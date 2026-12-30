"""Owner-native semantic epoch derivation and chronology composition.

This module composes complete receipts supplied by L5, Lex, Catalog
Acquisition, and the bounded Fabric source owner. Owner adapters read their
own evidence. The common commitment head stays separate from native authority.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from collections.abc import Mapping as MappingABC
from collections.abc import Sequence as SequenceABC
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NoReturn, Protocol, Self, get_args, get_origin

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.core import artifacts, canon, contracts
from polisyos.core.artifacts import artifact_manifest_profile_sha256
from polisyos.runtime.quality.chronology_qualification import (
    NativeChronologyAuthorityAdapter,
    QualificationConsumer,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from polisyos.runtime.quality.acquisition_executor import AdmissionPassport
    from polisyos.runtime.quality.epoch_deployment import EpochDeployment
    from polisyos.runtime.quality.epoch_source_boundary import (
        ManagedFabricSourceCutEpochBoundaryAdapter,
    )

ArtifactID = artifacts.ArtifactID
ArtifactRef = artifacts.ArtifactRef
ArtifactStore = artifacts.ArtifactStore
ArtifactWriteOptions = artifacts.ArtifactWriteOptions
InputRef = artifacts.InputRef
from_canonical_bytes = canon.from_canonical_bytes
chronology_contract = contracts.chronology
epoch_contract = contracts.epoch
Digest = epoch_contract.Digest
BoundaryOwnerKind = Literal[
    "l5_schema_regime", "lex_amendment_window", "catalog_acquisition", "fabric_source_cut"
]

_SCOPE_PREFIX = b"polisyos.epoch.scope.v1\0"
_BOUNDARY_REGISTRY_PREFIX = b"polisyos.epoch.boundary-registry.v1\0"
_BOUNDARY_DENOMINATOR_PREFIX = b"polisyos.epoch.boundary-denominator.v1\0"
_FACET_REGISTRY_PREFIX = b"polisyos.epoch.facet-registry.v1\0"
_FACET_DENOMINATOR_PREFIX = b"polisyos.epoch.facet-denominator.v1\0"
_MANIFEST_PREFIX = b"polisyos.epoch.semantic-manifest.v1\0"
_EPOCH_PREFIX = b"polisyos.epoch.semantic-version.v1\0"
_VARIABLE_SOURCE_CORE_KINDS = frozenset(
    {"catalog.variable_semantic_definition", "catalog.variable_representation"}
)


class _EpochModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _NativePolicyTrustSnapshot(_EpochModel):
    """Exact wire shape emitted by the native chronology owner."""

    schema_version: Literal["polisyos.epoch.native-policy-trust.v1"]
    keys: tuple[tuple[str, Digest, tuple[str, ...]], ...]
    revoked_key_ids: tuple[str, ...]


class _NativeOwnerVerificationReceipt(_EpochModel):
    """Exact wire shape binding one owner verification to its trust snapshot."""

    schema_version: Literal["polisyos.epoch.native-owner-verification.v1"]
    candidate_content_hash: Digest
    signed_policy_admission_ref: ArtifactRef
    owner_relation_ref: ArtifactRef
    native_predicate_evidence_refs: tuple[ArtifactRef, ...]
    trust_snapshot_ref: ArtifactRef
    verifier_provenance_ref: ArtifactRef


def _sha256(*chunks: bytes) -> Digest:
    digest = hashlib.sha256()
    for chunk in chunks:
        digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


def _model_hash(prefix: bytes, value: BaseModel | dict[str, object]) -> Digest:
    return _sha256(prefix, epoch_contract.canonical_epoch_bytes(value))


def _raw_cas_hash(payload: bytes) -> Digest:
    return _sha256(payload)


def _selected_cas_ref_matches_owner_projection(
    selected: ArtifactRef,
    owner: ArtifactRef | MappingABC[str, object] | object,
) -> bool:
    """Reconcile one selected CAS view with its typed owner projection."""
    try:
        owner_ref = owner if isinstance(owner, ArtifactRef) else ArtifactRef.model_validate(owner)
    except TypeError, ValueError:
        return False
    selected_identity = (str(selected.artifact_id), selected.kind, selected.media_type)
    owner_identity = (str(owner_ref.artifact_id), owner_ref.kind, owner_ref.media_type)
    return (
        selected_identity == owner_identity
        and selected.manifest_profile_sha256 is not None
        and owner_ref.manifest_profile_sha256 in (None, selected.manifest_profile_sha256)
    )


def _artifact_ref_graph(value: object) -> tuple[ArtifactRef, ...]:
    """Walk every typed reference in a model or persisted owner projection."""
    found: list[ArtifactRef] = []

    def visit(item: object) -> None:
        if isinstance(item, ArtifactRef):
            found.append(item)
            return
        if isinstance(item, BaseModel):
            for name in item.__class__.model_fields:
                visit(getattr(item, name))
            return
        if isinstance(item, MappingABC):
            if {"artifact_id", "kind", "media_type"}.issubset(item):
                try:
                    found.append(ArtifactRef.model_validate(item))
                except (TypeError, ValueError) as exc:
                    raise ValueError("selected reference graph contains a malformed ref") from exc
                return
            for nested in item.values():
                visit(nested)
            return
        if isinstance(item, SequenceABC) and not isinstance(item, str | bytes | bytearray):
            for nested in item:
                visit(nested)

    visit(value)
    return tuple(found)


_EPOCH_COORDINATE_REF_FIELDS = (
    ("valid_effect_coordinate_evidence_ref", "valid_effect_coordinate_ref", "valid_effect"),
    (
        "visibility_knowledge_cutoff_evidence_ref",
        "visibility_knowledge_cutoff_ref",
        "visibility_knowledge_cutoff",
    ),
    (
        "purpose_admission_cutoff_evidence_ref",
        "purpose_admission_cutoff_ref",
        "purpose_admission_cutoff",
    ),
)


def _epoch_coordinate_bindings(
    value: object,
) -> dict[tuple[str, str, str], tuple[str, str]]:
    """Bind complete typed query refs to role digests; ignore digest-only projections."""
    bindings: dict[tuple[str, str, str], tuple[str, str]] = {}
    evidence_fields = frozenset(ref for ref, _, _ in _EPOCH_COORDINATE_REF_FIELDS)
    digest_fields = frozenset(digest for _, digest, _ in _EPOCH_COORDINATE_REF_FIELDS)

    def visit(item: object) -> None:
        if isinstance(item, ArtifactRef):
            return
        if isinstance(item, BaseModel):
            mapping = {name: getattr(item, name) for name in item.__class__.model_fields}
        elif isinstance(item, MappingABC):
            if {"artifact_id", "kind", "media_type"}.issubset(item):
                return
            mapping = item
        else:
            if isinstance(item, SequenceABC) and not isinstance(item, str | bytes | bytearray):
                for nested in item:
                    visit(nested)
            return
        present_refs = evidence_fields.intersection(mapping)
        if present_refs:
            if present_refs != evidence_fields or not digest_fields.issubset(mapping):
                raise ValueError("epoch coordinate query lacks all typed role refs and digests")
            query = EpochResolutionQuery.model_validate(mapping)
            digests = tuple(mapping[digest] for _, digest, _ in _EPOCH_COORDINATE_REF_FIELDS)
            expected_context = epoch_contract.epoch_query_context_ref(
                family="epoch",
                scope_bytes=query.scope_identity.identity_bytes,
                authority_purpose=query.authority_purpose,
                coordinate_refs=digests,
            )
            if query.requested_query_context_ref != expected_context:
                raise ValueError("epoch coordinate query context differs from its role digests")
            for ref_field, digest_field, role in _EPOCH_COORDINATE_REF_FIELDS:
                ref = getattr(query, ref_field)
                if epoch_contract.acquisition_native_coordinate_role(ref.kind) != role:
                    raise ValueError("epoch coordinate query kind differs from its typed role")
                identity = _selected_ref_identity(ref)
                binding = (role, getattr(query, digest_field))
                previous = bindings.setdefault(identity, binding)
                if previous != binding:
                    raise ValueError("epoch coordinate ref has conflicting role bindings")
        for nested in mapping.values():
            visit(nested)

    visit(value)
    return bindings


def _codec_canon_spec(profile: artifacts.CanonInfo) -> canon.CanonSpec:
    """Recreate the Core canonical settings declared by one exact manifest profile."""
    return canon.CanonSpec(
        name=profile.name,
        version=profile.version,
        forbid_floats=profile.forbid_floats,
        forbid_nan_inf=profile.forbid_nan_inf,
        exclude_none=profile.exclude_none,
        max_depth=profile.max_depth,
        sort_keys=profile.sort_keys,
        separators=profile.separators,
        ensure_ascii=profile.ensure_ascii,
    )


def _is_aware_datetime(value: object) -> bool:
    """Return whether one producer timestamp carries a real timezone offset."""
    return (
        isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None
    )


def _connector_cache_payload_mapping(payload: bytes, *, media_type: str) -> dict[str, object]:
    """Read the serializer envelope without executing or decoding opaque payloads."""
    prefix = "application/vnd.polisyos.cached-result+"
    allowed_inner = {"application/json", "application/parquet", "application/pickle"}
    if not media_type.startswith(prefix):
        raise ValueError("connector cache outer media type is not registered")
    inner_media_type = media_type[len(prefix) :]
    if inner_media_type not in allowed_inner or media_type != prefix + inner_media_type:
        raise ValueError("connector cache inner media type is not registered")
    if len(payload) < 5:
        raise ValueError("connector cache payload has no complete envelope")
    envelope_size = int.from_bytes(payload[:4], "big")
    envelope_end = 4 + envelope_size
    if envelope_size == 0 or envelope_end >= len(payload):
        raise ValueError("connector cache envelope or data payload is empty")
    envelope_bytes = payload[4:envelope_end]
    try:
        envelope = canon.from_canonical_bytes(envelope_bytes)
    except (TypeError, ValueError) as exc:
        raise ValueError("connector cache envelope is malformed") from exc
    expected_keys = {
        "schema_id",
        "schema_version",
        "version",
        "fetched_at",
        "source_updated_at",
        "evidence_ref",
        "completeness",
        "quality_tier",
        "quality_flags",
        "row_count",
        "data_media_type",
        "has_more",
        "next_page_token",
        "total_count",
        "fetch_duration_ms",
        "bytes_transferred",
        "resilience",
        "pii_scan",
    }
    if (
        not isinstance(envelope, dict)
        or set(envelope) != expected_keys
        or canon.to_canonical_bytes(envelope, canon.CanonSpec(forbid_floats=False))
        != envelope_bytes
    ):
        raise ValueError("connector cache envelope differs from ResultSerializer v1")
    if envelope["data_media_type"] != inner_media_type:
        raise ValueError("connector cache envelope media differs from its manifest")
    if (
        type(envelope["schema_id"]) is not str
        or not envelope["schema_id"]
        or type(envelope["schema_version"]) is not str
        or not _is_aware_datetime(envelope["fetched_at"])
        or type(envelope["row_count"]) is not int
        or envelope["row_count"] < 0
        or type(envelope["has_more"]) is not bool
        or type(envelope["quality_tier"]) is not int
        or not isinstance(envelope["quality_flags"], list)
        or any(type(flag) is not str for flag in envelope["quality_flags"])
        or type(envelope["bytes_transferred"]) is not int
        or envelope["bytes_transferred"] < 0
        or type(envelope["fetch_duration_ms"]) not in {int, float}
        or envelope["fetch_duration_ms"] < 0
        or type(envelope["completeness"]) not in {int, float}
        or not 0 <= envelope["completeness"] <= 1
    ):
        raise ValueError("connector cache envelope fields differ from FetchResult")
    if envelope["source_updated_at"] is not None and not _is_aware_datetime(
        envelope["source_updated_at"]
    ):
        raise ValueError("connector cache source update time is malformed")
    if envelope["next_page_token"] is not None and type(envelope["next_page_token"]) is not str:
        raise ValueError("connector cache pagination token is malformed")
    if envelope["total_count"] is not None and type(envelope["total_count"]) is not int:
        raise ValueError("connector cache total count is malformed")
    if envelope["resilience"] is not None and not isinstance(envelope["resilience"], dict):
        raise ValueError("connector cache resilience envelope is malformed")
    if envelope["pii_scan"] is not None and not isinstance(envelope["pii_scan"], dict):
        raise ValueError("connector cache PII envelope is malformed")
    from polisyos.ir.connectors import DataVersion, QualityTier

    _version = DataVersion.model_validate(envelope["version"])
    QualityTier(envelope["quality_tier"])
    if envelope["evidence_ref"] is not None:
        contracts.EvidenceBundleRef.model_validate(envelope["evidence_ref"])
    data_bytes = payload[envelope_end:]
    if inner_media_type == "application/json":
        decoded = canon.from_canonical_bytes(data_bytes)
        if (
            not isinstance(decoded, dict | list)
            or canon.to_canonical_bytes(decoded, canon.CanonSpec(forbid_floats=False)) != data_bytes
        ):
            raise ValueError("connector cache JSON data differs from ResultSerializer")
    elif inner_media_type == "application/parquet":
        if not data_bytes.startswith(b"PAR1") or not data_bytes.endswith(b"PAR1"):
            raise ValueError("connector cache Parquet framing differs from its media type")
    elif len(data_bytes) <= 32:
        raise ValueError("connector cache pickle envelope has no opaque payload")
    return {str(key): value for key, value in envelope.items()}


def _selected_ref_identity(ref: ArtifactRef) -> tuple[str, str, str]:
    return (str(ref.artifact_id), ref.kind, ref.media_type)


def _selected_ref_graph_profiles(value: object) -> dict[tuple[str, str, str], str] | None:
    """Require one explicit selected profile for every ref in the typed graph."""
    try:
        refs = _artifact_ref_graph(value)
    except TypeError, ValueError:
        return None
    if not refs:
        return None
    profiles: dict[tuple[str, str, str], str] = {}
    for ref in refs:
        codec = epoch_contract.acquisition_artifact_codec(ref.kind, media_type=ref.media_type)
        if codec is not None and codec.payload_format == "identity_token":
            if codec.media_type != ref.media_type or ref.manifest_profile_sha256 is not None:
                return None
            continue
        profile = ref.manifest_profile_sha256
        if profile is None:
            return None
        identity = _selected_ref_identity(ref)
        prior = profiles.setdefault(identity, profile)
        if prior != profile:
            return None
    return profiles or None


def _load_selected_acquisition_mapping(
    store: ArtifactStore, ref: ArtifactRef, *, expected_kind: str
) -> dict[str, object]:
    """Resolve one selected acquisition payload through its registered byte codec."""
    if expected_kind == epoch_contract.L5_CANDIDATE_SCOPE_ASSUMPTION_KIND:
        return epoch_contract.load_l5_candidate_scope_assumption(store=store, ref=ref).model_dump(
            mode="json"
        )
    codec = epoch_contract.acquisition_artifact_codec(expected_kind, media_type=ref.media_type)
    if codec is not None and codec.payload_format == "epoch_frame" and codec.canon is not None:
        return epoch_contract.load_verified_epoch_statement(
            store=store,
            ref=ref,
            expected_kind=expected_kind,
            expected_media_type=codec.media_type,
        )
    if (
        codec is None
        or ref.manifest_profile_sha256 is None
        or ref.kind != expected_kind
        or ref.media_type != codec.media_type
    ):
        raise ValueError("selected acquisition artifact selector is not established")
    if codec.payload_format in {"identity_token", "unresolved_reference"}:
        raise ValueError("selected reference has no evidence-byte resolver")
    if expected_kind in _VARIABLE_SOURCE_CORE_KINDS:
        # Reuse the actual Core owners, including their selected-profile and
        # typed-schema checks; the evidence documents remain candidate inputs.
        manifest = store.get_manifest(ref)
        if expected_kind == "catalog.variable_semantic_definition":
            definition = artifacts.validate_core_model_json_artifact(
                contracts.VariableSemanticDefinition, store, ref
            )
            expected_inputs = tuple(
                artifacts.input_ref_from_artifact_ref(item, role="definition_evidence")
                for item in definition.definition_evidence_refs
            )
            if tuple(manifest.inputs) != expected_inputs:
                raise ValueError("selected variable definition manifest inputs differ")
            return definition.model_dump(mode="json")
        representation = contracts.load_variable_representation(
            store, contracts.VariableRepresentationRef.model_validate(ref.model_dump())
        )
        return representation.model_dump(mode="json")
    expected_schema = epoch_contract._known_epoch_statement_manifest_schema(expected_kind, codec)
    if codec.canon is not None:
        input_expectation = epoch_contract._known_epoch_statement_manifest_inputs(expected_kind)
        manifest = epoch_contract._preflight_core_manifest_profile(
            store=store,
            selector=ref,
            expected_kind=expected_kind,
            expected_media_type=codec.media_type,
            expected_canon=codec.canon,
            expected_schema=expected_schema,
            require_selected_profile=False,
            expected_inputs=input_expectation,
        )
    else:
        input_expectation = (
            epoch_contract._known_epoch_statement_manifest_inputs(expected_kind)
            if expected_kind == "epoch.chronology_query_context"
            else None
        )
        manifest = store.get_manifest(ref)
        exact_profile_mismatch = isinstance(
            input_expectation, epoch_contract._ExactManifestInputClosure
        ) and (
            getattr(manifest, "artifact_id", None) != ref.artifact_id
            or getattr(manifest, "kind", None) != expected_kind
            or getattr(manifest, "media_type", None) != codec.media_type
            or getattr(manifest, "canon", None) != codec.canon
            or getattr(manifest, "inputs", None) != list(input_expectation.refs)
            or artifact_manifest_profile_sha256(manifest) != ref.manifest_profile_sha256
        )
        if (
            not epoch_contract._manifest_schema_matches(manifest, expected_schema)
            or exact_profile_mismatch
        ):
            raise ValueError("selected acquisition artifact manifest profile differs")
    report = store.verify(ref)
    payload = store.get_bytes(ref)
    observed_manifest = store.get_manifest(ref)
    if observed_manifest != manifest:
        raise ValueError("selected acquisition artifact manifest changed after profile preflight")
    manifest = observed_manifest
    if (
        not bool(getattr(report, "ok", False))
        or _raw_cas_hash(payload) != str(ref.artifact_id)
        or getattr(manifest, "artifact_id", None) != ref.artifact_id
        or getattr(manifest, "kind", None) != expected_kind
        or getattr(manifest, "media_type", None) != codec.media_type
        or getattr(manifest, "canon", None) != codec.canon
        or artifacts.artifact_manifest_profile_sha256(manifest) != ref.manifest_profile_sha256
        or not epoch_contract._manifest_schema_matches(manifest, expected_schema)
    ):
        raise ValueError("selected acquisition artifact manifest or bytes differ")
    if expected_kind == "epoch.chronology_query_context":
        epoch_contract._validate_chronology_query_context_payload(payload)
        return {}
    if codec.payload_format in {
        "opaque_bytes",
        "native_coordinate",
        "full_prefix_bundle",
    }:
        return {}
    if codec.payload_format == "connector_cache_payload":
        return _connector_cache_payload_mapping(payload, media_type=codec.media_type)
    if codec.payload_format == "epoch_frame":
        from polisyos.core.artifacts import load_core_json_frame_records

        frames = chronology_contract._split_framed_records(payload)
        if len(frames) != 1:
            raise ValueError("selected acquisition frame denominator differs")
        records = load_core_json_frame_records(store, ref, raw_payload_bytes=payload)
        if len(records) != 1 or not isinstance(records[0], dict):
            raise ValueError("selected acquisition artifact is not one mapping")
        mapping = dict(records[0])
        if ref.kind == "epoch.history_append_receipt":
            statement = epoch_contract.SemanticEpochHistoryAppendReceiptStatement.model_validate(
                mapping
            )
            del statement
            if epoch_contract.canonical_epoch_bytes(mapping) != frames[0]:
                raise ValueError("history append receipt is not exact canonical wire data")
            return mapping
        if ref.kind == "epoch.production_receipt":
            epoch_contract.SemanticEpochProductionReceiptStatement.model_validate(mapping)
            if epoch_contract.canonical_epoch_bytes(mapping) != frames[0]:
                raise ValueError("production receipt is not exact canonical wire data")
            return mapping
        return mapping
    if codec.payload_format in {"full_prefix_verification", "native_projection"}:
        records = chronology_contract._split_framed_records(payload)
        if len(records) != 1:
            raise ValueError("selected chronology statement frame denominator differs")
        raw_mapping = canon.from_canonical_bytes(records[0])
        if (
            not isinstance(raw_mapping, dict)
            or chronology_contract._canonical_raw_bytes(raw_mapping) != records[0]
        ):
            raise ValueError("selected chronology statement is not canonical mapping data")
        statement_model = (
            chronology_contract.FullPrefixVerificationStatement
            if codec.payload_format == "full_prefix_verification"
            else chronology_contract.NativeChronologyProjectionStatement
        )
        statement = statement_model.model_validate(raw_mapping)
        canonical_mapping = chronology_contract._raw_model_mapping(statement)
        if chronology_contract._canonical_raw_bytes(canonical_mapping) != records[0]:
            raise ValueError("selected chronology statement differs from typed wire data")
        input_expectation = epoch_contract._known_epoch_statement_manifest_inputs(expected_kind)
        if isinstance(input_expectation, epoch_contract._PayloadDerivedManifestInputClosure):
            expected_inputs = epoch_contract._epoch_statement_manifest_inputs_after_decode(
                expected_kind, canonical_mapping
            )
            epoch_contract._verify_decoded_manifest_input_closure(
                manifest=manifest,
                expectation=input_expectation,
                decoded_inputs=expected_inputs,
                failure_message="chronology statement manifest input closure differs",
            )
        return canonical_mapping
    try:
        mapping = (
            from_canonical_bytes(payload)
            if codec.payload_format == "producer_json"
            else json.loads(payload)
        )
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise ValueError("selected owner JSON bytes are malformed") from exc
    if not isinstance(mapping, dict):
        raise ValueError("selected owner JSON artifact is not a mapping")
    if (
        codec.payload_format == "canonical_json"
        and epoch_contract.canonical_epoch_bytes(mapping) != payload
    ):
        raise ValueError("selected owner JSON differs from its declared canonical bytes")
    if codec.payload_format == "producer_json":
        if (
            codec.canon is None
            or canon.to_canonical_bytes(mapping, _codec_canon_spec(codec.canon)) != payload
        ):
            raise ValueError("selected producer JSON differs from its declared canonical bytes")
    elif codec.payload_format not in {"canonical_json", "raw_json"}:
        raise ValueError("selected acquisition payload format is unsupported")
    result = {str(key): value for key, value in mapping.items()}
    if expected_kind == "fabric.evidence_bundle":
        epoch_contract._verify_decoded_evidence_bundle_manifest_inputs(
            manifest=manifest,
            decoded=result,
        )
    if expected_kind == "fabric.data_snapshot":
        epoch_contract._verify_decoded_data_snapshot_manifest_inputs(
            manifest=manifest,
            decoded=result,
        )
        snapshot = artifacts.validate_core_model_json_artifact(contracts.DataSnapshot, store, ref)
        from polisyos.runtime.quality.data_snapshot_lineage import (
            validate_data_snapshot_owner_lineage,
        )

        validate_data_snapshot_owner_lineage(store, ref, snapshot)
    return result


def _load_owner_projection_mapping(
    store: ArtifactStore, ref: ArtifactRef
) -> tuple[ArtifactRef, dict[str, object]]:
    """Resolve an owner ref without a selector through its actual default manifest.

    The shared Core reader preserves the ref and refuses when the manifest itself
    lacks the declared Core profile.
    """
    codec = epoch_contract.acquisition_artifact_codec(ref.kind, media_type=ref.media_type)
    if (
        codec is None
        or codec.payload_format
        not in {
            "epoch_frame",
            "canonical_json",
            "raw_json",
            "producer_json",
            "selected_core_json",
            "connector_cache_payload",
            "opaque_bytes",
            "native_coordinate",
            "full_prefix_bundle",
            "full_prefix_verification",
            "native_projection",
        }
        or codec.media_type != ref.media_type
    ):
        raise ValueError("owner reference has no registered content resolver")
    if ref.kind in {"epoch.semantic_manifest", "epoch.production_receipt"}:
        return ref, _load_selected_acquisition_mapping(store, ref, expected_kind=ref.kind)
    if ref.manifest_profile_sha256 is None:
        manifest = store.get_manifest(ref)
        if (
            getattr(manifest, "artifact_id", None) != ref.artifact_id
            or getattr(manifest, "kind", None) != ref.kind
            or getattr(manifest, "media_type", None) != codec.media_type
            or (
                ref.kind not in _VARIABLE_SOURCE_CORE_KINDS
                and getattr(manifest, "canon", None) != codec.canon
            )
        ):
            raise ValueError("owner default manifest differs from its registered codec")
        profile = artifacts.artifact_manifest_profile_sha256(manifest)
        if not profile:
            raise ValueError("owner projection default manifest profile is not established")
        selected_ref = ArtifactRef.model_validate(
            ref.model_dump(mode="json") | {"manifest_profile_sha256": profile}
        )
    else:
        selected_ref = ref
    mapping = _load_selected_acquisition_mapping(
        store, selected_ref, expected_kind=selected_ref.kind
    )
    return selected_ref, mapping


def _read_native_owner_wire_artifact[ModelT: BaseModel](
    store: ArtifactStore,
    ref: ArtifactRef,
    *,
    expected_kind: str,
    model: type[ModelT],
) -> tuple[ArtifactRef, ModelT, bytes]:
    """Read one exact canonical raw owner artifact with its selected manifest."""
    from polisyos.core import FileSystemSignedArtifactEvidenceRepository

    if ref.kind != expected_kind or ref.media_type != "application/octet-stream":
        raise ValueError("native owner wire artifact selector differs")
    manifest = store.get_manifest(ref)
    profile = artifact_manifest_profile_sha256(manifest)
    if (
        manifest.artifact_id != ref.artifact_id
        or manifest.kind != ref.kind
        or manifest.media_type != ref.media_type
        or not profile
        or (ref.manifest_profile_sha256 is not None and ref.manifest_profile_sha256 != profile)
        or manifest.artifact_schema is not None
        or manifest.canon is not None
        or manifest.inputs
    ):
        raise ValueError("native owner wire manifest differs")
    selected_ref = ArtifactRef.model_validate(
        ref.model_dump(mode="json") | {"manifest_profile_sha256": profile}
    )
    payload = FileSystemSignedArtifactEvidenceRepository(store).read_raw(artifact_ref=selected_ref)
    if _raw_cas_hash(payload) != str(selected_ref.artifact_id):
        raise ValueError("native owner wire bytes differ from CAS identity")
    frames = chronology_contract._split_framed_records(payload)
    if len(frames) != 1:
        raise ValueError("native owner wire artifact has an unexpected frame count")
    mapping = json.loads(frames[0])
    if (
        not isinstance(mapping, dict)
        or chronology_contract._canonical_raw_bytes(mapping) != frames[0]
    ):
        raise ValueError("native owner wire artifact is not canonical")
    decoded = model.model_validate(mapping)
    if (
        chronology_contract._canonical_raw_bytes(chronology_contract._raw_model_mapping(decoded))
        != frames[0]
    ):
        raise ValueError("native owner wire artifact differs from its strict codec")
    return selected_ref, decoded, payload


def _replace_epoch_model[ModelT: BaseModel](model: ModelT, **updates: object) -> ModelT:
    mapping = model.model_dump(mode="python")
    mapping.update(updates)
    return type(model).model_validate(mapping)


def _read_native_applicable_denominator(
    store: ArtifactStore,
    denominator: chronology_contract.PersistedApplicablePredicateDenominator,
    reconciliation: chronology_contract.NativeChronologyReconciliation,
) -> tuple[ArtifactRef, tuple[InputRef, ...]]:
    """Reopen the typed denominator under its exact Core schema and input closure."""
    from polisyos.core.artifacts import load_core_json_frame_records

    ref = denominator.artifact_ref
    manifest = store.get_manifest(ref)
    schema = manifest.artifact_schema
    profile = artifact_manifest_profile_sha256(manifest)
    candidate = reconciliation.owner_context.owner_qualified_candidate.candidate
    owner = reconciliation.owner_context.owner_qualified_candidate.owner_relation_verification
    expected_inputs = (
        artifacts.input_ref_from_artifact_ref(
            owner.verification_receipt_ref, role="owner_qualification_receipt"
        ),
        artifacts.input_ref_from_artifact_ref(
            candidate.native_denominator_artifact_ref, role="native_denominator"
        ),
        artifacts.input_ref_from_artifact_ref(
            candidate.query_context_artifact_ref, role="query_context"
        ),
        *(
            artifacts.input_ref_from_artifact_ref(member.native_artifact_ref, role="native_member")
            for member in candidate.ordered_members
        ),
    )
    if (
        manifest.artifact_id != ref.artifact_id
        or manifest.kind != "core.chronology.applicable_predicate_denominator"
        or manifest.media_type != "application/octet-stream"
        or schema is None
        or schema.name != "polisyos.chronology.ApplicablePredicateDenominator"
        or schema.version != "1"
        or manifest.canon
        != chronology_contract.CanonInfo.from_spec(chronology_contract.CHRONOLOGY_CANON_SPEC)
        or tuple(manifest.inputs) != expected_inputs
        or not profile
        or (ref.manifest_profile_sha256 is not None and ref.manifest_profile_sha256 != profile)
    ):
        raise ValueError("native applicable denominator manifest differs")
    selected_ref = ArtifactRef.model_validate(
        ref.model_dump(mode="json") | {"manifest_profile_sha256": profile}
    )
    if not store.verify(selected_ref).ok:
        raise ValueError("native applicable denominator integrity is not established")
    payload = store.get_bytes(selected_ref)
    if _raw_cas_hash(payload) != str(selected_ref.artifact_id):
        raise ValueError("native applicable denominator bytes differ")
    frames = chronology_contract._split_framed_records(payload)
    if len(frames) != 1:
        raise ValueError("native applicable denominator frame count differs")
    raw = load_core_json_frame_records(store, selected_ref, raw_payload_bytes=payload)[0]
    if not isinstance(raw, dict) or chronology_contract._canonical_raw_bytes(raw) != frames[0]:
        raise ValueError("native applicable denominator is not canonical")
    statement = chronology_contract.ApplicablePredicateDenominatorStatement.model_validate(raw)
    if (
        statement != denominator.statement
        or chronology_contract._denominator_content_hash(statement)
        != denominator.denominator_content_hash
        or _raw_cas_hash(payload) != denominator.cas_raw_bytes_hash
    ):
        raise ValueError("native applicable denominator statement differs")
    return selected_ref, expected_inputs


def _native_trust_rows_are_well_formed(snapshot: _NativePolicyTrustSnapshot) -> bool:
    key_pairs = [(identity, pem_hash) for identity, pem_hash, _ in snapshot.keys]
    return (
        all(
            identity and roles and len(roles) == len(set(roles))
            for identity, _, roles in snapshot.keys
        )
        and len(key_pairs) == len(set(key_pairs))
        and len(snapshot.revoked_key_ids) == len(set(snapshot.revoked_key_ids))
    )


def _native_projection_requalification_is_exact(
    selected_ref: ArtifactRef,
    persisted: chronology_contract.NativeChronologyProjectionStatement,
    fresh: chronology_contract.NativeChronologyQualified,
) -> bool:
    return (
        fresh.reconciliation == persisted.reconciliation
        and fresh.proof_result == persisted.proof_result
        and fresh.projection_receipt.statement == persisted
        and _selected_cas_ref_matches_owner_projection(
            selected_ref, fresh.projection_receipt.artifact_ref
        )
    )


def _native_projection_requalification_matches(
    *,
    store: ArtifactStore,
    selected_projection_ref: ArtifactRef,
    persisted: chronology_contract.NativeChronologyProjectionStatement,
    fresh: chronology_contract.NativeChronologyQualified,
    deployment: object,
) -> bool:
    """Allow only a verified additive trust snapshot refresh of a native projection.

    The existing exact path returns before opening additional owner artifacts.
    The compatibility path reopens the historical projection, receipts and trust
    snapshots, then proves the original signed admission remains trusted under
    the current deployment and that every non-trust semantic field is unchanged.
    """
    if not isinstance(fresh, chronology_contract.NativeChronologyQualified):
        return False
    fresh_projection = fresh.projection_receipt
    if _native_projection_requalification_is_exact(selected_projection_ref, persisted, fresh):
        return True

    try:
        from polisyos.core import FileSystemSignedArtifactEvidenceRepository, security

        old_selected_ref, old_mapping = _load_owner_projection_mapping(
            store, selected_projection_ref
        )
        old_reopened = chronology_contract.NativeChronologyProjectionStatement.model_validate(
            old_mapping
        )
        if (
            old_reopened != persisted
            or not _selected_cas_ref_matches_owner_projection(
                old_selected_ref, selected_projection_ref
            )
            or fresh.proof_result != persisted.proof_result
            or fresh.reconciliation.owner_context.query
            != persisted.reconciliation.owner_context.query
        ):
            return False
        fresh_selected_ref, fresh_mapping = _load_owner_projection_mapping(
            store, fresh_projection.artifact_ref
        )
        if chronology_contract.NativeChronologyProjectionStatement.model_validate(
            fresh_mapping
        ) != fresh_projection.statement or not _selected_cas_ref_matches_owner_projection(
            fresh_selected_ref, fresh_projection.artifact_ref
        ):
            return False

        old_context = persisted.reconciliation.owner_context
        old_qualified = old_context.owner_qualified_candidate
        old_owner = old_qualified.owner_relation_verification
        old_provenance = old_owner.policy_owner_provenance
        current_reconciliation = fresh.reconciliation
        current_context = current_reconciliation.owner_context
        current_owner = current_context.owner_qualified_candidate.owner_relation_verification
        current_provenance = current_owner.policy_owner_provenance
        old_receipt_ref, old_receipt, old_receipt_bytes = _read_native_owner_wire_artifact(
            store,
            old_owner.verification_receipt_ref,
            expected_kind="epoch.native_owner_verification",
            model=_NativeOwnerVerificationReceipt,
        )
        current_receipt_ref, current_receipt, current_receipt_bytes = (
            _read_native_owner_wire_artifact(
                store,
                current_owner.verification_receipt_ref,
                expected_kind="epoch.native_owner_verification",
                model=_NativeOwnerVerificationReceipt,
            )
        )
        if (
            old_receipt_ref.artifact_id != old_owner.verification_receipt_ref.artifact_id
            or current_receipt_ref.artifact_id != current_owner.verification_receipt_ref.artifact_id
            or old_receipt.candidate_content_hash
            != chronology_contract._native_candidate_content_hash(old_qualified.candidate)
            or current_receipt.candidate_content_hash
            != chronology_contract._native_candidate_content_hash(
                current_context.owner_qualified_candidate.candidate
            )
            or old_receipt.signed_policy_admission_ref != old_provenance.verification_receipt_ref
            or current_receipt.signed_policy_admission_ref
            != current_provenance.verification_receipt_ref
            or old_receipt.owner_relation_ref != old_owner.owner_relation_ref
            or current_receipt.owner_relation_ref != current_owner.owner_relation_ref
            or old_receipt.trust_snapshot_ref != old_provenance.trust_snapshot_ref
            or current_receipt.trust_snapshot_ref != current_provenance.trust_snapshot_ref
            or old_provenance.trust_snapshot_content_hash
            != str(old_provenance.trust_snapshot_ref.artifact_id)
            or current_provenance.trust_snapshot_content_hash
            != str(current_provenance.trust_snapshot_ref.artifact_id)
            or old_owner.verification_receipt_content_hash
            != str(old_owner.verification_receipt_ref.artifact_id)
            or current_owner.verification_receipt_content_hash
            != str(current_owner.verification_receipt_ref.artifact_id)
            or old_receipt_bytes
            != chronology_contract._frame_record(
                chronology_contract._canonical_raw_bytes(
                    chronology_contract._raw_model_mapping(old_receipt)
                )
            )
        ):
            return False

        normalized_old_receipt = _replace_epoch_model(
            old_receipt, trust_snapshot_ref=current_receipt.trust_snapshot_ref
        )
        expected_current_receipt_bytes = chronology_contract._frame_record(
            chronology_contract._canonical_raw_bytes(
                chronology_contract._raw_model_mapping(normalized_old_receipt)
            )
        )
        if expected_current_receipt_bytes != current_receipt_bytes:
            return False

        old_trust_ref, old_trust, _ = _read_native_owner_wire_artifact(
            store,
            old_receipt.trust_snapshot_ref,
            expected_kind="epoch.native_policy_trust",
            model=_NativePolicyTrustSnapshot,
        )
        current_trust_ref, current_trust, _ = _read_native_owner_wire_artifact(
            store,
            current_receipt.trust_snapshot_ref,
            expected_kind="epoch.native_policy_trust",
            model=_NativePolicyTrustSnapshot,
        )
        if (
            old_trust_ref.artifact_id != old_receipt.trust_snapshot_ref.artifact_id
            or current_trust_ref.artifact_id != current_receipt.trust_snapshot_ref.artifact_id
            or not _native_trust_rows_are_well_formed(old_trust)
            or not _native_trust_rows_are_well_formed(current_trust)
            or old_trust.revoked_key_ids != current_trust.revoked_key_ids
        ):
            return False

        state = deployment._state()
        current_state_keys = tuple(
            (identity, security.raw_content_hash(pem), tuple(roles))
            for identity, pem, roles in state.keys
        )
        if current_trust.keys != current_state_keys or current_trust.revoked_key_ids != tuple(
            state.config.revoked_key_ids
        ):
            return False
        if not set(old_trust.keys).issubset(set(current_trust.keys)):
            return False

        old_denominator = persisted.reconciliation.applicable_predicate_denominator
        current_denominator = current_reconciliation.applicable_predicate_denominator
        old_denominator_ref, old_denominator_inputs = _read_native_applicable_denominator(
            store, old_denominator, persisted.reconciliation
        )
        current_denominator_ref, current_denominator_inputs = _read_native_applicable_denominator(
            store, current_denominator, current_reconciliation
        )
        if (
            current_denominator_ref.manifest_profile_sha256 is None
            or (old_denominator_inputs[0].role != "owner_qualification_receipt")
            or (current_denominator_inputs[0].role != "owner_qualification_receipt")
            or old_denominator_inputs[1:] != current_denominator_inputs[1:]
            or old_denominator_ref.artifact_id != current_denominator_ref.artifact_id
            or old_denominator_ref.kind != current_denominator_ref.kind
            or old_denominator_ref.media_type != current_denominator_ref.media_type
            or old_denominator.statement != current_denominator.statement
            or old_denominator.denominator_content_hash
            != current_denominator.denominator_content_hash
            or old_denominator.cas_raw_bytes_hash != current_denominator.cas_raw_bytes_hash
        ):
            return False
        normalized_old_provenance = _replace_epoch_model(
            old_provenance,
            trust_snapshot_ref=current_provenance.trust_snapshot_ref,
            trust_snapshot_content_hash=current_provenance.trust_snapshot_content_hash,
        )
        normalized_old_owner = _replace_epoch_model(
            old_owner,
            verification_receipt_ref=current_owner.verification_receipt_ref,
            verification_receipt_content_hash=current_owner.verification_receipt_content_hash,
            policy_owner_provenance=normalized_old_provenance,
        )
        normalized_old_candidate = _replace_epoch_model(
            old_qualified, owner_relation_verification=normalized_old_owner
        )
        normalized_old_context = _replace_epoch_model(
            old_context, owner_qualified_candidate=normalized_old_candidate
        )
        if (
            normalized_old_context != fresh.reconciliation.owner_context
            or persisted.reconciliation.authoritative_native_schema_profile
            != fresh.reconciliation.authoritative_native_schema_profile
        ):
            return False

        # The old receipt names a signed admission record. Verify that the old
        # trust rows actually include its signer, using current public key bytes
        # only where both identity and PEM digest match the historical snapshot.
        evidence_repository = FileSystemSignedArtifactEvidenceRepository(store)
        signed_admission = evidence_repository.read_exact(
            evidence_record_ref=old_receipt.signed_policy_admission_ref
        )
        signed_record = security.parse_canonical_statement(
            signed_admission.persisted.record_bytes,
            chronology_contract.SignedArtifactEvidenceRecord,
        )
        admission = security.parse_canonical_statement(
            signed_admission.blob_bytes,
            chronology_contract.PredicatePolicyAdmissionStatement,
        )
        query = old_context.query
        expected_key = chronology_contract.PredicatePolicySelectionKey(
            family=query.domain.family,
            proof_domain=query.domain.proof_domain,
            scope_ref=query.domain.scope_ref,
            authority_purpose=query.domain.authority_purpose,
            requested_cutoff_ref=query.requested_cutoff_ref,
        )
        if (
            signed_admission.persisted.evidence_record_ref
            != old_receipt.signed_policy_admission_ref
            or signed_record.artifact_ref != old_context.policy_admission_ref
            or old_context.policy_admission_content_hash
            != chronology_contract._policy_admission_content_hash(admission)
            or admission.key != expected_key
            or admission.requested_query_context_ref != query.requested_query_context_ref
            or admission.native_schema_profile
            != persisted.reconciliation.authoritative_native_schema_profile
            or admission.policy_ref != old_context.predicate_admission_policy_ref
            or admission.policy_content_hash != old_context.predicate_admission_policy_content_hash
            or admission.owner_relation_ref != old_owner.owner_relation_ref
            or admission.owner_relation_content_hash != old_owner.owner_relation_content_hash
        ):
            return False

        old_admission_rows = {
            (identity, pem_hash, roles)
            for identity, pem_hash, roles in old_trust.keys
            if "predicate_policy_admission" in roles
        }
        verifier = artifacts.Ed25519Verifier(strict_identity=True)
        signer_key_ids: set[str] = set()
        for identity, pem, roles in state.keys:
            row = (identity, security.raw_content_hash(pem), tuple(roles))
            if row in old_admission_rows:
                signer_key_ids.add(verifier.load_trusted_key_pem(pem, identity=identity))
        if not signer_key_ids:
            return False
        for key_id in old_trust.revoked_key_ids:
            verifier.add_revoked_key_id(key_id)
        signature = artifacts.DetachedSignature.model_validate_json(
            signed_admission.detached_signature_bytes
        )
        return signature.key_id in signer_key_ids and security.verify_signed_evidence(
            signed_admission, verifier=verifier
        )
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return False


def _data_snapshot_manifest_inputs_match(
    store: ArtifactStore,
    selected_snapshot_ref: ArtifactRef,
    snapshot: contracts.DataSnapshot,
) -> bool:
    """Reconcile typed snapshot edges and actual owner-family evidence."""
    if selected_snapshot_ref.manifest_profile_sha256 is None:
        return False
    manifest = store.get_manifest(selected_snapshot_ref)
    if (
        not store.verify(selected_snapshot_ref).ok
        or artifacts.artifact_manifest_profile_sha256(manifest)
        != selected_snapshot_ref.manifest_profile_sha256
    ):
        return False
    schema = getattr(manifest, "artifact_schema", None)
    if schema is None or schema.name != contracts.DataSnapshot.ARTIFACT_SCHEMA_NAME:
        return False
    try:
        from polisyos.core.contracts import data_snapshot_manifest_inputs_match

        if not data_snapshot_manifest_inputs_match(
            snapshot,
            manifest.inputs,
            schema_version=schema.version,
        ):
            return False
        from polisyos.runtime.quality.data_snapshot_lineage import (
            validate_data_snapshot_owner_lineage,
        )

        validate_data_snapshot_owner_lineage(store, selected_snapshot_ref, snapshot)
    except (OSError, TypeError, ValueError, RuntimeError):
        return False
    return True


def _verified_variable_document_leaves(
    store: ArtifactStore,
    *,
    kind: str,
    mapping: MappingABC[str, object],
) -> tuple[ArtifactRef, ...]:
    """Verify selected documents named in an already qualified typed source.

    Their bytes establish documentation identity, not semantic authority. This
    role-specific rule is not a codec for arbitrary unknown graph roots.
    """
    documents: list[ArtifactRef] = []
    if kind == "catalog.variable_semantic_definition":
        values = mapping.get("definition_evidence_refs")
        if not isinstance(values, (tuple, list)) or not values:
            raise ValueError("selected variable definition documents missing")
        documents.extend(
            contracts.SelectedVariableBindingRef.model_validate(item) for item in values
        )
    elif kind == "catalog.variable_representation":
        methodology = mapping.get("methodology_ref")
        if methodology is not None:
            documents.append(contracts.SelectedVariableBindingRef.model_validate(methodology))
    for document in documents:
        manifest = store.get_manifest(document)
        if (
            manifest.artifact_id != document.artifact_id
            or manifest.kind != document.kind
            or manifest.media_type != document.media_type
            or artifact_manifest_profile_sha256(manifest) != document.manifest_profile_sha256
            or not store.verify(document).ok
        ):
            raise ValueError("selected variable documentation differs")
    return tuple(documents)


def _l5_unresolved_scope_relation_reference_tokens(
    value: object, *, parent_kind: str
) -> frozenset[tuple[str, str, str, str | None]]:
    """Return only L5 relation identity refs from their validated owner role.

    Legacy L5 scope relations carry a provenance identifier without a CAS byte
    resolver. Their receipt and owner snapshot bind that identifier as typed
    provenance metadata; they do not select evidence bytes. Other unresolved
    references remain in the selected graph and fail closed.
    """
    if parent_kind == "l5.schema_regime_denominator_receipt":
        receipt = epoch_contract.L5SchemaRegimeDenominatorReceipt.model_validate(value)
        _validate_owner_receipt_reference_graph(receipt)
        relations = tuple(
            row.scope_relation for row in receipt.assessments if row.scope_relation is not None
        )
    elif parent_kind == "l5.schema_regime_owner_snapshot":
        _validate_owner_snapshot_reference_graph(value, owner_kind="l5_schema_regime")
        snapshot = _L5OwnerSnapshot.model_validate(value)
        relations = snapshot.scope_relations
    elif parent_kind == "l5.schema_regime_scope_registry":
        registry = _L5SchemaRegimeScopeRegistry.model_validate(value)
        relations = registry.relations
    else:
        raise ValueError("L5 relation metadata has no registered owner role")

    tokens: set[tuple[str, str, str, str | None]] = set()
    for relation in relations:
        ref = relation.relation_provenance_ref
        codec = epoch_contract.acquisition_artifact_codec(ref.kind, media_type=ref.media_type)
        if codec is None or codec.payload_format != "unresolved_reference":
            continue
        if (
            ref.kind != "l5.schema_regime_scope_relation"
            or ref.media_type != codec.media_type
            or ref.manifest_profile_sha256 is not None
        ):
            raise ValueError("L5 relation identity reference is not profileless and registered")
        tokens.add((*_selected_ref_identity(ref), ref.manifest_profile_sha256))
    return frozenset(tokens)


def _walk_verified_reference_graph(
    store: ArtifactStore,
    value: object,
    profiles: dict[tuple[str, str, str], str],
    *,
    allow_profileless_roots: bool,
    native_projection_qualifier: Callable[
        [ArtifactRef, chronology_contract.NativeChronologyProjectionStatement],
        chronology_contract.NativeChronologyQualified,
    ]
    | None = None,
    native_projection_requalification_matches: Callable[
        [
            ArtifactRef,
            chronology_contract.NativeChronologyProjectionStatement,
            chronology_contract.NativeChronologyQualified,
        ],
        bool,
    ]
    | None = None,
) -> dict[tuple[str, str, str], str] | None:
    """Resolve the whole selected CAS graph and bind every temporal leaf to a query."""
    try:
        coordinate_bindings = _epoch_coordinate_bindings(value)
        pending = [(ref, allow_profileless_roots) for ref in _artifact_ref_graph(value)]
    except TypeError, ValueError:
        return None
    resolved: set[tuple[tuple[str, str, str], str]] = set()
    deferred_native_projections: dict[
        tuple[tuple[str, str, str], str],
        tuple[ArtifactRef, MappingABC[str, object]],
    ] = {}
    qualified_native_projections: set[tuple[tuple[str, str, str], str]] = set()
    coordinate_payloads: list[tuple[ArtifactRef, str, bytes]] = []
    pending_l5_registries: dict[tuple[str, str, str], list[tuple[ArtifactRef, bool]]] = {}
    l5_scope_registry_content_hashes: dict[tuple[str, str, str], str] = {}
    l5_scope_registry_relation_rows: dict[tuple[str, str, str], tuple[bytes, ...]] = {}
    try:
        while pending or deferred_native_projections:
            if not pending:
                unqualified = tuple(
                    key
                    for key in deferred_native_projections
                    if key not in qualified_native_projections
                )
                if not unqualified:
                    break
                for key in unqualified:
                    _, projection_mapping = deferred_native_projections.pop(key)
                    pending.extend(
                        (nested, True) for nested in _artifact_ref_graph(projection_mapping)
                    )
                continue
            ref, allow_profileless = pending.pop()
            codec = epoch_contract.acquisition_artifact_codec(ref.kind, media_type=ref.media_type)
            if codec is None or codec.media_type != ref.media_type:
                return None
            if codec.payload_format == "identity_token":
                if ref.manifest_profile_sha256 is not None:
                    return None
                continue
            if codec.payload_format == "unresolved_reference":
                return None
            identity = _selected_ref_identity(ref)
            # A sibling may name the registry before the owning receipt. Retain
            # its exact selector and require the receipt before interpreting it.
            if (
                ref.kind == "l5.schema_regime_scope_registry"
                and identity not in l5_scope_registry_content_hashes
            ):
                pending_l5_registries.setdefault(identity, []).append((ref, allow_profileless))
                continue
            expected_profile = profiles.get(identity)
            if expected_profile is not None:
                if ref.manifest_profile_sha256 not in (None, expected_profile):
                    return None
                selected_ref = ArtifactRef.model_validate(
                    ref.model_dump(mode="json") | {"manifest_profile_sha256": expected_profile}
                )
                profile = expected_profile
                resolved_key = (identity, profile)
                if resolved_key in resolved:
                    continue
                mapping = _load_selected_acquisition_mapping(
                    store, selected_ref, expected_kind=selected_ref.kind
                )
            elif ref.manifest_profile_sha256 is None:
                if not allow_profileless:
                    return None
                selected_ref, mapping = _load_owner_projection_mapping(store, ref)
                profile = selected_ref.manifest_profile_sha256
            else:
                selected_ref = ref
                mapping = _load_selected_acquisition_mapping(
                    store, selected_ref, expected_kind=selected_ref.kind
                )
                profile = selected_ref.manifest_profile_sha256
            if profile is None:
                return None
            previous = profiles.setdefault(identity, profile)
            if previous != profile:
                return None
            resolved_key = (identity, profile)
            if resolved_key in resolved:
                continue
            resolved.add(resolved_key)
            owner_metadata_reference_tokens: frozenset[tuple[str, str, str, str | None]] = (
                frozenset()
            )
            if ref.kind == "l5.schema_regime_owner_snapshot":
                owner_metadata_reference_tokens = _l5_unresolved_scope_relation_reference_tokens(
                    mapping, parent_kind=ref.kind
                )
                _verify_l5_candidate_scope_snapshot(
                    store=store, snapshot=mapping, authority_purpose="candidate_simulation"
                )
            elif ref.kind == "l5.schema_regime_denominator_receipt":
                receipt = epoch_contract.L5SchemaRegimeDenominatorReceipt.model_validate(mapping)
                owner_metadata_reference_tokens = _l5_unresolved_scope_relation_reference_tokens(
                    receipt, parent_kind=ref.kind
                )
                scope_registry_identity = _selected_ref_identity(receipt.scope_registry_ref)
                previous_scope_registry_hash = l5_scope_registry_content_hashes.setdefault(
                    scope_registry_identity, str(receipt.scope_registry_content_hash)
                )
                if previous_scope_registry_hash != str(receipt.scope_registry_content_hash):
                    return None
                snapshot_ref, snapshot = _load_owner_projection_mapping(
                    store, receipt.owner_source_snapshot_ref
                )
                _verify_l5_snapshot(
                    payload=store.get_bytes(snapshot_ref),
                    receipt=receipt,
                    expected_query=receipt.query,
                )
                snapshot_scope_relations = _L5OwnerSnapshot.model_validate(snapshot).scope_relations
                snapshot_relation_rows = tuple(
                    epoch_contract.canonical_epoch_bytes(relation)
                    for relation in snapshot_scope_relations
                )
                previous_relation_rows = l5_scope_registry_relation_rows.setdefault(
                    scope_registry_identity, snapshot_relation_rows
                )
                if previous_relation_rows != snapshot_relation_rows:
                    return None
                candidate_refs = _verify_l5_candidate_scope_snapshot(
                    store=store,
                    snapshot=snapshot,
                    authority_purpose=receipt.query.authority_purpose,
                )
                if candidate_refs:
                    _replay_l5_candidate_receipt(store=store, snapshot=snapshot, receipt=receipt)
                pending.extend(pending_l5_registries.pop(scope_registry_identity, ()))
            elif ref.kind == "l5.schema_regime_scope_registry":
                expected_content_hash = l5_scope_registry_content_hashes[identity]
                source_payload = store.get_bytes(selected_ref)
                _require_owner_reference_payload(
                    selected_ref,
                    source_payload,
                    expected_kind="l5.schema_regime_scope_registry",
                )
                if _raw_cas_hash(source_payload) != expected_content_hash:
                    return None
                expected_relation_rows = l5_scope_registry_relation_rows.get(
                    _selected_ref_identity(selected_ref)
                )
                registry = _L5SchemaRegimeScopeRegistry.model_validate(mapping)
                actual_relation_rows = tuple(
                    epoch_contract.canonical_epoch_bytes(relation)
                    for relation in registry.relations
                )
                if expected_relation_rows is None or actual_relation_rows != expected_relation_rows:
                    return None
                owner_metadata_reference_tokens = _l5_unresolved_scope_relation_reference_tokens(
                    registry, parent_kind=ref.kind
                )
            elif ref.kind == "epoch.lex_amendment_window_denominator":
                lex_receipt = epoch_contract.LegalAmendmentWindowDenominatorReceipt.model_validate(
                    mapping
                )
                _require_owner_reference_role(
                    lex_receipt.owner_source_snapshot_ref,
                    expected_kind="lex.amendment_owner_snapshot",
                )
                snapshot_ref, _ = _load_owner_projection_mapping(
                    store, lex_receipt.owner_source_snapshot_ref
                )
                _verify_lex_snapshot(payload=store.get_bytes(snapshot_ref), receipt=lex_receipt)
            elif ref.kind == "epoch.boundary_denominator_receipt":
                _verify_l5_candidate_scope_evidence(store=store, mapping=mapping)
            if codec.payload_format == "native_coordinate":
                role = epoch_contract.acquisition_native_coordinate_role(selected_ref.kind)
                if role is None:
                    return None
                coordinate_payloads.append((selected_ref, role, store.get_bytes(selected_ref)))
            if ref.kind == "epoch.production_receipt":
                qualified_projection = _verify_epoch_production_chronology_chain(
                    store,
                    mapping,
                    native_projection_qualifier=native_projection_qualifier,
                    native_projection_requalification_matches=(
                        native_projection_requalification_matches
                    ),
                )
                if qualified_projection is not None:
                    qualified_native_projections.add(qualified_projection)
            for nested_identity, binding in _epoch_coordinate_bindings(mapping).items():
                previous_binding = coordinate_bindings.setdefault(nested_identity, binding)
                if previous_binding != binding:
                    return None
            if (
                codec.payload_format == "native_projection"
                and native_projection_qualifier is not None
            ):
                deferred_native_projections[resolved_key] = (selected_ref, mapping)
                continue
            document_keys: set[tuple[tuple[str, str, str], str]] = set()
            for document in _verified_variable_document_leaves(
                store, kind=ref.kind, mapping=mapping
            ):
                document_identity = _selected_ref_identity(document)
                document_profile = document.manifest_profile_sha256
                if document_profile is None:
                    return None
                if profiles.setdefault(document_identity, document_profile) != document_profile:
                    return None
                document_keys.add((document_identity, document_profile))
            pending.extend(
                (nested, True)
                for nested in _artifact_ref_graph(mapping)
                if (
                    *_selected_ref_identity(nested),
                    nested.manifest_profile_sha256,
                )
                not in owner_metadata_reference_tokens
                and (_selected_ref_identity(nested), nested.manifest_profile_sha256)
                not in document_keys
            )
        if pending_l5_registries:
            return None
        for ref, role, payload in coordinate_payloads:
            binding = coordinate_bindings.get(_selected_ref_identity(ref))
            if binding is None or binding[0] != role:
                return None
            expected_digest = epoch_contract.native_coordinate_ref(
                family="epoch",
                role=role,
                schema_profile=ref.kind,
                coordinate_bytes=payload,
            )
            if expected_digest != binding[1]:
                return None
    except Exception:
        return None
    return profiles


def _resolve_selected_reference_graph(
    store: ArtifactStore,
    value: object,
    *,
    native_projection_qualifier: Callable[
        [ArtifactRef, chronology_contract.NativeChronologyProjectionStatement],
        chronology_contract.NativeChronologyQualified,
    ]
    | None = None,
    native_projection_requalification_matches: Callable[
        [
            ArtifactRef,
            chronology_contract.NativeChronologyProjectionStatement,
            chronology_contract.NativeChronologyQualified,
        ],
        bool,
    ]
    | None = None,
) -> dict[tuple[str, str, str], str] | None:
    """Resolve the complete selected CAS graph, including nested owner refs.

    The caller's root graph must select every root view explicitly. References
    serialized inside those verified artifacts may be profileless owner
    projections; each is resolved from the store's actual default manifest and
    checked against the registered producer canon before its content is walked.
    """
    root_profiles = _selected_ref_graph_profiles(value)
    if root_profiles is None:
        return None
    return _walk_verified_reference_graph(
        store,
        value,
        dict(root_profiles),
        allow_profileless_roots=False,
        native_projection_qualifier=native_projection_qualifier,
        native_projection_requalification_matches=(native_projection_requalification_matches),
    )


def _verify_epoch_production_chronology_chain(
    store: ArtifactStore,
    value: MappingABC[str, object],
    *,
    native_projection_qualifier: Callable[
        [ArtifactRef, chronology_contract.NativeChronologyProjectionStatement],
        chronology_contract.NativeChronologyQualified,
    ]
    | None = None,
    native_projection_requalification_matches: Callable[
        [
            ArtifactRef,
            chronology_contract.NativeChronologyProjectionStatement,
            chronology_contract.NativeChronologyQualified,
        ],
        bool,
    ]
    | None = None,
) -> tuple[tuple[str, str, str], str] | None:
    """Replay a current epoch receipt's exact bundle against its owner projection.

    Historical positive receipts without the additive native projection remain
    readable as profile-bound graph records. They do not pass this native
    replay and therefore carry no new producer-attested projection claim.
    """
    receipt = epoch_contract.SemanticEpochProductionReceiptStatement.model_validate(value)
    if receipt.status not in {"appended", "no_change"} or receipt.chronology_projection_ref is None:
        return None
    if (
        receipt.semantic_manifest_ref is None
        or receipt.history_append_receipt_ref is None
        or receipt.chronology_bundle_ref is None
        or receipt.chronology_verification_ref is None
    ):
        raise ValueError("positive epoch chronology graph is incomplete")

    selected_manifest_ref, manifest_mapping = _load_owner_projection_mapping(
        store, receipt.semantic_manifest_ref
    )
    manifest = SemanticEpochManifest.model_validate(manifest_mapping)
    selected_history_receipt_ref, history_receipt_mapping = _load_owner_projection_mapping(
        store, receipt.history_append_receipt_ref
    )
    history_receipt = epoch_contract.SemanticEpochHistoryAppendReceiptStatement.model_validate(
        history_receipt_mapping
    )
    selected_history_snapshot_ref, history_snapshot = _load_owner_projection_mapping(
        store, history_receipt.resulting_history_snapshot_ref
    )
    selected_bundle_ref, _ = _load_owner_projection_mapping(store, receipt.chronology_bundle_ref)
    selected_verification_ref, verification_mapping = _load_owner_projection_mapping(
        store, receipt.chronology_verification_ref
    )
    verification = chronology_contract.FullPrefixVerificationStatement.model_validate(
        verification_mapping
    )
    selected_projection_ref, projection_mapping = _load_owner_projection_mapping(
        store, receipt.chronology_projection_ref
    )
    projection = chronology_contract.NativeChronologyProjectionStatement.model_validate(
        projection_mapping
    )

    query = projection.reconciliation.owner_context.query
    candidate = projection.reconciliation.owner_context.owner_qualified_candidate.candidate
    if (
        not _selected_cas_ref_matches_owner_projection(
            selected_manifest_ref, receipt.semantic_manifest_ref
        )
        or not _selected_cas_ref_matches_owner_projection(
            selected_history_receipt_ref, receipt.history_append_receipt_ref
        )
        or not _selected_cas_ref_matches_owner_projection(
            selected_bundle_ref, receipt.chronology_bundle_ref
        )
        or not _selected_cas_ref_matches_owner_projection(
            selected_verification_ref, receipt.chronology_verification_ref
        )
        or not _selected_cas_ref_matches_owner_projection(
            selected_projection_ref, receipt.chronology_projection_ref
        )
        or not _selected_cas_ref_matches_owner_projection(
            selected_bundle_ref, verification.bundle_ref
        )
        or query.requested_query_context_ref != receipt.requested_query_context_ref
        or query.requested_query_context_ref != manifest.requested_query_context_ref
        or query.requested_cutoff_ref != receipt.epoch_ref
        or query.domain.scope_ref != manifest.scope_identity.scope_identity_ref
        or query.domain.authority_purpose != manifest.authority_purpose
        or query.domain.family != "epoch"
        or query.domain.proof_domain != "semantic_epoch"
        or verification.expected_domain != query.domain
        or verification.expected_prefix is not None
        or verification.expected_bundle_content_hash is None
        or not isinstance(verification.result, chronology_contract.FullPrefixVerified)
        or projection.proof_result != verification.result
        or not chronology_contract._proof_header_matches_reconciliation(
            header=projection.proof_result.parsed_header,
            reconciliation=projection.reconciliation,
        )
    ):
        raise ValueError("epoch chronology sidecars differ from the outer owner context")

    history_entries_raw = history_snapshot.get("entries")
    history_heads_raw = history_snapshot.get("head_refs")
    if (
        set(history_snapshot)
        != {"schema_version", "scope", "authority_purpose", "entries", "head_refs"}
        or history_snapshot.get("schema_version") != "polisyos.epoch.scope-history.v1"
        or not isinstance(history_entries_raw, list)
        or not isinstance(history_heads_raw, list)
    ):
        raise ValueError("epoch history snapshot wire shape differs")
    history_scope = EpochScopeIdentity.model_validate(history_snapshot["scope"])
    history_entries = tuple(EpochHistoryEntry.model_validate(row) for row in history_entries_raw)
    if (
        history_scope != manifest.scope_identity
        or history_snapshot.get("authority_purpose") != manifest.authority_purpose
        or history_receipt.epoch_ref != manifest.epoch_ref
        or history_receipt.epoch_ref != receipt.epoch_ref
        or history_receipt.manifest_ref.kind != receipt.semantic_manifest_ref.kind
        or not _selected_cas_ref_matches_owner_projection(
            selected_manifest_ref, history_receipt.manifest_ref
        )
        or history_receipt.expected_head_refs != manifest.predecessor_refs
        or history_heads_raw != list(history_receipt.resulting_head_refs)
        or manifest.epoch_ref not in history_receipt.resulting_head_refs
        or history_receipt.resulting_history_snapshot_content_hash
        != str(selected_history_snapshot_ref.artifact_id)
        or not _selected_cas_ref_matches_owner_projection(
            selected_history_snapshot_ref, history_receipt.resulting_history_snapshot_ref
        )
        or (receipt.status == "no_change" and history_receipt.status != "idempotent")
        or (receipt.status == "appended" and history_receipt.status != "appended")
    ):
        raise ValueError("epoch append receipt differs from its persisted history snapshot")
    matching_entries = tuple(row for row in history_entries if row.epoch_ref == manifest.epoch_ref)
    if (
        len(matching_entries) != 1
        or not _selected_cas_ref_matches_owner_projection(
            selected_manifest_ref, matching_entries[0].manifest_ref
        )
        or matching_entries[0].manifest_content_hash != manifest.manifest_content_hash
        or matching_entries[0].predecessor_refs != manifest.predecessor_refs
        or not _selected_cas_ref_matches_owner_projection(
            selected_manifest_ref, matching_entries[0].native_member_ref
        )
        or matching_entries[0].native_member_content_hash != str(selected_manifest_ref.artifact_id)
    ):
        raise ValueError("epoch history snapshot omits or changes its appended manifest")

    bundle_bytes = store.get_bytes(selected_bundle_ref)
    frames = chronology_contract._split_framed_records(bundle_bytes)
    members = candidate.ordered_members
    if len(frames) != 1 + 2 * len(members):
        raise ValueError("full-prefix bundle frame count differs from owner member sequence")
    header_mapping = json.loads(frames[0])
    if (
        not isinstance(header_mapping, dict)
        or chronology_contract._canonical_raw_bytes(header_mapping) != frames[0]
    ):
        raise ValueError("full-prefix header is not canonical mapping data")
    header = chronology_contract.ChronologyBundleHeader.model_validate(header_mapping)
    if (
        header != verification.result.parsed_header
        or not chronology_contract._proof_header_matches_reconciliation(
            header=header,
            reconciliation=projection.reconciliation,
        )
        or header.member_count != len(members)
        or header.native_bytes_total != sum(len(member.native_bytes) for member in members)
    ):
        raise ValueError("full-prefix bundle header differs from the owner projection")
    predecessor = chronology_contract._domain_genesis(query.domain)
    for ordinal, member in enumerate(members):
        member_frame = frames[1 + (ordinal * 2)]
        native_frame = frames[2 + (ordinal * 2)]
        member_mapping = json.loads(member_frame)
        expected_member_mapping = chronology_contract._member_frame_raw_mapping(
            domain=query.domain,
            native_schema_profile=projection.reconciliation.authoritative_native_schema_profile,
            member_ordinal=ordinal,
            member=member,
            predecessor_commitment=predecessor,
        )
        if (
            not isinstance(member_mapping, dict)
            or chronology_contract._canonical_raw_bytes(member_mapping) != member_frame
            or member_mapping != expected_member_mapping
            or native_frame != member.native_bytes
        ):
            raise ValueError("full-prefix bundle member differs from owner-qualified bytes")
        source_report = store.verify(member.native_artifact_ref)
        source_manifest = store.get_manifest(member.native_artifact_ref)
        source_bytes = store.get_bytes(member.native_artifact_ref)
        if (
            not source_report.ok
            or _raw_cas_hash(source_bytes) != str(member.native_artifact_ref.artifact_id)
            or source_bytes != member.native_bytes
            or source_manifest.artifact_id != member.native_artifact_ref.artifact_id
            or source_manifest.kind != member.native_artifact_ref.kind
            or source_manifest.media_type != member.native_artifact_ref.media_type
            or (
                member.native_artifact_ref.manifest_profile_sha256 is not None
                and artifacts.artifact_manifest_profile_sha256(source_manifest)
                != member.native_artifact_ref.manifest_profile_sha256
            )
        ):
            raise ValueError("full-prefix native member source differs from owner artifact bytes")
        predecessor = chronology_contract._sha256_digest(
            chronology_contract._MEMBER_PREFIX, member_frame
        )

    from polisyos.runtime.quality.chronology_proof import ChronologyProofArtifactReader

    replay = ChronologyProofArtifactReader(store=store).load_and_verify(
        query=query,
        bundle_ref=selected_bundle_ref,
        expected_domain=query.domain,
        expected_prefix=None,
        expected_bundle_content_hash=verification.expected_bundle_content_hash,
        reconciliation=projection.reconciliation,
    )
    if (
        not isinstance(replay, chronology_contract.FullPrefixVerified)
        or replay != verification.result
        or replay != projection.proof_result
    ):
        raise ValueError("full-prefix verifier replay differs from persisted owner result")

    if native_projection_qualifier is None:
        raise ValueError("persisted native projection lacks fresh owner requalification")
    fresh = native_projection_qualifier(selected_projection_ref, projection)
    if not isinstance(fresh, chronology_contract.NativeChronologyQualified):
        raise ValueError("fresh native owner qualification differs from persisted projection")
    if native_projection_requalification_matches is None:
        matches = _native_projection_requalification_is_exact(
            selected_projection_ref, projection, fresh
        )
    else:
        matches = native_projection_requalification_matches(
            selected_projection_ref, projection, fresh
        )
    if not matches:
        raise ValueError("fresh native owner qualification differs from persisted projection")
    selected_profile = selected_projection_ref.manifest_profile_sha256
    if selected_profile is None:
        raise ValueError("fresh native owner projection lacks its selected profile")
    return (_selected_ref_identity(selected_projection_ref), selected_profile)


def _live_source_candidate_graph_matches(
    store: ArtifactStore,
    candidate: epoch_contract.AcquisitionSemanticBoundaryCandidateStatement,
    passport_mapping: MappingABC[str, object],
) -> bool:
    """Reconcile live payload lineage; caller-provided source labels stay descriptive."""
    schema_version = passport_mapping.get("schema_version")
    source_lane = passport_mapping.get("source_lane")
    if schema_version not in {
        "polisyos.runtime.acquisition_admission_passport.v2",
        "polisyos.runtime.acquisition_admission_passport.v3",
    }:
        return source_lane != "live_fetch"
    try:
        from polisyos.data_forge.read_api import catalog as catalog_read_api
        from polisyos.fabric.data_plane import verify_live_ingestion_snapshot_profile
        from polisyos.fabric.ingestion import verify_live_ingestion_evidence_profile
        from polisyos.runtime.quality.acquisition_executor import (
            PASSPORT_SCHEMA_VERSION,
            SCOPED_PASSPORT_SCHEMA_VERSION,
            AdmissionPassport,
        )

        if schema_version not in {PASSPORT_SCHEMA_VERSION, SCOPED_PASSPORT_SCHEMA_VERSION}:
            return False
        passport = AdmissionPassport.model_validate(passport_mapping)
        if passport.source_lane != "live_fetch":
            return passport.live_source_execution is None
        live = passport.live_source_execution
        if (
            live is None
            or live.schema_version
            != catalog_read_api.SELECTED_LIVE_SOURCE_EXECUTION_EVIDENCE_SCHEMA_VERSION
        ):
            return False
        if any(
            ref.manifest_profile_sha256 is None
            for ref in (
                live.data_snapshot_ref,
                live.evidence_bundle_ref,
                candidate.source_record_ref,
            )
        ):
            return False
        request_dataset_ids = live.authorization.request_variables
        if request_dataset_ids != (passport.registration.request_dataset_id,):
            return False
        expected_dataset_count = len(request_dataset_ids)
        selected_snapshot_ref, _snapshot_mapping = _load_owner_projection_mapping(
            store, live.data_snapshot_ref
        )
        snapshot = artifacts.validate_core_model_json_artifact(
            contracts.DataSnapshot, store, selected_snapshot_ref
        )
        if snapshot.evidence_ref is None or snapshot.quality_report_ref is None:
            return False
        verify_live_ingestion_snapshot_profile(store, selected_snapshot_ref, snapshot)
        selected_bundle_ref, bundle_mapping = _load_owner_projection_mapping(
            store, live.evidence_bundle_ref
        )
        bundle = contracts.EvidenceBundle.model_validate(bundle_mapping)
        verify_live_ingestion_evidence_profile(store, selected_bundle_ref, bundle)
        if any(source.manifest_profile_sha256 is None for source in bundle.sources):
            return False
        selected_quality_ref, quality = _load_owner_projection_mapping(
            store, snapshot.quality_report_ref
        )
        selected_data_ref, cache_envelope = _load_owner_projection_mapping(store, snapshot.data_ref)
        graph_matches = (
            _selected_cas_ref_matches_owner_projection(
                selected_snapshot_ref, live.data_snapshot_ref
            )
            and _selected_cas_ref_matches_owner_projection(
                selected_bundle_ref, live.evidence_bundle_ref
            )
            and _selected_cas_ref_matches_owner_projection(
                selected_bundle_ref, snapshot.evidence_ref
            )
            and _selected_cas_ref_matches_owner_projection(selected_data_ref, snapshot.data_ref)
            and _selected_cas_ref_matches_owner_projection(
                selected_data_ref, candidate.source_record_ref
            )
            and _data_snapshot_manifest_inputs_match(store, selected_snapshot_ref, snapshot)
            and snapshot.data_ref.artifact_id == live.normalized_data_artifact_id
            and candidate.source_record_content_hash == str(selected_data_ref.artifact_id)
            and len(bundle.sources) == 1
            and _selected_cas_ref_matches_owner_projection(selected_data_ref, bundle.sources[0])
            and type(snapshot.stats.get("datasets_fetched")) is int
            and snapshot.stats.get("datasets_fetched") == expected_dataset_count
            and isinstance(cache_envelope.get("version"), MappingABC)
            and cache_envelope["version"].get("content_hash")
            == live.normalized_result_content_sha256
        )
        if not graph_matches:
            return False

        if selected_quality_ref.kind == "fabric.retrieval_summary":
            from polisyos.core.contracts import RetrievalSummary

            summary = RetrievalSummary.model_validate(quality)
            return (
                selected_quality_ref.media_type == RetrievalSummary.ARTIFACT_MEDIA_TYPE
                and selected_quality_ref.manifest_profile_sha256 is not None
                and summary.assessment_status == "not_assessed"
                and len(bundle.sources) == 1
                and summary.source_refs == bundle.sources
                and all(ref.manifest_profile_sha256 is not None for ref in summary.source_refs)
                and _selected_cas_ref_matches_owner_projection(
                    selected_data_ref, summary.source_refs[0]
                )
                and summary.observed_counts
                == {"datasets_fetched": snapshot.stats["datasets_fetched"]}
                and summary.notes == bundle.notes
            )

        if selected_quality_ref.kind != "fabric.quality_report":
            return False
        return (
            set(quality) == {"source", "datasets_count", "notes"}
            and type(quality.get("source")) is str
            and type(quality.get("datasets_count")) is int
            and quality["datasets_count"] == expected_dataset_count
            and type(quality.get("notes")) is list
            and quality["notes"] == bundle.notes
            and all(type(note) is str for note in quality["notes"])
        )
    except Exception:
        return False


def _owner_reference_graph_matches_selected(
    selected_profiles: dict[tuple[str, str, str], str],
    owner: object,
    *,
    store: ArtifactStore,
    native_projection_qualifier: Callable[
        [ArtifactRef, chronology_contract.NativeChronologyProjectionStatement],
        chronology_contract.NativeChronologyQualified,
    ]
    | None = None,
    native_projection_requalification_matches: Callable[
        [
            ArtifactRef,
            chronology_contract.NativeChronologyProjectionStatement,
            chronology_contract.NativeChronologyQualified,
        ],
        bool,
    ]
    | None = None,
) -> bool:
    """Resolve every owner ref leaf and reconcile it with the verified CAS graph.

    A profileless owner projection is accepted only when its identity is already
    in the selected graph or its default manifest resolves to a real, producer-
    canon-bound CAS view. Every resolved payload is walked recursively; a missing,
    malformed, wrong-profile, or unknown-kind leaf fails closed.
    """
    return (
        _walk_verified_reference_graph(
            store,
            owner,
            dict(selected_profiles),
            allow_profileless_roots=True,
            native_projection_qualifier=native_projection_qualifier,
            native_projection_requalification_matches=(native_projection_requalification_matches),
        )
        is not None
    )


def _selected_ref_graph_matches_owner_projection(selected: object, owner: object) -> bool:
    """Compare a complete owner projection, allowing only profileless owner refs."""

    def normalize(value: object) -> object:
        if isinstance(value, BaseModel):
            return value.model_dump(mode="json")
        return value

    def compare(left: object, right: object) -> bool:
        if isinstance(left, ArtifactRef):
            return _selected_cas_ref_matches_owner_projection(left, right)
        if isinstance(right, ArtifactRef):
            return _selected_cas_ref_matches_owner_projection(right, left)
        left = normalize(left)
        right = normalize(right)
        if isinstance(left, MappingABC) and isinstance(right, MappingABC):
            left_is_ref = {"artifact_id", "kind", "media_type"}.issubset(left)
            right_is_ref = {"artifact_id", "kind", "media_type"}.issubset(right)
            if left_is_ref or right_is_ref:
                if not left_is_ref or not right_is_ref:
                    return False
                try:
                    return _selected_cas_ref_matches_owner_projection(
                        ArtifactRef.model_validate(left), right
                    )
                except TypeError, ValueError:
                    return False
            return left.keys() == right.keys() and all(
                compare(left[key], right[key]) for key in left
            )
        if isinstance(left, SequenceABC) and isinstance(right, SequenceABC):
            if isinstance(left, str | bytes | bytearray) or isinstance(
                right, str | bytes | bytearray
            ):
                return type(left) is type(right) and left == right
            return len(left) == len(right) and all(
                compare(first, second) for first, second in zip(left, right, strict=True)
            )
        return type(left) is type(right) and left == right

    return compare(selected, owner)


def _artifact_ref_for_bytes(*, payload: bytes, kind: str, media_type: str) -> ArtifactRef:
    return ArtifactRef(
        artifact_id=ArtifactID.model_validate(_raw_cas_hash(payload)),
        kind=kind,
        media_type=media_type,
    )


class EpochScopeIdentity(_EpochModel):
    """Opaque family scope whose bytes, profile, and digest agree."""

    schema_profile: str = Field(min_length=1)
    identity_bytes: bytes
    scope_identity_ref: Digest

    @model_validator(mode="after")
    def _bind_identity(self) -> Self:
        expected = _sha256(
            _SCOPE_PREFIX,
            len(self.schema_profile.encode()).to_bytes(8, "big"),
            self.schema_profile.encode(),
            len(self.identity_bytes).to_bytes(8, "big"),
            self.identity_bytes,
        )
        if self.scope_identity_ref != expected:
            raise ValueError("epoch scope identity ref differs from its bytes")
        return self


def build_epoch_scope_identity(*, schema_profile: str, identity_bytes: bytes) -> EpochScopeIdentity:
    """Construct one content-bound epoch scope identity."""

    return EpochScopeIdentity(
        schema_profile=schema_profile,
        identity_bytes=identity_bytes,
        scope_identity_ref=_sha256(
            _SCOPE_PREFIX,
            len(schema_profile.encode()).to_bytes(8, "big"),
            schema_profile.encode(),
            len(identity_bytes).to_bytes(8, "big"),
            identity_bytes,
        ),
    )


class EpochResolutionQuery(_EpochModel):
    """Sparse query over the three temporal roles needed by semantic epochs."""

    scope_identity: EpochScopeIdentity
    authority_purpose: str = Field(min_length=1)
    valid_effect_coordinate_evidence_ref: ArtifactRef
    valid_effect_coordinate_ref: Digest
    visibility_knowledge_cutoff_evidence_ref: ArtifactRef
    visibility_knowledge_cutoff_ref: Digest
    purpose_admission_cutoff_evidence_ref: ArtifactRef
    purpose_admission_cutoff_ref: Digest
    requested_query_context_ref: Digest


type EpochOwnerQuery = (
    epoch_contract.L5SchemaRegimeResolutionQuery
    | epoch_contract.LegalAmendmentWindowResolutionQuery
    | epoch_contract.AcquisitionBoundaryResolutionQuery
    | EpochResolutionQuery
)


def build_epoch_resolution_query_from_evidence(
    *,
    artifact_store: ArtifactStore,
    scope_identity: EpochScopeIdentity,
    authority_purpose: str,
    valid_effect_coordinate_evidence_ref: ArtifactRef,
    visibility_knowledge_cutoff_evidence_ref: ArtifactRef,
    purpose_admission_cutoff_evidence_ref: ArtifactRef,
) -> EpochResolutionQuery:
    """Build one query only from independently re-read coordinate evidence.

    Callers select the three evidence artifacts but never supply any of the
    semantic coordinate or query-context digests derived from their bytes.
    """

    evidence = (
        ("valid_effect", valid_effect_coordinate_evidence_ref),
        ("visibility_knowledge_cutoff", visibility_knowledge_cutoff_evidence_ref),
        ("purpose_admission_cutoff", purpose_admission_cutoff_evidence_ref),
    )
    coordinate_refs: list[Digest] = []
    for role, ref in evidence:
        native_role = epoch_contract.acquisition_native_coordinate_role(ref.kind)
        if native_role is None:
            if not bool(getattr(artifact_store.verify(ref), "ok", False)):
                raise ValueError("epoch_coordinate_evidence_basis_mismatch")
            manifest = artifact_store.get_manifest(ref)
        else:
            # Registered coordinates use their native byte codec. Historical
            # queries retain the original selector, including a default view.
            codec = epoch_contract.acquisition_artifact_codec(ref.kind, media_type=ref.media_type)
            manifest, declaration = artifacts.read_core_manifest_profile(
                artifact_store, ref, allow_profile_absent=True
            )
            if (
                native_role != role
                or codec is None
                or ref.media_type != codec.media_type
                or declaration.status != "absent"
                or manifest.artifact_schema is not None
            ):
                raise ValueError("epoch_coordinate_evidence_basis_mismatch")
        payload = artifact_store.get_bytes(ref)
        if (
            getattr(manifest, "artifact_id", None) != ref.artifact_id
            or getattr(manifest, "kind", None) != ref.kind
            or getattr(manifest, "media_type", None) != ref.media_type
            or _raw_cas_hash(payload) != str(ref.artifact_id)
            or (
                native_role is not None
                and (
                    manifest.byte_size != len(payload)
                    or manifest.integrity.sha256 != ref.artifact_id.hex
                    or artifact_store.get_manifest(ref) != manifest
                )
            )
        ):
            raise ValueError("epoch_coordinate_evidence_basis_mismatch")
        coordinate_refs.append(
            epoch_contract.native_coordinate_ref(
                family="epoch",
                role=role,
                schema_profile=ref.kind,
                coordinate_bytes=payload,
            )
        )
    context_ref = epoch_contract.epoch_query_context_ref(
        family="epoch",
        scope_bytes=scope_identity.identity_bytes,
        authority_purpose=authority_purpose,
        coordinate_refs=tuple(coordinate_refs),
    )
    return EpochResolutionQuery(
        scope_identity=scope_identity,
        authority_purpose=authority_purpose,
        valid_effect_coordinate_evidence_ref=valid_effect_coordinate_evidence_ref,
        valid_effect_coordinate_ref=coordinate_refs[0],
        visibility_knowledge_cutoff_evidence_ref=(visibility_knowledge_cutoff_evidence_ref),
        visibility_knowledge_cutoff_ref=coordinate_refs[1],
        purpose_admission_cutoff_evidence_ref=purpose_admission_cutoff_evidence_ref,
        purpose_admission_cutoff_ref=coordinate_refs[2],
        requested_query_context_ref=context_ref,
    )


class EpochBoundarySourceRegistration(_EpochModel):
    """Data registration for one owner-native boundary source."""

    registration_id: str = Field(min_length=1)
    owner_kind: BoundaryOwnerKind
    owner_source_ref: Digest
    opaque_scope_binding_ref: Digest


class EpochBoundarySourceRegistry(_EpochModel):
    """Complete data-owned set of owner source registrations."""

    schema_version: Literal["polisyos.epoch.boundary-source-registry.v1"]
    registrations: tuple[EpochBoundarySourceRegistration, ...] = Field(min_length=1)
    registry_content_hash: Digest

    @model_validator(mode="after")
    def _bind_registry(self) -> Self:
        ids = tuple(row.registration_id for row in self.registrations)
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate epoch boundary registration")
        expected = _model_hash(
            _BOUNDARY_REGISTRY_PREFIX,
            {
                "schema_version": self.schema_version,
                "registrations": [row.model_dump(mode="json") for row in self.registrations],
            },
        )
        if self.registry_content_hash != expected:
            raise ValueError("boundary registry hash differs from registrations")
        return self


def build_boundary_registry(
    registrations: Sequence[EpochBoundarySourceRegistration],
) -> EpochBoundarySourceRegistry:
    """Build a registry without mapping registration IDs in engine code."""

    rows = tuple(registrations)
    mapping: dict[str, object] = {
        "schema_version": "polisyos.epoch.boundary-source-registry.v1",
        "registrations": [row.model_dump(mode="json") for row in rows],
    }
    return EpochBoundarySourceRegistry(
        **mapping,
        registry_content_hash=_model_hash(_BOUNDARY_REGISTRY_PREFIX, mapping),
    )


def load_boundary_registry(path: Path) -> EpochBoundarySourceRegistry:
    """Load the complete tracked boundary registry without ID-specific code."""

    value = json.loads(Path(path).read_bytes())
    if not isinstance(value, dict) or set(value) != {"schema_version", "registrations"}:
        raise ValueError("epoch boundary registry has an unexpected top-level shape")
    rows = value.get("registrations")
    if not isinstance(rows, list):
        raise ValueError("epoch boundary registrations are not a list")
    return build_boundary_registry(
        tuple(EpochBoundarySourceRegistration.model_validate(row) for row in rows)
    )


class EpochBoundaryAssessment(_EpochModel):
    """One complete owner-native member assessment."""

    native_member_ref: ArtifactRef
    native_member_content_hash: Digest
    semantic_value_hash: Digest | None
    disposition: Literal["applicable", "not_applicable", "unresolved"]
    failure_code: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _failure_matches_disposition(self) -> Self:
        if (self.disposition == "unresolved") != (self.failure_code is not None):
            raise ValueError("boundary failure must match unresolved disposition")
        if self.disposition == "applicable" and self.semantic_value_hash is None:
            raise ValueError("applicable boundary lacks a semantic value")
        return self


class EpochOwnerEvidenceBinding(_EpochModel):
    """One owner receipt/projection kept outside semantic epoch identity."""

    role: str = Field(min_length=1)
    artifact_ref: ArtifactRef
    content_hash: Digest


class EpochBoundaryOwnerBatch(_EpochModel):
    """Reloaded complete receipt from one registered native owner."""

    registration_id: str = Field(min_length=1)
    owner_kind: BoundaryOwnerKind
    owner_source_ref: Digest
    opaque_scope_binding_ref: Digest
    requested_query_context_ref: Digest
    owner_source_snapshot_ref: ArtifactRef
    owner_source_snapshot_content_hash: Digest
    denominator_receipt_ref: ArtifactRef
    denominator_receipt_content_hash: Digest
    supporting_evidence: tuple[EpochOwnerEvidenceBinding, ...] = ()
    projection_status: Literal["resolved", "unresolved", "contested"] = "resolved"
    aggregate_failure_codes: tuple[str, ...] = ()
    declared_member_count: int = Field(ge=0)
    assessments: tuple[EpochBoundaryAssessment, ...]
    denominator_hash: Digest
    status: Literal["resolved", "unresolved"]
    failure_codes: tuple[str, ...]
    predicate_class: Literal["independently_reconciled"]

    @model_validator(mode="after")
    def _complete_owner_batch(self) -> Self:
        if self.declared_member_count != len(self.assessments):
            raise ValueError("owner batch count differs from assessments")
        refs = tuple(str(row.native_member_ref.artifact_id) for row in self.assessments)
        if len(refs) != len(set(refs)):
            raise ValueError("owner batch repeats a native member")
        if self.aggregate_failure_codes != tuple(sorted(set(self.aggregate_failure_codes))):
            raise ValueError("owner aggregate failure codes must be unique and sorted")
        failure_set = {row.failure_code for row in self.assessments if row.failure_code} | set(
            self.aggregate_failure_codes
        )
        if self.projection_status != "resolved":
            failure_set.add(f"{self.owner_kind}_projection_{self.projection_status}")
        failures = tuple(sorted(failure_set))
        if self.failure_codes != failures or self.status != (
            "unresolved" if failures else "resolved"
        ):
            raise ValueError("owner batch status/failures are not recomputed")
        evidence_refs = (
            self.denominator_receipt_ref,
            *(row.artifact_ref for row in self.supporting_evidence),
        )
        evidence_roles = tuple(row.role for row in self.supporting_evidence)
        required_roles = {
            "l5_schema_regime": ("scoped_projection",),
            "lex_amendment_window": (),
            "catalog_acquisition": (
                "native_membership",
                "semantic_projection_verification",
            ),
            "fabric_source_cut": ("source_cut_binding",),
        }[self.owner_kind]
        if self.owner_kind == "l5_schema_regime":
            roles_match = evidence_roles[:1] == required_roles and all(
                role == "candidate_scope_assumption" for role in evidence_roles[1:]
            )
            roles_match = roles_match and all(
                row.artifact_ref.kind == epoch_contract.L5_CANDIDATE_SCOPE_ASSUMPTION_KIND
                and row.content_hash == str(row.artifact_ref.artifact_id)
                for row in self.supporting_evidence[1:]
            )
        else:
            roles_match = evidence_roles == required_roles
        if not roles_match:
            raise ValueError("owner batch supporting-evidence role denominator differs")
        if len({str(ref.artifact_id) for ref in evidence_refs}) != len(evidence_refs):
            raise ValueError("owner batch repeats an evidence artifact")
        expected_hash = _model_hash(
            _BOUNDARY_DENOMINATOR_PREFIX,
            {
                "registration_id": self.registration_id,
                "owner_kind": self.owner_kind,
                "owner_source_ref": self.owner_source_ref,
                "opaque_scope_binding_ref": self.opaque_scope_binding_ref,
                "requested_query_context_ref": self.requested_query_context_ref,
                "semantic_projection": [
                    {
                        "semantic_value_hash": row.semantic_value_hash,
                        "disposition": row.disposition,
                        "failure_code": row.failure_code,
                    }
                    for row in self.assessments
                ],
            },
        )
        if self.denominator_hash != expected_hash:
            raise ValueError("owner batch denominator hash is not recomputed")
        return self

    @property
    def all_owner_evidence_refs(self) -> tuple[ArtifactRef, ...]:
        """Return the complete evidence set without changing semantic identity."""

        return (
            self.denominator_receipt_ref,
            *(row.artifact_ref for row in self.supporting_evidence),
        )


class EpochBoundaryDenominatorReceipt(_EpochModel):
    """Complete aggregate over every registered owner batch."""

    query: EpochResolutionQuery
    boundary_registry_content_hash: Digest
    batches: tuple[EpochBoundaryOwnerBatch, ...]
    denominator_hash: Digest
    status: Literal["resolved", "unresolved"]
    failure_codes: tuple[str, ...]
    predicate_class: Literal["independently_reconciled"]

    @model_validator(mode="after")
    def _bind_complete_denominator(self) -> Self:
        if any(
            batch.requested_query_context_ref != self.query.requested_query_context_ref
            for batch in self.batches
        ):
            raise ValueError("boundary receipt batch belongs to another query")
        failures = tuple(sorted({code for batch in self.batches for code in batch.failure_codes}))
        expected = _model_hash(
            _BOUNDARY_DENOMINATOR_PREFIX,
            {
                "query_semantics": {
                    "scope_identity_ref": self.query.scope_identity.scope_identity_ref,
                    "authority_purpose": self.query.authority_purpose,
                    "valid_effect_coordinate_ref": self.query.valid_effect_coordinate_ref,
                    "visibility_knowledge_cutoff_ref": (self.query.visibility_knowledge_cutoff_ref),
                    "purpose_admission_cutoff_ref": (self.query.purpose_admission_cutoff_ref),
                    "requested_query_context_ref": self.query.requested_query_context_ref,
                },
                "registry_content_hash": self.boundary_registry_content_hash,
                "batches": [
                    {
                        "registration_id": row.registration_id,
                        "owner_kind": row.owner_kind,
                        "denominator_hash": row.denominator_hash,
                        "status": row.status,
                        "failure_codes": row.failure_codes,
                    }
                    for row in self.batches
                ],
            },
        )
        if self.denominator_hash != expected:
            raise ValueError("boundary receipt denominator hash is not recomputed")
        if self.failure_codes != failures or self.status != (
            "unresolved" if failures else "resolved"
        ):
            raise ValueError("boundary receipt status/failures are not recomputed")
        return self


class SemanticFacetRegistration(_EpochModel):
    """One opaque semantic facet registration."""

    facet_id: str = Field(min_length=1)
    source_binding_ref: Digest


class SemanticFacetRegistry(_EpochModel):
    """Complete data-owned semantic-facet set."""

    schema_version: Literal["polisyos.epoch.semantic-facet-registry.v1"]
    registrations: tuple[SemanticFacetRegistration, ...] = Field(min_length=1)
    registry_content_hash: Digest

    @model_validator(mode="after")
    def _bind_registry(self) -> Self:
        ids = tuple(row.facet_id for row in self.registrations)
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate semantic facet registration")
        expected = _model_hash(
            _FACET_REGISTRY_PREFIX,
            {
                "schema_version": self.schema_version,
                "registrations": [row.model_dump(mode="json") for row in self.registrations],
            },
        )
        if self.registry_content_hash != expected:
            raise ValueError("facet registry hash differs from registrations")
        return self


def build_facet_registry(
    registrations: Sequence[SemanticFacetRegistration],
) -> SemanticFacetRegistry:
    """Build the complete data-owned semantic-facet registry."""

    rows = tuple(registrations)
    mapping: dict[str, object] = {
        "schema_version": "polisyos.epoch.semantic-facet-registry.v1",
        "registrations": [row.model_dump(mode="json") for row in rows],
    }
    return SemanticFacetRegistry(
        **mapping,
        registry_content_hash=_model_hash(_FACET_REGISTRY_PREFIX, mapping),
    )


def load_facet_registry(path: Path) -> SemanticFacetRegistry:
    """Load the complete tracked facet registry without facet-specific code."""

    value = json.loads(Path(path).read_bytes())
    if not isinstance(value, dict) or set(value) != {"schema_version", "registrations"}:
        raise ValueError("semantic facet registry has an unexpected top-level shape")
    rows = value.get("registrations")
    if not isinstance(rows, list):
        raise ValueError("semantic facet registrations are not a list")
    return build_facet_registry(
        tuple(SemanticFacetRegistration.model_validate(row) for row in rows)
    )


class SemanticFacetValue(_EpochModel):
    """One source-bound semantic facet value."""

    facet_id: str = Field(min_length=1)
    source_record_ref: ArtifactRef
    source_record_content_hash: Digest
    semantic_value_hash: Digest
    annotation_hash: Digest
    status: Literal["resolved", "unresolved"]
    failure_code: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _failure_matches_status(self) -> Self:
        if (self.status == "unresolved") != (self.failure_code is not None):
            raise ValueError("facet failure must match unresolved status")
        return self


class SemanticFacetDenominatorReceipt(_EpochModel):
    """Complete ordered facet denominator under one query."""

    query: EpochResolutionQuery
    facet_registry_content_hash: Digest
    values: tuple[SemanticFacetValue, ...]
    denominator_hash: Digest
    status: Literal["resolved", "unresolved"]
    failure_codes: tuple[str, ...]
    predicate_class: Literal["independently_reconciled"]

    @model_validator(mode="after")
    def _bind_complete_denominator(self) -> Self:
        failures = tuple(sorted({row.failure_code for row in self.values if row.failure_code}))
        expected = _model_hash(
            _FACET_DENOMINATOR_PREFIX,
            {
                "query_semantics": {
                    "scope_identity_ref": self.query.scope_identity.scope_identity_ref,
                    "authority_purpose": self.query.authority_purpose,
                    "valid_effect_coordinate_ref": self.query.valid_effect_coordinate_ref,
                    "visibility_knowledge_cutoff_ref": (self.query.visibility_knowledge_cutoff_ref),
                    "purpose_admission_cutoff_ref": (self.query.purpose_admission_cutoff_ref),
                    "requested_query_context_ref": self.query.requested_query_context_ref,
                },
                "registry_content_hash": self.facet_registry_content_hash,
                "values": [
                    {
                        "facet_id": row.facet_id,
                        "semantic_value_hash": row.semantic_value_hash,
                        "status": row.status,
                        "failure_code": row.failure_code,
                    }
                    for row in self.values
                ],
            },
        )
        if self.denominator_hash != expected:
            raise ValueError("facet receipt denominator hash is not recomputed")
        if self.failure_codes != failures or self.status != (
            "unresolved" if failures else "resolved"
        ):
            raise ValueError("facet receipt status/failures are not recomputed")
        return self


class EpochInputReconciliation(_EpochModel):
    """Pure reconciliation of complete registered owner and facet inputs."""

    query: EpochResolutionQuery
    boundary_registry_content_hash: Digest
    facet_registry_content_hash: Digest
    owner_batches: tuple[EpochBoundaryOwnerBatch, ...]
    facet_values: tuple[SemanticFacetValue, ...]
    boundary_denominator_hash: Digest
    facet_denominator_hash: Digest
    status: Literal["resolved", "unresolved"]
    failure_codes: tuple[str, ...]


class SemanticEpochManifest(_EpochModel):
    """Content-bound semantic version; no operational ordinal enters its identity."""

    schema_version: Literal["polisyos.epoch.semantic-manifest.v1"]
    scope_identity: EpochScopeIdentity
    authority_purpose: str = Field(min_length=1)
    valid_effect_coordinate_ref: Digest
    visibility_knowledge_cutoff_ref: Digest
    purpose_admission_cutoff_ref: Digest
    requested_query_context_ref: Digest
    boundary_registry_content_hash: Digest
    facet_registry_content_hash: Digest
    boundary_denominator_hash: Digest
    facet_denominator_hash: Digest
    boundary_semantic_hashes: tuple[Digest, ...]
    facet_semantic_hashes: tuple[Digest, ...]
    predecessor_refs: tuple[Digest, ...]
    manifest_content_hash: Digest
    epoch_ref: Digest

    @model_validator(mode="after")
    def _bind_manifest_and_epoch(self) -> Self:
        payload = self.identity_payload()
        manifest_hash = _model_hash(_MANIFEST_PREFIX, payload)
        if self.manifest_content_hash != manifest_hash:
            raise ValueError("semantic manifest hash differs from its content")
        if self.epoch_ref != _sha256(_EPOCH_PREFIX, manifest_hash.encode()):
            raise ValueError("epoch ref differs from semantic manifest")
        return self

    def identity_payload(self) -> dict[str, object]:
        """Return the semantic manifest projection excluding its own identities."""

        return {
            key: value
            for key, value in self.model_dump(mode="json").items()
            if key not in {"manifest_content_hash", "epoch_ref"}
        }


def _build_manifest(
    *, reconciliation: EpochInputReconciliation, predecessor_refs: tuple[Digest, ...]
) -> SemanticEpochManifest:
    query = reconciliation.query
    values: dict[str, object] = {
        "schema_version": "polisyos.epoch.semantic-manifest.v1",
        "scope_identity": query.scope_identity.model_dump(mode="json"),
        "authority_purpose": query.authority_purpose,
        "valid_effect_coordinate_ref": query.valid_effect_coordinate_ref,
        "visibility_knowledge_cutoff_ref": query.visibility_knowledge_cutoff_ref,
        "purpose_admission_cutoff_ref": query.purpose_admission_cutoff_ref,
        "requested_query_context_ref": query.requested_query_context_ref,
        "boundary_registry_content_hash": reconciliation.boundary_registry_content_hash,
        "facet_registry_content_hash": reconciliation.facet_registry_content_hash,
        "boundary_denominator_hash": reconciliation.boundary_denominator_hash,
        "facet_denominator_hash": reconciliation.facet_denominator_hash,
        "boundary_semantic_hashes": sorted(
            row.semantic_value_hash
            for batch in reconciliation.owner_batches
            for row in batch.assessments
            if row.disposition == "applicable" and row.semantic_value_hash is not None
        ),
        "facet_semantic_hashes": sorted(
            row.semantic_value_hash for row in reconciliation.facet_values
        ),
        "predecessor_refs": list(predecessor_refs),
    }
    manifest_hash = _model_hash(_MANIFEST_PREFIX, values)
    return SemanticEpochManifest(
        **values,
        manifest_content_hash=manifest_hash,
        epoch_ref=_sha256(_EPOCH_PREFIX, manifest_hash.encode()),
    )


class EpochBranchAdjudication(_EpochModel):
    """Owner evidence selecting one branch without transaction-time ordering."""

    competing_head_refs: tuple[Digest, ...] = Field(min_length=2)
    selected_head_ref: Digest
    adjudication_ref: ArtifactRef
    adjudication_content_hash: Digest
    verifier_provenance_ref: ArtifactRef
    predicate_class: Literal["independently_reconciled", "institutionally_supplied"]

    @model_validator(mode="after")
    def _selected_head_is_competing(self) -> Self:
        if self.selected_head_ref not in self.competing_head_refs:
            raise ValueError("branch adjudication selects a non-competing head")
        return self


class EpochResolutionResult(_EpochModel):
    """Pure semantic epoch resolution result."""

    status: Literal["resolved", "no_change", "not_established", "contested"]
    reconciliation: EpochInputReconciliation
    manifest: SemanticEpochManifest | None
    failure_codes: tuple[str, ...]

    @model_validator(mode="after")
    def _result_shape(self) -> Self:
        positive = self.status in {"resolved", "no_change"}
        if positive != (self.manifest is not None):
            raise ValueError("epoch result manifest presence differs from status")
        if positive == bool(self.failure_codes):
            raise ValueError("epoch failures are required exactly for negative results")
        return self


def reconcile_epoch_inputs(
    *,
    query: EpochResolutionQuery,
    boundary_registry: EpochBoundarySourceRegistry,
    owner_batches: Sequence[EpochBoundaryOwnerBatch],
    facet_registry: SemanticFacetRegistry,
    facet_values: Sequence[SemanticFacetValue],
) -> EpochInputReconciliation:
    """Reconcile complete owner/facet denominators without reading their stores."""

    batches = tuple(owner_batches)
    facets = tuple(facet_values)
    expected_registrations = tuple(row.registration_id for row in boundary_registry.registrations)
    observed_registrations = tuple(row.registration_id for row in batches)
    expected_facets = tuple(row.facet_id for row in facet_registry.registrations)
    observed_facets = tuple(row.facet_id for row in facets)
    failures: set[str] = set()
    if observed_registrations != expected_registrations:
        failures.add("epoch_boundary_registration_denominator_mismatch")
    else:
        expected_bindings = {
            row.registration_id: (
                row.owner_kind,
                row.owner_source_ref,
                row.opaque_scope_binding_ref,
            )
            for row in boundary_registry.registrations
        }
        if any(
            expected_bindings[row.registration_id]
            != (row.owner_kind, row.owner_source_ref, row.opaque_scope_binding_ref)
            for row in batches
        ):
            failures.add("epoch_boundary_owner_binding_mismatch")
    if observed_facets != expected_facets:
        failures.add("epoch_facet_denominator_mismatch")
    if any(row.requested_query_context_ref != query.requested_query_context_ref for row in batches):
        failures.add("epoch_query_context_mismatch")
    failures.update(code for batch in batches for code in batch.failure_codes)
    failures.update(
        code for row in facets if row.failure_code is not None for code in (row.failure_code,)
    )
    boundary_hash = _model_hash(
        _BOUNDARY_DENOMINATOR_PREFIX,
        {
            "query_semantics": {
                "scope_identity_ref": query.scope_identity.scope_identity_ref,
                "authority_purpose": query.authority_purpose,
                "valid_effect_coordinate_ref": query.valid_effect_coordinate_ref,
                "visibility_knowledge_cutoff_ref": query.visibility_knowledge_cutoff_ref,
                "purpose_admission_cutoff_ref": query.purpose_admission_cutoff_ref,
                "requested_query_context_ref": query.requested_query_context_ref,
            },
            "registry_content_hash": boundary_registry.registry_content_hash,
            "batches": [
                {
                    "registration_id": row.registration_id,
                    "owner_kind": row.owner_kind,
                    "denominator_hash": row.denominator_hash,
                    "status": row.status,
                    "failure_codes": row.failure_codes,
                }
                for row in batches
            ],
        },
    )
    facet_hash = _model_hash(
        _FACET_DENOMINATOR_PREFIX,
        {
            "query_semantics": {
                "scope_identity_ref": query.scope_identity.scope_identity_ref,
                "authority_purpose": query.authority_purpose,
                "valid_effect_coordinate_ref": query.valid_effect_coordinate_ref,
                "visibility_knowledge_cutoff_ref": query.visibility_knowledge_cutoff_ref,
                "purpose_admission_cutoff_ref": query.purpose_admission_cutoff_ref,
                "requested_query_context_ref": query.requested_query_context_ref,
            },
            "registry_content_hash": facet_registry.registry_content_hash,
            "values": [
                {
                    "facet_id": row.facet_id,
                    "semantic_value_hash": row.semantic_value_hash,
                    "status": row.status,
                    "failure_code": row.failure_code,
                }
                for row in facets
            ],
        },
    )
    codes = tuple(sorted(failures))
    return EpochInputReconciliation(
        query=query,
        boundary_registry_content_hash=boundary_registry.registry_content_hash,
        facet_registry_content_hash=facet_registry.registry_content_hash,
        owner_batches=batches,
        facet_values=facets,
        boundary_denominator_hash=boundary_hash,
        facet_denominator_hash=facet_hash,
        status="unresolved" if codes else "resolved",
        failure_codes=codes,
    )


def resolve_semantic_epoch(
    *,
    query: EpochResolutionQuery,
    boundary_registry: EpochBoundarySourceRegistry,
    owner_batches: Sequence[EpochBoundaryOwnerBatch],
    facet_registry: SemanticFacetRegistry,
    facet_values: Sequence[SemanticFacetValue],
    prior_manifests: Sequence[SemanticEpochManifest],
    owner_branch_adjudications: Sequence[EpochBranchAdjudication] = (),
) -> EpochResolutionResult:
    """Resolve a semantic version; incomparable current branches fail closed."""

    reconciliation = reconcile_epoch_inputs(
        query=query,
        boundary_registry=boundary_registry,
        owner_batches=owner_batches,
        facet_registry=facet_registry,
        facet_values=facet_values,
    )
    if reconciliation.status != "resolved":
        contested = any(
            code.endswith("_projection_contested") for code in reconciliation.failure_codes
        )
        return EpochResolutionResult(
            status="contested" if contested else "not_established",
            reconciliation=reconciliation,
            manifest=None,
            failure_codes=reconciliation.failure_codes or ("epoch_scope_unresolved",),
        )
    prior = tuple(prior_manifests)
    referenced_predecessors = {ref for row in prior for ref in row.predecessor_refs}
    heads = tuple(row.epoch_ref for row in prior if row.epoch_ref not in referenced_predecessors)
    if len(heads) > 1:
        selected = [
            row.selected_head_ref
            for row in owner_branch_adjudications
            if set(row.competing_head_refs) == set(heads)
        ]
        if len(set(selected)) != 1:
            return EpochResolutionResult(
                status="contested",
                reconciliation=reconciliation,
                manifest=None,
                failure_codes=("epoch_branches_incomparable",),
            )
        heads = (selected[0],)
    manifest = _build_manifest(reconciliation=reconciliation, predecessor_refs=heads)
    current = next((row for row in prior if row.epoch_ref in heads), None)
    if current is not None:
        semantic_fields = {
            key
            for key in SemanticEpochManifest.model_fields
            if key not in {"predecessor_refs", "manifest_content_hash", "epoch_ref"}
        }
        if all(getattr(current, key) == getattr(manifest, key) for key in semantic_fields):
            manifest = current
    if current is not None and manifest.epoch_ref == current.epoch_ref:
        return EpochResolutionResult(
            status="no_change",
            reconciliation=reconciliation,
            manifest=manifest,
            failure_codes=(),
        )
    return EpochResolutionResult(
        status="resolved",
        reconciliation=reconciliation,
        manifest=manifest,
        failure_codes=(),
    )


class EpochHistoryEntry(_EpochModel):
    """Content-bound native history row sufficient for later validity replay."""

    epoch_ref: Digest
    manifest_ref: ArtifactRef
    manifest_content_hash: Digest
    native_member_ref: ArtifactRef
    native_member_content_hash: Digest
    predecessor_refs: tuple[Digest, ...]


class EpochHistoryAppendReceipt(_EpochModel):
    """Native compare-and-append receipt."""

    status: Literal["appended", "idempotent", "conflict"]
    manifest_ref: ArtifactRef
    epoch_ref: Digest
    expected_head_refs: tuple[Digest, ...]
    resulting_head_refs: tuple[Digest, ...]
    resulting_history_snapshot_ref: ArtifactRef | None
    resulting_history_snapshot_content_hash: Digest | None
    history_receipt_ref: ArtifactRef | None
    history_receipt_content_hash: Digest | None

    @model_validator(mode="after")
    def _receipt_shape(self) -> Self:
        persisted = (
            self.resulting_history_snapshot_ref,
            self.resulting_history_snapshot_content_hash,
            self.history_receipt_ref,
            self.history_receipt_content_hash,
        )
        if self.status == "conflict" and any(value is not None for value in persisted):
            raise ValueError("conflict append receipt cannot carry persisted success artifacts")
        if self.status != "conflict" and any(value is None for value in persisted):
            raise ValueError("successful append receipt lacks its qualified history snapshot")
        return self


class EpochScopeHistory(_EpochModel):
    """Exact native history snapshot returned by the epoch owner."""

    scope: EpochScopeIdentity
    authority_purpose: str = Field(min_length=1)
    entries: tuple[EpochHistoryEntry, ...]
    head_refs: tuple[Digest, ...]
    history_snapshot_ref: ArtifactRef
    history_snapshot_content_hash: Digest
    predicate_class: Literal["recomputed"]


class SemanticEpochHistoryRepository(Protocol):
    def append_if_current(
        self,
        *,
        expected_head_refs: tuple[Digest, ...],
        manifest_ref: ArtifactRef,
        native_member_ref: ArtifactRef,
        predecessor_refs: tuple[Digest, ...],
        expected_resulting_history_snapshot_hash: Digest,
    ) -> EpochHistoryAppendReceipt: ...

    def resolve_scope_history(
        self, *, scope: EpochScopeIdentity, authority_purpose: str
    ) -> EpochScopeHistory: ...

    def resolve_scope_history_by_ref(
        self, *, scope_identity_ref: Digest, authority_purpose: str
    ) -> EpochScopeHistory: ...


class _UnallocatedSemanticEpochHistoryRepository:
    """Reject any owner-history read from the query-only composition.

    A missing predicate-policy admission is decided before adapter evidence is
    read.  This object records that boundary without constructing an empty
    history and accidentally presenting it as owner state.
    """

    @staticmethod
    def _unavailable() -> NoReturn:
        raise RuntimeError("epoch_resolution_owner_components_not_established")

    def append_if_current(
        self,
        *,
        expected_head_refs: tuple[Digest, ...],
        manifest_ref: ArtifactRef,
        native_member_ref: ArtifactRef,
        predecessor_refs: tuple[Digest, ...],
        expected_resulting_history_snapshot_hash: Digest,
    ) -> EpochHistoryAppendReceipt:
        del (
            expected_head_refs,
            manifest_ref,
            native_member_ref,
            predecessor_refs,
            expected_resulting_history_snapshot_hash,
        )
        self._unavailable()

    def resolve_scope_history(
        self, *, scope: EpochScopeIdentity, authority_purpose: str
    ) -> EpochScopeHistory:
        del scope, authority_purpose
        self._unavailable()

    def resolve_scope_history_by_ref(
        self, *, scope_identity_ref: Digest, authority_purpose: str
    ) -> EpochScopeHistory:
        del scope_identity_ref, authority_purpose
        self._unavailable()


class EpochBoundaryOwnerAdapter(Protocol):
    owner_kind: BoundaryOwnerKind

    def resolve_complete_batch(
        self,
        *,
        registration: EpochBoundarySourceRegistration,
        owner_query: EpochOwnerQuery,
        candidate_refs: tuple[ArtifactRef, ...] = (),
    ) -> EpochBoundaryOwnerBatch: ...


class SemanticFacetProvider(Protocol):
    def resolve_all(
        self,
        *,
        registry: SemanticFacetRegistry,
        owner_batches: tuple[EpochBoundaryOwnerBatch, ...],
        query: EpochResolutionQuery,
    ) -> tuple[SemanticFacetValue, ...]: ...


class EpochChronologyPolicyOwner(Protocol):
    """Epoch-family carrier for native predicate and projection provenance."""

    native_schema_profile: str
    projection_verifier_provenance_ref: ArtifactRef
    projection_verifier_provenance_content_hash: Digest

    def member_predicates(
        self,
        *,
        query: chronology_contract.NativeChronologyQuery,
        entries: tuple[EpochHistoryEntry, ...],
    ) -> tuple[chronology_contract.MemberPredicateDisposition, ...]: ...

    def query_predicates(
        self, *, query: chronology_contract.NativeChronologyQuery
    ) -> tuple[chronology_contract.QueryPredicateDisposition, ...]: ...


def _history_view_bytes(
    *,
    scope: EpochScopeIdentity,
    authority_purpose: str,
    entries: tuple[EpochHistoryEntry, ...],
    head_refs: tuple[Digest, ...],
) -> bytes:
    statement = {
        "schema_version": "polisyos.epoch.scope-history.v1",
        "scope": scope.model_dump(mode="json"),
        "authority_purpose": authority_purpose,
        "entries": [entry.model_dump(mode="json") for entry in entries],
        "head_refs": list(head_refs),
    }
    return chronology_contract._frame_record(epoch_contract.canonical_epoch_bytes(statement))


def _persist_history_view(
    *,
    artifacts: ArtifactStore,
    scope: EpochScopeIdentity,
    authority_purpose: str,
    entries: tuple[EpochHistoryEntry, ...],
    head_refs: tuple[Digest, ...],
) -> EpochScopeHistory:
    raw = _history_view_bytes(
        scope=scope,
        authority_purpose=authority_purpose,
        entries=entries,
        head_refs=head_refs,
    )
    ref = artifacts.put_bytes(
        raw,
        ArtifactWriteOptions(
            kind="epoch.scope_history",
            media_type="application/vnd.polisyos.epoch+json",
            canon=epoch_contract.epoch_canon_info(),
        ),
    )
    if _raw_cas_hash(artifacts.get_bytes(ref)) != str(ref.artifact_id):
        raise ValueError("epoch scope-history view failed CAS readback")
    return EpochScopeHistory(
        scope=scope,
        authority_purpose=authority_purpose,
        entries=entries,
        head_refs=head_refs,
        history_snapshot_ref=ref,
        history_snapshot_content_hash=_raw_cas_hash(raw),
        predicate_class="recomputed",
    )


class SemanticEpochQualificationAdapter(NativeChronologyAuthorityAdapter):
    """Epoch-native adapter over exact owner history and projection bytes."""

    _policy_owner: EpochChronologyPolicyOwner | None

    def __init__(
        self,
        *,
        history: SemanticEpochHistoryRepository,
        artifacts: ArtifactStore,
        policy_owner: EpochChronologyPolicyOwner,
        _fixed_history: EpochScopeHistory | None = None,
    ) -> None:
        self._history = history
        self._artifacts = artifacts
        self._policy_owner = policy_owner
        self._fixed_history = _fixed_history

    @classmethod
    def from_unallocated_policy_authority(
        cls,
        *,
        history: SemanticEpochHistoryRepository,
        artifacts: ArtifactStore,
    ) -> SemanticEpochQualificationAdapter:
        """Build the epoch adapter without inventing a predicate-policy owner.

        The adapter may be routed into the qualification consumer, but any
        attempt to reconcile a candidate or issue a projection fails closed.
        The production unallocated-policy consumer returns before either call.
        """

        adapter = object.__new__(cls)
        adapter._history = history
        adapter._artifacts = artifacts
        adapter._policy_owner = None
        adapter._fixed_history = None
        return adapter

    def for_history(self, history: EpochScopeHistory) -> SemanticEpochQualificationAdapter:
        """Return a query-local adapter over an immutable prospective history."""

        if self._policy_owner is None:
            adapter = SemanticEpochQualificationAdapter.from_unallocated_policy_authority(
                history=self._history,
                artifacts=self._artifacts,
            )
            adapter._fixed_history = history
            return adapter
        return SemanticEpochQualificationAdapter(
            history=self._history,
            artifacts=self._artifacts,
            policy_owner=self._policy_owner,
            _fixed_history=history,
        )

    def _appointed_policy_owner(self) -> EpochChronologyPolicyOwner:
        owner = self._policy_owner
        if owner is None:
            raise ValueError("epoch_predicate_policy_authority_unallocated")
        return owner

    def _history_for_query(
        self, request: chronology_contract.NativeChronologyQuery
    ) -> EpochScopeHistory:
        if self._fixed_history is not None:
            if (
                self._fixed_history.scope.scope_identity_ref != request.domain.scope_ref
                or self._fixed_history.authority_purpose != request.domain.authority_purpose
            ):
                raise ValueError("fixed epoch history belongs to another query")
            return self._fixed_history
        return self._history.resolve_scope_history_by_ref(
            scope_identity_ref=request.domain.scope_ref,
            authority_purpose=request.domain.authority_purpose,
        )

    def _cutoff_history(
        self, request: chronology_contract.NativeChronologyQuery
    ) -> EpochScopeHistory:
        history = self._history_for_query(request)
        by_ref = {row.epoch_ref: row for row in history.entries}
        if request.requested_cutoff_ref not in by_ref:
            raise ValueError("requested epoch cutoff is absent from native history")
        selected: set[Digest] = set()
        visiting: set[Digest] = set()

        def visit(ref: Digest) -> None:
            if ref in selected:
                return
            if ref in visiting or ref not in by_ref:
                raise ValueError("epoch cutoff ancestry is cyclic or dangling")
            visiting.add(ref)
            for predecessor in by_ref[ref].predecessor_refs:
                visit(predecessor)
            visiting.remove(ref)
            selected.add(ref)

        visit(request.requested_cutoff_ref)
        return _persist_history_view(
            artifacts=self._artifacts,
            scope=history.scope,
            authority_purpose=history.authority_purpose,
            entries=tuple(row for row in history.entries if row.epoch_ref in selected),
            head_refs=(request.requested_cutoff_ref,),
        )

    def reconcile_candidate(
        self, request: chronology_contract.NativeChronologyQuery
    ) -> chronology_contract.NativeChronologyCandidate:
        policy_owner = self._appointed_policy_owner()
        history = self._cutoff_history(request)
        entries = history.entries
        members: list[chronology_contract.ChronologyMemberInput] = []
        for row in entries:
            payload = self._artifacts.get_bytes(row.native_member_ref)
            members.append(
                chronology_contract.ChronologyMemberInput(
                    member_ref=row.epoch_ref,
                    native_artifact_ref=row.native_member_ref,
                    native_content_hash=chronology_contract._native_content_hash(payload),
                    native_schema_profile=policy_owner.native_schema_profile,
                    native_bytes=payload,
                    member_admission_basis_ref=history.history_snapshot_content_hash,
                    member_admission_context_ref=request.requested_query_context_ref,
                )
            )
        context_payload = chronology_contract._frame_record(
            chronology_contract._canonical_raw_bytes(
                chronology_contract._raw_model_mapping(request)
            )
        )
        context_ref = self._artifacts.put_bytes(
            context_payload,
            ArtifactWriteOptions(
                kind="epoch.chronology_query_context",
                media_type="application/vnd.polisyos.chronology-query+json",
            ),
        )
        return chronology_contract.NativeChronologyCandidate(
            query=request,
            declared_denominator_ref=history.history_snapshot_content_hash,
            native_denominator_artifact_ref=history.history_snapshot_ref,
            native_denominator_content_hash=history.history_snapshot_content_hash,
            query_context_artifact_ref=context_ref,
            query_context_content_hash=_sha256(
                b"polisyos.epoch.chronology-query-context.v1\0", context_payload
            ),
            ordered_members=tuple(members),
            member_predicates=policy_owner.member_predicates(query=request, entries=entries),
            query_predicates=policy_owner.query_predicates(query=request),
            exterior_limitation_code=None,
            native_authority_head_refs=history.head_refs,
        )


class PreparedBoundaryCandidateBinding(_EpochModel):
    """Preserve the registry row that owns each opaque preparation candidate."""

    registration_id: str = Field(min_length=1)
    candidate_refs: tuple[ArtifactRef, ...]


class PreparedSemanticEpoch(_EpochModel):
    prepared_epoch_ref: ArtifactRef
    prepared_content_hash: Digest
    query: EpochResolutionQuery
    stamp: epoch_contract.SemanticEpochStamp
    boundary_candidate_refs: tuple[ArtifactRef, ...]
    boundary_candidates_by_registration: tuple[PreparedBoundaryCandidateBinding, ...]
    owner_denominator_receipt_refs: tuple[ArtifactRef, ...]
    status: Literal["prepared"]

    @classmethod
    def canonical_statement_projection(
        cls, value: PreparedSemanticEpoch | dict[str, object]
    ) -> dict[str, object]:
        """Select the exact owner statement persisted for this prepared epoch.

        The projection reads declared model fields directly so nullable artifact
        view selectors remain explicit in the canonical bytes. It is shared by
        the producer, validator, and every admission consumer.
        """

        fields = tuple(
            name
            for name in cls.model_fields
            if name not in {"prepared_epoch_ref", "prepared_content_hash"}
        )
        if isinstance(value, cls):
            return {name: getattr(value, name) for name in fields}
        if set(value) != set(fields):
            raise ValueError("prepared semantic epoch statement fields differ")
        return {name: value[name] for name in fields}

    def statement_projection(self) -> dict[str, object]:
        """Return the canonical persisted statement owned by this epoch."""

        return self.canonical_statement_projection(self)

    @model_validator(mode="after")
    def _candidate_mapping_is_complete(self) -> Self:
        statement = self.statement_projection()
        raw = chronology_contract._frame_record(epoch_contract.canonical_epoch_bytes(statement))
        if (
            str(self.prepared_epoch_ref.artifact_id) != _raw_cas_hash(raw)
            or self.prepared_epoch_ref.kind != "epoch.prepared"
            or self.prepared_epoch_ref.media_type != "application/vnd.polisyos.epoch+json"
        ):
            raise ValueError("prepared epoch ref/profile differs from canonical statement")
        if self.prepared_content_hash != _model_hash(b"polisyos.epoch.prepared.v1\0", statement):
            raise ValueError("prepared epoch semantic hash differs from canonical statement")
        ids = tuple(row.registration_id for row in self.boundary_candidates_by_registration)
        if len(ids) != len(set(ids)):
            raise ValueError("prepared epoch repeats a boundary registration")
        flattened = tuple(
            ref for row in self.boundary_candidates_by_registration for ref in row.candidate_refs
        )
        if flattened != self.boundary_candidate_refs:
            raise ValueError("prepared epoch candidate mapping differs from flat identity set")
        if (
            self.stamp.requested_query_context_ref != self.query.requested_query_context_ref
            or self.stamp.authority_purpose != self.query.authority_purpose
            or self.stamp.valid_effect_coordinate_ref != self.query.valid_effect_coordinate_ref
            or self.stamp.visibility_knowledge_cutoff_ref
            != self.query.visibility_knowledge_cutoff_ref
            or self.stamp.purpose_admission_cutoff_ref != self.query.purpose_admission_cutoff_ref
        ):
            raise ValueError("prepared epoch stamp differs from its query")
        return self


def _read_prepared_epoch(
    store: ArtifactStore, prepared_epoch_ref: ArtifactRef
) -> PreparedSemanticEpoch:
    mapping = epoch_contract.load_verified_epoch_statement(
        store=store,
        ref=prepared_epoch_ref,
        expected_kind="epoch.prepared",
    )
    return PreparedSemanticEpoch.model_validate(
        {
            **mapping,
            "prepared_epoch_ref": prepared_epoch_ref.model_dump(mode="json"),
            "prepared_content_hash": _model_hash(b"polisyos.epoch.prepared.v1\0", mapping),
        }
    )


class SemanticEpochProductionReceipt(epoch_contract.SemanticEpochProductionReceiptStatement):
    """Runtime name for the import-safe exact production statement."""

    def statement_projection(self) -> dict[str, object]:
        """Return the exact historical wire mapping owned by this producer.

        Pydantic JSON serialization omits nullable selected-view fields. The
        owner also preserves historical absence of chronology projection for
        base and persisted receipt models while retaining explicit null and any
        non-null selected manifest profile.

        Returns:
            The owner receipt statement, excluding only persistence wrapper fields.
        """
        payload = self.model_dump(
            mode="json",
            include=set(epoch_contract.SemanticEpochProductionReceiptStatement.model_fields),
        )
        if not isinstance(payload, dict):
            raise TypeError("semantic epoch receipt projection is not a mapping")
        if "chronology_projection_ref" not in self.model_fields_set:
            payload.pop("chronology_projection_ref", None)
        return payload


class PersistedSemanticEpochProductionReceipt(SemanticEpochProductionReceipt):
    """CAS identity for exact production-receipt bytes.

    The two persistence fields are deliberately excluded from the persisted
    payload.  ``SemanticEpochProductionReceipt`` remains the exact plan-owned
    statement and therefore cannot contain a reference to itself.
    """

    receipt_ref: ArtifactRef
    receipt_content_hash: Digest

    @model_validator(mode="after")
    def _bind_exact_statement(self) -> Self:
        statement = self.statement_projection()
        raw = chronology_contract._frame_record(epoch_contract.canonical_epoch_bytes(statement))
        if (
            str(self.receipt_ref.artifact_id) != _raw_cas_hash(raw)
            or self.receipt_ref.kind != "epoch.production_receipt"
            or self.receipt_ref.media_type
            != "application/vnd.polisyos.epoch-production-receipt+json"
        ):
            raise ValueError("persisted epoch production receipt ref/profile differs")
        if self.receipt_content_hash != _model_hash(
            b"polisyos.epoch.production-receipt.v1\0", statement
        ):
            raise ValueError("persisted epoch production receipt content hash differs")
        return self

    @model_serializer(mode="wrap")
    def _serialize_exact_statement(self, handler: SerializerFunctionWrapHandler) -> object:
        """Retain the absent projection field in pre-projection receipt grammar."""
        payload = handler(self)
        if "chronology_projection_ref" not in self.model_fields_set and isinstance(payload, dict):
            payload.pop("chronology_projection_ref", None)
        return payload


def _persist_model(
    *,
    store: ArtifactStore,
    value: BaseModel,
    kind: str,
    inputs: list[InputRef] | None = None,
    return_selected_profile: bool = False,
) -> tuple[ArtifactRef, Digest]:
    from polisyos.core.artifacts import load_core_json_frame_records

    raw = chronology_contract._frame_record(epoch_contract.canonical_epoch_bytes(value))
    ref = store.put_bytes(
        raw,
        ArtifactWriteOptions(
            kind=kind,
            media_type="application/vnd.polisyos.epoch+json",
            canon=epoch_contract.epoch_canon_info(),
            inputs=inputs,
        ),
        return_selected_profile=return_selected_profile,
    )
    report = store.verify(ref)
    readback = store.get_bytes(ref)
    manifest = store.get_manifest(ref)
    records = chronology_contract._split_framed_records(readback)
    if (
        not report.ok
        or _raw_cas_hash(readback) != str(ref.artifact_id)
        or manifest.artifact_id != ref.artifact_id
        or manifest.kind != kind
        or manifest.media_type != "application/vnd.polisyos.epoch+json"
        or len(records) != 1
    ):
        raise RuntimeError("semantic epoch artifact CAS readback failed")
    decoded = (
        epoch_contract.load_verified_epoch_statement(
            store=store,
            ref=ref,
            expected_kind="epoch.semantic_manifest",
        )
        if kind == "epoch.semantic_manifest"
        else load_core_json_frame_records(store, ref, raw_payload_bytes=readback)[0]
    )
    reparsed = value.__class__.model_validate(decoded)
    if reparsed != value:
        raise RuntimeError("semantic epoch artifact changed after CAS readback")
    return ref, _model_hash(kind.encode() + b"\0", value)


def persist_semantic_epoch_production_receipt(
    *, store: ArtifactStore, receipt: SemanticEpochProductionReceipt
) -> PersistedSemanticEpochProductionReceipt:
    """Persist and reread one exact production receipt without self-reference."""
    # Current writes keep the v1 explicit-null field. Historical reads use
    # model_fields_set to preserve an absent field from older receipt bytes.
    current_receipt = receipt.model_copy(
        update={"chronology_projection_ref": receipt.chronology_projection_ref}
    )
    statement = current_receipt.statement_projection()
    if current_receipt.semantic_manifest_ref is not None:
        manifest_mapping = epoch_contract.load_verified_epoch_statement(
            store=store,
            ref=current_receipt.semantic_manifest_ref,
            expected_kind="epoch.semantic_manifest",
        )
        semantic_manifest = SemanticEpochManifest.model_validate(manifest_mapping)
        if semantic_manifest.epoch_ref != current_receipt.epoch_ref:
            raise ValueError("epoch production receipt semantic manifest differs")
    raw = chronology_contract._frame_record(epoch_contract.canonical_epoch_bytes(statement))
    inputs = list(epoch_contract._semantic_epoch_production_receipt_input_refs(current_receipt))
    receipt_ref = store.put_bytes(
        raw,
        ArtifactWriteOptions(
            kind="epoch.production_receipt",
            media_type="application/vnd.polisyos.epoch-production-receipt+json",
            canon=epoch_contract.epoch_canon_info(),
            inputs=inputs,
        ),
        return_selected_profile=True,
    )
    report = store.verify(receipt_ref)
    readback = store.get_bytes(receipt_ref)
    manifest = store.get_manifest(receipt_ref)
    records = chronology_contract._split_framed_records(readback)
    if (
        not report.ok
        or _raw_cas_hash(readback) != str(receipt_ref.artifact_id)
        or manifest.artifact_id != receipt_ref.artifact_id
        or manifest.kind != "epoch.production_receipt"
        or manifest.media_type != "application/vnd.polisyos.epoch-production-receipt+json"
        or manifest.canon != epoch_contract.epoch_canon_info()
        or receipt_ref.manifest_profile_sha256 is None
        or manifest.inputs != inputs
        or len(records) != 1
    ):
        raise RuntimeError("epoch production receipt frame denominator differs from one")
    reread = epoch_contract.load_verified_epoch_statement(
        store=store,
        ref=receipt_ref,
        expected_kind="epoch.production_receipt",
        expected_media_type="application/vnd.polisyos.epoch-production-receipt+json",
    )
    if (
        reread != statement
        or SemanticEpochProductionReceipt.model_validate(reread) != current_receipt
    ):
        raise RuntimeError("epoch production receipt changed after CAS readback")
    return PersistedSemanticEpochProductionReceipt(
        **statement,
        receipt_ref=receipt_ref,
        receipt_content_hash=_model_hash(b"polisyos.epoch.production-receipt.v1\0", statement),
    )


def _owner_batch_hash(
    *,
    registration_id: str,
    owner_kind: BoundaryOwnerKind,
    owner_source_ref: Digest,
    opaque_scope_binding_ref: Digest,
    requested_query_context_ref: Digest,
    assessments: tuple[EpochBoundaryAssessment, ...],
) -> Digest:
    return _model_hash(
        _BOUNDARY_DENOMINATOR_PREFIX,
        {
            "registration_id": registration_id,
            "owner_kind": owner_kind,
            "owner_source_ref": owner_source_ref,
            "opaque_scope_binding_ref": opaque_scope_binding_ref,
            "requested_query_context_ref": requested_query_context_ref,
            "semantic_projection": [
                {
                    "semantic_value_hash": row.semantic_value_hash,
                    "disposition": row.disposition,
                    "failure_code": row.failure_code,
                }
                for row in assessments
            ],
        },
    )


class L5SchemaRegimeOwner(Protocol):
    def resolve_schema_regime_denominator(
        self, *, query: epoch_contract.L5SchemaRegimeResolutionQuery
    ) -> epoch_contract.L5SchemaRegimeDenominatorReceipt: ...

    def project_scoped_schema_regimes(
        self, *, receipt: epoch_contract.L5SchemaRegimeDenominatorReceipt
    ) -> epoch_contract.ScopedSchemaRegimeProjection: ...

    def load_schema_regime_owner_snapshot(self, *, ref: ArtifactRef) -> bytes: ...

    def load_schema_regime_source_artifact_bytes(self, *, ref: ArtifactRef) -> bytes: ...


class LegalAmendmentWindowOwner(Protocol):
    def resolve_amendment_window_denominator(
        self, *, query: epoch_contract.LegalAmendmentWindowResolutionQuery
    ) -> epoch_contract.LegalAmendmentWindowDenominatorReceipt: ...

    def load_amendment_owner_snapshot(self, *, ref: ArtifactRef) -> bytes: ...

    def verify_amendment_window_snapshot(
        self,
        *,
        source_rows: list[dict[str, object]],
        receipt: epoch_contract.LegalAmendmentWindowDenominatorReceipt,
    ) -> None: ...


class CatalogAcquisitionBoundaryOwner(Protocol):
    def resolve_native_membership(
        self,
        *,
        query: epoch_contract.AcquisitionBoundaryResolutionQuery,
        candidate: epoch_contract.AcquisitionSemanticBoundaryCandidate | None = None,
    ) -> epoch_contract.AcquisitionNativeMembershipReceipt: ...

    def resolve_semantic_candidate_denominator(
        self,
        *,
        query: epoch_contract.AcquisitionBoundaryResolutionQuery,
        native_membership: epoch_contract.AcquisitionNativeMembershipReceipt,
        candidate: epoch_contract.AcquisitionSemanticBoundaryCandidate | None = None,
    ) -> epoch_contract.AcquisitionSemanticCandidateDenominatorReceipt: ...

    def verify_semantic_projection(
        self,
        *,
        native_membership_ref: ArtifactRef,
        semantic_denominator_ref: ArtifactRef,
        prospective_candidate: epoch_contract.AcquisitionSemanticBoundaryCandidate | None,
    ) -> epoch_contract.AcquisitionSemanticProjectionVerificationReceipt: ...

    def load_acquisition_owner_snapshot(self, *, ref: ArtifactRef) -> bytes: ...


def _require_owner_reference_role(
    ref: ArtifactRef, *, expected_kind: str
) -> epoch_contract.AcquisitionArtifactCodec:
    actual_kind = (
        ref.kind
        if expected_kind == "l5.schema_regime_scope_relation"
        and ref.kind == epoch_contract.L5_CANDIDATE_SCOPE_ASSUMPTION_KIND
        else expected_kind
    )
    codec = epoch_contract.acquisition_artifact_codec(actual_kind, media_type=ref.media_type)
    if codec is None or ref.kind != actual_kind or ref.media_type != codec.media_type:
        raise ValueError("owner artifact role mismatch")
    if codec.payload_format in {"identity_token", "unresolved_reference"} and (
        ref.manifest_profile_sha256 is not None
    ):
        raise ValueError("non-content owner reference cannot select a CAS profile")
    if actual_kind == epoch_contract.L5_CANDIDATE_SCOPE_ASSUMPTION_KIND and (
        ref.manifest_profile_sha256 is None
    ):
        raise ValueError("candidate scope owner reference requires its selected profile")
    return codec


def _require_owner_reference_payload(
    ref: ArtifactRef, payload: bytes, *, expected_kind: str
) -> epoch_contract.AcquisitionArtifactCodec:
    codec = _require_owner_reference_role(ref, expected_kind=expected_kind)
    if codec.payload_format in {"identity_token", "unresolved_reference"}:
        raise ValueError("owner reference role has no content payload")
    if str(ref.artifact_id) != _raw_cas_hash(payload):
        raise ValueError("owner artifact role bytes differ from their source ref")
    try:
        if codec.payload_format == "epoch_frame":
            records = chronology_contract._split_framed_records(payload)
            if len(records) != 1 or not isinstance(json.loads(records[0]), dict):
                raise ValueError("owner frame does not match its registered format")
        elif codec.payload_format in {"canonical_json", "raw_json"}:
            mapping = json.loads(payload)
            if not isinstance(mapping, dict):
                raise ValueError("owner JSON does not match its registered format")
            if (
                codec.payload_format == "canonical_json"
                and epoch_contract.canonical_epoch_bytes(mapping) != payload
            ):
                raise ValueError("owner JSON bytes differ from the registered canonical format")
        else:
            raise ValueError("owner payload format has no content verifier")
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("owner bytes do not match their registered payload format") from exc
    return codec


def _require_owner_identity_reference(
    ref: ArtifactRef, identity: str, *, expected_kind: str
) -> None:
    codec = _require_owner_reference_role(ref, expected_kind=expected_kind)
    if codec.payload_format != "identity_token":
        raise ValueError("owner identity role is not an identity-token codec")
    if ref.manifest_profile_sha256 is not None or str(ref.artifact_id) != _raw_cas_hash(
        identity.encode("utf-8")
    ):
        raise ValueError("owner identity ref differs from its source row")


_OWNER_RECEIPT_REFERENCE_ROLES: dict[type[BaseModel], dict[tuple[str, ...], str]] = {
    epoch_contract.L5SchemaRegimeDenominatorReceipt: {
        ("owner_source_snapshot_ref",): "l5.schema_regime_owner_snapshot",
        ("regime_registry_ref",): "l5.schema_regime_registry",
        ("scope_registry_ref",): "l5.schema_regime_scope_registry",
        ("assessments", "*", "regime_source_ref"): "l5.schema_regime",
        (
            "assessments",
            "*",
            "scope_relation",
            "relation_provenance_ref",
        ): "l5.schema_regime_scope_relation",
    },
    epoch_contract.ScopedSchemaRegimeProjection: {
        ("owner_source_snapshot_ref",): "l5.schema_regime_owner_snapshot",
        ("denominator_receipt_ref",): "l5.schema_regime_denominator_receipt",
    },
    epoch_contract.LegalAmendmentWindowDenominatorReceipt: {
        ("owner_source_snapshot_ref",): "lex.amendment_owner_snapshot",
        ("assessments", "*", "amendment_ref"): "lex.amendment",
        ("assessments", "*", "amended_doc_ref"): "lex.document",
    },
    epoch_contract.AcquisitionNativeMembershipReceipt: {
        ("owner_source_snapshot_ref",): "epoch.acquisition_owner_snapshot",
        ("assessments", "*", "native_member_ref"): "epoch.acquisition_native_member",
        ("assessments", "*", "passport_ref"): "epoch.acquisition_passport_snapshot",
        (
            "assessments",
            "*",
            "semantic_candidate_ref",
        ): "epoch.acquisition_semantic_boundary_candidate",
    },
    epoch_contract.AcquisitionSemanticCandidateDenominatorReceipt: {
        (
            "assessments",
            "*",
            "semantic_candidate_ref",
        ): "epoch.acquisition_semantic_boundary_candidate",
    },
    epoch_contract.AcquisitionSemanticProjectionVerificationReceipt: {
        ("native_membership_receipt_ref",): "epoch.acquisition_native_membership",
        ("semantic_denominator_receipt_ref",): "epoch.acquisition_semantic_denominator_receipt",
        ("prospective_candidate_ref",): "epoch.acquisition_semantic_boundary_candidate",
        ("verifier_provenance_ref",): "epoch.acquisition_projection_verifier_provenance",
    },
}

_OWNER_SNAPSHOT_REFERENCE_ROLES: dict[str, dict[tuple[str, ...], str]] = {
    "l5_schema_regime": {
        ("scope_relations", "*", "relation_provenance_ref"): "l5.schema_regime_scope_relation",
    },
    "lex_amendment_window": {},
    "catalog_acquisition": {
        ("rows", "*", "passport_ref"): "epoch.acquisition_passport_snapshot",
        ("rows", "*", "prepared_semantic_epoch_ref"): "epoch.prepared",
        ("rows", "*", "semantic_epoch_production_receipt_ref"): "epoch.production_receipt",
        ("rows", "*", "semantic_epoch_stamp", "semantic_manifest_ref"): "epoch.semantic_manifest",
        (
            "rows",
            "*",
            "semantic_epoch_stamp",
            "boundary_denominator_receipt_ref",
        ): "epoch.boundary_denominator_receipt",
        (
            "rows",
            "*",
            "semantic_epoch_stamp",
            "facet_denominator_receipt_ref",
        ): "epoch.facet_denominator_receipt",
        (
            "rows",
            "*",
            "observed_passport_json",
            "live_source_execution",
            "raw_artifact_ref",
        ): "fabric.acquisition.raw_evidence",
        (
            "rows",
            "*",
            "observed_passport_json",
            "live_source_execution",
            "evidence_bundle_ref",
        ): "fabric.evidence_bundle",
        (
            "rows",
            "*",
            "observed_passport_json",
            "live_source_execution",
            "data_snapshot_ref",
        ): "fabric.data_snapshot",
        (
            "rows",
            "*",
            "observed_passport_json",
            "source_authority_entry",
            "source_semantic_definition_ref",
        ): "catalog.variable_semantic_definition",
        (
            "rows",
            "*",
            "observed_passport_json",
            "source_authority_entry",
            "source_representation_ref",
        ): "catalog.variable_representation",
        (
            "rows",
            "*",
            "observed_passport_json",
            "source_authority_entry",
            "source_unit_declaration_ref",
        ): "fabric.source_metric_unit_declaration",
        (
            "rows",
            "*",
            "observed_passport_json",
            "semantic_boundary_candidate_ref",
        ): "epoch.acquisition_semantic_boundary_candidate",
        ("rows", "*", "observed_passport_json", "prepared_semantic_epoch_ref"): "epoch.prepared",
        (
            "rows",
            "*",
            "observed_passport_json",
            "semantic_epoch_stamp",
            "semantic_manifest_ref",
        ): "epoch.semantic_manifest",
        (
            "rows",
            "*",
            "observed_passport_json",
            "semantic_epoch_stamp",
            "boundary_denominator_receipt_ref",
        ): "epoch.boundary_denominator_receipt",
        (
            "rows",
            "*",
            "observed_passport_json",
            "semantic_epoch_stamp",
            "facet_denominator_receipt_ref",
        ): "epoch.facet_denominator_receipt",
    },
}


def _declared_artifact_ref_paths(
    annotation: object,
    prefix: tuple[str, ...] = (),
    active_models: frozenset[type[BaseModel]] = frozenset(),
) -> set[tuple[str, ...]]:
    """Derive ArtifactRef leaves from a complete typed owner output schema."""
    if isinstance(annotation, type) and issubclass(annotation, ArtifactRef):
        return {prefix}
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin is not None:
        if getattr(origin, "__name__", "") == "Annotated":
            return _declared_artifact_ref_paths(args[0], prefix, active_models) if args else set()
        if origin in (list, tuple, set, frozenset, SequenceABC):
            return (
                set().union(
                    *(
                        _declared_artifact_ref_paths(arg, (*prefix, "*"), active_models)
                        for arg in args
                        if arg is not Ellipsis
                    )
                )
                if args
                else set()
            )
        if origin in (dict, MappingABC):
            return (
                _declared_artifact_ref_paths(args[-1], (*prefix, "*"), active_models)
                if args
                else set()
            )
        return (
            set().union(
                *(
                    _declared_artifact_ref_paths(arg, prefix, active_models)
                    for arg in args
                    if arg is not type(None) and arg is not Ellipsis
                )
            )
            if args
            else set()
        )
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        if annotation in active_models:
            return set()
        next_active = active_models | {annotation}
        paths: set[tuple[str, ...]] = set()
        for name, field in annotation.model_fields.items():
            paths.update(
                _declared_artifact_ref_paths(field.annotation, (*prefix, name), next_active)
            )
        return paths
    return set()


def _owner_receipt_ref_values(value: BaseModel) -> tuple[tuple[tuple[str, ...], ArtifactRef], ...]:
    found: list[tuple[tuple[str, ...], ArtifactRef]] = []

    def visit(item: object, path: tuple[str, ...]) -> None:
        if isinstance(item, ArtifactRef):
            found.append((path, item))
            return
        if isinstance(item, BaseModel):
            for name in item.__class__.model_fields:
                if not path and name == "query":
                    continue
                visit(getattr(item, name), (*path, name))
            return
        if isinstance(item, MappingABC):
            if "artifact_id" in item:
                try:
                    found.append((path, ArtifactRef.model_validate(item)))
                except (TypeError, ValueError) as exc:
                    raise ValueError("owner reference graph contains a malformed ref") from exc
                return
            for key, nested in item.items():
                visit(nested, (*path, str(key)))
            return
        if isinstance(item, SequenceABC) and not isinstance(item, str | bytes | bytearray):
            for nested in item:
                visit(nested, (*path, "*"))

    visit(value, ())
    return tuple(found)


def _validate_owner_receipt_reference_graph(
    value: BaseModel, *, expected_query: BaseModel | None = None
) -> None:
    """Check every typed reference leaf, rejecting schema additions without role rules."""
    roles = _OWNER_RECEIPT_REFERENCE_ROLES.get(type(value))
    if roles is None:
        raise ValueError("owner receipt reference schema has no role contract")
    if expected_query is not None and getattr(value, "query", None) != expected_query:
        raise ValueError("owner receipt query differs from the selected request")
    declared: set[tuple[str, ...]] = set()
    for name, field in value.__class__.model_fields.items():
        if name == "query":
            continue
        declared.update(_declared_artifact_ref_paths(field.annotation, (name,)))
    if declared != set(roles):
        raise ValueError("owner receipt reference schema role table is incomplete")
    for path, ref in _owner_receipt_ref_values(value):
        expected_kind = roles.get(path)
        if expected_kind is None:
            raise ValueError("owner receipt contains an unregistered reference path")
        _require_owner_reference_role(ref, expected_kind=expected_kind)


class _L5OwnerSnapshot(_EpochModel):
    """Strict source-row schema for the L5 owner snapshot."""

    regimes: dict[str, dict[str, object]]
    scope_relations: tuple[epoch_contract.L5SchemaRegimeScopeRelation, ...]
    changepoints: tuple[dict[str, object], ...]


class _L5SchemaRegimeScopeRegistry(_EpochModel):
    """Exact raw JSON schema for the L5 scope-registry source artifact."""

    schema_version: Literal["polisyos.l5.schema-regime-scope-registry.v1"]
    relations: tuple[epoch_contract.L5SchemaRegimeScopeRelation, ...]


class _LexOwnerSnapshotRow(_EpochModel):
    """Strict source-row schema for the Lex amendment snapshot."""

    amendment_id: str
    amended_doc_id: str
    target_anchor: str
    effective_from: str
    effective_to: str | None
    created_at: str | None
    scope_values: tuple[tuple[str, str], ...]


class _LexOwnerSnapshot(_EpochModel):
    """Strict outer schema for the Lex amendment snapshot."""

    owner_failure_code: str | None
    rows: tuple[_LexOwnerSnapshotRow, ...]


class _CatalogAcquisitionOwnerMember(_EpochModel):
    """One exact native membership row in the Catalog owner snapshot."""

    table_name: str
    canonical_primary_key_bytes: str
    canonical_primary_key_hash: Digest


class _CatalogAcquisitionOwnerRow(_EpochModel):
    """Typed Catalog owner row, including every declared reference slot."""

    epoch_id: int
    passport_id: str
    admission_content_sha256: str | None
    baseline_content_sha256: str | None
    admitted_observation_count: int | None
    observation_class: str | None
    semantic_epoch_ref: str | None
    semantic_epoch_stamp_sha256: str | None
    semantic_epoch_stamp: epoch_contract.SemanticEpochStamp | None
    prepared_semantic_epoch_ref: ArtifactRef | None
    semantic_epoch_production_receipt_ref: ArtifactRef | None
    epoch_activation_state: str | None
    epoch_row_present: bool
    passport_row_present: bool
    observed_passport_content_hash: Digest | None
    observed_passport_json: str | None
    passport_ref: ArtifactRef | None
    passport_content_hash: Digest | None
    members: tuple[_CatalogAcquisitionOwnerMember, ...]


class _BoundV2CatalogAcquisitionOwnerRow(_CatalogAcquisitionOwnerRow):
    """Required duplicate binding carriers for a currently bound v2 passport."""

    semantic_epoch_ref: Digest
    semantic_epoch_stamp_sha256: Digest
    semantic_epoch_stamp: epoch_contract.SemanticEpochStamp
    prepared_semantic_epoch_ref: ArtifactRef


class _CatalogAcquisitionOwnerSnapshot(_EpochModel):
    """Strict typed envelope for the complete Catalog owner snapshot."""

    schema_version: Literal["polisyos.data_forge.acquisition_overlay.v2"]
    rows: tuple[_CatalogAcquisitionOwnerRow, ...]


def _model_artifact_ref_paths(
    model_type: type[BaseModel], *, prefix: tuple[str, ...] = ()
) -> set[tuple[str, ...]]:
    """Derive every declared ArtifactRef path from one strict source model."""
    paths: set[tuple[str, ...]] = set()
    for name, field in model_type.model_fields.items():
        paths.update(_declared_artifact_ref_paths(field.annotation, (*prefix, name)))
    return paths


def _owner_snapshot_ref_values(
    value: object, *, prefix: tuple[str, ...] = ()
) -> tuple[tuple[tuple[str, ...], ArtifactRef], ...]:
    """Collect references only from validated typed source models and sequences."""
    found: list[tuple[tuple[str, ...], ArtifactRef]] = []

    def visit(item: object, path: tuple[str, ...]) -> None:
        if isinstance(item, ArtifactRef):
            found.append((path, item))
            return
        if isinstance(item, BaseModel):
            for name in item.__class__.model_fields:
                visit(getattr(item, name), (*path, name))
            return
        if isinstance(item, SequenceABC) and not isinstance(item, str | bytes | bytearray):
            for nested in item:
                visit(nested, (*path, "*"))

    visit(value, prefix)
    return tuple(found)


def _catalog_passport_models(
    snapshot: _CatalogAcquisitionOwnerSnapshot,
) -> tuple[tuple[BaseModel, tuple[str, ...], dict[str, object], _CatalogAcquisitionOwnerRow], ...]:
    """Decode each current or historical passport with its owning strict schema."""
    from polisyos.data_forge.read_api import catalog as catalog_read_api
    from polisyos.runtime.quality.acquisition_executor import (
        PASSPORT_SCHEMA_VERSION,
        SCOPED_PASSPORT_SCHEMA_VERSION,
        AdmissionPassport,
    )

    decoded: list[
        tuple[BaseModel, tuple[str, ...], dict[str, object], _CatalogAcquisitionOwnerRow]
    ] = []
    for row in snapshot.rows:
        raw = row.observed_passport_json
        if raw is None:
            continue
        try:
            value = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("acquisition owner passport JSON is malformed") from exc
        if not isinstance(value, dict):
            raise ValueError("acquisition owner passport is not a mapping")
        version = value.get("schema_version")
        if version in {PASSPORT_SCHEMA_VERSION, SCOPED_PASSPORT_SCHEMA_VERSION}:
            passport = AdmissionPassport.model_validate(value)
        elif version == catalog_read_api.LEGACY_ADMISSION_PASSPORT_SCHEMA_VERSION:
            passport = catalog_read_api.LegacyAdmissionPassport.model_validate(value)
        else:
            raise ValueError("acquisition owner passport schema is not registered")
        decoded.append((passport, ("rows", "*", "observed_passport_json"), value, row))
    return tuple(decoded)


def _catalog_bound_v2_producer_decision_matches(
    *,
    row: _BoundV2CatalogAcquisitionOwnerRow,
    passport: AdmissionPassport,
    receipt: epoch_contract.AcquisitionNativeMembershipReceipt,
    assessment: epoch_contract.AcquisitionNativeMemberAssessment,
    expected_query: epoch_contract.AcquisitionBoundaryResolutionQuery,
    expected_member_id: Digest,
    expected_member_content_hash: Digest,
    passport_content_hash: str,
) -> bool:
    """Recompute the producer's bound-v2 decision against its complete receipt."""
    matching_assessments = tuple(
        item
        for item in receipt.assessments
        if str(item.native_member_ref.artifact_id) == expected_member_id
    )
    return (
        receipt.query == expected_query
        and receipt.declared_native_member_count == len(receipt.assessments)
        and matching_assessments == (assessment,)
        and assessment.native_member_content_hash == expected_member_content_hash
        and assessment.native_member_ref.kind == "epoch.acquisition_native_member"
        and assessment.native_member_ref.media_type == "application/vnd.polisyos.epoch+json"
        and row.epoch_row_present
        and row.passport_row_present
        and row.epoch_activation_state in {"pending_epoch_activation", "active"}
        and row.epoch_id == passport.epoch_id
        and row.passport_id == passport.passport_id
        and row.semantic_epoch_ref == passport.semantic_epoch_ref
        and row.semantic_epoch_ref == passport.semantic_epoch_stamp.epoch_ref
        and row.semantic_epoch_stamp_sha256 == passport.semantic_epoch_stamp_sha256
        and row.semantic_epoch_stamp_sha256
        == epoch_contract.semantic_epoch_stamp_content_hash(passport.semantic_epoch_stamp)
        and row.semantic_epoch_stamp == passport.semantic_epoch_stamp
        and row.prepared_semantic_epoch_ref == passport.prepared_semantic_epoch_ref
        and row.passport_ref is not None
        and assessment.binding_status == "bound"
        and assessment.operational_epoch_id == row.epoch_id
        and assessment.passport_ref == row.passport_ref
        and row.passport_content_hash == passport_content_hash
        and row.observed_passport_content_hash == passport_content_hash
        and assessment.passport_content_hash == passport_content_hash
        and assessment.semantic_candidate_ref == passport.semantic_boundary_candidate_ref
        and assessment.semantic_candidate_content_hash
        == passport.semantic_boundary_candidate_content_hash
    )


def _validate_bound_v2_catalog_row_passport(
    *,
    source_row: dict[str, object],
    passport_mapping: dict[str, object],
    receipt: epoch_contract.AcquisitionNativeMembershipReceipt,
    assessment: epoch_contract.AcquisitionNativeMemberAssessment,
    expected_query: epoch_contract.AcquisitionBoundaryResolutionQuery,
    expected_member_id: Digest,
    expected_member_content_hash: Digest,
    passport_content_hash: str,
) -> None:
    """Require the producer-defined bound-v2 relation before owner writes."""
    if assessment.binding_status != "bound":
        return

    from polisyos.runtime.quality.acquisition_executor import (
        PASSPORT_SCHEMA_VERSION,
        SCOPED_PASSPORT_SCHEMA_VERSION,
        AdmissionPassport,
    )

    if passport_mapping.get("schema_version") not in {
        PASSPORT_SCHEMA_VERSION,
        SCOPED_PASSPORT_SCHEMA_VERSION,
    }:
        raise ValueError("bound acquisition passport schema is unsupported")
    row = _BoundV2CatalogAcquisitionOwnerRow.model_validate(source_row)
    passport = AdmissionPassport.model_validate(passport_mapping)
    if not _catalog_bound_v2_producer_decision_matches(
        row=row,
        passport=passport,
        receipt=receipt,
        assessment=assessment,
        expected_query=expected_query,
        expected_member_id=expected_member_id,
        expected_member_content_hash=expected_member_content_hash,
        passport_content_hash=passport_content_hash,
    ):
        raise ValueError(
            "bound v2 producer decision differs across owner row, passport, and receipt"
        )


def _validate_owner_snapshot_reference_graph(value: object, *, owner_kind: str) -> None:
    """Validate registered reference slots from strict owner schemas, then roles."""
    roles = _OWNER_SNAPSHOT_REFERENCE_ROLES.get(owner_kind)
    if roles is None:
        raise ValueError("owner snapshot reference schema has no role contract")

    model_nodes: list[tuple[BaseModel, tuple[str, ...]]] = []
    if owner_kind == "l5_schema_regime":
        snapshot = _L5OwnerSnapshot.model_validate(value)
        declared = _model_artifact_ref_paths(_L5OwnerSnapshot)
        if declared != set(roles):
            raise ValueError("L5 owner snapshot schema reference roles are incomplete")
        model_nodes.append((snapshot, ()))
    elif owner_kind == "lex_amendment_window":
        snapshot = _LexOwnerSnapshot.model_validate(value)
        declared = _model_artifact_ref_paths(_LexOwnerSnapshot)
        if declared != set(roles):
            raise ValueError("Lex owner snapshot schema reference roles are incomplete")
        model_nodes.append((snapshot, ()))
    elif owner_kind == "catalog_acquisition":
        snapshot = _CatalogAcquisitionOwnerSnapshot.model_validate(value)
        passport_prefix = ("rows", "*", "observed_passport_json")
        row_roles = {
            path: role
            for path, role in roles.items()
            if path[: len(passport_prefix)] != passport_prefix
        }
        if _model_artifact_ref_paths(_CatalogAcquisitionOwnerSnapshot) != set(row_roles):
            raise ValueError("Catalog owner row schema reference roles are incomplete")
        model_nodes.append((snapshot, ()))
        passports = _catalog_passport_models(snapshot)
        embedded_roles = {
            path[len(passport_prefix) :]: role
            for path, role in roles.items()
            if path[: len(passport_prefix)] == passport_prefix
        }
        for passport, prefix, _mapping, row in passports:
            declared = _model_artifact_ref_paths(type(passport))
            if declared != set(embedded_roles):
                if declared:
                    raise ValueError("Catalog passport schema reference roles are incomplete")
                if embedded_roles and getattr(passport, "schema_version", None) in {
                    "polisyos.runtime.acquisition_admission_passport.v2",
                    "polisyos.runtime.acquisition_admission_passport.v3",
                }:
                    raise ValueError("Catalog v2 passport reference schema is incomplete")
            model_nodes.append((passport, prefix))
            top_stamp = row.semantic_epoch_stamp
            passport_stamp = getattr(passport, "semantic_epoch_stamp", None)
            if top_stamp is not None and passport_stamp is not None and top_stamp != passport_stamp:
                raise ValueError("acquisition owner row stamp differs from passport")
            if top_stamp is not None:
                if row.semantic_epoch_ref != top_stamp.epoch_ref:
                    raise ValueError("acquisition owner row epoch ref differs from stamp")
                if row.semantic_epoch_stamp_sha256 != (
                    epoch_contract.semantic_epoch_stamp_content_hash(top_stamp)
                ):
                    raise ValueError("acquisition owner row stamp hash differs from stamp")
    else:
        raise ValueError("owner snapshot kind has no source schema")

    for model, prefix in model_nodes:
        for path, ref in _owner_snapshot_ref_values(model, prefix=prefix):
            expected_kind = roles.get(path)
            if expected_kind is None:
                raise ValueError("owner snapshot contains an unregistered typed reference path")
            _require_owner_reference_role(ref, expected_kind=expected_kind)


def _preflight_acquisition_owner_snapshot(
    *,
    payload: bytes,
    receipt: epoch_contract.AcquisitionNativeMembershipReceipt,
    expected_query: epoch_contract.AcquisitionBoundaryResolutionQuery,
) -> dict[str, object]:
    """Recompute typed source rows and passport hashes before any snapshot CAS write."""
    _validate_owner_receipt_reference_graph(receipt, expected_query=expected_query)
    records = chronology_contract._split_framed_records(payload)
    if len(records) != 1:
        raise ValueError("acquisition owner snapshot frame denominator differs from one")
    value = json.loads(records[0])
    if not isinstance(value, dict):
        raise ValueError("acquisition owner snapshot is not a mapping")
    _validate_owner_snapshot_reference_graph(value, owner_kind="catalog_acquisition")
    if receipt.owner_source_snapshot_content_hash != _model_hash(
        b"polisyos.epoch.acquisition-owner-snapshot.v1\0", value
    ):
        raise ValueError("acquisition owner snapshot semantic hash differs")
    rows = value.get("rows")
    if not isinstance(rows, list) or len(rows) != receipt.declared_native_member_count:
        raise ValueError("acquisition receipt is not complete over its owner snapshot")
    assessments = {str(row.native_member_ref.artifact_id): row for row in receipt.assessments}
    if len(assessments) != len(receipt.assessments):
        raise ValueError("acquisition receipt repeats a native member")
    from polisyos.fabric.data_plane import content_sha256

    for source_row in rows:
        canonical = epoch_contract.canonical_epoch_bytes(source_row)
        framed = chronology_contract._frame_record(canonical)
        ref_id = _raw_cas_hash(framed)
        assessment = assessments.get(ref_id)
        if assessment is None:
            raise ValueError("acquisition owner row has no matching native assessment")
        passport_json = source_row.get("observed_passport_json")
        if passport_json is None:
            if assessment.binding_status == "bound":
                raise ValueError("bound acquisition passport source is absent")
            continue
        try:
            passport_mapping = json.loads(passport_json)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("acquisition owner passport JSON is malformed") from exc
        if not isinstance(passport_mapping, dict):
            raise ValueError("acquisition owner passport is not a mapping")
        recomputed_hash = content_sha256(passport_mapping)
        expected_member_content_hash = _model_hash(
            b"polisyos.epoch.acquisition-native-member.v1\0", source_row
        )
        _validate_bound_v2_catalog_row_passport(
            source_row=source_row,
            passport_mapping=passport_mapping,
            receipt=receipt,
            assessment=assessment,
            expected_query=expected_query,
            expected_member_id=ref_id,
            expected_member_content_hash=expected_member_content_hash,
            passport_content_hash=recomputed_hash,
        )
        owner_hashes = (
            source_row.get("observed_passport_content_hash"),
            source_row.get("passport_content_hash"),
            assessment.passport_content_hash,
        )
        if any(value is not None and value != recomputed_hash for value in owner_hashes):
            raise ValueError("acquisition passport content hash differs from frozen JSON")
        if assessment.binding_status == "bound" and any(
            value != recomputed_hash for value in owner_hashes
        ):
            raise ValueError("bound acquisition passport content hash is incomplete")
    return value


def _load_owner_candidate_statement(
    store: ArtifactStore, ref: ArtifactRef, *, expected_content_hash: Digest
) -> tuple[ArtifactRef, epoch_contract.AcquisitionSemanticBoundaryCandidateStatement]:
    """Resolve a candidate owner ref from its actual selected/default CAS view."""
    _require_owner_reference_role(
        ref, expected_kind="epoch.acquisition_semantic_boundary_candidate"
    )
    selected_ref, mapping = _load_owner_projection_mapping(store, ref)
    statement = epoch_contract.AcquisitionSemanticBoundaryCandidateStatement.model_validate(mapping)
    if (
        epoch_contract.acquisition_semantic_candidate_content_hash(statement)
        != expected_content_hash
    ):
        raise ValueError("owner candidate content hash differs from its verified statement")
    return selected_ref, statement


def _persist_owner_artifact_bytes(
    *, artifacts: ArtifactStore, ref: ArtifactRef, payload: bytes, expected_kind: str
) -> ArtifactRef:
    codec = _require_owner_reference_payload(ref, payload, expected_kind=expected_kind)
    if codec.payload_format in {"identity_token", "unresolved_reference"}:
        raise ValueError("non-content owner role cannot be persisted")
    selected = artifacts.put_bytes(
        payload,
        ArtifactWriteOptions(kind=expected_kind, media_type=codec.media_type, canon=codec.canon),
        return_selected_profile=True,
    )
    _require_owner_reference_role(selected, expected_kind=expected_kind)
    report = artifacts.verify(selected)
    manifest = artifacts.get_manifest(selected)
    readback = artifacts.get_bytes(selected)
    if (
        not _selected_cas_ref_matches_owner_projection(selected, ref)
        or selected.manifest_profile_sha256 is None
        or not bool(getattr(report, "ok", False))
        or readback != payload
        or _raw_cas_hash(readback) != str(selected.artifact_id)
        or getattr(manifest, "artifact_id", None) != selected.artifact_id
        or getattr(manifest, "kind", None) != expected_kind
        or getattr(manifest, "media_type", None) != codec.media_type
        or getattr(manifest, "canon", None) != codec.canon
        or artifact_manifest_profile_sha256(manifest) != selected.manifest_profile_sha256
    ):
        raise ValueError("owner source CAS admission/profile mismatch")
    _load_selected_acquisition_mapping(artifacts, selected, expected_kind=expected_kind)
    return selected


def _admit_owner_snapshot(
    *, artifacts: ArtifactStore, ref: ArtifactRef, payload: bytes, expected_kind: str
) -> ArtifactRef:
    return _persist_owner_artifact_bytes(
        artifacts=artifacts, ref=ref, payload=payload, expected_kind=expected_kind
    )


def _verify_l5_candidate_scope_snapshot(
    *, store: ArtifactStore, snapshot: object, authority_purpose: str
) -> tuple[ArtifactRef, ...]:
    """Reopen every candidate premise and reconcile it to its native source row."""
    parsed = _L5OwnerSnapshot.model_validate(snapshot)
    refs: dict[tuple[str, str, str, str | None], ArtifactRef] = {}
    for relation in parsed.scope_relations:
        ref = relation.relation_provenance_ref
        if ref.kind != epoch_contract.L5_CANDIDATE_SCOPE_ASSUMPTION_KIND:
            continue
        regime = parsed.regimes.get(relation.schema_regime_id)
        if regime is None:
            raise ValueError("candidate L5 scope has no corresponding owner regime row")
        epoch_contract.verify_l5_candidate_scope_assumption(
            store=store,
            relation=relation,
            regime_row=regime,
            authority_purpose=authority_purpose,
        )
        refs[(*_selected_ref_identity(ref), ref.manifest_profile_sha256)] = ref
    return tuple(refs[key] for key in sorted(refs))


def _replay_l5_candidate_receipt(
    *,
    store: ArtifactStore,
    snapshot: object,
    receipt: epoch_contract.L5SchemaRegimeDenominatorReceipt,
) -> epoch_contract.ScopedSchemaRegimeProjection:
    """Use the native L5 owner to replay a candidate receipt from its frozen rows."""
    from polisyos.runtime.quality.substrate_registry import replay_l5_candidate_scope_projection

    parsed = _L5OwnerSnapshot.model_validate(snapshot)
    return replay_l5_candidate_scope_projection(
        regimes=parsed.regimes,
        relations=parsed.scope_relations,
        changepoints=parsed.changepoints,
        receipt=receipt,
        artifacts=store,
    )


def _verify_l5_candidate_scope_evidence(
    *, store: ArtifactStore, mapping: dict[str, object]
) -> None:
    """Bind candidate limitations in the boundary receipt to its whole L5 snapshot."""
    boundary = EpochBoundaryDenominatorReceipt.model_validate(mapping)
    for batch in boundary.batches:
        if batch.owner_kind != "l5_schema_regime":
            continue
        _, snapshot = _load_owner_projection_mapping(store, batch.owner_source_snapshot_ref)
        expected = _verify_l5_candidate_scope_snapshot(
            store=store, snapshot=snapshot, authority_purpose=boundary.query.authority_purpose
        )
        expected_views = {
            (*_selected_ref_identity(ref), ref.manifest_profile_sha256) for ref in expected
        }
        actual_views = {
            (*_selected_ref_identity(row.artifact_ref), row.artifact_ref.manifest_profile_sha256)
            for row in batch.supporting_evidence
            if row.role == "candidate_scope_assumption"
        }
        if actual_views != expected_views:
            raise ValueError("L5 candidate scope evidence differs from the owner snapshot")
        if not expected:
            continue
        registrations = tuple(
            EpochBoundarySourceRegistration(
                registration_id=row.registration_id,
                owner_kind=row.owner_kind,
                owner_source_ref=row.owner_source_ref,
                opaque_scope_binding_ref=row.opaque_scope_binding_ref,
            )
            for row in boundary.batches
        )
        if build_boundary_registry(registrations).registry_content_hash != (
            boundary.boundary_registry_content_hash
        ):
            raise ValueError("L5 boundary source registrations differ from the frozen registry")
        native_query = SemanticEpochService._owner_query_from_evidence(
            artifact_store=store, kind="l5_schema_regime", query=boundary.query
        )
        if not isinstance(native_query, epoch_contract.L5SchemaRegimeResolutionQuery):
            raise TypeError("L5 owner query has a different native type")
        receipt = epoch_contract.L5SchemaRegimeDenominatorReceipt.model_validate(
            _load_selected_acquisition_mapping(
                store,
                batch.denominator_receipt_ref,
                expected_kind="l5.schema_regime_denominator_receipt",
            )
        )
        snapshot_payload = store.get_bytes(batch.owner_source_snapshot_ref)
        _verify_l5_snapshot(payload=snapshot_payload, receipt=receipt, expected_query=native_query)
        if (
            not _selected_cas_ref_matches_owner_projection(
                batch.owner_source_snapshot_ref, receipt.owner_source_snapshot_ref
            )
            or batch.owner_source_snapshot_content_hash != _raw_cas_hash(snapshot_payload)
            or batch.denominator_receipt_content_hash
            != _model_hash(b"l5.schema_regime_denominator_receipt\0", receipt)
        ):
            raise ValueError("L5 boundary source or denominator binding differs")
        expected_projection = _replay_l5_candidate_receipt(
            store=store, snapshot=snapshot, receipt=receipt
        )
        projection_binding = batch.supporting_evidence[0]
        projection = epoch_contract.ScopedSchemaRegimeProjection.model_validate(
            _load_selected_acquisition_mapping(
                store,
                projection_binding.artifact_ref,
                expected_kind="epoch.l5_scoped_schema_regime_projection",
            )
        )
        if (
            projection != expected_projection
            or not _selected_cas_ref_matches_owner_projection(
                batch.denominator_receipt_ref, projection.denominator_receipt_ref
            )
            or projection_binding.content_hash
            != _model_hash(b"epoch.l5_scoped_schema_regime_projection\0", projection)
            or batch.assessments != _l5_boundary_assessments(receipt, projection)
        ):
            raise ValueError("L5 boundary projection differs from its recomputed native owner")


def _l5_boundary_assessments(
    receipt: epoch_contract.L5SchemaRegimeDenominatorReceipt,
    projection: epoch_contract.ScopedSchemaRegimeProjection,
) -> tuple[EpochBoundaryAssessment, ...]:
    """Project the real L5 denominator using the owner's selected projection."""
    return tuple(
        EpochBoundaryAssessment(
            native_member_ref=row.regime_source_ref,
            native_member_content_hash=row.regime_content_hash,
            semantic_value_hash=(
                _sha256(
                    b"polisyos.epoch.l5-scoped-regime.v1\0",
                    row.regime_content_hash.encode(),
                    projection.projection_content_hash.encode(),
                )
                if row.disposition == "applicable"
                else None
            ),
            disposition=row.disposition,
            failure_code=row.failure_code,
        )
        for row in receipt.assessments
    )


def _verify_l5_snapshot(
    *,
    payload: bytes,
    receipt: epoch_contract.L5SchemaRegimeDenominatorReceipt,
    expected_query: epoch_contract.L5SchemaRegimeResolutionQuery,
) -> None:
    _validate_owner_receipt_reference_graph(receipt, expected_query=expected_query)
    _require_owner_reference_payload(
        receipt.owner_source_snapshot_ref,
        payload,
        expected_kind="l5.schema_regime_owner_snapshot",
    )
    value = json.loads(payload)
    if not isinstance(value, dict) or set(value) != {"regimes", "scope_relations", "changepoints"}:
        raise ValueError("L5 owner snapshot has an unexpected shape")
    _validate_owner_snapshot_reference_graph(value, owner_kind="l5_schema_regime")
    regimes = value["regimes"]
    relations = value["scope_relations"]
    if not isinstance(regimes, dict) or not isinstance(relations, list):
        raise ValueError("L5 owner snapshot rows are not typed mappings")
    relation_models: dict[bytes, epoch_contract.L5SchemaRegimeScopeRelation] = {}
    for relation in relations:
        if not isinstance(relation, dict):
            raise ValueError("L5 owner scope relation is malformed")
        model = epoch_contract.L5SchemaRegimeScopeRelation.model_validate(relation)
        relation_models[epoch_contract.canonical_epoch_bytes(model)] = model
    if tuple(sorted(regimes)) != tuple(row.schema_regime_id for row in receipt.assessments):
        raise ValueError("L5 owner receipt is not complete over its snapshot")
    for row in receipt.assessments:
        native = epoch_contract.canonical_epoch_bytes(regimes[row.schema_regime_id])
        _require_owner_reference_payload(
            row.regime_source_ref, native, expected_kind="l5.schema_regime"
        )
        if row.regime_content_hash != _raw_cas_hash(native):
            raise ValueError("L5 assessment differs from frozen owner bytes")
        if row.scope_relation is not None:
            relation_bytes = epoch_contract.canonical_epoch_bytes(row.scope_relation)
            if relation_bytes not in relation_models:
                raise ValueError("L5 assessment relation is absent from the owner snapshot")
    denominator = epoch_contract.canonical_epoch_bytes(
        {
            "query": receipt.query.model_dump(mode="json"),
            "owner_source_snapshot_content_hash": receipt.owner_source_snapshot_content_hash,
            "assessments": [row.model_dump(mode="json") for row in receipt.assessments],
        }
    )
    if receipt.denominator_hash != _raw_cas_hash(denominator):
        raise ValueError("L5 denominator hash is not recomputed")


def _verify_lex_applicability_from_snapshot(
    *,
    snapshot_rows: list[dict[str, object]],
    owner_failure_code: str | None,
    receipt: epoch_contract.LegalAmendmentWindowDenominatorReceipt,
) -> None:
    """Replay the versioned Lex rule over frozen rows before semantic admission."""
    if receipt.predicate_class != "recomputed":
        raise ValueError("Lex owner receipt overstates its predicate classification")
    expected = epoch_contract.recompute_legal_amendment_window_assessments(
        source_rows=snapshot_rows,
        query=receipt.query,
        applicability_rule_version=receipt.applicability_rule_version,
    )
    if receipt.assessments != expected:
        raise ValueError("Lex disposition differs from recomputed source decision")
    failures = tuple(
        sorted(
            {
                *(row.failure_code for row in expected if row.failure_code),
                *((owner_failure_code,) if owner_failure_code else ()),
            }
        )
    )
    if receipt.failure_codes != failures or receipt.status != (
        "unresolved" if failures else "resolved"
    ):
        raise ValueError("Lex receipt status differs from recomputed source decisions")


def _verify_lex_snapshot(
    *,
    payload: bytes,
    receipt: epoch_contract.LegalAmendmentWindowDenominatorReceipt,
    expected_query: epoch_contract.LegalAmendmentWindowResolutionQuery | None = None,
    owner: LegalAmendmentWindowOwner | None = None,
) -> _LexOwnerSnapshot:
    """Recompute the recorded rule over the exact ordered snapshot."""
    _validate_owner_receipt_reference_graph(receipt, expected_query=expected_query)
    _require_owner_reference_payload(
        receipt.owner_source_snapshot_ref,
        payload,
        expected_kind="lex.amendment_owner_snapshot",
    )
    value = json.loads(payload)
    _validate_owner_snapshot_reference_graph(value, owner_kind="lex_amendment_window")
    snapshot = _LexOwnerSnapshot.model_validate(value)
    rows = value.get("rows") if isinstance(value, dict) else None
    owner_failure_code = value.get("owner_failure_code") if isinstance(value, dict) else None
    snapshot_hash = _raw_cas_hash(payload)
    if (
        not isinstance(rows, list)
        or any(not isinstance(row, dict) for row in rows)
        or len(rows) != receipt.declared_amendment_count
        or owner_failure_code != receipt.owner_failure_code
        or receipt.owner_source_snapshot_content_hash != snapshot_hash
        or str(receipt.owner_source_snapshot_ref.artifact_id) != snapshot_hash
    ):
        raise ValueError("Lex owner receipt is not complete over its snapshot")
    source_refs = [_raw_cas_hash(epoch_contract.canonical_epoch_bytes(row)) for row in rows]
    if len(set(source_refs)) != len(source_refs) or source_refs != [
        str(assessment.amendment_ref.artifact_id) for assessment in receipt.assessments
    ]:
        raise ValueError("Lex assessment order or membership differs from frozen owner bytes")
    for row, assessment in zip(rows, receipt.assessments, strict=True):
        if assessment.amendment_content_hash != str(assessment.amendment_ref.artifact_id):
            raise ValueError("Lex assessment content hash differs from its native ref")
        row_payload = epoch_contract.canonical_epoch_bytes(row)
        _require_owner_reference_payload(
            assessment.amendment_ref, row_payload, expected_kind="lex.amendment"
        )
        document_id = row.get("amended_doc_id")
        if not isinstance(document_id, str):
            raise ValueError("Lex owner document identity is not a string")
        _require_owner_identity_reference(
            assessment.amended_doc_ref, document_id, expected_kind="lex.document"
        )
    _verify_lex_applicability_from_snapshot(
        snapshot_rows=rows,
        owner_failure_code=snapshot.owner_failure_code,
        receipt=receipt,
    )
    if owner is not None:
        owner.verify_amendment_window_snapshot(source_rows=rows, receipt=receipt)
    expected_denominator = epoch_contract.epoch_semantic_content_hash(
        domain=epoch_contract.LEX_AMENDMENT_WINDOW_DENOMINATOR_DOMAIN,
        value={
            "query": receipt.query.model_dump(mode="json"),
            "snapshot_hash": snapshot_hash,
            "applicability_rule_version": receipt.applicability_rule_version,
            "assessments": [row.model_dump(mode="json") for row in receipt.assessments],
        },
    )
    if receipt.denominator_hash != expected_denominator:
        raise ValueError("Lex denominator hash is not recomputed under its rule version")
    return snapshot


def _lex_boundary_assessments(
    receipt: epoch_contract.LegalAmendmentWindowDenominatorReceipt,
    source_rows: tuple[_LexOwnerSnapshotRow, ...],
) -> tuple[EpochBoundaryAssessment, ...]:
    """Project applicable windows using the same value shape as an issued v1 row."""
    assessments = []
    for row, source in zip(receipt.assessments, source_rows, strict=True):
        semantic_value_hash = None
        if row.disposition == "applicable":
            semantic_value_hash = row.amendment_content_hash
            if source.effective_to is None and row.effective_to is not None:
                value = source.model_dump(mode="json") | {
                    "effective_to": row.effective_to.isoformat()
                }
                semantic_value_hash = _raw_cas_hash(epoch_contract.canonical_epoch_bytes(value))
        assessments.append(
            EpochBoundaryAssessment(
                native_member_ref=row.amendment_ref,
                native_member_content_hash=row.amendment_content_hash,
                semantic_value_hash=semantic_value_hash,
                disposition=row.disposition,
                failure_code=row.failure_code,
            )
        )
    return tuple(assessments)


def _verify_acquisition_snapshot(
    *,
    store: ArtifactStore,
    payload: bytes,
    receipt: epoch_contract.AcquisitionNativeMembershipReceipt,
    expected_query: epoch_contract.AcquisitionBoundaryResolutionQuery,
) -> None:
    _preflight_acquisition_owner_snapshot(
        payload=payload, receipt=receipt, expected_query=expected_query
    )
    _validate_owner_receipt_reference_graph(receipt, expected_query=expected_query)
    _require_owner_reference_payload(
        receipt.owner_source_snapshot_ref,
        payload,
        expected_kind="epoch.acquisition_owner_snapshot",
    )
    records = chronology_contract._split_framed_records(payload)
    if len(records) != 1:
        raise ValueError("acquisition owner snapshot frame denominator differs from one")
    value = json.loads(records[0])
    _validate_owner_snapshot_reference_graph(value, owner_kind="catalog_acquisition")
    rows = value.get("rows") if isinstance(value, dict) else None
    if not isinstance(rows, list) or len(rows) != receipt.declared_native_member_count:
        raise ValueError("acquisition receipt is not complete over its owner snapshot")
    expected: dict[str, Digest] = {}
    expected_payloads: dict[str, bytes] = {}
    source_rows: dict[str, dict[str, object]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("acquisition owner source row is malformed")
        framed = chronology_contract._frame_record(epoch_contract.canonical_epoch_bytes(row))
        native_ref = _artifact_ref_for_bytes(
            payload=framed,
            kind="epoch.acquisition_native_member",
            media_type="application/vnd.polisyos.epoch+json",
        )
        ref_id = str(native_ref.artifact_id)
        if ref_id in expected:
            raise ValueError("acquisition owner snapshot repeats a native member")
        expected[ref_id] = _model_hash(b"polisyos.epoch.acquisition-native-member.v1\0", row)
        expected_payloads[ref_id] = framed
        source_rows[ref_id] = row
    observed = {
        str(row.native_member_ref.artifact_id): row.native_member_content_hash
        for row in receipt.assessments
    }
    if expected != observed:
        raise ValueError("acquisition native assessments differ from frozen owner bytes")
    assessment_by_member = {
        str(row.native_member_ref.artifact_id): row for row in receipt.assessments
    }
    for ref_id, source_row in source_rows.items():
        assessment = assessment_by_member[ref_id]
        _require_owner_reference_payload(
            assessment.native_member_ref,
            expected_payloads[ref_id],
            expected_kind="epoch.acquisition_native_member",
        )
        raw_passport = source_row.get("passport_ref")
        if raw_passport is None:
            if assessment.passport_ref is not None or assessment.semantic_candidate_ref is not None:
                raise ValueError("acquisition receipt refs are absent from its owner row")
            continue
        try:
            passport_ref = ArtifactRef.model_validate(raw_passport)
        except (TypeError, ValueError) as exc:
            raise ValueError("acquisition owner passport ref is malformed") from exc
        _require_owner_reference_role(
            passport_ref, expected_kind="epoch.acquisition_passport_snapshot"
        )
        if assessment.passport_ref != passport_ref:
            raise ValueError("acquisition passport ref differs from its frozen owner row")
        passport_json = source_row.get("observed_passport_json")
        passport_hash = source_row.get("observed_passport_content_hash")
        if not isinstance(passport_json, str):
            if assessment.binding_status == "bound":
                raise ValueError("bound acquisition passport source is absent")
            if assessment.semantic_candidate_ref is not None:
                raise ValueError("unresolved passport cannot carry a candidate ref")
            continue
        try:
            passport_mapping = json.loads(passport_json)
        except json.JSONDecodeError as exc:
            if (
                assessment.binding_status == "bound"
                or assessment.semantic_candidate_ref is not None
            ):
                raise ValueError("malformed acquisition passport cannot carry a binding") from exc
            continue
        if not isinstance(passport_mapping, dict):
            if (
                assessment.binding_status == "bound"
                or assessment.semantic_candidate_ref is not None
            ):
                raise ValueError("non-mapping acquisition passport cannot carry a binding")
            continue
        external_bytes = epoch_contract.canonical_external_epoch_statement_bytes(passport_mapping)
        passport_payload = chronology_contract._frame_record(external_bytes)
        expected_passport_ref = _artifact_ref_for_bytes(
            payload=passport_payload,
            kind="epoch.acquisition_passport_snapshot",
            media_type="application/vnd.polisyos.epoch+json",
        )
        if passport_ref != expected_passport_ref:
            raise ValueError("acquisition passport ref differs from its frozen JSON")
        if assessment.passport_content_hash != passport_hash:
            raise ValueError("acquisition passport hash differs from its frozen owner row")
        raw_candidate = passport_mapping.get("semantic_boundary_candidate_ref")
        raw_candidate_hash = passport_mapping.get("semantic_boundary_candidate_content_hash")
        if raw_candidate is None:
            if (
                assessment.semantic_candidate_ref is not None
                or assessment.semantic_candidate_content_hash is not None
            ):
                raise ValueError("owner receipt candidate is absent from its passport")
            continue
        try:
            candidate_ref = ArtifactRef.model_validate(raw_candidate)
        except (TypeError, ValueError) as exc:
            raise ValueError("acquisition passport candidate ref is malformed") from exc
        _require_owner_reference_role(
            candidate_ref,
            expected_kind="epoch.acquisition_semantic_boundary_candidate",
        )
        if (
            assessment.semantic_candidate_ref != candidate_ref
            or assessment.semantic_candidate_content_hash != raw_candidate_hash
            or not isinstance(raw_candidate_hash, str)
        ):
            raise ValueError("acquisition candidate ref/hash differs from its passport")
        _load_owner_candidate_statement(
            store, candidate_ref, expected_content_hash=raw_candidate_hash
        )
        if assessment.binding_status == "bound":
            stamp = epoch_contract.SemanticEpochStamp.model_validate(
                passport_mapping.get("semantic_epoch_stamp")
            )
            prepared_ref = ArtifactRef.model_validate(
                passport_mapping.get("prepared_semantic_epoch_ref")
            )
            for ref, expected_kind in (
                (prepared_ref, "epoch.prepared"),
                (stamp.semantic_manifest_ref, "epoch.semantic_manifest"),
                (stamp.boundary_denominator_receipt_ref, "epoch.boundary_denominator_receipt"),
                (stamp.facet_denominator_receipt_ref, "epoch.facet_denominator_receipt"),
            ):
                _require_owner_reference_role(ref, expected_kind=expected_kind)
                _load_owner_projection_mapping(store, ref)
    membership_hash = _model_hash(
        b"polisyos.epoch.acquisition-native-membership.v1\0",
        {
            "query": receipt.query.model_dump(mode="json"),
            "owner_source_snapshot_content_hash": receipt.owner_source_snapshot_content_hash,
            "assessments": [row.model_dump(mode="json") for row in receipt.assessments],
        },
    )
    if receipt.native_membership_hash != membership_hash:
        raise ValueError("native acquisition membership hash is not recomputed")


class L5EpochBoundaryOwnerAdapter:
    """Convert one complete L5 owner receipt without re-deciding scope."""

    owner_kind: BoundaryOwnerKind = "l5_schema_regime"

    def __init__(self, *, owner: L5SchemaRegimeOwner, artifacts: ArtifactStore) -> None:
        self._owner = owner
        self._artifacts = artifacts

    def resolve_complete_batch(
        self,
        *,
        registration: EpochBoundarySourceRegistration,
        owner_query: EpochOwnerQuery,
        candidate_refs: tuple[ArtifactRef, ...] = (),
    ) -> EpochBoundaryOwnerBatch:
        if not isinstance(owner_query, epoch_contract.L5SchemaRegimeResolutionQuery):
            raise TypeError("L5 adapter received a different owner query")
        if candidate_refs:
            raise ValueError("L5 boundary does not accept acquisition candidates")
        receipt = self._owner.resolve_schema_regime_denominator(query=owner_query)
        snapshot = self._owner.load_schema_regime_owner_snapshot(
            ref=receipt.owner_source_snapshot_ref
        )
        if receipt.owner_source_snapshot_content_hash != _raw_cas_hash(snapshot):
            raise ValueError("L5 owner snapshot semantic hash differs from its bytes")
        _verify_l5_snapshot(payload=snapshot, receipt=receipt, expected_query=owner_query)
        snapshot_mapping = json.loads(snapshot)
        scope_assumption_refs = _verify_l5_candidate_scope_snapshot(
            store=self._artifacts,
            snapshot=snapshot_mapping,
            authority_purpose=owner_query.authority_purpose,
        )
        source_loader = self._owner.load_schema_regime_source_artifact_bytes
        registry_inputs = []
        for source_ref, source_hash, expected_kind in (
            (
                receipt.regime_registry_ref,
                receipt.regime_registry_content_hash,
                "l5.schema_regime_registry",
            ),
            (
                receipt.scope_registry_ref,
                receipt.scope_registry_content_hash,
                "l5.schema_regime_scope_registry",
            ),
        ):
            if source_hash != str(source_ref.artifact_id):
                raise ValueError("L5 registry source hash differs from its owner ref")
            source_payload = source_loader(ref=source_ref)
            _require_owner_reference_payload(
                source_ref, source_payload, expected_kind=expected_kind
            )
            registry_inputs.append((source_ref, source_payload, expected_kind))
        regimes = snapshot_mapping.get("regimes")
        if not isinstance(regimes, dict):
            raise ValueError("L5 owner regime source rows are not a mapping")
        regime_inputs = []
        for assessment in receipt.assessments:
            source_row = regimes.get(assessment.schema_regime_id)
            if not isinstance(source_row, dict):
                raise ValueError("L5 assessed source row is absent from its snapshot")
            source_payload = epoch_contract.canonical_epoch_bytes(source_row)
            _require_owner_reference_payload(
                assessment.regime_source_ref,
                source_payload,
                expected_kind="l5.schema_regime",
            )
            regime_inputs.append((assessment.regime_source_ref, source_payload))
        selected_owner_snapshot_ref = _admit_owner_snapshot(
            artifacts=self._artifacts,
            ref=receipt.owner_source_snapshot_ref,
            payload=snapshot,
            expected_kind="l5.schema_regime_owner_snapshot",
        )
        for source_ref, source_payload, expected_kind in registry_inputs:
            _persist_owner_artifact_bytes(
                artifacts=self._artifacts,
                ref=source_ref,
                payload=source_payload,
                expected_kind=expected_kind,
            )
        for source_ref, source_payload in regime_inputs:
            _persist_owner_artifact_bytes(
                artifacts=self._artifacts,
                ref=source_ref,
                payload=source_payload,
                expected_kind="l5.schema_regime",
            )
        receipt_ref, receipt_hash = _persist_model(
            store=self._artifacts,
            value=receipt,
            kind="l5.schema_regime_denominator_receipt",
            return_selected_profile=True,
        )
        projection = self._owner.project_scoped_schema_regimes(receipt=receipt)
        _validate_owner_receipt_reference_graph(projection)
        if (
            not _selected_cas_ref_matches_owner_projection(
                receipt_ref, projection.denominator_receipt_ref
            )
            or not _selected_cas_ref_matches_owner_projection(
                selected_owner_snapshot_ref, projection.owner_source_snapshot_ref
            )
            or projection.denominator_receipt_ref.kind != "l5.schema_regime_denominator_receipt"
            or projection.owner_source_snapshot_ref != receipt.owner_source_snapshot_ref
            or projection.scope_identity_ref != owner_query.scope_identity_ref
            or projection.valid_effect_coordinate_ref != owner_query.valid_effect_coordinate_ref
            or projection.requested_query_context_ref != owner_query.requested_query_context_ref
        ):
            raise ValueError("L5 scoped projection differs from its owner receipt")
        projection_ref, projection_hash = _persist_model(
            store=self._artifacts,
            value=projection,
            kind="epoch.l5_scoped_schema_regime_projection",
        )
        projection_failures = set(receipt.failure_codes)
        if projection.status != "resolved":
            projection_failures.add(f"{self.owner_kind}_projection_{projection.status}")
        assessments = _l5_boundary_assessments(receipt, projection)
        return EpochBoundaryOwnerBatch(
            registration_id=registration.registration_id,
            owner_kind=self.owner_kind,
            owner_source_ref=registration.owner_source_ref,
            opaque_scope_binding_ref=registration.opaque_scope_binding_ref,
            requested_query_context_ref=owner_query.requested_query_context_ref,
            owner_source_snapshot_ref=selected_owner_snapshot_ref,
            owner_source_snapshot_content_hash=receipt.owner_source_snapshot_content_hash,
            denominator_receipt_ref=receipt_ref,
            denominator_receipt_content_hash=receipt_hash,
            supporting_evidence=(
                EpochOwnerEvidenceBinding(
                    role="scoped_projection",
                    artifact_ref=projection_ref,
                    content_hash=projection_hash,
                ),
                *(
                    EpochOwnerEvidenceBinding(
                        role="candidate_scope_assumption",
                        artifact_ref=ref,
                        content_hash=str(ref.artifact_id),
                    )
                    for ref in scope_assumption_refs
                ),
            ),
            projection_status=projection.status,
            declared_member_count=len(assessments),
            assessments=assessments,
            denominator_hash=_owner_batch_hash(
                registration_id=registration.registration_id,
                owner_kind=self.owner_kind,
                owner_source_ref=registration.owner_source_ref,
                opaque_scope_binding_ref=registration.opaque_scope_binding_ref,
                requested_query_context_ref=owner_query.requested_query_context_ref,
                assessments=assessments,
            ),
            status="unresolved" if projection_failures else "resolved",
            failure_codes=tuple(sorted(projection_failures)),
            predicate_class="independently_reconciled",
        )


class LexEpochBoundaryOwnerAdapter:
    """Convert one complete legal amendment-window owner receipt."""

    owner_kind: BoundaryOwnerKind = "lex_amendment_window"

    def __init__(self, *, owner: LegalAmendmentWindowOwner, artifacts: ArtifactStore) -> None:
        self._owner = owner
        self._artifacts = artifacts

    def resolve_complete_batch(
        self,
        *,
        registration: EpochBoundarySourceRegistration,
        owner_query: EpochOwnerQuery,
        candidate_refs: tuple[ArtifactRef, ...] = (),
    ) -> EpochBoundaryOwnerBatch:
        if not isinstance(owner_query, epoch_contract.LegalAmendmentWindowResolutionQuery):
            raise TypeError("Lex adapter received a different owner query")
        if candidate_refs:
            raise ValueError("Lex boundary does not accept acquisition candidates")
        receipt = self._owner.resolve_amendment_window_denominator(query=owner_query)
        if receipt.applicability_rule_version != epoch_contract.LEX_AMENDMENT_WINDOW_RULE_VERSION:
            raise ValueError("Lex current admission requires the current applicability rule")
        snapshot = self._owner.load_amendment_owner_snapshot(ref=receipt.owner_source_snapshot_ref)
        if receipt.owner_source_snapshot_content_hash != _raw_cas_hash(snapshot):
            raise ValueError("Lex owner snapshot semantic hash differs from its bytes")
        owner_snapshot = _verify_lex_snapshot(
            owner=self._owner, payload=snapshot, receipt=receipt, expected_query=owner_query
        )
        _admit_owner_snapshot(
            artifacts=self._artifacts,
            ref=receipt.owner_source_snapshot_ref,
            payload=snapshot,
            expected_kind="lex.amendment_owner_snapshot",
        )
        for source_row, assessment in zip(owner_snapshot.rows, receipt.assessments, strict=True):
            _persist_owner_artifact_bytes(
                artifacts=self._artifacts,
                ref=assessment.amendment_ref,
                payload=epoch_contract.canonical_epoch_bytes(source_row),
                expected_kind="lex.amendment",
            )
        receipt_ref, receipt_hash = _persist_model(
            store=self._artifacts,
            value=receipt,
            kind="epoch.lex_amendment_window_denominator",
        )
        assessments = _lex_boundary_assessments(receipt, owner_snapshot.rows)
        return EpochBoundaryOwnerBatch(
            registration_id=registration.registration_id,
            owner_kind=self.owner_kind,
            owner_source_ref=registration.owner_source_ref,
            opaque_scope_binding_ref=registration.opaque_scope_binding_ref,
            requested_query_context_ref=owner_query.requested_query_context_ref,
            owner_source_snapshot_ref=receipt.owner_source_snapshot_ref,
            owner_source_snapshot_content_hash=receipt.owner_source_snapshot_content_hash,
            denominator_receipt_ref=receipt_ref,
            denominator_receipt_content_hash=receipt_hash,
            aggregate_failure_codes=tuple(
                sorted(
                    set(receipt.failure_codes)
                    - {row.failure_code for row in receipt.assessments if row.failure_code}
                )
            ),
            declared_member_count=len(assessments),
            assessments=assessments,
            denominator_hash=_owner_batch_hash(
                registration_id=registration.registration_id,
                owner_kind=self.owner_kind,
                owner_source_ref=registration.owner_source_ref,
                opaque_scope_binding_ref=registration.opaque_scope_binding_ref,
                requested_query_context_ref=owner_query.requested_query_context_ref,
                assessments=assessments,
            ),
            status=receipt.status,
            failure_codes=receipt.failure_codes,
            predicate_class="independently_reconciled",
        )


class CatalogAcquisitionEpochBoundaryOwnerAdapter:
    """Convert complete N13b native membership into the semantic boundary."""

    owner_kind: BoundaryOwnerKind = "catalog_acquisition"

    def __init__(self, *, owner: CatalogAcquisitionBoundaryOwner, artifacts: ArtifactStore) -> None:
        self._owner = owner
        self._artifacts = artifacts

    def resolve_complete_batch(
        self,
        *,
        registration: EpochBoundarySourceRegistration,
        owner_query: EpochOwnerQuery,
        candidate_refs: tuple[ArtifactRef, ...] = (),
    ) -> EpochBoundaryOwnerBatch:
        if not isinstance(owner_query, epoch_contract.AcquisitionBoundaryResolutionQuery):
            raise TypeError("N13b adapter received a different owner query")
        if len(candidate_refs) > 1:
            raise ValueError("one N13b preparation cannot introduce two candidates")
        candidate = None
        if candidate_refs:
            candidate_mapping = epoch_contract.load_verified_epoch_statement(
                store=self._artifacts,
                ref=candidate_refs[0],
                expected_kind="epoch.acquisition_semantic_boundary_candidate",
            )
            statement = epoch_contract.AcquisitionSemanticBoundaryCandidateStatement.model_validate(
                candidate_mapping
            )
            candidate = epoch_contract.AcquisitionSemanticBoundaryCandidate(
                candidate_ref=candidate_refs[0],
                candidate_content_hash=(
                    epoch_contract.acquisition_semantic_candidate_content_hash(statement)
                ),
                statement=statement,
            )
        receipt = self._owner.resolve_native_membership(
            query=owner_query,
            candidate=candidate,
        )
        snapshot = self._owner.load_acquisition_owner_snapshot(
            ref=receipt.owner_source_snapshot_ref
        )
        snapshot_mapping = json.loads(chronology_contract._split_framed_records(snapshot)[0])
        if receipt.owner_source_snapshot_content_hash != _model_hash(
            b"polisyos.epoch.acquisition-owner-snapshot.v1\0", snapshot_mapping
        ):
            raise ValueError("acquisition owner snapshot semantic hash differs")
        _verify_acquisition_snapshot(
            store=self._artifacts, payload=snapshot, receipt=receipt, expected_query=owner_query
        )
        source_rows = snapshot_mapping.get("rows") if isinstance(snapshot_mapping, dict) else None
        if not isinstance(source_rows, list):
            raise ValueError("acquisition owner source rows are not a list")
        assessments_by_ref = {
            str(row.native_member_ref.artifact_id): row for row in receipt.assessments
        }
        source_inputs = []
        for source_row in source_rows:
            if not isinstance(source_row, dict):
                raise ValueError("acquisition owner source row is malformed")
            source_payload = chronology_contract._frame_record(
                epoch_contract.canonical_epoch_bytes(source_row)
            )
            source_ref = _artifact_ref_for_bytes(
                payload=source_payload,
                kind="epoch.acquisition_native_member",
                media_type="application/vnd.polisyos.epoch+json",
            )
            assessment = assessments_by_ref.get(str(source_ref.artifact_id))
            if assessment is None:
                raise ValueError("acquisition owner source row has no matching assessment")
            _require_owner_reference_payload(
                assessment.native_member_ref,
                source_payload,
                expected_kind="epoch.acquisition_native_member",
            )
            source_inputs.append((assessment.native_member_ref, source_payload))
        _admit_owner_snapshot(
            artifacts=self._artifacts,
            ref=receipt.owner_source_snapshot_ref,
            payload=snapshot,
            expected_kind="epoch.acquisition_owner_snapshot",
        )
        for source_ref, source_payload in source_inputs:
            _persist_owner_artifact_bytes(
                artifacts=self._artifacts,
                ref=source_ref,
                payload=source_payload,
                expected_kind="epoch.acquisition_native_member",
            )
        native_ref, native_hash = _persist_model(
            store=self._artifacts,
            value=receipt,
            kind="epoch.acquisition_native_membership",
            return_selected_profile=True,
        )
        semantic = self._owner.resolve_semantic_candidate_denominator(
            query=owner_query,
            native_membership=receipt,
            candidate=candidate,
        )
        _validate_owner_receipt_reference_graph(semantic, expected_query=owner_query)
        expected_candidate_refs: dict[tuple[str, str, str], tuple[ArtifactRef, str]] = {}
        for native_assessment in receipt.assessments:
            if native_assessment.semantic_candidate_ref is None:
                continue
            if native_assessment.semantic_candidate_content_hash is None:
                raise ValueError("native candidate ref lacks its content hash")
            ref, _ = _load_owner_candidate_statement(
                self._artifacts,
                native_assessment.semantic_candidate_ref,
                expected_content_hash=native_assessment.semantic_candidate_content_hash,
            )
            key = (str(ref.artifact_id), ref.kind, ref.media_type)
            prior = expected_candidate_refs.get(key)
            if prior is not None and prior != (
                ref,
                native_assessment.semantic_candidate_content_hash,
            ):
                raise ValueError("native candidate refs disagree on selected profile or content")
            expected_candidate_refs[key] = (ref, native_assessment.semantic_candidate_content_hash)
        if candidate is not None:
            selected_candidate, _ = _load_owner_candidate_statement(
                self._artifacts,
                candidate.candidate_ref,
                expected_content_hash=candidate.candidate_content_hash,
            )
            key = (
                str(selected_candidate.artifact_id),
                selected_candidate.kind,
                selected_candidate.media_type,
            )
            prior = expected_candidate_refs.get(key)
            if prior is not None and prior != (
                selected_candidate,
                candidate.candidate_content_hash,
            ):
                raise ValueError("prospective candidate differs from native owner profile")
            expected_candidate_refs[key] = (selected_candidate, candidate.candidate_content_hash)
        observed_candidate_refs: dict[tuple[str, str, str], tuple[ArtifactRef, str]] = {}
        for semantic_assessment in semantic.assessments:
            selected_candidate, _ = _load_owner_candidate_statement(
                self._artifacts,
                semantic_assessment.semantic_candidate_ref,
                expected_content_hash=semantic_assessment.semantic_candidate_content_hash,
            )
            key = (
                str(selected_candidate.artifact_id),
                selected_candidate.kind,
                selected_candidate.media_type,
            )
            if key in observed_candidate_refs:
                raise ValueError("semantic owner denominator duplicates a selected candidate")
            observed_candidate_refs[key] = (
                selected_candidate,
                semantic_assessment.semantic_candidate_content_hash,
            )
        if observed_candidate_refs != expected_candidate_refs:
            raise ValueError(
                "semantic candidate set differs from the complete native owner projection"
            )
        semantic_ref, semantic_hash = _persist_model(
            store=self._artifacts,
            value=semantic,
            kind="epoch.acquisition_semantic_denominator_receipt",
            return_selected_profile=True,
        )
        projection = self._owner.verify_semantic_projection(
            native_membership_ref=native_ref,
            semantic_denominator_ref=semantic_ref,
            prospective_candidate=candidate,
        )
        _validate_owner_receipt_reference_graph(projection)
        if not _selected_cas_ref_matches_owner_projection(
            native_ref, projection.native_membership_receipt_ref
        ) or not _selected_cas_ref_matches_owner_projection(
            semantic_ref, projection.semantic_denominator_receipt_ref
        ):
            raise ValueError("semantic projection refs differ from selected owner receipts")
        if candidate is None:
            if projection.prospective_candidate_ref is not None:
                raise ValueError("semantic projection introduced an unrequested candidate")
        elif not _selected_cas_ref_matches_owner_projection(
            candidate.candidate_ref, projection.prospective_candidate_ref
        ):
            raise ValueError("semantic projection candidate differs from the request")
        projection_ref, projection_hash = _persist_model(
            store=self._artifacts,
            value=projection,
            kind="epoch.acquisition_semantic_projection_verification_receipt",
            return_selected_profile=True,
        )
        if projection.status != "verified":
            raise ValueError("acquisition semantic projection is not verified")
        assessments = tuple(
            EpochBoundaryAssessment(
                native_member_ref=row.semantic_candidate_ref,
                native_member_content_hash=row.semantic_candidate_content_hash,
                semantic_value_hash=(
                    row.semantic_candidate_content_hash if row.disposition == "applicable" else None
                ),
                disposition=row.disposition,
                failure_code=row.failure_code,
            )
            for row in semantic.assessments
        )
        return EpochBoundaryOwnerBatch(
            registration_id=registration.registration_id,
            owner_kind=self.owner_kind,
            owner_source_ref=registration.owner_source_ref,
            opaque_scope_binding_ref=registration.opaque_scope_binding_ref,
            requested_query_context_ref=owner_query.requested_query_context_ref,
            owner_source_snapshot_ref=receipt.owner_source_snapshot_ref,
            owner_source_snapshot_content_hash=receipt.owner_source_snapshot_content_hash,
            denominator_receipt_ref=semantic_ref,
            denominator_receipt_content_hash=semantic_hash,
            supporting_evidence=(
                EpochOwnerEvidenceBinding(
                    role="native_membership",
                    artifact_ref=native_ref,
                    content_hash=native_hash,
                ),
                EpochOwnerEvidenceBinding(
                    role="semantic_projection_verification",
                    artifact_ref=projection_ref,
                    content_hash=projection_hash,
                ),
            ),
            aggregate_failure_codes=tuple(
                sorted(
                    set(semantic.failure_codes)
                    - {row.failure_code for row in semantic.assessments if row.failure_code}
                )
            ),
            declared_member_count=len(assessments),
            assessments=assessments,
            denominator_hash=_owner_batch_hash(
                registration_id=registration.registration_id,
                owner_kind=self.owner_kind,
                owner_source_ref=registration.owner_source_ref,
                opaque_scope_binding_ref=registration.opaque_scope_binding_ref,
                requested_query_context_ref=owner_query.requested_query_context_ref,
                assessments=assessments,
            ),
            status=semantic.status,
            failure_codes=semantic.failure_codes,
            predicate_class="independently_reconciled",
        )


class ArtifactSemanticFacetProvider:
    """One generic provider over the complete data-owned facet registry."""

    def __init__(
        self, *, artifacts: ArtifactStore, source_refs: Mapping[Digest, ArtifactRef]
    ) -> None:
        self._artifacts = artifacts
        self._source_refs = dict(source_refs)

    def resolve_all(
        self,
        *,
        registry: SemanticFacetRegistry,
        owner_batches: tuple[EpochBoundaryOwnerBatch, ...],
        query: EpochResolutionQuery,
    ) -> tuple[SemanticFacetValue, ...]:
        del owner_batches, query
        expected = tuple(row.source_binding_ref for row in registry.registrations)
        if set(expected) != set(self._source_refs):
            raise ValueError("semantic facet source denominator mismatch")
        values: list[SemanticFacetValue] = []
        for registration in registry.registrations:
            ref = self._source_refs[registration.source_binding_ref]
            if registration.source_binding_ref != str(ref.artifact_id):
                raise ValueError("semantic facet source binding is not content-addressed")
            selected_ref, decoded = _load_owner_projection_mapping(self._artifacts, ref)
            raw = self._artifacts.get_bytes(selected_ref)
            if _raw_cas_hash(raw) != str(selected_ref.artifact_id):
                raise ValueError("semantic facet source failed CAS verification")
            if "semantic_value" in decoded:
                semantic_bytes = epoch_contract.canonical_epoch_bytes(
                    {"semantic_value": decoded["semantic_value"]}
                )
                annotation_bytes = epoch_contract.canonical_epoch_bytes(
                    {"annotation": decoded.get("annotation")}
                )
            else:
                semantic_bytes = raw
                annotation_bytes = registration.facet_id.encode()
            semantic_hash = _sha256(b"polisyos.epoch.facet-value.v1\0", semantic_bytes)
            values.append(
                SemanticFacetValue(
                    facet_id=registration.facet_id,
                    source_record_ref=selected_ref,
                    source_record_content_hash=_raw_cas_hash(raw),
                    semantic_value_hash=semantic_hash,
                    annotation_hash=_sha256(
                        b"polisyos.epoch.facet-annotation.v1\0",
                        annotation_bytes,
                    ),
                    status="resolved",
                    failure_code=None,
                )
            )
        return tuple(values)


class SemanticEpochService:
    """Production composition root for complete native receipts and C2 proof."""

    def __init__(
        self,
        *,
        boundary_registry: EpochBoundarySourceRegistry,
        boundary_adapters: Mapping[BoundaryOwnerKind, EpochBoundaryOwnerAdapter],
        facet_registry: SemanticFacetRegistry,
        facet_provider: SemanticFacetProvider,
        history: SemanticEpochHistoryRepository,
        artifact_store: ArtifactStore,
        qualification_consumer: QualificationConsumer,
        chronology_adapter: SemanticEpochQualificationAdapter,
    ) -> None:
        expected = {row.owner_kind for row in boundary_registry.registrations}
        observed = set(boundary_adapters)
        if expected != observed:
            raise ValueError("epoch owner-kind adapter denominator mismatch")
        if any(adapter.owner_kind != kind for kind, adapter in boundary_adapters.items()):
            raise ValueError("epoch owner-kind adapter key mismatch")
        self._boundary_registry = boundary_registry
        self._boundary_adapters = dict(boundary_adapters)
        self._facet_registry = facet_registry
        self._facet_provider = facet_provider
        self._history = history
        self._artifact_store = artifact_store
        self._qualification_consumer = qualification_consumer
        self._chronology_adapter = chronology_adapter
        self._resolution_components_established = True
        self._managed_source_deployment: EpochDeployment | None = None

    @classmethod
    def for_unallocated_policy_query(cls, *, artifact_store: ArtifactStore) -> SemanticEpochService:
        """Build the query band without inventing boundary/history owners.

        This composition can establish the procedural
        ``policy_admission_missing`` result.  Semantic-resolution entry points
        remain blocked because no boundary, facet, or history owner is
        appointed by this constructor.
        """

        service = object.__new__(cls)
        history = _UnallocatedSemanticEpochHistoryRepository()
        service._artifact_store = artifact_store
        service._qualification_consumer = QualificationConsumer.from_unallocated_policy_authority()
        service._chronology_adapter = (
            SemanticEpochQualificationAdapter.from_unallocated_policy_authority(
                history=history,
                artifacts=artifact_store,
            )
        )
        service._resolution_components_established = False
        return service

    @classmethod
    def for_deployment_policy_query(
        cls,
        *,
        artifact_store: ArtifactStore,
        deployment: object,
    ) -> SemanticEpochService:
        """Bind configured native evidence to the unchanged qualification consumer.

        The query exchange supplies existing native DTOs; it does not appoint
        boundary/facet owners or resolve new semantic epoch production inputs.
        """
        from polisyos.runtime.quality.epoch_deployment import EpochDeployment
        from polisyos.runtime.quality.epoch_evidence_exchange import EpochEvidenceExchange

        if type(deployment) is not EpochDeployment:
            raise TypeError("semantic epoch query requires a registered deployment")
        service = object.__new__(cls)
        service._artifact_store = artifact_store
        service._qualification_consumer = QualificationConsumer.from_deployment(
            deployment, runtime_artifact_store=artifact_store
        )
        service._chronology_adapter = EpochEvidenceExchange(deployment)
        service._resolution_components_established = False
        return service

    def qualify_chronology_query(
        self,
        *,
        query: chronology_contract.NativeChronologyQuery,
    ) -> chronology_contract.NativeChronologyQualificationResult:
        """Invoke the real epoch adapter through the configured C2 consumer."""

        return self._qualification_consumer.qualify(
            adapter=self._chronology_adapter,
            request=query,
        )

    def _requalify_persisted_native_projection(
        self,
        selected_projection_ref: ArtifactRef,
        projection: chronology_contract.NativeChronologyProjectionStatement,
    ) -> chronology_contract.NativeChronologyQualified:
        """Freshly replay the actual owner qualification for one persisted view.

        The current history repository and configured qualification consumer
        resolve the admission index and verify the selected owner sources again.
        A typed projection alone is never treated as an owner-verification
        receipt.
        """
        query = projection.reconciliation.owner_context.query
        history = self._history.resolve_scope_history_by_ref(
            scope_identity_ref=query.domain.scope_ref,
            authority_purpose=query.domain.authority_purpose,
        )
        fresh = self._qualification_consumer.qualify(
            adapter=self._chronology_adapter.for_history(history),
            request=query,
        )
        if not isinstance(fresh, chronology_contract.NativeChronologyQualified) or not (
            self._native_projection_requalification_matches(
                selected_projection_ref, projection, fresh
            )
        ):
            raise ValueError("fresh owner qualification differs from persisted projection")
        return fresh

    def _native_projection_requalification_matches(
        self,
        selected_projection_ref: ArtifactRef,
        projection: chronology_contract.NativeChronologyProjectionStatement,
        fresh: chronology_contract.NativeChronologyQualified,
    ) -> bool:
        """Apply the exact-or-bounded-additive owner-trust comparison."""
        from polisyos.runtime.quality.epoch_deployment import EpochDeployment

        if _native_projection_requalification_is_exact(selected_projection_ref, projection, fresh):
            return True
        owner = getattr(self._chronology_adapter, "_policy_owner", None)
        deployment = getattr(owner, "deployment", None)
        if type(deployment) is not EpochDeployment:
            return False
        try:
            before = deployment.attestation_state()
            matches = _native_projection_requalification_matches(
                store=self._artifact_store,
                selected_projection_ref=selected_projection_ref,
                persisted=projection,
                fresh=fresh,
                deployment=deployment,
            )
            return matches and deployment.attestation_state() == before
        except (RuntimeError, TypeError, ValueError):
            return False

    def _require_resolution_components(self) -> None:
        if not self._resolution_components_established:
            raise RuntimeError("epoch_resolution_owner_components_not_established")

    @staticmethod
    def _owner_query_from_evidence(
        *, artifact_store: ArtifactStore, kind: BoundaryOwnerKind, query: EpochResolutionQuery
    ) -> EpochOwnerQuery:
        def raw(ref: ArtifactRef) -> bytes:
            report = artifact_store.verify(ref)
            payload = artifact_store.get_bytes(ref)
            manifest = artifact_store.get_manifest(ref)
            if (
                not report.ok
                or _raw_cas_hash(payload) != str(ref.artifact_id)
                or manifest.artifact_id != ref.artifact_id
                or manifest.kind != ref.kind
                or manifest.media_type != ref.media_type
            ):
                raise ValueError("epoch coordinate evidence is not CAS-verified")
            return payload

        valid = raw(query.valid_effect_coordinate_evidence_ref)
        visibility = raw(query.visibility_knowledge_cutoff_evidence_ref)
        admission = raw(query.purpose_admission_cutoff_evidence_ref)
        evidence = (
            (
                "valid_effect",
                query.valid_effect_coordinate_evidence_ref,
                valid,
                query.valid_effect_coordinate_ref,
            ),
            (
                "visibility_knowledge_cutoff",
                query.visibility_knowledge_cutoff_evidence_ref,
                visibility,
                query.visibility_knowledge_cutoff_ref,
            ),
            (
                "purpose_admission_cutoff",
                query.purpose_admission_cutoff_evidence_ref,
                admission,
                query.purpose_admission_cutoff_ref,
            ),
        )
        for role, ref, payload, observed in evidence:
            expected = epoch_contract.native_coordinate_ref(
                family="epoch",
                role=role,
                schema_profile=ref.kind,
                coordinate_bytes=payload,
            )
            if expected != observed:
                raise ValueError("epoch coordinate evidence bytes/ref mismatch")
        expected_context = epoch_contract.epoch_query_context_ref(
            family="epoch",
            scope_bytes=query.scope_identity.identity_bytes,
            authority_purpose=query.authority_purpose,
            coordinate_refs=(
                query.valid_effect_coordinate_ref,
                query.visibility_knowledge_cutoff_ref,
                query.purpose_admission_cutoff_ref,
            ),
        )
        if expected_context != query.requested_query_context_ref:
            raise ValueError("epoch query context differs from its bound coordinates")
        if kind == "fabric_source_cut":
            return query
        common: dict[str, object] = {
            "authority_purpose": query.authority_purpose,
            "visibility_knowledge_cutoff_schema_profile": (
                query.visibility_knowledge_cutoff_evidence_ref.kind
            ),
            "visibility_knowledge_cutoff_bytes": visibility,
            "visibility_knowledge_cutoff_ref": epoch_contract.native_coordinate_ref(
                family=kind,
                role="visibility_knowledge_cutoff",
                schema_profile=query.visibility_knowledge_cutoff_evidence_ref.kind,
                coordinate_bytes=visibility,
            ),
            "purpose_admission_cutoff_schema_profile": (
                query.purpose_admission_cutoff_evidence_ref.kind
            ),
            "purpose_admission_cutoff_bytes": admission,
            "purpose_admission_cutoff_ref": epoch_contract.native_coordinate_ref(
                family=kind,
                role="purpose_admission_cutoff",
                schema_profile=query.purpose_admission_cutoff_evidence_ref.kind,
                coordinate_bytes=admission,
            ),
            "requested_query_context_ref": query.requested_query_context_ref,
        }
        if kind == "l5_schema_regime":
            return epoch_contract.L5SchemaRegimeResolutionQuery(
                scope_identity_ref=query.scope_identity.scope_identity_ref,
                valid_effect_value=__import__("datetime").date.fromisoformat(valid.decode()),
                valid_effect_coordinate_schema_profile=(
                    query.valid_effect_coordinate_evidence_ref.kind
                ),
                valid_effect_coordinate_ref=epoch_contract.native_coordinate_ref(
                    family=kind,
                    role="valid_effect",
                    schema_profile=query.valid_effect_coordinate_evidence_ref.kind,
                    coordinate_bytes=valid,
                ),
                **common,
            )
        if kind == "lex_amendment_window":
            scope = json.loads(query.scope_identity.identity_bytes)
            if not isinstance(scope, dict):
                raise ValueError("lex epoch scope is not a mapping")
            jurisdiction = scope.get("jurisdiction")
            domain = scope.get("domain")
            if (
                type(jurisdiction) is not str
                or not jurisdiction.strip()
                or type(domain) is not str
                or not domain.strip()
            ):
                raise ValueError("lex epoch scope lacks exact jurisdiction/domain")
            return epoch_contract.LegalAmendmentWindowResolutionQuery(
                jurisdiction=jurisdiction,
                domain=domain,
                valid_effect_value=__import__("datetime").date.fromisoformat(valid.decode()),
                valid_effect_coordinate_schema_profile=(
                    query.valid_effect_coordinate_evidence_ref.kind
                ),
                valid_effect_coordinate_ref=epoch_contract.native_coordinate_ref(
                    family=kind,
                    role="valid_effect",
                    schema_profile=query.valid_effect_coordinate_evidence_ref.kind,
                    coordinate_bytes=valid,
                ),
                **common,
            )
        return epoch_contract.AcquisitionBoundaryResolutionQuery(
            scope_identity_ref=query.scope_identity.scope_identity_ref,
            valid_effect_coordinate_schema_profile=(
                query.valid_effect_coordinate_evidence_ref.kind
            ),
            valid_effect_coordinate_bytes=valid,
            valid_effect_coordinate_ref=epoch_contract.native_coordinate_ref(
                family=kind,
                role="valid_effect",
                schema_profile=query.valid_effect_coordinate_evidence_ref.kind,
                coordinate_bytes=valid,
            ),
            **common,
        )

    def _owner_query(
        self, *, kind: BoundaryOwnerKind, query: EpochResolutionQuery
    ) -> EpochOwnerQuery:
        return SemanticEpochService._owner_query_from_evidence(
            artifact_store=self._artifact_store, kind=kind, query=query
        )

    def _collect(
        self,
        *,
        query: EpochResolutionQuery,
        boundary_candidate_refs: Mapping[str, tuple[ArtifactRef, ...]] | None = None,
    ) -> tuple[tuple[EpochBoundaryOwnerBatch, ...], tuple[SemanticFacetValue, ...]]:
        if boundary_candidate_refs is not None:
            registered = {row.registration_id for row in self._boundary_registry.registrations}
            unknown = set(boundary_candidate_refs) - registered
            if unknown:
                raise ValueError(
                    "unregistered epoch boundary candidate keys: " + ",".join(sorted(unknown))
                )
        batches = tuple(
            self._boundary_adapters[registration.owner_kind].resolve_complete_batch(
                registration=registration,
                owner_query=self._owner_query(kind=registration.owner_kind, query=query),
                candidate_refs=(
                    ()
                    if boundary_candidate_refs is None
                    else boundary_candidate_refs.get(registration.registration_id, ())
                ),
            )
            for registration in self._boundary_registry.registrations
        )
        facets = self._facet_provider.resolve_all(
            registry=self._facet_registry,
            owner_batches=batches,
            query=query,
        )
        return batches, facets

    def _negative(
        self,
        *,
        mode: Literal["ordinary", "acquisition_finalization"],
        query: EpochResolutionQuery,
        status: Literal["not_established", "contested"],
        codes: tuple[str, ...],
        prepared_ref: ArtifactRef | None = None,
        admitted_ref: ArtifactRef | None = None,
        owner_receipt_refs: tuple[ArtifactRef, ...] = (),
    ) -> PersistedSemanticEpochProductionReceipt:
        receipt = SemanticEpochProductionReceipt(
            production_mode=mode,
            status=status,
            prepared_epoch_ref=prepared_ref,
            admitted_boundary_evidence_ref=admitted_ref,
            epoch_ref=None,
            semantic_manifest_ref=None,
            owner_denominator_receipt_refs=owner_receipt_refs,
            history_append_receipt_ref=None,
            chronology_bundle_ref=None,
            chronology_verification_ref=None,
            requested_query_context_ref=query.requested_query_context_ref,
            failure_codes=codes,
        )
        return persist_semantic_epoch_production_receipt(
            store=self._artifact_store,
            receipt=receipt,
        )

    def _append_and_qualify(
        self,
        *,
        query: EpochResolutionQuery,
        result: EpochResolutionResult,
        mode: Literal["ordinary", "acquisition_finalization"],
        prepared_ref: ArtifactRef | None = None,
        admitted_ref: ArtifactRef | None = None,
    ) -> PersistedSemanticEpochProductionReceipt:
        manifest = result.manifest
        batches = result.reconciliation.owner_batches
        owner_receipt_refs = tuple(
            ref for batch in batches for ref in batch.all_owner_evidence_refs
        )
        if manifest is None:
            return self._negative(
                mode=mode,
                query=query,
                status="contested" if result.status == "contested" else "not_established",
                codes=result.failure_codes,
                prepared_ref=prepared_ref,
                admitted_ref=admitted_ref,
                owner_receipt_refs=owner_receipt_refs,
            )
        managed: ManagedFabricSourceCutEpochBoundaryAdapter | None = None
        if any(row.owner_kind == "fabric_source_cut" for row in batches):
            if mode == "ordinary" and len(batches) == 1:
                managed = self._managed_source_owner(query)
            if managed is None:
                return self._negative(
                    mode=mode,
                    query=query,
                    status="not_established",
                    codes=("epoch_fabric_source_production_authority_not_established",),
                    prepared_ref=prepared_ref,
                    admitted_ref=admitted_ref,
                    owner_receipt_refs=owner_receipt_refs,
                )
        if managed is not None:
            managed._require_staging_deadline()
        manifest_ref, _ = _persist_model(
            store=self._artifact_store,
            value=manifest,
            kind="epoch.semantic_manifest",
            return_selected_profile=True,
        )
        native_member_ref = manifest_ref
        current_history = self._history.resolve_scope_history(
            scope=query.scope_identity,
            authority_purpose=query.authority_purpose,
        )
        staged_entries = current_history.entries
        if manifest.epoch_ref not in {row.epoch_ref for row in staged_entries}:
            manifest_raw = self._artifact_store.get_bytes(manifest_ref)
            staged_entries = (
                *staged_entries,
                EpochHistoryEntry(
                    epoch_ref=manifest.epoch_ref,
                    manifest_ref=manifest_ref,
                    manifest_content_hash=manifest.manifest_content_hash,
                    native_member_ref=native_member_ref,
                    native_member_content_hash=_raw_cas_hash(manifest_raw),
                    predecessor_refs=manifest.predecessor_refs,
                ),
            )
        staged = _persist_history_view(
            artifacts=self._artifact_store,
            scope=query.scope_identity,
            authority_purpose=query.authority_purpose,
            entries=staged_entries,
            head_refs=(manifest.epoch_ref,),
        )
        chronology_query = chronology_contract.NativeChronologyQuery(
            domain=chronology_contract.ChronologyProofDomain(
                format="polisyos.chronology.full-prefix.v1",
                profile="full_prefix_canon_json_0_2_0_sha256_256_v1",
                proof_domain="semantic_epoch",
                family="epoch",
                scope_ref=query.scope_identity.scope_identity_ref,
                authority_purpose=query.authority_purpose,
            ),
            requested_cutoff_ref=manifest.epoch_ref,
            requested_query_context_ref=query.requested_query_context_ref,
        )
        if managed is not None:
            managed._require_staging_deadline()
        qualified = self._qualification_consumer.qualify(
            adapter=self._chronology_adapter.for_history(staged),
            request=chronology_query,
        )
        if not isinstance(qualified, chronology_contract.NativeChronologyQualified):
            failure_code = (
                qualified.failure.code
                if isinstance(
                    qualified,
                    chronology_contract.NativeChronologyPolicyResolutionFailed,
                )
                else str(getattr(qualified, "code", qualified.result_kind))
            )
            return self._negative(
                mode=mode,
                query=query,
                status="not_established",
                codes=(failure_code,),
                prepared_ref=prepared_ref,
                admitted_ref=admitted_ref,
                owner_receipt_refs=owner_receipt_refs,
            )
        if managed is None:
            append = self._history.append_if_current(
                expected_head_refs=manifest.predecessor_refs,
                manifest_ref=manifest_ref,
                native_member_ref=native_member_ref,
                predecessor_refs=manifest.predecessor_refs,
                expected_resulting_history_snapshot_hash=staged.history_snapshot_content_hash,
            )
        else:
            append, source_profile_ref = managed._append_current_source(
                registration=self._boundary_registry.registrations[0],
                query=query,
                batch=batches[0],
                manifest=manifest,
                manifest_ref=manifest_ref,
                expected_history=staged.history_snapshot_content_hash,
            )
            if source_profile_ref is not None:
                owner_receipt_refs = (*owner_receipt_refs, source_profile_ref)
        if (
            append.status == "conflict"
            or append.history_receipt_ref is None
            or manifest.epoch_ref not in append.resulting_head_refs
        ):
            return self._negative(
                mode=mode,
                query=query,
                status="contested",
                codes=("epoch_history_head_conflict",),
                prepared_ref=prepared_ref,
                admitted_ref=admitted_ref,
                owner_receipt_refs=owner_receipt_refs,
            )
        receipt = SemanticEpochProductionReceipt(
            production_mode=mode,
            status="no_change" if result.status == "no_change" else "appended",
            prepared_epoch_ref=prepared_ref,
            admitted_boundary_evidence_ref=admitted_ref,
            epoch_ref=manifest.epoch_ref,
            semantic_manifest_ref=manifest_ref,
            owner_denominator_receipt_refs=owner_receipt_refs,
            history_append_receipt_ref=append.history_receipt_ref,
            chronology_bundle_ref=qualified.persisted_proof.artifact_ref,
            chronology_verification_ref=qualified.persisted_proof.verifier_result_ref,
            chronology_projection_ref=qualified.projection_receipt.artifact_ref,
            requested_query_context_ref=query.requested_query_context_ref,
            failure_codes=(),
        )
        return persist_semantic_epoch_production_receipt(
            store=self._artifact_store,
            receipt=receipt,
        )

    def _managed_source_owner(
        self, query: EpochResolutionQuery
    ) -> ManagedFabricSourceCutEpochBoundaryAdapter | None:
        registrations = self._boundary_registry.registrations
        if len(registrations) != 1 or registrations[0].owner_kind != "fabric_source_cut":
            return None
        from polisyos.runtime.quality.epoch_source_boundary import (
            ManagedFabricSourceCutEpochBoundaryAdapter,
        )

        installed = self._boundary_adapters["fabric_source_cut"]
        if (
            type(installed) is ManagedFabricSourceCutEpochBoundaryAdapter
            and installed._history is self._history
            and installed._supports_purpose(query.authority_purpose)
        ):
            profile = installed._decision_validity_profile
            if query.authority_purpose == "candidate_simulation" or (
                profile is not None and profile[0] is self._managed_source_deployment
            ):
                return installed
        return None

    def resolve_and_persist_epoch(
        self, *, query: EpochResolutionQuery
    ) -> PersistedSemanticEpochProductionReceipt:
        """Resolve complete owner inputs, append native history, and persist C2 proof."""
        self._require_resolution_components()
        try:
            managed = self._managed_source_owner(query)
            if managed is not None:
                from polisyos.runtime.quality.epoch_source_boundary import (
                    FabricSourceCandidateRefusalError,
                )

                try:
                    with managed._hold_source_use(
                        registration=self._boundary_registry.registrations[0], query=query
                    ):
                        return self._resolve_and_append_epoch(query)
                except FabricSourceCandidateRefusalError as exc:
                    return self._negative(
                        mode="ordinary",
                        query=query,
                        status="not_established",
                        codes=(str(exc),),
                    )
            return self._resolve_and_append_epoch(query)
        except CanonicalProfileRefusalError:
            raise
        except KeyError, OSError, RuntimeError, TypeError, ValueError:
            return self._negative(
                mode="ordinary",
                query=query,
                status="not_established",
                codes=("epoch_scope_unresolved",),
            )

    def _resolve_and_append_epoch(
        self, query: EpochResolutionQuery
    ) -> PersistedSemanticEpochProductionReceipt:
        batches, facets = self._collect(query=query)
        history = self._history.resolve_scope_history(
            scope=query.scope_identity,
            authority_purpose=query.authority_purpose,
        )
        result = resolve_semantic_epoch(
            query=query,
            boundary_registry=self._boundary_registry,
            owner_batches=batches,
            facet_registry=self._facet_registry,
            facet_values=facets,
            prior_manifests=tuple(
                SemanticEpochManifest.model_validate(
                    epoch_contract.load_verified_epoch_statement(
                        store=self._artifact_store,
                        ref=row.manifest_ref,
                        expected_kind="epoch.semantic_manifest",
                    )
                )
                for row in history.entries
            ),
        )
        return self._append_and_qualify(query=query, result=result, mode="ordinary")

    def prepare_epoch_candidate(
        self,
        *,
        query: EpochResolutionQuery,
        boundary_candidate_refs: Mapping[str, tuple[ArtifactRef, ...]],
    ) -> PreparedSemanticEpoch:
        """Persist a stable candidate/stamp without moving a native head."""
        self._require_resolution_components()
        managed = self._managed_source_owner(query)
        if managed is None:
            return self._prepare_candidate(query, boundary_candidate_refs)
        with managed._hold_source_use(
            registration=self._boundary_registry.registrations[0], query=query
        ):
            prepared = self._prepare_candidate(query, boundary_candidate_refs)
            managed._require_staging_deadline()
            return prepared

    def _prepare_candidate(
        self,
        query: EpochResolutionQuery,
        boundary_candidate_refs: Mapping[str, tuple[ArtifactRef, ...]],
    ) -> PreparedSemanticEpoch:
        batches, facets = self._collect(
            query=query,
            boundary_candidate_refs=boundary_candidate_refs,
        )
        history = self._history.resolve_scope_history(
            scope=query.scope_identity,
            authority_purpose=query.authority_purpose,
        )
        result = resolve_semantic_epoch(
            query=query,
            boundary_registry=self._boundary_registry,
            owner_batches=batches,
            facet_registry=self._facet_registry,
            facet_values=facets,
            prior_manifests=tuple(
                SemanticEpochManifest.model_validate(
                    epoch_contract.load_verified_epoch_statement(
                        store=self._artifact_store,
                        ref=row.manifest_ref,
                        expected_kind="epoch.semantic_manifest",
                    )
                )
                for row in history.entries
            ),
        )
        if result.manifest is None:
            raise ValueError("semantic epoch candidate is not resolvable")
        manifest_ref, _ = _persist_model(
            store=self._artifact_store,
            value=result.manifest,
            kind="epoch.semantic_manifest",
            return_selected_profile=True,
        )
        boundary_receipt = EpochBoundaryDenominatorReceipt(
            query=query,
            boundary_registry_content_hash=self._boundary_registry.registry_content_hash,
            batches=batches,
            denominator_hash=result.reconciliation.boundary_denominator_hash,
            status="resolved",
            failure_codes=(),
            predicate_class="independently_reconciled",
        )
        boundary_ref, boundary_hash = _persist_model(
            store=self._artifact_store,
            value=boundary_receipt,
            kind="epoch.boundary_denominator_receipt",
            return_selected_profile=True,
        )
        facet_receipt = SemanticFacetDenominatorReceipt(
            query=query,
            facet_registry_content_hash=self._facet_registry.registry_content_hash,
            values=facets,
            denominator_hash=result.reconciliation.facet_denominator_hash,
            status="resolved",
            failure_codes=(),
            predicate_class="independently_reconciled",
        )
        facet_ref, facet_hash = _persist_model(
            store=self._artifact_store,
            value=facet_receipt,
            kind="epoch.facet_denominator_receipt",
            return_selected_profile=True,
        )
        stamp = epoch_contract.SemanticEpochStamp(
            epoch_ref=result.manifest.epoch_ref,
            semantic_manifest_ref=manifest_ref,
            semantic_manifest_hash=result.manifest.manifest_content_hash,
            boundary_denominator_receipt_ref=boundary_ref,
            boundary_denominator_receipt_hash=boundary_hash,
            facet_denominator_receipt_ref=facet_ref,
            facet_denominator_receipt_hash=facet_hash,
            requested_query_context_ref=query.requested_query_context_ref,
            authority_purpose=query.authority_purpose,
            valid_effect_coordinate_ref=query.valid_effect_coordinate_ref,
            visibility_knowledge_cutoff_ref=query.visibility_knowledge_cutoff_ref,
            purpose_admission_cutoff_ref=query.purpose_admission_cutoff_ref,
            predicate_provenance_class="independently_reconciled",
        )
        candidate_refs = tuple(
            ref
            for registration in self._boundary_registry.registrations
            for ref in boundary_candidate_refs.get(registration.registration_id, ())
        )
        candidate_bindings = tuple(
            PreparedBoundaryCandidateBinding(
                registration_id=registration.registration_id,
                candidate_refs=boundary_candidate_refs.get(registration.registration_id, ()),
            )
            for registration in self._boundary_registry.registrations
        )
        statement: dict[str, object] = {
            "query": query,
            "stamp": stamp,
            "boundary_candidate_refs": candidate_refs,
            "boundary_candidates_by_registration": candidate_bindings,
            "owner_denominator_receipt_refs": tuple(
                ref for batch in batches for ref in batch.all_owner_evidence_refs
            ),
            "status": "prepared",
        }
        statement = PreparedSemanticEpoch.canonical_statement_projection(statement)
        framed = chronology_contract._frame_record(epoch_contract.canonical_epoch_bytes(statement))
        prepared_ref = self._artifact_store.put_bytes(
            framed,
            ArtifactWriteOptions(
                kind="epoch.prepared",
                media_type="application/vnd.polisyos.epoch+json",
                canon=epoch_contract.epoch_canon_info(),
                inputs=[
                    artifacts.input_ref_from_artifact_ref(manifest_ref, role="semantic_manifest")
                ],
            ),
            return_selected_profile=True,
        )
        prepared_readback = epoch_contract.load_verified_epoch_statement(
            store=self._artifact_store,
            ref=prepared_ref,
            expected_kind="epoch.prepared",
        )
        expected_prepared = from_canonical_bytes(epoch_contract.canonical_epoch_bytes(statement))
        if prepared_readback != expected_prepared:
            raise RuntimeError("prepared semantic epoch changed after CAS readback")
        return PreparedSemanticEpoch(
            prepared_epoch_ref=prepared_ref,
            prepared_content_hash=_model_hash(b"polisyos.epoch.prepared.v1\0", statement),
            **statement,
        )

    def acquisition_owner_query(
        self, *, query: EpochResolutionQuery
    ) -> epoch_contract.AcquisitionBoundaryResolutionQuery:
        """Derive the sole registered acquisition owner's native query."""

        self._require_resolution_components()
        registrations = tuple(
            row
            for row in self._boundary_registry.registrations
            if row.owner_kind == "catalog_acquisition"
        )
        if len(registrations) != 1:
            raise ValueError("acquisition epoch registration denominator differs from one")
        native = self._owner_query(kind="catalog_acquisition", query=query)
        if not isinstance(native, epoch_contract.AcquisitionBoundaryResolutionQuery):
            raise TypeError("acquisition epoch query resolved to another owner kind")
        return native

    def prepare_acquisition_candidate(
        self,
        *,
        query: EpochResolutionQuery,
        candidate_ref: ArtifactRef,
    ) -> PreparedSemanticEpoch:
        """Prepare one acquisition candidate through its registry-owned route."""

        self._require_resolution_components()
        registrations = tuple(
            row
            for row in self._boundary_registry.registrations
            if row.owner_kind == "catalog_acquisition"
        )
        if len(registrations) != 1:
            raise ValueError("acquisition epoch registration denominator differs from one")
        return self.prepare_epoch_candidate(
            query=query,
            boundary_candidate_refs={registrations[0].registration_id: (candidate_ref,)},
        )

    def finalize_admitted_epoch(
        self,
        *,
        prepared_epoch_ref: ArtifactRef,
        admitted_boundary_evidence_ref: ArtifactRef,
    ) -> PersistedSemanticEpochProductionReceipt:
        """Re-enumerate owner state and append only the admitted stable candidate."""
        from polisyos.fabric.data_plane import content_sha256

        self._require_resolution_components()
        prepared_for_failure: PreparedSemanticEpoch | None = None
        try:

            def load_mapping(ref: ArtifactRef, *, kind: str) -> dict[str, object]:
                return _load_selected_acquisition_mapping(
                    self._artifact_store, ref, expected_kind=kind
                )

            prepared = _read_prepared_epoch(self._artifact_store, prepared_epoch_ref)
            prepared_for_failure = prepared
            admitted = epoch_contract.AdmittedAcquisitionBoundaryEvidence.model_validate(
                load_mapping(
                    admitted_boundary_evidence_ref,
                    kind="epoch.admitted_acquisition_boundary_evidence",
                )
            )
            native_projection_qualification_cache: dict[
                tuple[tuple[str, str, str], str],
                tuple[
                    ArtifactRef,
                    chronology_contract.NativeChronologyProjectionStatement,
                    chronology_contract.NativeChronologyQualified,
                ],
            ] = {}

            def qualify_persisted_projection(
                ref: ArtifactRef,
                projection: chronology_contract.NativeChronologyProjectionStatement,
            ) -> chronology_contract.NativeChronologyQualified:
                profile = ref.manifest_profile_sha256
                if profile is None:
                    raise ValueError("persisted native projection has no selected profile")
                key = (_selected_ref_identity(ref), profile)
                cached = native_projection_qualification_cache.get(key)
                if cached is not None:
                    if cached[0] != ref or cached[1] != projection:
                        raise ValueError("cached native owner qualification differs")
                    return cached[2]
                fresh = self._requalify_persisted_native_projection(ref, projection)
                native_projection_qualification_cache[key] = (ref, projection, fresh)
                return fresh

            def projection_requalification_matches(
                ref: ArtifactRef,
                projection: chronology_contract.NativeChronologyProjectionStatement,
                fresh: chronology_contract.NativeChronologyQualified,
            ) -> bool:
                profile = ref.manifest_profile_sha256
                if profile is None:
                    return False
                cached = native_projection_qualification_cache.get(
                    (_selected_ref_identity(ref), profile)
                )
                if cached is not None:
                    return cached == (ref, projection, fresh)
                return self._native_projection_requalification_matches(ref, projection, fresh)

            selected_ref_profiles = _resolve_selected_reference_graph(
                self._artifact_store,
                admitted,
                native_projection_qualifier=qualify_persisted_projection,
                native_projection_requalification_matches=(projection_requalification_matches),
            )
            if selected_ref_profiles is None:
                raise ValueError("admitted acquisition selected reference graph is unresolved")
            if (
                admitted.prepared_epoch_ref != prepared_epoch_ref
                or admitted.semantic_epoch_stamp != prepared.stamp
            ):
                raise ValueError("admitted acquisition evidence differs from prepared epoch")

            candidate_mapping = load_mapping(
                admitted.semantic_candidate_ref,
                kind="epoch.acquisition_semantic_boundary_candidate",
            )
            candidate_statement = (
                epoch_contract.AcquisitionSemanticBoundaryCandidateStatement.model_validate(
                    candidate_mapping
                )
            )
            candidate = epoch_contract.AcquisitionSemanticBoundaryCandidate(
                candidate_ref=admitted.semantic_candidate_ref,
                candidate_content_hash=admitted.semantic_candidate_content_hash,
                statement=candidate_statement,
            )
            native_mapping = load_mapping(
                admitted.native_member_ref,
                kind="epoch.acquisition_native_member",
            )
            passport_mapping = load_mapping(
                admitted.passport_ref,
                kind="epoch.acquisition_passport_snapshot",
            )
            pending_mapping = load_mapping(
                admitted.pending_overlay_receipt_ref,
                kind="epoch.pending_overlay_admission_receipt",
            )
            pending = epoch_contract.PendingOverlayAdmissionStatement.model_validate(
                pending_mapping
            )
            native_receipt = epoch_contract.AcquisitionNativeMembershipReceipt.model_validate(
                load_mapping(
                    admitted.native_membership_receipt_ref,
                    kind="epoch.acquisition_native_membership",
                )
            )
            semantic_receipt = (
                epoch_contract.AcquisitionSemanticCandidateDenominatorReceipt.model_validate(
                    load_mapping(
                        admitted.semantic_denominator_receipt_ref,
                        kind="epoch.acquisition_semantic_denominator_receipt",
                    )
                )
            )
            projection_receipt = (
                epoch_contract.AcquisitionSemanticProjectionVerificationReceipt.model_validate(
                    load_mapping(
                        admitted.semantic_projection_verification_receipt_ref,
                        kind=("epoch.acquisition_semantic_projection_verification_receipt"),
                    )
                )
            )
            provenance = epoch_contract.AcquisitionProjectionVerifierProvenance.model_validate(
                load_mapping(
                    admitted.verifier_provenance_ref,
                    kind="epoch.acquisition_projection_verifier_provenance",
                )
            )
            owner_reference_graphs = (
                prepared,
                candidate_statement,
                native_mapping,
                passport_mapping,
                pending,
                native_receipt,
                semantic_receipt,
                projection_receipt,
                provenance,
            )
            if any(
                not _owner_reference_graph_matches_selected(
                    selected_ref_profiles,
                    owner_graph,
                    store=self._artifact_store,
                    native_projection_qualifier=qualify_persisted_projection,
                    native_projection_requalification_matches=(projection_requalification_matches),
                )
                for owner_graph in owner_reference_graphs
            ):
                raise ValueError("admitted acquisition owner reference graph differs")
            if not _live_source_candidate_graph_matches(
                self._artifact_store, candidate_statement, passport_mapping
            ):
                raise ValueError("admitted acquisition live source graph differs")
            if (
                not any(
                    _selected_cas_ref_matches_owner_projection(
                        admitted.semantic_candidate_ref, owner_ref
                    )
                    for owner_ref in prepared.boundary_candidate_refs
                )
                or candidate.statement.requested_query_context_ref
                != native_receipt.query.requested_query_context_ref
                or candidate.statement.scope_identity_ref != native_receipt.query.scope_identity_ref
                or candidate.statement.authority_purpose != native_receipt.query.authority_purpose
                or candidate.statement.valid_effect_coordinate_ref
                != native_receipt.query.valid_effect_coordinate_ref
                or candidate.statement.visibility_knowledge_cutoff_ref
                != native_receipt.query.visibility_knowledge_cutoff_ref
                or candidate.statement.purpose_admission_cutoff_ref
                != native_receipt.query.purpose_admission_cutoff_ref
                or str(passport_mapping.get("passport_id")) != pending.passport_id
                or int(passport_mapping.get("epoch_id", 0)) != admitted.epoch_id
                or not _selected_cas_ref_matches_owner_projection(
                    admitted.semantic_candidate_ref,
                    passport_mapping.get("semantic_boundary_candidate_ref"),
                )
                or passport_mapping.get("semantic_boundary_candidate_content_hash")
                != admitted.semantic_candidate_content_hash
                or not _selected_ref_graph_matches_owner_projection(
                    admitted.semantic_epoch_stamp, passport_mapping.get("semantic_epoch_stamp")
                )
                or not _selected_cas_ref_matches_owner_projection(
                    prepared_epoch_ref, passport_mapping.get("prepared_semantic_epoch_ref")
                )
                or int(native_mapping.get("epoch_id", 0)) != admitted.epoch_id
                or native_mapping.get("passport_id") != pending.passport_id
                or not _selected_cas_ref_matches_owner_projection(
                    admitted.passport_ref, native_mapping.get("passport_ref")
                )
                or native_mapping.get("passport_content_hash") != admitted.passport_content_hash
                or not _selected_cas_ref_matches_owner_projection(
                    prepared_epoch_ref, pending.prepared_semantic_epoch_ref
                )
                or not _selected_cas_ref_matches_owner_projection(
                    admitted.semantic_candidate_ref, pending.boundary_candidate_ref
                )
                or not _selected_ref_graph_matches_owner_projection(
                    prepared.stamp, pending.semantic_epoch_stamp
                )
                or projection_receipt.status != "verified"
                or not _selected_cas_ref_matches_owner_projection(
                    admitted.native_membership_receipt_ref,
                    projection_receipt.native_membership_receipt_ref,
                )
                or not _selected_cas_ref_matches_owner_projection(
                    admitted.semantic_denominator_receipt_ref,
                    projection_receipt.semantic_denominator_receipt_ref,
                )
                or not _selected_cas_ref_matches_owner_projection(
                    admitted.verifier_provenance_ref,
                    projection_receipt.verifier_provenance_ref,
                )
                or provenance.owner_kind != "catalog_acquisition"
            ):
                raise ValueError("admitted acquisition recursive binding differs")
            expected_hashes = (
                (
                    _model_hash(
                        b"polisyos.epoch.acquisition-native-member.v1\0",
                        native_mapping,
                    ),
                    admitted.native_member_content_hash,
                ),
                (content_sha256(passport_mapping), admitted.passport_content_hash),
                (content_sha256(pending_mapping), admitted.pending_overlay_receipt_content_hash),
                (
                    _model_hash(
                        b"polisyos.epoch.acquisition-native-membership-receipt.v1\0",
                        native_receipt,
                    ),
                    admitted.native_membership_receipt_content_hash,
                ),
                (
                    _model_hash(
                        b"polisyos.epoch.acquisition-semantic-denominator-receipt.v1\0",
                        semantic_receipt,
                    ),
                    admitted.semantic_denominator_receipt_content_hash,
                ),
                (
                    _model_hash(
                        b"polisyos.epoch.acquisition-semantic-projection-verification-receipt.v1\0",
                        projection_receipt,
                    ),
                    admitted.semantic_projection_verification_receipt_content_hash,
                ),
                (
                    _model_hash(
                        b"polisyos.epoch.acquisition-projection-verifier.v1\0",
                        provenance,
                    ),
                    projection_receipt.verifier_provenance_content_hash,
                ),
            )
            if any(expected != observed for expected, observed in expected_hashes):
                raise ValueError("admitted acquisition semantic content hash differs")
            batches, facets = self._collect(query=prepared.query)
            catalog_batches = tuple(
                batch for batch in batches if batch.owner_kind == "catalog_acquisition"
            )
            if len(catalog_batches) != 1:
                raise ValueError("catalog acquisition owner batch denominator differs")
            catalog_batch = catalog_batches[0]
            evidence_by_role = {
                row.role: row.artifact_ref for row in catalog_batch.supporting_evidence
            }
            if (
                not _selected_cas_ref_matches_owner_projection(
                    admitted.semantic_denominator_receipt_ref,
                    catalog_batch.denominator_receipt_ref,
                )
                or not _selected_cas_ref_matches_owner_projection(
                    admitted.native_membership_receipt_ref,
                    evidence_by_role.get("native_membership"),
                )
                or not _selected_cas_ref_matches_owner_projection(
                    admitted.semantic_projection_verification_receipt_ref,
                    evidence_by_role.get("semantic_projection_verification"),
                )
                or semantic_receipt.query != native_receipt.query
                or not any(
                    row.operational_epoch_id == admitted.epoch_id
                    and _selected_cas_ref_matches_owner_projection(
                        admitted.native_member_ref, row.native_member_ref
                    )
                    and _selected_cas_ref_matches_owner_projection(
                        admitted.passport_ref, row.passport_ref
                    )
                    and _selected_cas_ref_matches_owner_projection(
                        admitted.semantic_candidate_ref, row.semantic_candidate_ref
                    )
                    and row.binding_status == "bound"
                    for row in native_receipt.assessments
                )
            ):
                raise ValueError("post-admission owner denominator differs from evidence")
            history = self._history.resolve_scope_history(
                scope=prepared.query.scope_identity,
                authority_purpose=prepared.query.authority_purpose,
            )
            result = resolve_semantic_epoch(
                query=prepared.query,
                boundary_registry=self._boundary_registry,
                owner_batches=batches,
                facet_registry=self._facet_registry,
                facet_values=facets,
                prior_manifests=tuple(
                    SemanticEpochManifest.model_validate(
                        epoch_contract.load_verified_epoch_statement(
                            store=self._artifact_store,
                            ref=row.manifest_ref,
                            expected_kind="epoch.semantic_manifest",
                        )
                    )
                    for row in history.entries
                ),
            )
            if result.manifest is None or result.manifest.epoch_ref != prepared.stamp.epoch_ref:
                raise ValueError("post-admission semantic denominator changed")
            return self._append_and_qualify(
                query=prepared.query,
                result=result,
                mode="acquisition_finalization",
                prepared_ref=prepared_epoch_ref,
                admitted_ref=admitted_boundary_evidence_ref,
            )
        except CanonicalProfileRefusalError:
            raise
        except KeyError, OSError, RuntimeError, TypeError, ValueError:
            if prepared_for_failure is not None:
                return self._negative(
                    mode="acquisition_finalization",
                    query=prepared_for_failure.query,
                    status="not_established",
                    codes=("epoch_scope_unresolved",),
                    prepared_ref=prepared_epoch_ref,
                    admitted_ref=admitted_boundary_evidence_ref,
                )
            # The query is deliberately not guessed from ambient state.  A malformed
            # prepared artifact cannot mint a query-bound production receipt.
            raise ValueError("epoch_finalization_evidence_not_established") from None


__all__ = [
    "BoundaryOwnerKind",
    "EpochBoundaryAssessment",
    "EpochBoundaryDenominatorReceipt",
    "EpochBoundaryOwnerAdapter",
    "EpochBoundaryOwnerBatch",
    "EpochBoundarySourceRegistration",
    "EpochBoundarySourceRegistry",
    "EpochBranchAdjudication",
    "EpochChronologyPolicyOwner",
    "EpochHistoryAppendReceipt",
    "EpochHistoryEntry",
    "EpochInputReconciliation",
    "EpochOwnerEvidenceBinding",
    "EpochResolutionQuery",
    "EpochResolutionResult",
    "EpochScopeHistory",
    "EpochScopeIdentity",
    "PersistedSemanticEpochProductionReceipt",
    "PreparedSemanticEpoch",
    "SemanticEpochHistoryRepository",
    "SemanticEpochManifest",
    "SemanticEpochProductionReceipt",
    "SemanticEpochQualificationAdapter",
    "SemanticEpochService",
    "SemanticFacetDenominatorReceipt",
    "SemanticFacetProvider",
    "SemanticFacetRegistration",
    "SemanticFacetRegistry",
    "SemanticFacetValue",
    "build_boundary_registry",
    "build_epoch_resolution_query_from_evidence",
    "build_epoch_scope_identity",
    "build_facet_registry",
    "persist_semantic_epoch_production_receipt",
    "reconcile_epoch_inputs",
    "resolve_semantic_epoch",
]
