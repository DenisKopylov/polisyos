"""Corpus index artifacts that connect structured legal text to later norm-pack assembly."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BeforeValidator, ConfigDict, Field, model_validator

from polisyos.core.artifacts.manifest import SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.data_forge.domains.legal.contracts import LexIndexError
from polisyos.data_forge.kernel.artifacts import load_json_artifact
from polisyos.ir.kernel.base import ARTIFACT_ID_PATTERN, ID_PATTERN, KernelModel, reject_floats_deep

PROVISION_INDEX_KIND = "lex.corpus.provision_index"
VERSION_INDEX_KIND = "lex.corpus.version_index"
DOC_SOURCE_PROPS_KIND = "lex.corpus.doc_source_props"

_PROVISION_INDEX_SCHEMA = SchemaInfo(
    name="polisyos.data_forge.domains.legal.corpus.ProvisionIndex", version="1.0"
)
_VERSION_INDEX_SCHEMA_V1 = SchemaInfo(
    name="polisyos.data_forge.domains.legal.corpus.VersionIndex", version="1.0"
)
_VERSION_INDEX_SCHEMA_V2 = SchemaInfo(
    name="polisyos.data_forge.domains.legal.corpus.VersionIndex", version="2.0"
)
_DOC_SOURCE_PROPS_SCHEMA = SchemaInfo(
    name="polisyos.data_forge.domains.legal.corpus.DocSourceProps", version="1.0"
)


class ProvisionEntryV1(KernelModel):
    """Provision entry V 1 public type."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provision_key: str
    fragment_id: str = Field(..., pattern=ID_PATTERN)
    citation_label: str
    parent_provision_key: str | None = None
    anchor_path: str
    offset_start: int = Field(..., ge=0)
    offset_end: int = Field(..., ge=0)
    kind: Literal["article", "part", "point", "subpoint", "paragraph"]
    number: str | None = None
    props: Annotated[
        dict[str, str | int | bool],
        BeforeValidator(reject_floats_deep),
    ] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_offsets(self) -> ProvisionEntryV1:
        if self.offset_end <= self.offset_start:
            raise ValueError("offset_end must be > offset_start")
        return self


class ProvisionIndexV1(KernelModel):
    """Provision index V 1 public type."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    doc_source_id: str = Field(..., pattern=ID_PATTERN)
    doc_version_id: str = Field(..., pattern=ID_PATTERN)
    doc_meta_artifact_id: str = Field(..., pattern=ARTIFACT_ID_PATTERN)
    structure_algorithm_id: str
    range_semantics: Literal["python_slice"] = "python_slice"
    provisions: list[ProvisionEntryV1] = Field(default_factory=list)
    stats: Annotated[dict[str, int], BeforeValidator(reject_floats_deep)] = Field(
        default_factory=dict
    )
    quality_issues: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class VersionEntryV1(KernelModel):
    """Version entry V 1 public type."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    doc_version_id: str = Field(..., pattern=ID_PATTERN)
    doc_meta_artifact_id: str = Field(..., pattern=ARTIFACT_ID_PATTERN)
    published_at: str | None = None
    effective_from: str | None = None
    effective_to: str | None = None
    confidence: str
    quality_issues: list[str] = Field(default_factory=list)


class VersionIndexV1(KernelModel):
    """Version index V 1 public type."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    doc_source_id: str = Field(..., pattern=ID_PATTERN)
    selection_policy_id: str
    versions: list[VersionEntryV1] = Field(default_factory=list)
    quality_issues: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class VersionEntryV2(KernelModel):
    """Version entry V 2 with exact source, content, and temporal provenance."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    doc_version_id: str = Field(..., pattern=ID_PATTERN)
    doc_meta_artifact_id: str | None = Field(default=None, pattern=ARTIFACT_ID_PATTERN)
    official_id: str | None = None
    canonical_url: str | None = None
    raw_ref: str | None = Field(default=None, pattern=ARTIFACT_ID_PATTERN)
    published_at: str | None = None
    effective_from: str | None = None
    effective_to: str | None = None
    effective_to_status: Literal["open", "bounded", "unknown"] = "unknown"
    temporal_resolution_status: str | None = None
    retrieved_at: str | None = None
    known_at: str | None = None
    confidence: str
    quality_issues: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_end_status(self) -> VersionEntryV2:
        """Keep explicit open, bounded, and unknown end states distinct."""
        has_effective_to = isinstance(self.effective_to, str) and bool(self.effective_to.strip())
        if self.effective_to_status == "open" and has_effective_to:
            raise ValueError("effective_to_status_open_with_date")
        if self.effective_to_status == "bounded" and not has_effective_to:
            raise ValueError("effective_to_status_bounded_without_date")
        if (self.official_id is None) == (
            self.canonical_url is None
        ) and self.doc_meta_artifact_id is not None:
            raise ValueError("version_entry_source_identity_invalid")
        return self


class VersionIndexV2(KernelModel):
    """Version index V 2 preserving unresolved candidates and source-time lineage."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["2.0"] = "2.0"
    doc_source_id: str = Field(..., pattern=ID_PATTERN)
    selection_policy_id: str
    versions: list[VersionEntryV2] = Field(default_factory=list)
    quality_issues: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_unique_versions(self) -> VersionIndexV2:
        """Reject duplicate revision rows that could depend on input order."""
        version_ids = [entry.doc_version_id for entry in self.versions]
        if len(version_ids) != len(set(version_ids)):
            raise ValueError("version_index_duplicate_doc_version_id")
        return self


class DocSourcePropsV1(KernelModel):
    """Doc source props V 1 public type."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    doc_source_id: str = Field(..., pattern=ID_PATTERN)
    version_index_ref: str = Field(..., pattern=ARTIFACT_ID_PATTERN)
    updated_at_iso: str
    notes: list[str] = Field(default_factory=list)


def persist_provision_index(cas: FileSystemCAS, payload: ProvisionIndexV1) -> str:
    """Persist the provision index derived from structured fragments for norm-pack lookup."""
    try:
        ref = cas.put_json(
            payload.model_dump(mode="python"),
            opts=PutOptions(
                kind=PROVISION_INDEX_KIND,
                media_type="application/json",
                schema=_PROVISION_INDEX_SCHEMA,
            ),
        )
        return str(ref.artifact_id)
    except Exception as exc:  # pragma: no cover - defensive
        raise LexIndexError(f"failed to persist provision index: {exc}") from exc


def persist_version_index(cas: FileSystemCAS, payload: VersionIndexV1 | VersionIndexV2) -> str:
    """Persist the document-version index used to resolve the active text at an as-of date."""
    try:
        ref = cas.put_json(
            payload.model_dump(mode="python"),
            opts=PutOptions(
                kind=VERSION_INDEX_KIND,
                media_type="application/json",
                schema=(
                    _VERSION_INDEX_SCHEMA_V2
                    if isinstance(payload, VersionIndexV2)
                    else _VERSION_INDEX_SCHEMA_V1
                ),
            ),
        )
        return str(ref.artifact_id)
    except Exception as exc:  # pragma: no cover - defensive
        raise LexIndexError(f"failed to persist version index: {exc}") from exc


def persist_doc_source_props(cas: FileSystemCAS, payload: DocSourcePropsV1) -> str:
    """Persist per-source corpus metadata that links a source to its version index artifact."""
    try:
        ref = cas.put_json(
            payload.model_dump(mode="python"),
            opts=PutOptions(
                kind=DOC_SOURCE_PROPS_KIND,
                media_type="application/json",
                schema=_DOC_SOURCE_PROPS_SCHEMA,
            ),
        )
        return str(ref.artifact_id)
    except Exception as exc:  # pragma: no cover - defensive
        raise LexIndexError(f"failed to persist doc source props: {exc}") from exc


def load_provision_index(cas: FileSystemCAS, artifact_id: str) -> ProvisionIndexV1:
    """Load provision index."""
    try:
        payload = load_json_artifact(
            cas,
            artifact_id,
            error_cls=LexIndexError,
            wrap_read_errors=True,
        )
        return ProvisionIndexV1.model_validate(payload)
    except LexIndexError:
        raise
    except Exception as exc:
        raise LexIndexError(f"failed to parse provision index {artifact_id}: {exc}") from exc


def load_version_index(cas: FileSystemCAS, artifact_id: str) -> VersionIndexV1 | VersionIndexV2:
    """Load an append-only V1 or V2 version-index artifact by its stored schema version."""
    try:
        payload = load_json_artifact(
            cas,
            artifact_id,
            error_cls=LexIndexError,
            wrap_read_errors=True,
        )
        schema_version = payload.get("schema_version", "1.0")
        if schema_version == "2.0":
            return VersionIndexV2.model_validate(payload)
        if schema_version == "1.0":
            return VersionIndexV1.model_validate(payload)
        raise LexIndexError(f"unsupported version index schema: {schema_version}")
    except LexIndexError:
        raise
    except Exception as exc:
        raise LexIndexError(f"failed to parse version index {artifact_id}: {exc}") from exc


def load_doc_source_props(cas: FileSystemCAS, artifact_id: str) -> DocSourcePropsV1:
    """Load doc source props."""
    try:
        payload = load_json_artifact(
            cas,
            artifact_id,
            error_cls=LexIndexError,
            wrap_read_errors=True,
        )
        return DocSourcePropsV1.model_validate(payload)
    except LexIndexError:
        raise
    except Exception as exc:
        raise LexIndexError(f"failed to parse doc source props {artifact_id}: {exc}") from exc


__all__ = [
    "DOC_SOURCE_PROPS_KIND",
    "PROVISION_INDEX_KIND",
    "VERSION_INDEX_KIND",
    "DocSourcePropsV1",
    "ProvisionEntryV1",
    "ProvisionIndexV1",
    "VersionEntryV1",
    "VersionEntryV2",
    "VersionIndexV1",
    "VersionIndexV2",
    "load_doc_source_props",
    "load_provision_index",
    "load_version_index",
    "persist_doc_source_props",
    "persist_provision_index",
    "persist_version_index",
]
