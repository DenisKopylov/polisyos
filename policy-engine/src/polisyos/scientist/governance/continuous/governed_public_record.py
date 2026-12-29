"""Canonical admission and historical verification of exact owner PUBLIC records.

The finite profile is total over a raw typed Claim ledger. It permits only
injective relocation of typed identifiers and references, never prose editing.
Unknown metadata and identifiers embedded in material text are bounded refusals.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypeVar

from pydantic import AwareDatetime, BaseModel, Field, JsonValue

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.core import artifacts, canon
from polisyos.core.security import (
    get_current_cell_id,
    get_current_tenant_id_or_none,
    tenant_scope,
)
from polisyos.scientist.evidence.claims.audit import _load_append_only_claim_ledger
from polisyos.scientist.evidence.claims.export import ClaimExportAudience
from polisyos.scientist.evidence.claims.head_index import (
    ClaimLedgerOwnerPort,
    PacketBoundClaimLedgerSnapshot,
)
from polisyos.scientist.evidence.claims.lifecycle import (
    AppendOnlyClaimLedger,
    ClaimLifecycleAction,
    ClaimLifecycleEvent,
)
from polisyos.scientist.evidence.claims.models import ClaimRecord, ClaimType, MethodNeedPrecondition
from polisyos.scientist.governance.continuous.governed_public_record_contracts import (
    MANDATE_PURPOSE,
    PUBLICATION_PROFILE,
    PUBLICATION_PROFILE_V1,
    PUBLICATION_PROFILE_V2,
    PUBLICATION_PURPOSE,
    PUBLICATION_RULE_V3,
    GovernedPublicCustodyBinding,
    GovernedPublicIssuanceRefusal,
    GovernedPublicRecord,
    GovernedPublicRecordBoundaryRead,
    GovernedPublicRecordDimensions,
    GovernedPublicRecordDraft,
    GovernedPublicRecordError,
    GovernedPublicRecordVerificationResponse,
    GovernedPublicSignatureObservation,
    GovernedPublicSignatureWindow,
    LocalDataOnlyPublication,
    LocalDataOnlyPublicationObservation,
    PublicationLegalApplicabilityCheck,
    PublicationMandateStatement,
    PublicationSigningSlot,
    PublicationTrustedKey,
    _StrictModel,
)

GovernedPublicRecordProjection = GovernedPublicRecord
_T = TypeVar("_T", bound=BaseModel)
_PRIVATE_DRAFT_KIND = "scientist.publication.private_draft"
_PUBLICATION_CANON = canon.CanonSpec(forbid_floats=False, exclude_none=False)
_ID = re.compile(r"^gpr_[A-Za-z0-9_-]{32}$")
_OPERATION_KEY = re.compile(r"^[\x21-\x7e]{16,128}$")
_USES = ["bounded_public_custody"]
_DENIED = [
    "policy_performance",
    "current_policy_authority",
    "complete_public_history",
    "first_publication",
]
_LIMITATIONS = [
    "Exact assertions and statuses from the initial immutable owner-admitted root snapshot; transition heads are unsupported by this publication profile.",
    "No independent policy-performance claim.",
    "Publication time dates this issuance; historical or live snapshot selection and pending-event cutoff are not established.",
    "gph_ opaque reference handles preserve relations and JSON types; they are not CAS addresses or evidence retrieval URLs.",
    "Public evidence obtainability is not established.",
    "No claim of complete public history, first publication, current authority or indefinite durability.",
    "Disclosure proof covers this exact source tree and public proof metadata, not external side channels.",
]

# Every model field must be classified. New fields fail closed until the finite
# profile is extended; the verifier walks actual objects, including every value.
_REFERENCE_FIELDS: dict[type[BaseModel], frozenset[str]] = {
    artifacts.ArtifactRef: frozenset({"artifact_id"}),
    AppendOnlyClaimLedger: frozenset({"run_id", "base_ledger_ref"}),
    ClaimRecord: frozenset(
        {
            "claim_id",
            "run_id",
            "facet_refs",
            "obligation_refs",
            "concept_spine_refs",
            "authority_profile_refs",
            "baseline_refs",
            "alternative_refs",
            "comparison_refs",
            "evidence_refs",
            "counterevidence_refs",
            "uncertainty_profile_ref",
            "provenance_ref",
            "reviewer_refs",
        }
    ),
    MethodNeedPrecondition: frozenset(
        {"precondition_id", "claim_id", "facet_refs", "obligation_refs"}
    ),
    ClaimLifecycleEvent: frozenset(
        {
            "event_id",
            "claim_id",
            "run_id",
            "actor_id",
            "previous_claim_ref",
            "next_claim_ref",
            "evidence_refs",
            "reviewer_refs",
        }
    ),
}
_MATERIAL_FIELDS: dict[type[BaseModel], frozenset[str]] = {
    # The v1 projection predates selected-manifest identity. Keep the newly
    # present field in the v1 schema inventory, but refuse non-null selectors
    # before serialization so the historical projection cannot erase one.
    artifacts.ArtifactRef: frozenset({"kind", "media_type", "manifest_profile_sha256"}),
    AppendOnlyClaimLedger: frozenset(
        {
            "schema_version",
            "current_claims",
            "events",
            "retention_policy",
            "metadata",
        }
    ),
    ClaimRecord: frozenset(
        {
            "schema_version",
            "claim_type",
            "claim_family",
            "claim_use",
            "text",
            "normalized_subject",
            "support_status",
            "publishability",
            "readiness_level",
            "method_need_preconditions",
            "decomposition_source_class",
            "source_attribution",
            "blocked_reasons",
            "metadata",
        }
    ),
    MethodNeedPrecondition: frozenset(
        {
            "claim_type",
            "method_need",
            "reason",
            "source",
            "metadata",
        }
    ),
    ClaimLifecycleEvent: frozenset(
        {"schema_version", "action", "occurred_at", "effective_at", "reason", "metadata"}
    ),
}
_REFERENCE_FIELDS_V2 = {
    **_REFERENCE_FIELDS,
    artifacts.ArtifactRef: frozenset({"artifact_id", "manifest_profile_sha256"}),
}
_MATERIAL_FIELDS_V2 = {
    **_MATERIAL_FIELDS,
    artifacts.ArtifactRef: frozenset({"kind", "media_type"}),
}


def _bytes(value: BaseModel | dict[str, object] | dict[str, JsonValue]) -> bytes:
    data = (
        value.model_dump(mode="json", exclude_none=False) if isinstance(value, BaseModel) else value
    )
    return json.dumps(
        data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def _digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def publication_trust_epoch(
    issuer_id: str,
    publisher_trusted_keys: tuple[PublicationTrustedKey, ...],
    mandate_trusted_keys: tuple[PublicationTrustedKey, ...],
) -> str:
    """Recompute the trust-policy epoch independently of its authorization subject."""
    rows = [
        {
            "role": role,
            "public_key_pem_hex": key.public_key_pem.hex(),
            "issuer_id": key.issuer_id,
            "purposes": sorted(key.purposes),
            "revoked": key.revoked,
        }
        for role, keys in (("publisher", publisher_trusted_keys), ("mandate", mandate_trusted_keys))
        for key in keys
    ]
    rows.sort(key=lambda row: json.dumps(row, sort_keys=True))
    return _digest(_bytes({"issuer_id": issuer_id, "keys": rows}))


class _PrivateDraft(_StrictModel):
    snapshot: PacketBoundClaimLedgerSnapshot
    prepared_at: AwareDatetime
    original_decision_id: str
    relocation: dict[str, str]
    public_document: dict[str, JsonValue]
    public_document_digest: str
    local_data_only: LocalDataOnlyPublication | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class _ExactSignature(_StrictModel):
    artifact_ref: artifacts.ArtifactRef
    manifest_ref: artifacts.ArtifactRef
    signature_ref: artifacts.ArtifactRef


class _PrivateIssuanceRefusal(_StrictModel):
    schema_version: Literal["polisyos.governed_public_issuance_refusal.v1"] = (
        "polisyos.governed_public_issuance_refusal.v1"
    )
    scope_digest: str
    nonce: str = Field(pattern=r"^[0-9a-f]{32}$")
    observed_at: AwareDatetime
    reason_code: str = Field(pattern=r"^[a-z][a-z0-9_]{0,95}$")


class _PrivateAdmission(_StrictModel):
    schema_version: Literal[
        "polisyos.governed_public_admission.v1", "polisyos.governed_public_admission.v2"
    ] = "polisyos.governed_public_admission.v2"
    record_id: str
    issuer_id: str
    signing_key_id: str
    purpose: Literal["governed_public_record"] = PUBLICATION_PURPOSE
    draft_ref: artifacts.ArtifactRef
    publication: _ExactSignature
    mandate: _ExactSignature
    verifier_epoch: str
    published_at: AwareDatetime
    authenticated_tenant_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    authenticated_cell_id: str | None = Field(default=None, exclude_if=lambda value: value is None)


class _IssuanceIndex(_StrictModel):
    record_id: str
    admission: _ExactSignature
    authenticated_tenant_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    authenticated_cell_id: str | None = Field(default=None, exclude_if=lambda value: value is None)


class _IssuanceTransaction(_StrictModel):
    """Immutable private intent that permits exact retry across issuance crashes."""

    schema_version: Literal["polisyos.governed_public_issuance_transaction.v1"] = (
        "polisyos.governed_public_issuance_transaction.v1"
    )
    record_id: str
    locator_sha256: str
    index_json: str


class _IssuanceCompletion(_StrictModel):
    """Immutable receipt tying one locator to its exact active read closure."""

    schema_version: Literal["polisyos.governed_public_issuance_completion.v1"] = (
        "polisyos.governed_public_issuance_completion.v1"
    )
    record_id: str
    transaction_sha256: str
    locator_sha256: str
    closure_sha256: str


class _GovernedIssuanceOperation(_StrictModel):
    """Durable exact intent reservation for a crash-recoverable publication."""

    schema_version: Literal["polisyos.governed_public_operation.v1"] = (
        "polisyos.governed_public_operation.v1"
    )
    idempotency_key_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    intent_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    publication_class: Literal["governed_public_record"]
    record_id: str = Field(pattern=r"^gpr_[A-Za-z0-9_-]{32}$")
    issued_at: AwareDatetime


def _sha256(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _document_version(document: dict[str, JsonValue]) -> Literal["v1", "v2"]:
    schema_version = document.get("schema_version")
    profile = document.get("profile")
    if type(schema_version) is not str or type(profile) is not str:
        raise GovernedPublicRecordError("public_document_schema_unsupported")
    identity = (schema_version, profile)
    versions = {
        ("polisyos.governed_public_document.v1", PUBLICATION_PROFILE_V1): "v1",
        ("polisyos.governed_public_document.v2", PUBLICATION_PROFILE_V2): "v2",
    }
    version = versions.get(identity)
    if version is None:
        raise GovernedPublicRecordError("public_document_schema_unsupported")
    return version


def _stored_schema_version(value: BaseModel | dict[str, object], name: str) -> str:
    """Select the CAS schema version from the artifact's typed projection version."""
    if isinstance(value, GovernedPublicRecord):
        return value.schema_version.rsplit(".", maxsplit=1)[1].removeprefix("v")
    if isinstance(value, PublicationMandateStatement):
        return value.schema_version.rsplit(".", maxsplit=1)[1].removeprefix("v")
    if isinstance(value, _PrivateAdmission):
        return value.schema_version.rsplit(".", maxsplit=1)[1].removeprefix("v")
    if isinstance(value, _PrivateDraft):
        return _document_version(value.public_document).removeprefix("v")
    if isinstance(value, dict) and name == _PRIVATE_DRAFT_KIND:
        document = value.get("public_document")
        if not isinstance(document, dict):
            raise GovernedPublicRecordError("public_document_schema_unsupported")
        return _document_version(document).removeprefix("v")
    return "1"


def _metadata(value: BaseModel) -> None:
    metadata = getattr(value, "metadata", {})
    if isinstance(value, AppendOnlyClaimLedger):
        if metadata and (
            set(metadata) != {"base_schema_version", "created_by_node_id"}
            or metadata["base_schema_version"] != "1.0"
            or (
                metadata["created_by_node_id"] is not None
                and type(metadata["created_by_node_id"]) is not str
            )
        ):
            raise GovernedPublicRecordError("source_metadata_profile_unsupported")
        if value.retention_policy and (
            set(value.retention_policy) != {"max_events"}
            or type(value.retention_policy["max_events"]) is not int
            or value.retention_policy["max_events"] <= 0
        ):
            raise GovernedPublicRecordError("source_retention_profile_unsupported")
    elif isinstance(value, ClaimLifecycleEvent) and metadata:
        fields = {"claim_type", "support_status", "publishability", "readiness_level"}
        if value.action is not ClaimLifecycleAction.CREATED or set(metadata) != fields:
            raise GovernedPublicRecordError("source_metadata_profile_unsupported")
        if not all(type(item) is str for item in metadata.values()):
            raise GovernedPublicRecordError("source_metadata_profile_unsupported")
    elif metadata:
        raise GovernedPublicRecordError("source_metadata_profile_unsupported")


def _source_leaves(
    value: BaseModel,
    *,
    version: Literal["v1", "v2"],
) -> tuple[dict[tuple[str | int, ...], str], dict[str, JsonValue]]:
    leaves: dict[tuple[str | int, ...], str] = {}
    reference_fields = _REFERENCE_FIELDS if version == "v1" else _REFERENCE_FIELDS_V2
    material_fields = _MATERIAL_FIELDS if version == "v1" else _MATERIAL_FIELDS_V2

    def walk(node: object, path: tuple[str | int, ...], reference: bool = False) -> None:
        if artifacts.is_artifact_id(node):
            if not reference:
                raise GovernedPublicRecordError("source_schema_profile_unsupported")
            leaves[path] = str(node)
        elif isinstance(node, BaseModel):
            cls = type(node)
            if cls not in reference_fields or set(cls.model_fields) != (
                reference_fields[cls] | material_fields[cls]
            ):
                raise GovernedPublicRecordError("source_schema_profile_unsupported")
            if (
                version == "v1"
                and isinstance(node, artifacts.ArtifactRef)
                and node.manifest_profile_sha256 is not None
            ):
                raise GovernedPublicRecordError("source_schema_profile_unsupported")
            _metadata(node)
            for field in cls.model_fields:
                walk(getattr(node, field), (*path, field), field in reference_fields[cls])
        elif isinstance(node, list):
            for index, child in enumerate(node):
                walk(child, (*path, index), reference)
        elif reference and node is not None:
            leaves[path] = str(node)

    walk(value, ())
    if (
        isinstance(value, AppendOnlyClaimLedger)
        and value.metadata.get("created_by_node_id") is not None
    ):
        leaves[("metadata", "created_by_node_id")] = value.metadata["created_by_node_id"]
    # Preserve the actual owner's raw JSON codec, including tagged timestamps,
    # omitted optional fields and dictionary membership. No lossy DTO dump.
    return leaves, json.loads(canon.to_canonical_bytes(value, canon.CanonSpec(forbid_floats=False)))


def _project(
    ledger: AppendOnlyClaimLedger,
    *,
    mapping: dict[str, str] | None = None,
    version: Literal["v1", "v2"] = "v2",
) -> tuple[dict[str, JsonValue], dict[str, str]]:
    leaves, raw = _source_leaves(ledger, version=version)
    originals = set(leaves.values())
    if mapping is None:
        mapping = {value: "gph_" + secrets.token_urlsafe(24) for value in sorted(originals)}
    if set(mapping) != originals or len(set(mapping.values())) != len(mapping):
        raise GovernedPublicRecordError("projection_relocation_invalid")
    for original, public in mapping.items():
        pattern = r"gph_[A-Za-z0-9_-]{32}"
        if re.fullmatch(pattern, public) is None or public in originals:
            raise GovernedPublicRecordError("projection_relocation_invalid")

    def transform(node: JsonValue, path: tuple[str | int, ...]) -> JsonValue:
        if path in leaves:
            return mapping[leaves[path]]
        if isinstance(node, dict):
            return {key: transform(child, (*path, key)) for key, child in node.items()}
        if isinstance(node, list):
            return [transform(child, (*path, index)) for index, child in enumerate(node)]
        if isinstance(node, str) and any(value and value in node for value in originals):
            raise GovernedPublicRecordError("source_reference_embedded_in_material")
        return node

    relocated = transform(raw, ())
    # The source model validates private references. The public encoding uses
    # handles, not pretend content hashes; the injective total transform retains
    # all field identities, membership, JSON types, relations and ordering.
    schema_version, profile = (
        ("polisyos.governed_public_document.v1", PUBLICATION_PROFILE_V1)
        if version == "v1"
        else ("polisyos.governed_public_document.v2", PUBLICATION_PROFILE_V2)
    )
    document: dict[str, JsonValue] = {
        "schema_version": schema_version,
        "profile": profile,
        "ledger": relocated,
        "permitted_uses": list(_USES),
        "denied_uses": list(_DENIED),
        "limitations": list(_LIMITATIONS),
    }
    return document, mapping


def _project_local_data(
    snapshot: PacketBoundClaimLedgerSnapshot,
    selection: LocalDataOnlyPublication,
    observation: LocalDataOnlyPublicationObservation,
    *,
    mapping: dict[str, str] | None,
) -> tuple[dict[str, JsonValue], dict[str, str]]:
    selected = [
        claim for claim in snapshot.ledger.current_claims if claim.claim_id == selection.claim_id
    ]
    visible = [
        row
        for row in snapshot.public_export.claims
        if row.claim_id == selection.claim_id and row.visible
    ]
    if len(selected) != 1 or len(visible) != 1:
        raise GovernedPublicRecordError("local_data_only_claim_not_public")
    claim = selected[0]
    exported = visible[0]
    if (
        claim.claim_type is not ClaimType.FACTUAL
        or exported.text != claim.text
        or claim.text != observation.data_claim
        or observation.comparison_ref not in claim.evidence_refs
        or snapshot.current_head_projection.claim_currentness != "current"
        or snapshot.current_head_projection.claim_bridge_pending
    ):
        raise GovernedPublicRecordError("local_data_only_claim_binding_invalid")

    run_id, claim_id = snapshot.ledger.run_id, claim.claim_id
    originals = {run_id, claim_id}
    if len(originals) != 2:
        raise GovernedPublicRecordError("local_data_only_claim_binding_invalid")
    if mapping is None:
        mapping = {value: "gph_" + secrets.token_urlsafe(24) for value in sorted(originals)}
    if (
        set(mapping) != originals
        or len(set(mapping.values())) != 2
        or any(
            re.fullmatch(r"gph_[A-Za-z0-9_-]{32}", handle) is None for handle in mapping.values()
        )
        or any(value in observation.data_claim for value in originals)
    ):
        raise GovernedPublicRecordError("projection_relocation_invalid")

    row: dict[str, JsonValue] = {
        "schema_version": "1.0",
        "claim_id": mapping[claim_id],
        "run_id": mapping[run_id],
        "claim_type": "factual",
        "text": observation.data_claim,
        "support_status": exported.support_status,
        "publishability": exported.publishability,
        "readiness_level": exported.readiness_level,
        "facet_refs": [],
        "obligation_refs": [],
        "concept_spine_refs": [],
        "authority_profile_refs": [],
        "baseline_refs": [],
        "alternative_refs": [],
        "comparison_refs": [],
        "method_need_preconditions": [],
        "evidence_refs": [],
        "counterevidence_refs": [],
        "source_attribution": [],
        "reviewer_refs": [],
        "blocked_reasons": [],
        "metadata": {},
    }
    return (
        {
            "schema_version": "polisyos.governed_public_document.v2",
            "profile": PUBLICATION_PROFILE_V2,
            "ledger": {
                "schema_version": "2.0",
                "run_id": mapping[run_id],
                "base_ledger_ref": None,
                "current_claims": [row],
                "events": [],
                "retention_policy": {},
                "metadata": {},
            },
            "permitted_uses": list(_USES),
            "denied_uses": list(_DENIED),
            "limitations": [
                "This isolated local test releases one checked observation.",
                "Counts describe the selected cohort and time. Policy authority is empty.",
                "Other claims, private fields and source identifiers are outside this view.",
            ],
            "local_data_only": {
                "schema_version": "polisyos.local_data_only_publication_view.v1",
                "scope": "isolated_local_test",
                "audience": "public",
                "authority": {"status": "empty", "authoritative_for": []},
                "classification_rule": "fg-39.local-data-only.v1",
                "valid_until": selection.valid_until.isoformat(),
                "omitted_fields": [
                    "unselected_claims",
                    "source_identifiers",
                    "protected_fields",
                    "policy_authority",
                ],
                "source": {
                    "status": "observed",
                    "completed_cases": observation.completed_cases,
                    "population_cases": observation.population_cases,
                    "registered_cases": observation.registered_cases,
                    "observed_through": observation.observed_through,
                    "coordinates": {
                        "district": observation.district,
                        "group": observation.group,
                        "channel": observation.channel,
                    },
                },
            },
        },
        mapping,
    )


class GovernedPublicRecordOwner:
    """Single source intake and issuance emission boundary for governed PUBLIC."""

    def __init__(
        self,
        *,
        store: artifacts.FileSystemCAS,
        claim_owner: ClaimLedgerOwnerPort,
        index_root: Path,
        slot: PublicationSigningSlot,
        custody_observation_reader: (
            Callable[[GovernedPublicCustodyBinding], GovernedPublicSignatureObservation | None]
            | None
        ) = None,
        local_data_only_views: tuple[LocalDataOnlyPublication, ...] = (),
        local_data_only_observer: (
            Callable[[LocalDataOnlyPublication], LocalDataOnlyPublicationObservation] | None
        ) = None,
    ) -> None:
        self.store = store
        self.claim_owner = claim_owner
        self.index_root = Path(index_root)
        self.slot = slot
        self._custody_observation_reader = custody_observation_reader
        self._local_data_only_views = {
            artifacts.artifact_ref_identity_key(view.decision_packet_ref): view
            for view in local_data_only_views
        }
        if len(self._local_data_only_views) != len(local_data_only_views) or bool(
            local_data_only_views
        ) != (local_data_only_observer is not None):
            raise ValueError("local_data_only_publication_configuration_invalid")
        self._local_data_only_observer = local_data_only_observer
        self.last_boundary_reads: tuple[GovernedPublicRecordBoundaryRead, ...] = ()
        register_public_reader = getattr(
            store,
            "_register_governed_public_read_owner",
            None,
        )
        self._public_read_owner_token = (
            register_public_reader() if callable(register_public_reader) else None
        )
        self._local_read_root_identity = (
            self._inspect_local_read_root() if self.local_data_only else None
        )
        # Production stays unavailable until deployment-root custody is independently
        # established. Tests may set this private marker only for a synthetic temp CAS.
        self._synthetic_public_read_root_custody_for_tests = False
        self._publisher_verifier, self._publisher_keys = self._trust(slot.publisher_trusted_keys)
        self._mandate_verifier, self._mandate_keys = self._trust(slot.mandate_trusted_keys)

    @property
    def local_data_only(self) -> bool:
        """Indicate that outward reads belong to the loopback test profile."""
        return bool(self._local_data_only_views)

    def _data_only_document(
        self,
        snapshot: PacketBoundClaimLedgerSnapshot,
        selection: LocalDataOnlyPublication,
        *,
        mapping: dict[str, str] | None = None,
    ) -> tuple[dict[str, JsonValue], dict[str, str]]:
        observer = self._local_data_only_observer
        if (
            observer is None
            or self._local_data_only_views.get(
                artifacts.artifact_ref_identity_key(snapshot.decision_packet_ref)
            )
            != selection
            or selection.run_id != snapshot.ledger.run_id
        ):
            raise GovernedPublicRecordError("local_data_only_publication_not_current")
        try:
            result = observer(selection)
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            raise GovernedPublicRecordError("local_data_only_eligibility_not_established") from exc
        if type(result) is not LocalDataOnlyPublicationObservation:
            raise GovernedPublicRecordError("local_data_only_eligibility_not_established")
        return _project_local_data(snapshot, selection, result, mapping=mapping)

    @staticmethod
    def _trust(
        keys: tuple[PublicationTrustedKey, ...],
    ) -> tuple[artifacts.Ed25519Verifier, dict[str, PublicationTrustedKey]]:
        verifier = artifacts.Ed25519Verifier(strict_identity=False)
        rows: dict[str, PublicationTrustedKey] = {}
        for row in keys:
            key_id = verifier.load_trusted_key_pem(row.public_key_pem, identity=row.issuer_id)
            if key_id in rows:
                raise ValueError("publication_duplicate_trust_key")
            rows[key_id] = row
        return verifier, rows

    def _put(self, value: BaseModel | dict[str, object], name: str) -> artifacts.ArtifactRef:
        options = artifacts.ArtifactWriteOptions(
            kind=name,
            media_type="application/json",
            schema=artifacts.SchemaInfo(name=name, version=_stored_schema_version(value, name)),
        )
        wire = (
            value.model_dump(mode="json", exclude_none=False)
            if isinstance(value, BaseModel)
            else value
        )
        if canon.to_canonical_bytes(wire, _PUBLICATION_CANON) != _bytes(wire):
            raise GovernedPublicRecordError("record_canonical_bytes_invalid")
        return self.store.put_json(wire, options, _PUBLICATION_CANON, return_selected_profile=True)

    def _read(
        self,
        ref: artifacts.ArtifactRef,
        cls: type[_T],
        name: str,
        *,
        allow_retained_private_draft: bool = False,
    ) -> _T:
        raw = self._raw(ref)
        manifest = self.store.get_manifest(ref)
        if allow_retained_private_draft and cls is _PrivateDraft and name == _PRIVATE_DRAFT_KIND:
            candidate = artifacts.read_core_json_artifact(
                self.store, ref, raw_payload_bytes=raw, allow_profile_absent=True
            )
            if candidate.status != "profile_absent_unqualified_candidate":
                raise GovernedPublicRecordError("record_canonical_bytes_invalid")
        else:
            raw = artifacts.read_core_json_artifact_bytes(self.store, ref, raw_payload_bytes=raw)
        # Decode the owner's wire schema from exact selected bytes, including literal tag objects.
        result = cls.model_validate_json(raw)
        if (
            manifest.kind != name
            or ref.kind != name
            or ref.media_type != "application/json"
            or manifest.artifact_schema
            != artifacts.SchemaInfo(name=name, version=_stored_schema_version(result, name))
        ):
            raise GovernedPublicRecordError("record_schema_invalid")
        if _bytes(result) != raw:
            raise GovernedPublicRecordError("record_canonical_bytes_invalid")
        return result

    def _raw(self, ref: artifacts.ArtifactRef) -> bytes:
        try:
            result = self.store.verify(ref)
            raw = self.store.get_bytes(ref)
            manifest = self.store.get_manifest(ref)
            if (
                not result.ok
                or _digest(raw) != str(ref.artifact_id)
                or manifest.artifact_id != ref.artifact_id
                or manifest.kind != ref.kind
                or manifest.media_type != ref.media_type
            ):
                raise ValueError("CAS binding invalid")
            return raw
        except artifacts.ArtifactOwnershipError as exc:
            if getattr(exc, "code", None) == "public_read_closure_not_established":
                raise GovernedPublicRecordError("public_read_closure_not_established") from exc
            raise GovernedPublicRecordError(
                "record_evidence_unavailable",
                reads=(
                    GovernedPublicRecordBoundaryRead(
                        operation="cas.verify_and_get_bytes",
                        selector=str(ref.artifact_id),
                        outcome="invalid",
                    ),
                ),
            ) from exc
        except (OSError, ValueError, KeyError) as exc:
            raise GovernedPublicRecordError(
                "record_evidence_unavailable",
                reads=(
                    GovernedPublicRecordBoundaryRead(
                        operation="cas.verify_and_get_bytes",
                        selector=str(ref.artifact_id),
                        outcome="invalid",
                    ),
                ),
            ) from exc

    def _capture(self, ref: artifacts.ArtifactRef) -> _ExactSignature:
        self._raw(ref)
        signature = self.store.get_signature_bytes(ref)
        return _ExactSignature(
            artifact_ref=ref,
            manifest_ref=self.store.put_bytes(
                self.store.get_manifest_bytes(ref),
                artifacts.ArtifactWriteOptions(
                    kind="scientist.publication.exact_manifest", media_type="application/json"
                ),
            ),
            signature_ref=self.store.put_bytes(
                signature,
                artifacts.ArtifactWriteOptions(
                    kind="scientist.publication.exact_signature", media_type="application/json"
                ),
            ),
        )

    def _signed(
        self,
        evidence: _ExactSignature,
        cls: type[_T],
        name: str,
        *,
        mandate: bool = False,
        historical: bool = False,
    ) -> tuple[_T, PublicationTrustedKey]:
        value = self._read(evidence.artifact_ref, cls, name)
        raw = self._raw(evidence.artifact_ref)
        manifest = self._raw(evidence.manifest_ref)
        sig_raw = self._raw(evidence.signature_ref)
        if manifest != self.store.get_manifest_bytes(
            evidence.artifact_ref
        ) or sig_raw != self.store.get_signature_bytes(evidence.artifact_ref):
            raise GovernedPublicRecordError("record_exact_signature_evidence_changed")
        signature = artifacts.DetachedSignature.model_validate_json(sig_raw)
        verifier = self._mandate_verifier if mandate else self._publisher_verifier
        keys = self._mandate_keys if mandate else self._publisher_keys
        row = keys.get(signature.key_id)
        if row is None:
            raise GovernedPublicRecordError("record_key_untrusted")
        issuer_field, key_field = (
            ("authority_issuer_id", "authority_key_id")
            if mandate
            else ("issuer_id", "signing_key_id")
        )
        purpose = MANDATE_PURPOSE if mandate else PUBLICATION_PURPOSE
        if (
            getattr(value, issuer_field) != row.issuer_id
            or getattr(value, key_field) != signature.key_id
            or value.purpose != purpose
            or purpose not in row.purposes
        ):
            raise GovernedPublicRecordError("record_issuer_purpose_untrusted")
        if not verifier.verify(
            evidence.artifact_ref.artifact_id, raw, manifest, signature, strict_identity=False
        ).ok:
            raise GovernedPublicRecordError("record_signature_invalid")
        if row.revoked and not historical:
            raise GovernedPublicRecordError("record_key_revoked")
        return value, row

    @staticmethod
    def _atomic_new(path: Path, raw: bytes) -> None:
        missing_directories: list[Path] = []
        ancestor = path.parent
        while not ancestor.exists():
            missing_directories.append(ancestor)
            parent = ancestor.parent
            if parent == ancestor:
                raise OSError("issuance_path_has_no_existing_ancestor")
            ancestor = parent
        path.parent.mkdir(parents=True, exist_ok=True)
        for directory in reversed(missing_directories):
            parent_fd = os.open(directory.parent, os.O_RDONLY)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
        descriptor, temporary_name = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.link(temporary, path)
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _read_regular_file(path: Path, *, code: str) -> bytes:
        if path.is_symlink() or not path.is_file():
            raise GovernedPublicRecordError(code)
        try:
            return path.read_bytes()
        except OSError as exc:
            raise GovernedPublicRecordError(code) from exc

    @staticmethod
    def _publish_immutable(
        path: Path,
        raw: bytes,
        *,
        code: str,
        existing_reader: Callable[[Path, str], bytes] | None = None,
    ) -> None:
        try:
            GovernedPublicRecordOwner._atomic_new(path, raw)
        except FileExistsError:
            existing = (
                existing_reader(path, code)
                if existing_reader is not None
                else GovernedPublicRecordOwner._read_regular_file(path, code=code)
            )
            if existing != raw:
                raise GovernedPublicRecordError(code)

    def _refusal_scope(
        self, decision_id: str, decision_packet_ref: artifacts.ArtifactRef
    ) -> tuple[str, Path]:
        tenant_id = get_current_tenant_id_or_none()
        cell_id = get_current_cell_id()
        if not tenant_id or not cell_id:
            raise GovernedPublicRecordError("publication_refusal_scope_not_established")
        try:
            manifest, _ = artifacts.read_core_manifest_profile(self.store, decision_packet_ref)
        except (CanonicalProfileRefusalError, artifacts.ArtifactOwnershipError, OSError) as exc:
            raise GovernedPublicRecordError("publication_refusal_packet_unavailable") from exc
        exact_packet_ref = artifacts.artifact_ref_for_manifest(manifest)
        scope_digest = _digest(
            _bytes(
                {
                    "tenant_id": tenant_id,
                    "cell_id": cell_id,
                    "decision_id": decision_id,
                    "packet_identity": artifacts.artifact_ref_identity_key(exact_packet_ref),
                    "purpose": "governed_public_issuance_refusal",
                }
            )
        ).removeprefix("sha256:")
        directory = self.index_root / "refusals" / scope_digest
        self._validate_owner_directories((self.index_root, directory.parent, directory))
        return scope_digest, directory

    def record_issuance_refusal(
        self,
        *,
        decision_id: str,
        decision_packet_ref: artifacts.ArtifactRef,
        observed_at: datetime,
        reason_code: str,
    ) -> None:
        """Persist one actual issuance refusal in the established operator scope."""
        scope_digest, directory = self._refusal_scope(decision_id, decision_packet_ref)
        try:
            event = _PrivateIssuanceRefusal(
                scope_digest=scope_digest,
                nonce=secrets.token_hex(16),
                observed_at=observed_at,
                reason_code=reason_code,
            )
            raw = _bytes(event)
            filename = _digest(raw).removeprefix("sha256:") + ".json"
            self._publish_immutable(directory / filename, raw, code="publication_refusal_invalid")
        except (OSError, ValueError) as exc:
            raise GovernedPublicRecordError("publication_refusal_storage_unavailable") from exc

    def read_issuance_refusals(
        self, *, decision_id: str, decision_packet_ref: artifacts.ArtifactRef
    ) -> tuple[GovernedPublicIssuanceRefusal, ...]:
        """Reopen owner observations for the current tenant, cell, run and packet view."""
        scope_digest, directory = self._refusal_scope(decision_id, decision_packet_ref)
        try:
            paths = tuple(directory.iterdir())
        except FileNotFoundError:
            return ()
        except OSError as exc:
            raise GovernedPublicRecordError("publication_refusal_storage_unavailable") from exc
        try:
            rows = []
            for path in paths:
                if path.suffix != ".json":
                    continue
                raw = self._read_regular_file(path, code="publication_refusal_invalid")
                digest = _digest(raw).removeprefix("sha256:")
                event = _PrivateIssuanceRefusal.model_validate_json(raw)
                if (
                    path.stem != digest
                    or event.scope_digest != scope_digest
                    or raw != _bytes(event)
                ):
                    raise GovernedPublicRecordError("publication_refusal_invalid")
                rows.append(
                    GovernedPublicIssuanceRefusal(
                        event_id="refusal_" + digest,
                        observed_at=event.observed_at,
                        reason_code=event.reason_code,
                    )
                )
        except (OSError, ValueError) as exc:
            raise GovernedPublicRecordError("publication_refusal_storage_unavailable") from exc
        return tuple(sorted(rows, key=lambda row: (row.observed_at, row.event_id)))

    def _inspect_local_read_root(self) -> tuple[int, int] | None:
        """Identify the private filesystem root of the configured local stand."""
        root = getattr(self.store, "root", None)
        current_uid = getattr(os, "geteuid", None)
        if not isinstance(root, Path) or not callable(current_uid):
            return None
        if not root.is_absolute() or self.index_root != root / "runtime/governed-public-record":
            return None
        try:
            metadata = root.lstat()
            if (
                not stat.S_ISDIR(metadata.st_mode)
                or metadata.st_uid != current_uid()
                or stat.S_IMODE(metadata.st_mode) & 0o077
                or root.resolve(strict=True) != root
                or self.index_root.resolve() != self.index_root
            ):
                return None
        except (OSError, RuntimeError):
            return None
        return metadata.st_dev, metadata.st_ino

    def _require_public_read_root_custody(self) -> None:
        """Require fresh custody of the isolated root or the legacy test fixture."""
        if self.local_data_only:
            if (
                self._local_read_root_identity is None
                or self._inspect_local_read_root() != self._local_read_root_identity
            ):
                raise GovernedPublicRecordError("public_read_root_custody_not_established")
        elif not self._synthetic_public_read_root_custody_for_tests:
            raise GovernedPublicRecordError("public_read_root_custody_not_established")
        if self._public_read_owner_token is None:
            raise GovernedPublicRecordError("public_read_closure_store_unsupported")

    def _validate_owner_directory_set(self) -> None:
        """Reject symlinked or non-directory paths in the owner-controlled index tree.

        The check covers the configured owner root and every directory directly
        containing issuance transactions, completions, or public locators. The
        configured parent outside ``index_root`` remains a runtime custody input.
        """
        self._validate_owner_directories(
            (
                self.index_root,
                self.index_root / "transactions",
                self.index_root / "completions",
                self.index_root / "issued",
                self.index_root / "operations",
            )
        )

    @staticmethod
    def _validate_owner_directories(directories: tuple[Path, ...]) -> None:
        for directory in directories:
            try:
                mode = directory.lstat().st_mode
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise GovernedPublicRecordError("issuance_owner_directory_invalid") from exc
            if not stat.S_ISDIR(mode):
                raise GovernedPublicRecordError("issuance_owner_directory_invalid")

    def _issuance_transaction_path(self, record_id: str) -> Path:
        return self.index_root / "transactions" / (record_id + ".json")

    def _issuance_completion_path(self, record_id: str) -> Path:
        return self.index_root / "completions" / (record_id + ".json")

    def _reserve_publication_operation(
        self,
        *,
        idempotency_key: str,
        authenticated_subject: str,
        authenticated_tenant_id: str,
        decision_id: str,
        decision_packet_ref: artifacts.ArtifactRef,
        candidate: GovernedPublicRecordDraft,
        publication_class: Literal["governed_public_record"],
        issued_at: datetime,
    ) -> _GovernedIssuanceOperation:
        """Bind one key to the exact actor, head, projection, mandate and record ID."""
        if (
            type(idempotency_key) is not str
            or _OPERATION_KEY.fullmatch(idempotency_key) is None
            or not authenticated_subject
            or authenticated_subject != authenticated_subject.strip()
            or not authenticated_tenant_id
            or authenticated_tenant_id != authenticated_tenant_id.strip()
            or not decision_id
            or publication_class != PUBLICATION_PURPOSE
        ):
            raise GovernedPublicRecordError("publication_idempotency_key_invalid")
        draft = self._read(candidate.candidate_ref, _PrivateDraft, _PRIVATE_DRAFT_KIND)
        key_digest = hashlib.sha256(idempotency_key.encode("ascii")).hexdigest()
        intent_sha256 = _digest(
            _bytes(
                {
                    "authenticated_subject": authenticated_subject,
                    "authenticated_tenant_id": authenticated_tenant_id,
                    "decision_id": decision_id,
                    "publication_class": publication_class,
                    "decision_packet_ref": artifacts.artifact_ref_identity_key(decision_packet_ref),
                    "candidate_ref": artifacts.artifact_ref_identity_key(candidate.candidate_ref),
                    "head_ref": artifacts.artifact_ref_identity_key(draft.snapshot.head.head_ref),
                    "ledger_ref": artifacts.artifact_ref_identity_key(
                        draft.snapshot.head.statement.ledger_artifact_ref
                    ),
                    "public_document_digest": candidate.public_document_digest,
                    "mandate_ref": (
                        None
                        if self.slot.mandate_ref is None
                        else artifacts.artifact_ref_identity_key(self.slot.mandate_ref)
                    ),
                    "verifier_epoch": self.slot.verifier_epoch,
                }
            )
        )
        operation = _GovernedIssuanceOperation(
            idempotency_key_sha256=key_digest,
            intent_sha256=intent_sha256,
            publication_class=publication_class,
            record_id="gpr_" + secrets.token_urlsafe(24),
            issued_at=issued_at,
        )
        path = self.index_root / "operations" / (key_digest + ".json")
        raw = _bytes(operation)
        try:
            self._atomic_new(path, raw)
            return operation
        except FileExistsError:
            existing_raw = self._read_regular_file(path, code="publication_operation_invalid")
            try:
                existing = _GovernedIssuanceOperation.model_validate_json(existing_raw)
            except (ValueError, TypeError) as exc:
                raise GovernedPublicRecordError("publication_operation_invalid") from exc
            if (
                existing.idempotency_key_sha256 != key_digest
                or existing.intent_sha256 != intent_sha256
                or existing.publication_class != publication_class
            ):
                raise GovernedPublicRecordError("publication_idempotency_conflict")
            return existing

    def _persist_issuance_transaction(
        self, index_raw: bytes
    ) -> tuple[_IssuanceTransaction, bytes, _IssuanceIndex]:
        self._validate_owner_directory_set()
        try:
            index = _IssuanceIndex.model_validate_json(index_raw)
        except (ValueError, TypeError) as exc:
            raise GovernedPublicRecordError("issuance_index_invalid") from exc
        if _ID.fullmatch(index.record_id) is None:
            raise GovernedPublicRecordError("issuance_index_invalid")
        transaction = _IssuanceTransaction(
            record_id=index.record_id,
            locator_sha256=_sha256(index_raw),
            index_json=index_raw.decode("utf-8"),
        )
        transaction_raw = _bytes(transaction)
        self._publish_immutable(
            self._issuance_transaction_path(index.record_id),
            transaction_raw,
            code="issuance_transaction_conflict",
        )
        return transaction, transaction_raw, index

    def _load_issuance_transaction(
        self, path: Path
    ) -> tuple[_IssuanceTransaction, bytes, bytes, _IssuanceIndex]:
        if path.suffix != ".json" or _ID.fullmatch(path.stem) is None:
            raise GovernedPublicRecordError("issuance_transaction_invalid")
        raw = self._read_regular_file(path, code="issuance_transaction_invalid")
        try:
            transaction = _IssuanceTransaction.model_validate_json(raw)
            index_raw = transaction.index_json.encode("utf-8")
            index = _IssuanceIndex.model_validate_json(index_raw)
        except (ValueError, TypeError, UnicodeError) as exc:
            raise GovernedPublicRecordError("issuance_transaction_invalid") from exc
        if (
            transaction.record_id != path.stem
            or transaction.record_id != index.record_id
            or _ID.fullmatch(transaction.record_id) is None
            or transaction.locator_sha256 != _sha256(index_raw)
        ):
            raise GovernedPublicRecordError("issuance_transaction_binding_invalid")
        return transaction, raw, index_raw, index

    def _record_and_replay_public_read_closure(self, index: _IssuanceIndex) -> dict[str, object]:
        """Derive a closure from successful exact owner reads, then replay it."""
        capture_read_set = getattr(self.store, "_capture_public_read_set", None)
        record_closure = getattr(self.store, "_record_governed_public_read_closure", None)
        authorize_read = getattr(self.store, "_authorize_governed_public_read", None)
        if not all(callable(item) for item in (capture_read_set, record_closure, authorize_read)):
            raise GovernedPublicRecordError("public_read_closure_store_unsupported")
        with capture_read_set() as observed:
            self._resolve_index(index)
        closure = record_closure(
            index.record_id,
            observed,
            owner_token=self._public_read_owner_token,
        )
        try:
            with authorize_read(index.record_id, owner_token=self._public_read_owner_token):
                with capture_read_set() as replayed:
                    self._resolve_index(index)
        except artifacts.ArtifactOwnershipError as exc:
            code = getattr(exc, "code", None)
            if code is not None:
                raise GovernedPublicRecordError(str(code)) from exc
            raise
        if frozenset(observed.operation_refs) != frozenset(replayed.operation_refs):
            raise GovernedPublicRecordError("public_read_closure_owner_readset_mismatch")
        return closure

    def _public_read_closure_is_revoked(self, record_id: str) -> bool:
        """Return whether the owner index has terminally withdrawn this closure."""
        closure = self.store._ownership_index._get_public_read_closure(record_id)
        return closure is not None and closure["status"] == "revoked"

    def _record_issued_index_boundary_read(
        self,
        boundary_reads: list[GovernedPublicRecordBoundaryRead],
        path: Path,
        *,
        operation: Literal["issued_index.lstat", "issued_index.read_bytes"],
        outcome: Literal["read", "absent", "invalid"],
    ) -> None:
        boundary_reads.append(
            GovernedPublicRecordBoundaryRead(
                operation=operation,
                selector=str(path),
                outcome=outcome,
                unresolved_by_construction=(
                    "unselected_index_extensions",
                    "other_owner_stores",
                    "unregistered_external_publications",
                ),
            )
        )
        self.last_boundary_reads = tuple(boundary_reads)

    def _classify_issued_index_locator(
        self,
        path: Path,
        *,
        boundary_reads: list[GovernedPublicRecordBoundaryRead],
    ) -> Literal["regular", "absent", "invalid"]:
        """Classify one locator without converting inspection failures into absence."""
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            self._record_issued_index_boundary_read(
                boundary_reads, path, operation="issued_index.lstat", outcome="absent"
            )
            return "absent"
        except OSError:
            self._record_issued_index_boundary_read(
                boundary_reads, path, operation="issued_index.lstat", outcome="invalid"
            )
            return "invalid"
        if not stat.S_ISREG(metadata.st_mode):
            self._record_issued_index_boundary_read(
                boundary_reads, path, operation="issued_index.lstat", outcome="invalid"
            )
            return "invalid"
        self._record_issued_index_boundary_read(
            boundary_reads, path, operation="issued_index.lstat", outcome="read"
        )
        return "regular"

    def _read_issued_index_bytes(
        self,
        path: Path,
        *,
        code: str,
        boundary_reads: list[GovernedPublicRecordBoundaryRead],
    ) -> bytes:
        """Read a previously classified regular locator and record actual I/O."""
        try:
            raw = path.read_bytes()
        except OSError as exc:
            self._record_issued_index_boundary_read(
                boundary_reads, path, operation="issued_index.read_bytes", outcome="invalid"
            )
            raise GovernedPublicRecordError(code) from exc
        self._record_issued_index_boundary_read(
            boundary_reads, path, operation="issued_index.read_bytes", outcome="read"
        )
        return raw

    def _complete_issuance_transaction(
        self,
        transaction: _IssuanceTransaction,
        transaction_raw: bytes,
        index_raw: bytes,
        index: _IssuanceIndex,
        *,
        boundary_reads: list[GovernedPublicRecordBoundaryRead],
    ) -> None:
        """Replay exact source, persist closure, publish locator, and append completion."""
        self._validate_owner_directory_set()
        if self._public_read_closure_is_revoked(index.record_id):
            raise GovernedPublicRecordError("public_read_closure_not_established")
        locator_path = self.index_root / "issued" / (index.record_id + ".json")
        locator_state = self._classify_issued_index_locator(
            locator_path, boundary_reads=boundary_reads
        )
        if locator_state == "invalid":
            raise GovernedPublicRecordError("issuance_index_invalid")
        if locator_state == "regular":
            existing = self._read_issued_index_bytes(
                locator_path,
                code="issuance_index_invalid",
                boundary_reads=boundary_reads,
            )
            if existing != index_raw:
                raise GovernedPublicRecordError("issuance_transaction_locator_conflict")

        closure = self._record_and_replay_public_read_closure(index)
        if closure.get("status") != "active" or closure.get("record_id") != index.record_id:
            raise GovernedPublicRecordError("public_read_closure_not_established")

        # The public locator is the visibility boundary. It follows the durable
        # closure and its exact owner-authorized replay, never the other way round.
        # Remember the first lstat result: if it was absent, attempt atomic
        # publication unconditionally so FileExistsError must read and compare
        # any locator another writer created during closure replay.
        if locator_state == "absent":

            def read_existing_locator(path: Path, code: str) -> bytes:
                state = self._classify_issued_index_locator(path, boundary_reads=boundary_reads)
                if state != "regular":
                    raise GovernedPublicRecordError(code)
                return self._read_issued_index_bytes(path, code=code, boundary_reads=boundary_reads)

            self._publish_immutable(
                locator_path,
                index_raw,
                code="issuance_transaction_locator_conflict",
                existing_reader=read_existing_locator,
            )

        current_closure = self.store._ownership_index._get_public_read_closure(index.record_id)
        if current_closure != closure:
            raise GovernedPublicRecordError("public_read_closure_changed_during_issuance")
        completion = _IssuanceCompletion(
            record_id=index.record_id,
            transaction_sha256=_sha256(transaction_raw),
            locator_sha256=transaction.locator_sha256,
            closure_sha256=_sha256(_bytes(current_closure)),
        )
        self._publish_immutable(
            self._issuance_completion_path(index.record_id),
            _bytes(completion),
            code="issuance_completion_conflict",
        )

    def reconcile_public_read_closures(self) -> tuple[str, ...]:
        """Privately close retained exact issuance and retry interrupted transitions.

        This is an owner maintenance operation. Public verification never calls it.
        The only positive root-custody setting in this finite slice is synthetic
        test setup; production remains not established until an appointment exists.
        """
        self.last_boundary_reads = ()
        self._require_public_read_root_custody()
        self._validate_owner_directory_set()
        reads: list[GovernedPublicRecordBoundaryRead] = []
        transactions_dir = self.index_root / "transactions"
        transaction_paths: dict[str, Path] = {}
        if transactions_dir.exists():
            if transactions_dir.is_symlink() or not transactions_dir.is_dir():
                raise GovernedPublicRecordError("issuance_transaction_inventory_invalid")
            for path in transactions_dir.iterdir():
                if path.name.startswith(".pending-"):
                    continue
                if path.suffix != ".json" or _ID.fullmatch(path.stem) is None:
                    raise GovernedPublicRecordError("issuance_transaction_inventory_invalid")
                if path.is_symlink() or not path.is_file():
                    raise GovernedPublicRecordError("issuance_transaction_inventory_invalid")
                transaction_paths[path.stem] = path
        reads.append(
            GovernedPublicRecordBoundaryRead(
                operation="issuance_transaction.iterdir",
                selector=str(transactions_dir),
                outcome="read" if transactions_dir.exists() else "absent",
                unresolved_by_construction=(
                    "other_owner_stores",
                    "unregistered_external_publications",
                ),
            )
        )
        self.last_boundary_reads = tuple(reads)

        completions_dir = self.index_root / "completions"
        if completions_dir.exists():
            if completions_dir.is_symlink() or not completions_dir.is_dir():
                raise GovernedPublicRecordError("issuance_completion_inventory_invalid")
            for path in completions_dir.iterdir():
                if path.name.startswith(".pending-"):
                    continue
                if (
                    path.suffix != ".json"
                    or _ID.fullmatch(path.stem) is None
                    or path.is_symlink()
                    or not path.is_file()
                    or path.stem not in transaction_paths
                ):
                    raise GovernedPublicRecordError("issuance_completion_inventory_invalid")

        completed_ids: set[str] = set()
        for record_id, path in sorted(transaction_paths.items()):
            transaction, transaction_raw, index_raw, index = self._load_issuance_transaction(path)
            if self._public_read_closure_is_revoked(record_id):
                reads.append(
                    GovernedPublicRecordBoundaryRead(
                        operation="public_read_closure.reconcile",
                        selector=record_id,
                        outcome="read",
                        unresolved_by_construction=(
                            "other_owner_stores",
                            "unregistered_external_publications",
                        ),
                    )
                )
                self.last_boundary_reads = tuple(reads)
                continue
            self._complete_issuance_transaction(
                transaction,
                transaction_raw,
                index_raw,
                index,
                boundary_reads=reads,
            )
            completed_ids.add(record_id)
            reads.append(
                GovernedPublicRecordBoundaryRead(
                    operation="public_read_closure.reconcile",
                    selector=record_id,
                    outcome="read",
                    unresolved_by_construction=(
                        "other_owner_stores",
                        "unregistered_external_publications",
                    ),
                )
            )
            self.last_boundary_reads = tuple(reads)

        issued_dir = self.index_root / "issued"
        if issued_dir.exists():
            if issued_dir.is_symlink() or not issued_dir.is_dir():
                raise GovernedPublicRecordError("issuance_index_invalid")
        reads.append(
            GovernedPublicRecordBoundaryRead(
                operation="issued_index.iterdir",
                selector=str(issued_dir),
                outcome="read" if issued_dir.exists() else "absent",
                unresolved_by_construction=(
                    "unselected_index_extensions",
                    "other_owner_stores",
                    "unregistered_external_publications",
                ),
            )
        )
        self.last_boundary_reads = tuple(reads)
        if issued_dir.exists():
            for path in sorted(issued_dir.iterdir()):
                if path.name.startswith(".pending-"):
                    continue
                if path.suffix != ".json" or _ID.fullmatch(path.stem) is None:
                    raise GovernedPublicRecordError("issuance_index_invalid")
                if path.stem in transaction_paths:
                    continue
                locator_state = self._classify_issued_index_locator(path, boundary_reads=reads)
                if locator_state != "regular":
                    raise GovernedPublicRecordError("issuance_index_invalid")
                index_raw = self._read_issued_index_bytes(
                    path, code="issuance_index_invalid", boundary_reads=reads
                )
                try:
                    index = _IssuanceIndex.model_validate_json(index_raw)
                except (ValueError, TypeError) as exc:
                    raise GovernedPublicRecordError("issuance_index_invalid") from exc
                if index.record_id != path.stem:
                    raise GovernedPublicRecordError("issuance_index_invalid")
                if self._public_read_closure_is_revoked(index.record_id):
                    reads.append(
                        GovernedPublicRecordBoundaryRead(
                            operation="public_read_closure.reconcile",
                            selector=index.record_id,
                            outcome="read",
                            unresolved_by_construction=(
                                "other_owner_stores",
                                "unregistered_external_publications",
                            ),
                        )
                    )
                    self.last_boundary_reads = tuple(reads)
                    continue
                # Validate the historical record before persisting an intent for it.
                with self.store._capture_public_read_set():
                    self._resolve_index(index)
                transaction, transaction_raw, parsed_index = self._persist_issuance_transaction(
                    index_raw
                )
                self._complete_issuance_transaction(
                    transaction,
                    transaction_raw,
                    index_raw,
                    parsed_index,
                    boundary_reads=reads,
                )
                completed_ids.add(index.record_id)
                reads.append(
                    GovernedPublicRecordBoundaryRead(
                        operation="public_read_closure.reconcile",
                        selector=index.record_id,
                        outcome="read",
                        unresolved_by_construction=(
                            "other_owner_stores",
                            "unregistered_external_publications",
                        ),
                    )
                )
                self.last_boundary_reads = tuple(reads)
        return tuple(sorted(completed_ids))

    def prepare(
        self,
        *,
        decision_id: str,
        decision_packet_ref: artifacts.ArtifactRef,
        issued_at: datetime,
    ) -> GovernedPublicRecordDraft:
        """Persist a private exact candidate; never write a public issuance index."""
        try:
            return self._prepare(
                decision_id=decision_id,
                decision_packet_ref=decision_packet_ref,
                issued_at=issued_at,
            )
        except GovernedPublicRecordError:
            raise
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise GovernedPublicRecordError(
                "publication_preparation_invalid", reads=self.last_boundary_reads
            ) from exc

    def _prepare(
        self,
        *,
        decision_id: str,
        decision_packet_ref: artifacts.ArtifactRef,
        issued_at: datetime,
    ) -> GovernedPublicRecordDraft:
        if issued_at.tzinfo is None:
            raise GovernedPublicRecordError("publication_time_invalid")
        local = self._local_data_only_views.get(
            artifacts.artifact_ref_identity_key(decision_packet_ref)
        )
        if self.local_data_only and (
            local is None
            or local.run_id != decision_id
            or local.tenant_id != get_current_tenant_id_or_none()
            or local.cell_id != get_current_cell_id()
            or issued_at >= local.valid_until
        ):
            raise GovernedPublicRecordError("local_data_only_publication_not_current")
        snapshot = self.claim_owner.resolve_current_for_packet(
            decision_packet_ref=decision_packet_ref
        )
        self.last_boundary_reads = (
            GovernedPublicRecordBoundaryRead(
                operation="claim_owner.resolve_current_for_packet",
                selector=str(decision_packet_ref.artifact_id),
                outcome="read",
            ),
        )
        if type(snapshot) is not PacketBoundClaimLedgerSnapshot:
            raise GovernedPublicRecordError(
                "source_owner_not_admitted",
                reads=(
                    GovernedPublicRecordBoundaryRead(
                        operation="claim_owner.resolve_current_for_packet",
                        selector=str(decision_packet_ref.artifact_id),
                        outcome="unknown",
                    ),
                ),
            )
        if (
            snapshot.ledger.run_id != decision_id
            or snapshot.decision_packet_ref != decision_packet_ref
        ):
            raise GovernedPublicRecordError("source_scope_mismatch")
        self._historical_source(snapshot, local=local)
        cache_identity: dict[str, object] = {
            "packet": str(decision_packet_ref.artifact_id),
            "head": str(snapshot.head.head_ref.artifact_id),
            "profile": PUBLICATION_PROFILE,
        }
        if local is None:
            self._eligible(snapshot)
        else:
            cache_identity["local_data_only"] = local.model_dump(mode="json")
        key = _digest(_bytes(cache_identity)).split(":")[1]
        cache_path = self.index_root / "drafts" / (key + ".json")
        ref = None
        retained_unprofiled = False
        if cache_path.exists():
            cached_ref = artifacts.ArtifactRef.model_validate_json(cache_path.read_bytes())
            manifest, declaration = artifacts.read_core_manifest_profile(
                self.store, cached_ref, allow_profile_absent=True
            )
            ref = artifacts.artifact_ref_for_manifest(manifest)
            retained_unprofiled = declaration.status == "absent"
            draft = self._read(
                ref,
                _PrivateDraft,
                _PRIVATE_DRAFT_KIND,
                allow_retained_private_draft=retained_unprofiled,
            )
            if draft.snapshot != snapshot or draft.local_data_only != local:
                raise GovernedPublicRecordError("source_changed_since_preparation")
        else:
            public_document, relocation = (
                _project(snapshot.ledger)
                if local is None
                else self._data_only_document(snapshot, local)
            )
            draft = _PrivateDraft(
                snapshot=snapshot,
                prepared_at=issued_at,
                original_decision_id=decision_id,
                relocation=relocation,
                public_document=public_document,
                public_document_digest=_digest(_bytes(public_document)),
                local_data_only=local,
            )
        self._validate_draft(draft)
        if ref is None:
            ref = self._put(draft, _PRIVATE_DRAFT_KIND)
            try:
                self._atomic_new(cache_path, _bytes(ref))
            except FileExistsError:
                return self.prepare(
                    decision_id=decision_id,
                    decision_packet_ref=decision_packet_ref,
                    issued_at=issued_at,
                )
        elif retained_unprofiled:
            # Retain the historical cache ref and select a declared view of its exact bytes.
            declared_ref = self._put(draft, _PRIVATE_DRAFT_KIND)
            if declared_ref.artifact_id != ref.artifact_id:
                raise GovernedPublicRecordError("record_canonical_bytes_invalid")
            ref = declared_ref
        return GovernedPublicRecordDraft(
            candidate_ref=ref,
            public_document=draft.public_document,
            public_document_digest=draft.public_document_digest,
        )

    @staticmethod
    def _eligible(snapshot: PacketBoundClaimLedgerSnapshot) -> None:
        claims = snapshot.ledger.current_claims
        exported = snapshot.public_export
        if (
            not claims
            or exported.audience is not ClaimExportAudience.PUBLIC
            or [item.claim_id for item in exported.claims] != [item.claim_id for item in claims]
            or any(not item.visible or not item.text.strip() for item in exported.claims)
            or exported.omitted_claim_ids
            or snapshot.current_head_projection.claim_currentness != "current"
            or snapshot.current_head_projection.claim_bridge_pending
        ):
            raise GovernedPublicRecordError("source_not_wholly_public_eligible")

    def _historical_source(
        self,
        snapshot: PacketBoundClaimLedgerSnapshot,
        *,
        local: LocalDataOnlyPublication | None = None,
    ) -> AppendOnlyClaimLedger:
        ledger = (
            self.claim_owner.verify_historical_packet_snapshot(snapshot=snapshot)
            if local is None
            else self.claim_owner.verify_historical_packet_snapshot(
                snapshot=snapshot, selected_public_claim_ids=(local.claim_id,)
            )
        )
        if type(ledger) is not AppendOnlyClaimLedger:
            raise GovernedPublicRecordError(
                "claim_historical_transition_profile_unsupported"
                if ledger.code == "claim_historical_transition_profile_unsupported"
                else "historical_source_admission_not_established",
                reads=(
                    GovernedPublicRecordBoundaryRead(
                        operation="claim_owner.verify_historical_packet_snapshot",
                        selector=str(snapshot.head.head_ref.artifact_id),
                        outcome="invalid",
                    ),
                ),
            )
        return ledger

    def _validate_draft(self, draft: _PrivateDraft) -> None:
        snapshot = draft.snapshot
        ledger = self._historical_source(snapshot, local=draft.local_data_only)
        if ledger.run_id != draft.original_decision_id or any(
            not claim.text.strip() for claim in ledger.current_claims
        ):
            raise GovernedPublicRecordError("source_scope_or_content_invalid")
        for ref in (
            snapshot.decision_packet_ref,
            snapshot.head.head_ref,
            snapshot.head.statement.root_receipt_ref,
            snapshot.head.statement.issuance_verifier_receipt_ref,
        ):
            self._raw(ref)
        stored_ledger = _load_append_only_claim_ledger(
            self.store, snapshot.head.statement.ledger_artifact_ref
        )
        if ledger != snapshot.ledger or stored_ledger != ledger:
            raise GovernedPublicRecordError("source_ledger_binding_invalid")
        version = _document_version(draft.public_document)
        if draft.local_data_only is None:
            if self.local_data_only:
                raise GovernedPublicRecordError("local_data_only_publication_not_current")
            public_document, _ = _project(ledger, mapping=draft.relocation, version=version)
        else:
            public_document, _ = self._data_only_document(
                snapshot, draft.local_data_only, mapping=draft.relocation
            )
        if (
            public_document != draft.public_document
            or _digest(_bytes(public_document)) != draft.public_document_digest
        ):
            raise GovernedPublicRecordError("projection_complete_transform_mismatch")

    def _mandate_binding(
        self,
        mandate: PublicationMandateStatement,
        draft: _PrivateDraft,
        record: GovernedPublicRecord,
    ) -> None:
        snapshot = draft.snapshot
        projection_version = _document_version(draft.public_document)
        mandate_version = mandate.schema_version.rsplit(".", maxsplit=1)[1]
        local = draft.local_data_only
        if mandate_version == "v3":
            version_matches = (
                mandate.profile == draft.public_document["profile"]
                and mandate.rule_version == PUBLICATION_RULE_V3
                and record.schema_version == f"polisyos.governed_public_record.{projection_version}"
                and record.rule_version == f"governed-public-record.{projection_version}"
                and mandate.legal_applicability_evidence is not None
            )
        else:
            version_matches = (
                mandate.schema_version == f"polisyos.publication_mandate.{projection_version}"
                and mandate.profile == draft.public_document["profile"]
                and mandate.rule_version == f"governed-public-record.{projection_version}"
                and record.schema_version == f"polisyos.governed_public_record.{projection_version}"
                and record.rule_version == mandate.rule_version
            )
        if (
            mandate.public_document_digest != draft.public_document_digest
            or not version_matches
            or mandate.decision_packet_ref != snapshot.decision_packet_ref
            or mandate.ledger_artifact_ref != snapshot.head.statement.ledger_artifact_ref
            or mandate.owner_scope_ref != snapshot.head.statement.owner_key.scope_ref
            or mandate.issuer_id != record.issuer_id
            or mandate.signing_key_id != record.signing_key_id
            or not mandate.valid_from <= record.issued_at < mandate.valid_until
            or mandate.issued_at > record.issued_at
            or draft.prepared_at > record.issued_at
            or mandate.local_eligibility_ref != (None if local is None else local.eligibility_ref)
            or (local is not None and mandate.valid_until != local.valid_until)
        ):
            raise GovernedPublicRecordError("publication_mandate_binding_invalid")

    def _replay_publication_legal_applicability(
        self,
        mandate: PublicationMandateStatement,
        *,
        decision_packet_ref: artifacts.ArtifactRef,
        issued_at: datetime,
    ) -> None:
        """Refuse v3 issuance unless exact evidence is replayed; local reads cannot publish."""
        if mandate.schema_version != "polisyos.publication_mandate.v3":
            return
        evidence = mandate.legal_applicability_evidence
        if evidence is None or mandate.decision_packet_ref != decision_packet_ref:
            raise GovernedPublicRecordError("publication_legal_applicability_binding_mismatch")
        verifier = self.slot.legal_applicability_verifier
        if verifier is None:
            raise GovernedPublicRecordError(
                "publication_legal_applicability_replay_not_established"
            )
        try:
            check = PublicationLegalApplicabilityCheck.model_validate(
                verifier.replay(
                    evidence,
                    decision_packet_ref=decision_packet_ref,
                    issued_at=issued_at,
                )
            )
        except GovernedPublicRecordError:
            raise
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            raise GovernedPublicRecordError(
                "publication_legal_applicability_replay_not_established"
            ) from exc
        if check.evidence != evidence or check.decision_packet_ref != decision_packet_ref:
            raise GovernedPublicRecordError("publication_legal_applicability_binding_mismatch")
        raise GovernedPublicRecordError(f"publication_legal_applicability_{check.reason_code}")

    def issue(
        self,
        *,
        decision_id: str,
        decision_packet_ref: artifacts.ArtifactRef,
        issued_at: datetime,
        idempotency_key: str,
        authenticated_subject: str,
        authenticated_tenant_id: str,
        publication_class: Literal["governed_public_record"],
        observed_at: datetime | None = None,
    ) -> str:
        """Admit source, external mandate and exact publisher signature before indexing."""
        try:
            return self._issue(
                decision_id=decision_id,
                decision_packet_ref=decision_packet_ref,
                issued_at=issued_at,
                idempotency_key=idempotency_key,
                authenticated_subject=authenticated_subject,
                authenticated_tenant_id=authenticated_tenant_id,
                publication_class=publication_class,
                observed_at=observed_at,
            )
        except GovernedPublicRecordError:
            raise
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise GovernedPublicRecordError(
                "publication_issuance_invalid", reads=self.last_boundary_reads
            ) from exc

    def _issue(
        self,
        *,
        decision_id: str,
        decision_packet_ref: artifacts.ArtifactRef,
        issued_at: datetime,
        idempotency_key: str,
        authenticated_subject: str,
        authenticated_tenant_id: str,
        publication_class: Literal["governed_public_record"],
        observed_at: datetime | None,
    ) -> str:
        self._validate_owner_directory_set()
        current_observation = issued_at if observed_at is None else observed_at
        if current_observation.tzinfo is None:
            raise GovernedPublicRecordError("publication_time_invalid")
        active_tenant_id = get_current_tenant_id_or_none()
        if active_tenant_id is not None and active_tenant_id != authenticated_tenant_id:
            raise GovernedPublicRecordError("publication_authenticated_scope_mismatch")
        candidate = self.prepare(
            decision_id=decision_id, decision_packet_ref=decision_packet_ref, issued_at=issued_at
        )
        # Candidate preparation remains available under unknown deployment-root
        # custody. Authority-bearing issuance requires the appointed root owner.
        self._require_public_read_root_custody()
        slot = self.slot
        if slot.signer is None or slot.issuer_id is None or slot.verifier_epoch is None:
            raise GovernedPublicRecordError("publication_signer_not_configured")
        if slot.mandate_ref is None:
            raise GovernedPublicRecordError("publication_mandate_not_configured")
        if slot.verifier_epoch != publication_trust_epoch(
            slot.issuer_id, slot.publisher_trusted_keys, slot.mandate_trusted_keys
        ):
            raise GovernedPublicRecordError("publication_verifier_epoch_mismatch")
        # V3 evidence is checked before reserving an idempotency operation. The
        # current scoped assessment explicitly excludes publication, so it can
        # only produce a typed limitation here; it cannot promote this record.
        preflight_mandate_evidence = self._capture(slot.mandate_ref)
        preflight_mandate, _ = self._signed(
            preflight_mandate_evidence,
            PublicationMandateStatement,
            "polisyos.publication_mandate",
            mandate=True,
        )
        if preflight_mandate.schema_version == "polisyos.publication_mandate.v3":
            if (
                not preflight_mandate.valid_from
                <= current_observation
                < preflight_mandate.valid_until
            ):
                raise GovernedPublicRecordError("publication_mandate_not_current")
            self._replay_publication_legal_applicability(
                preflight_mandate,
                decision_packet_ref=decision_packet_ref,
                issued_at=issued_at,
            )
        operation = self._reserve_publication_operation(
            idempotency_key=idempotency_key,
            authenticated_subject=authenticated_subject,
            authenticated_tenant_id=authenticated_tenant_id,
            decision_id=decision_id,
            decision_packet_ref=decision_packet_ref,
            candidate=candidate,
            publication_class=publication_class,
            issued_at=issued_at,
        )
        draft = self._read(candidate.candidate_ref, _PrivateDraft, _PRIVATE_DRAFT_KIND)
        row = self._publisher_keys.get(slot.signer.key_id)
        if (
            row is None
            or row.issuer_id != slot.issuer_id
            or PUBLICATION_PURPOSE not in row.purposes
        ):
            raise GovernedPublicRecordError("record_issuer_purpose_untrusted")
        if row.revoked:
            raise GovernedPublicRecordError("record_key_revoked")
        record = GovernedPublicRecord(
            record_id=operation.record_id,
            decision_id=draft.relocation[draft.original_decision_id],
            issuer_id=slot.issuer_id,
            signing_key_id=slot.signer.key_id,
            issued_at=operation.issued_at,
            public_document_digest=draft.public_document_digest,
        )
        mandate_evidence = preflight_mandate_evidence
        mandate = preflight_mandate
        if not mandate.valid_from <= current_observation < mandate.valid_until:
            raise GovernedPublicRecordError("publication_mandate_not_current")
        self._mandate_binding(mandate, draft, record)
        if mandate.verifier_epoch != slot.verifier_epoch:
            raise GovernedPublicRecordError("publication_verifier_epoch_mismatch")
        # Re-read the actual owner after mandate verification and before signing.
        latest = self.claim_owner.resolve_current_for_packet(
            decision_packet_ref=decision_packet_ref
        )
        if latest != draft.snapshot:
            raise GovernedPublicRecordError("source_changed_during_admission")
        record_ref = self._put(record, "polisyos.governed_public_record")
        if self.store.get_signature(record_ref) is None:
            self.store.sign_artifact(record_ref, slot.signer, signer_identity=slot.issuer_id)
        publication = self._capture(record_ref)
        self._signed(publication, GovernedPublicRecord, "polisyos.governed_public_record")
        admission = _PrivateAdmission(
            record_id=record.record_id,
            issuer_id=record.issuer_id,
            signing_key_id=record.signing_key_id,
            draft_ref=candidate.candidate_ref,
            publication=publication,
            mandate=mandate_evidence,
            verifier_epoch=slot.verifier_epoch,
            published_at=record.issued_at,
            authenticated_tenant_id=authenticated_tenant_id,
            authenticated_cell_id=get_current_cell_id(),
        )
        admission_ref = self._put(admission, "scientist.publication.private_admission")
        if self.store.get_signature(admission_ref) is None:
            self.store.sign_artifact(admission_ref, slot.signer, signer_identity=slot.issuer_id)
        index = _IssuanceIndex(
            record_id=record.record_id,
            admission=self._capture(admission_ref),
            authenticated_tenant_id=authenticated_tenant_id,
            authenticated_cell_id=get_current_cell_id(),
        )
        index_raw = _bytes(index)
        transaction, transaction_raw, parsed_index = self._persist_issuance_transaction(index_raw)
        issuance_reads: list[GovernedPublicRecordBoundaryRead] = []
        self._complete_issuance_transaction(
            transaction,
            transaction_raw,
            index_raw,
            parsed_index,
            boundary_reads=issuance_reads,
        )
        self.last_boundary_reads = tuple(issuance_reads)
        return record.record_id

    def _resolve_index(
        self, index: _IssuanceIndex
    ) -> tuple[
        GovernedPublicRecord,
        _PrivateDraft,
        PublicationMandateStatement,
        PublicationTrustedKey,
        _PrivateAdmission,
    ]:
        admission, _ = self._signed(
            index.admission,
            _PrivateAdmission,
            "scientist.publication.private_admission",
            historical=True,
        )
        record, key = self._signed(
            admission.publication,
            GovernedPublicRecord,
            "polisyos.governed_public_record",
            historical=True,
        )
        mandate, _ = self._signed(
            admission.mandate,
            PublicationMandateStatement,
            "polisyos.publication_mandate",
            mandate=True,
            historical=True,
        )
        draft = self._read(admission.draft_ref, _PrivateDraft, _PRIVATE_DRAFT_KIND)
        if draft.local_data_only is not None and (
            datetime.now(UTC) >= draft.local_data_only.valid_until
            or key.revoked
            or self._mandate_keys[mandate.authority_key_id].revoked
            or admission.verifier_epoch != self.slot.verifier_epoch
        ):
            raise GovernedPublicRecordError("local_data_only_publication_not_current")
        self._validate_draft(draft)
        self._mandate_binding(mandate, draft, record)
        if (
            index.record_id != admission.record_id
            or index.record_id != record.record_id
            or admission.issuer_id != record.issuer_id
            or admission.signing_key_id != record.signing_key_id
            or admission.published_at != record.issued_at
            or admission.verifier_epoch != mandate.verifier_epoch
            or index.authenticated_tenant_id != admission.authenticated_tenant_id
            or index.authenticated_cell_id != admission.authenticated_cell_id
            or record.public_document_digest != draft.public_document_digest
            or record.decision_id != draft.relocation[draft.original_decision_id]
        ):
            raise GovernedPublicRecordError("record_private_admission_binding_invalid")
        return record, draft, mandate, key, admission

    def _index(self, record_id: str) -> _IssuanceIndex:
        if _ID.fullmatch(record_id) is None:
            raise GovernedPublicRecordError(
                "client_token_not_server_issued",
                reads=(
                    GovernedPublicRecordBoundaryRead(
                        operation="issued_locator_selection", selector=record_id, outcome="unknown"
                    ),
                ),
            )
        self._validate_owner_directory_set()
        path = self.index_root / "issued" / (record_id + ".json")
        try:
            if path.is_symlink():
                raise GovernedPublicRecordError("issuance_index_invalid")
            result = _IssuanceIndex.model_validate_json(path.read_bytes())
        except FileNotFoundError as exc:
            raise GovernedPublicRecordError(
                "record_not_issued",
                reads=(
                    GovernedPublicRecordBoundaryRead(
                        operation="issued_index.read_bytes", selector=str(path), outcome="absent"
                    ),
                ),
            ) from exc
        if result.record_id != record_id:
            raise GovernedPublicRecordError("issuance_index_invalid")
        return result

    def _resolve_public_index(
        self,
        record_id: str,
    ) -> tuple[
        GovernedPublicRecord,
        _PrivateDraft,
        PublicationMandateStatement,
        PublicationTrustedKey,
        _PrivateAdmission,
    ]:
        """Resolve one anonymous record only through its exact current read closure."""
        with self._authorized_public_index(record_id) as resolved:
            return resolved

    @contextmanager
    def _authorized_public_index(
        self,
        record_id: str,
    ) -> Iterator[
        tuple[
            GovernedPublicRecord,
            _PrivateDraft,
            PublicationMandateStatement,
            PublicationTrustedKey,
            _PrivateAdmission,
        ]
    ]:
        """Keep the exact current record capability active for owner-mediated reads."""
        self._require_public_read_root_custody()
        try:
            with self.store._authorize_governed_public_read(
                record_id,
                owner_token=self._public_read_owner_token,
            ) as capability:
                index = self._index(record_id)
                with self.store._capture_public_read_set() as observed:
                    resolved = self._resolve_index(index)
                if frozenset(observed.operation_refs) != capability.operation_refs:
                    raise GovernedPublicRecordError("public_read_closure_owner_readset_mismatch")
                yield resolved
        except artifacts.ArtifactOwnershipError as exc:
            if getattr(exc, "code", None) == "public_read_closure_not_established":
                raise GovernedPublicRecordError("public_read_closure_not_established") from exc
            raise

    def _revoke_public_read_closure_for_test(self, record_id: str) -> bool:
        """Withdraw one closure in a synthetic test deployment's owner path."""
        if self._public_read_owner_token is None:
            raise GovernedPublicRecordError("public_read_closure_store_unsupported")
        return self.store._revoke_governed_public_read_closure(
            record_id,
            owner_token=self._public_read_owner_token,
        )

    def withdraw_local_data_only_publication(
        self,
        record_id: str,
        *,
        public_document_digest: str,
    ) -> bool:
        """Withdraw the exact test record through its private scoped owner."""
        if not self.local_data_only:
            raise GovernedPublicRecordError("local_data_only_publication_not_current")
        record, draft, _, _, _ = self._resolve_public_index(record_id)
        selected = draft.local_data_only
        if (
            selected is None
            or selected.tenant_id != get_current_tenant_id_or_none()
            or selected.cell_id != get_current_cell_id()
            or record.public_document_digest != public_document_digest
        ):
            raise GovernedPublicRecordError("local_data_only_publication_not_current")
        return self.store._revoke_governed_public_read_closure(
            record_id,
            owner_token=self._public_read_owner_token,
        )

    def verify(self, record_id: str) -> GovernedPublicRecordVerificationResponse:
        """Reverify exact historical admission; never promote it to current authority."""
        binding = None
        try:
            with self._authorized_public_index(record_id) as resolved:
                record, draft, mandate, key, admission = resolved
                if self._custody_observation_reader is not None and not key.revoked:
                    with suppress(KeyError, OSError, RuntimeError, TypeError, ValueError):
                        binding = self._selected_custody_binding(record, draft, mandate, admission)
        except (GovernedPublicRecordError, OSError, ValueError, TypeError, KeyError) as exc:
            code = (
                exc.code
                if isinstance(exc, GovernedPublicRecordError)
                else "record_evidence_invalid"
            )
            self.last_boundary_reads = (
                exc.reads
                if isinstance(exc, GovernedPublicRecordError)
                else (
                    GovernedPublicRecordBoundaryRead(
                        operation="issued_record.resolve", selector=record_id, outcome="invalid"
                    ),
                )
            )
            return GovernedPublicRecordVerificationResponse(
                record_id=record_id,
                report_authentication="not_established"
                if code
                in {
                    "record_not_issued",
                    "client_token_not_server_issued",
                    "public_read_root_custody_not_established",
                    "public_read_closure_not_established",
                    "public_read_closure_owner_readset_mismatch",
                    "public_read_closure_store_unsupported",
                    "local_data_only_publication_not_current",
                }
                else "invalid",
                reason_codes=(code,),
                cryptographic_signature="invalid"
                if code == "record_signature_invalid"
                else "not_established",
                report_key_status="untrusted"
                if code == "record_key_untrusted"
                else "not_established",
            )
        observed_at = datetime.now(UTC)
        review_due_at = record.issued_at + timedelta(seconds=mandate.staleness_after_seconds)
        observation = None
        if self._custody_observation_reader is not None and binding is not None:
            try:
                selected = self._custody_observation_reader(binding)
            except (KeyError, OSError, RuntimeError, TypeError, ValueError):
                selected = None
            if (
                isinstance(selected, GovernedPublicSignatureObservation)
                and selected.binding == binding
                and record.issued_at <= selected.observed_at <= observed_at
            ):
                observation = selected
        disposition = "not_established" if observation is None else observation.disposition
        if observed_at >= review_due_at and (
            observation is None
            or observation.observed_at < review_due_at
            or disposition != "protected_review_recorded"
        ):
            disposition = "review_required"
        return GovernedPublicRecordVerificationResponse(
            record_id=record_id,
            report_authentication="verified",
            cryptographic_signature="valid",
            report_key_status="revoked" if key.revoked else "trusted",
            decision_id=record.decision_id,
            issuer_id=record.issuer_id,
            issued_at=record.issued_at,
            public_document_digest=record.public_document_digest,
            public_document=draft.public_document,
            promoted_record=record,
            signature_window=GovernedPublicSignatureWindow(
                review_due_at=review_due_at,
                status=(
                    "signing_key_revoked"
                    if key.revoked
                    else "review_due"
                    if observed_at >= review_due_at
                    else "within_signed_window"
                ),
                observation_coverage="not_established"
                if observation is None
                else observation.coverage,
                observed_at=None if observation is None else observation.observed_at,
                custody_disposition=disposition,
            ),
            dimensions=GovernedPublicRecordDimensions(
                issuer_issuance="established",
                projection_faithfulness="established",
            ),
        )

    def issued_record_ids(self) -> tuple[str, ...]:
        """List this local owner's issued locators, without global-history claims."""
        directory = self.index_root / "issued"
        try:
            entries = tuple(directory.iterdir())
        except FileNotFoundError:
            self.last_boundary_reads = (
                GovernedPublicRecordBoundaryRead(
                    operation="issued_index.iterdir", selector=str(directory), outcome="absent"
                ),
            )
            return ()
        reads = [
            GovernedPublicRecordBoundaryRead(
                operation="issued_index.iterdir", selector=str(directory), outcome="read"
            )
        ]
        record_ids = []
        for path in entries:
            if path.suffix != ".json":
                reads.append(
                    GovernedPublicRecordBoundaryRead(
                        operation="issued_index.extension_selector",
                        selector=str(path),
                        outcome="unknown",
                        unresolved_by_construction=(
                            "unselected_index_extensions",
                            "other_owner_stores",
                            "unregistered_external_publications",
                        ),
                    )
                )
                continue
            try:
                if path.is_symlink() or not path.is_file() or _ID.fullmatch(path.stem) is None:
                    raise ValueError("invalid controlled index member")
                self._index(path.stem)
                reads.append(
                    GovernedPublicRecordBoundaryRead(
                        operation="issued_index.read_bytes",
                        selector=str(path),
                        outcome="read",
                    )
                )
            except (OSError, ValueError, GovernedPublicRecordError) as exc:
                reads.append(
                    GovernedPublicRecordBoundaryRead(
                        operation="issued_index.read_bytes", selector=str(path), outcome="invalid"
                    )
                )
                self.last_boundary_reads = tuple(reads)
                raise GovernedPublicRecordError(
                    "issuance_index_invalid", reads=tuple(reads)
                ) from exc
            record_ids.append(path.stem)
        self.last_boundary_reads = tuple(reads)
        return tuple(sorted(record_ids))

    def resolve_public_claim_handle(
        self,
        record_id: str,
        *,
        claim_id: str,
        public_document_digest: str,
        evidence_ref: artifacts.ArtifactRef | None = None,
    ) -> str:
        """Resolve an emitted claim and, when supplied, its exact private evidence edge."""
        record, draft, _, key, _ = self._resolve_public_index(record_id)
        claim = next(
            (row for row in draft.snapshot.ledger.current_claims if row.claim_id == claim_id),
            None,
        )
        if (
            key.revoked
            or record.public_document_digest != public_document_digest
            or claim is None
            or (draft.local_data_only is not None and draft.local_data_only.claim_id != claim_id)
            or (
                evidence_ref is not None
                and (
                    evidence_ref.manifest_profile_sha256 is None
                    or evidence_ref not in claim.evidence_refs
                )
            )
        ):
            raise GovernedPublicRecordError("public_claim_handle_unavailable")
        return draft.relocation[claim_id]

    def resolve_public_alias(
        self, alias: str, *, observed_at: datetime
    ) -> GovernedPublicRecord | None:
        """Discover only a unique, freshly readable alias approved by its exact mandate."""
        self._require_public_read_root_custody()
        if observed_at.utcoffset() is None or re.fullmatch(r"[a-z][a-z0-9-]{2,63}", alias) is None:
            return None
        match = None
        for record_id in self.issued_record_ids():
            try:
                # The local locator is a bootstrap hint only; _resolve_index below
                # verifies these fields against the publisher-signed admission.
                index = self._index(record_id)
            except GovernedPublicRecordError:
                continue
            tenant_id = index.authenticated_tenant_id
            cell_id = index.authenticated_cell_id
            if tenant_id is None or cell_id is None:
                continue
            try:
                with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                    with self._authorized_public_index(record_id) as resolved:
                        record, draft, mandate, key, admission = resolved
                        if (
                            mandate.discoverable_alias != alias
                            or not record.issued_at <= observed_at < mandate.valid_until
                            or admission.verifier_epoch != self.slot.verifier_epoch
                            or key.revoked
                            or self._mandate_keys[mandate.authority_key_id].revoked
                        ):
                            continue
                        binding = (
                            self._selected_custody_binding(record, draft, mandate, admission)
                            if self._custody_observation_reader is not None
                            else None
                        )
                    current = self.claim_owner.resolve_current_for_packet(
                        decision_packet_ref=draft.snapshot.decision_packet_ref
                    )
            except GovernedPublicRecordError:
                # Alias lookup is an anonymous discovery surface. Any broken,
                # unreadable, or no-longer-authorized private closure must be
                # indistinguishable from an absent alias.
                continue
            except (OSError, RuntimeError, TypeError, ValueError, KeyError):
                continue
            if (
                type(current) is not PacketBoundClaimLedgerSnapshot
                or current != draft.snapshot
                or not self._alias_signature_status_is_current(
                    record, mandate, binding, observed_at=observed_at
                )
            ):
                continue
            if match is not None:
                return None
            match = record
        return match

    def _alias_signature_status_is_current(
        self,
        record: GovernedPublicRecord,
        mandate: PublicationMandateStatement,
        binding: GovernedPublicCustodyBinding | None,
        *,
        observed_at: datetime,
    ) -> bool:
        """Respect custody observations and the mandate's signed staleness window."""
        review_due_at = record.issued_at + timedelta(seconds=mandate.staleness_after_seconds)
        within_signed_window = observed_at < review_due_at
        reader = self._custody_observation_reader
        if reader is None:
            return within_signed_window
        if binding is None:
            return False
        try:
            observation = reader(binding)
        except (GovernedPublicRecordError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            return False
        if observation is None:
            return within_signed_window
        if (
            type(observation) is not GovernedPublicSignatureObservation
            or observation.binding != binding
            or not record.issued_at <= observation.observed_at <= observed_at
            or observation.coverage != "complete_for_selected_cut"
        ):
            return False
        if within_signed_window:
            return observation.disposition == "monitored"
        return (
            observation.observed_at >= review_due_at
            and observation.disposition == "protected_review_recorded"
        )

    def resolve_custody_binding(self, record_id: str) -> GovernedPublicCustodyBinding:
        """Return observed refs; callers must re-enter the owner for every protected open."""
        try:
            record, draft, mandate, _, admission = self._resolve_public_index(record_id)
        except GovernedPublicRecordError:
            raise
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise GovernedPublicRecordError(
                "record_evidence_invalid",
                reads=(
                    GovernedPublicRecordBoundaryRead(
                        operation="issued_record.resolve", selector=record_id, outcome="invalid"
                    ),
                ),
            ) from exc
        return self._custody_binding(
            record, draft, mandate, admission, packet_ref=draft.snapshot.decision_packet_ref
        )

    def resolve_selected_custody_binding(self, record_id: str) -> GovernedPublicCustodyBinding:
        """Pin a legacy packet ref to the exact profile admitted by this record's read closure."""
        with self._authorized_public_index(record_id) as resolved:
            record, draft, mandate, _, admission = resolved
            return self._selected_custody_binding(record, draft, mandate, admission)

    def _selected_custody_binding(
        self,
        record: GovernedPublicRecord,
        draft: _PrivateDraft,
        mandate: PublicationMandateStatement,
        admission: _PrivateAdmission,
    ) -> GovernedPublicCustodyBinding:
        packet_ref = draft.snapshot.decision_packet_ref
        if packet_ref.manifest_profile_sha256 is None:
            profile = artifacts.artifact_manifest_profile_sha256(
                self.store.get_manifest(packet_ref)
            )
            packet_ref = packet_ref.model_copy(update={"manifest_profile_sha256": profile})
        return self._custody_binding(record, draft, mandate, admission, packet_ref=packet_ref)

    @staticmethod
    def _custody_binding(
        record: GovernedPublicRecord,
        draft: _PrivateDraft,
        mandate: PublicationMandateStatement,
        admission: _PrivateAdmission,
        *,
        packet_ref: artifacts.ArtifactRef,
    ) -> GovernedPublicCustodyBinding:
        return GovernedPublicCustodyBinding(
            record_id=record.record_id,
            signature_ref=admission.publication.artifact_ref,
            decision_packet_ref=packet_ref,
            affected_claim_ids=tuple(
                claim.claim_id
                for claim in draft.snapshot.ledger.current_claims
                if draft.local_data_only is None or claim.claim_id == draft.local_data_only.claim_id
            ),
            published_at=record.issued_at,
            staleness_after_seconds=mandate.staleness_after_seconds,
        )

    def verify_custody_binding_artifacts(
        self,
        record_id: str,
        *,
        signature_ref: artifacts.ArtifactRef,
        decision_packet_ref: artifacts.ArtifactRef,
    ) -> None:
        """Re-resolve and verify only this record's exact artifacts under its live closure.

        The returned refs from :meth:`resolve_custody_binding` are observations, not read
        authority. This method replays the current owner record and retains its scoped
        capability across the artifact reads so revocation is checked at each CAS operation.
        """
        with self._authorized_public_index(record_id) as resolved:
            record, draft, mandate, _, admission = resolved
            expected_signature_ref = admission.publication.artifact_ref
            expected_decision_packet_ref = draft.snapshot.decision_packet_ref
            if (
                artifacts.artifact_ref_identity_key(signature_ref)
                != artifacts.artifact_ref_identity_key(expected_signature_ref)
                or artifacts.artifact_ref_identity_key(decision_packet_ref)
                != artifacts.artifact_ref_identity_key(expected_decision_packet_ref)
                or record.record_id != record_id
                or mandate.decision_packet_ref != expected_decision_packet_ref
            ):
                raise GovernedPublicRecordError("record_custody_binding_mismatch")
            self._raw(signature_ref)
            self._raw(decision_packet_ref)


__all__ = [
    "GovernedPublicCustodyBinding",
    "GovernedPublicRecord",
    "GovernedPublicRecordDraft",
    "GovernedPublicRecordError",
    "GovernedPublicRecordOwner",
    "GovernedPublicRecordProjection",
    "GovernedPublicRecordVerificationResponse",
    "PublicationMandateStatement",
    "PublicationSigningSlot",
    "PublicationTrustedKey",
    "publication_trust_epoch",
]
