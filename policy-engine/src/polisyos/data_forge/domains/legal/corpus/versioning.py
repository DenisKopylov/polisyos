"""Lex temporal-version indexing and active-version resolution.

``build_version_index`` derives a source-level revision index from world facts and ``DocMeta``
temporal metadata, while ``resolve_active_version`` applies inclusive date semantics and
deterministic tie-breaking to select the revision used by NormPack assembly.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from polisyos.common.timestamps import parse_iso_date, parse_iso_datetime, to_iso_utc
from polisyos.core.artifacts import ArtifactID
from polisyos.data_forge.domains.legal.contracts import (
    ActiveVersionResult,
    ActiveVersionStrategy,
    LexError,
    LexNotReadyError,
    LexValidationError,
    LexVersionIndexOptions,
    LexVersionIndexResult,
    LexVersioningError,
)
from polisyos.data_forge.domains.legal.corpus.index import (
    DocSourcePropsV1,
    VersionEntryV2,
    VersionIndexV1,
    VersionIndexV2,
    load_doc_source_props,
    load_version_index,
    persist_doc_source_props,
    persist_version_index,
)
from polisyos.data_forge.kernel.artifacts import load_doc_meta_artifact, load_json_artifact
from polisyos.fabric.world import (
    append_world_segment_index,
    emit_world_node_facts,
    load_world_facts,
    stable_world_provenance_v1,
    validate_doc_meta_ids,
    validate_world_event_id,
    write_world_fact_segment,
)
from polisyos.fabric.world.events import (
    build_deterministic_world_event,
    persist_world_event_with_facts,
)
from polisyos.ir.world.abi import EdgeKind, NodeKind
from polisyos.ir.world.event import (
    EventKind,
    ProvActivityType,
    ProvAgentType,
    WorldEvent,
    WorldObjectRef,
)
from polisyos.ir.world.predicates import WORLD_ARTIFACT_ID, WORLD_PROPS_REF, rel

if TYPE_CHECKING:
    import pandas as pd

    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.ir.world.doc import DocMeta

_FACT_COLUMNS = ["fact_id", "subject_id", "predicate_id", "object_value", "target_id", "tx_time"]


def parse_version_date(value: object) -> tuple[date | None, bool]:
    """Parse one source date while distinguishing blank from malformed nonempty data."""
    if value is None:
        return None, False
    if not isinstance(value, str):
        return None, True
    if not value.strip():
        return None, False
    parsed = parse_iso_date(value)
    return parsed, parsed is None


def _parse_iso_date(
    value: object,
    *,
    field: str,
    issues: list[str],
    doc_version_id: str,
) -> date | None:
    parsed, invalid = parse_version_date(value)
    if invalid:
        issues.append(f"invalid_iso:{field}:{doc_version_id}")
    return parsed


def _latest_meta_fact_records(
    facts: pd.DataFrame,
    *,
    subject_ids: set[str],
) -> dict[str, tuple[str, str]]:
    """Return exact latest DocMeta artifact IDs and their transaction-known times."""
    if not subject_ids:
        return {}
    subset = facts[
        (facts["predicate_id"] == WORLD_ARTIFACT_ID)
        & (facts["subject_id"].isin(subject_ids))
        & (facts["object_value"].notna())
    ].copy()
    if subset.empty:
        return {}
    subset["tx_time"] = subset["tx_time"].fillna("").astype(str)
    subset["fact_id"] = subset["fact_id"].fillna("").astype(str)
    subset = subset.sort_values(
        by=["subject_id", "tx_time", "fact_id"], ascending=[True, False, False]
    ).drop_duplicates(subset=["subject_id"], keep="first")
    return {
        str(row["subject_id"]): (str(row["object_value"]), str(row["tx_time"]))
        for _, row in subset.iterrows()
    }


def _try_load_world_event(cas: FileSystemCAS, artifact_id: str) -> WorldEvent | None:
    """Load a content-bound WorldEvent, returning None when its artifact is invalid."""
    try:
        payload = load_json_artifact(cas, artifact_id, error_cls=LexValidationError)
        event = WorldEvent.model_validate(payload)
        validate_world_event_id(event)
    except Exception:
        return None
    return event


def _try_load_doc_meta(cas: FileSystemCAS, artifact_id: str) -> DocMeta | None:
    """Load and identity-validate one DocMeta artifact, returning None when invalid."""
    try:
        meta = load_doc_meta_artifact(cas, artifact_id, error_cls=LexValidationError)
        validate_doc_meta_ids(meta)
    except Exception:
        return None
    return meta


def _source_meta_fact_records(
    facts: pd.DataFrame,
    *,
    cas: FileSystemCAS,
    doc_source_id: str,
    subject_ids: set[str],
) -> dict[str, tuple[str, str]]:
    """Resolve source-scoped DocMeta pointers through verified ingestion events."""
    direct = _latest_meta_fact_records(facts, subject_ids=subject_ids)
    if not subject_ids:
        return {}

    import pandas as pd

    generated_by = rel(EdgeKind.PROV_WAS_GENERATED_BY)
    generated_rows = facts[
        (facts["predicate_id"] == generated_by)
        & (facts["subject_id"].isin(subject_ids))
        & (facts["target_id"].notna())
    ][["subject_id", "target_id", "tx_time", "fact_id"]].rename(
        columns={"subject_id": "doc_version_id", "target_id": "event_id"}
    )
    used_rows = facts[
        (facts["predicate_id"] == rel(EdgeKind.PROV_USED))
        & (facts["target_id"].isin(subject_ids))
        & (facts["subject_id"].notna())
    ][["subject_id", "target_id", "tx_time", "fact_id"]].rename(
        columns={"subject_id": "event_id", "target_id": "doc_version_id"}
    )
    event_edges = pd.concat([generated_rows, used_rows], ignore_index=True)
    if event_edges.empty:
        event_edges = facts.iloc[0:0].copy()
        event_edges["doc_version_id"] = pd.Series(dtype=str)
        event_edges["event_id"] = pd.Series(dtype=str)
    else:
        for column in ("doc_version_id", "event_id", "tx_time", "fact_id"):
            event_edges[column] = event_edges[column].fillna("").astype(str)
        event_edges = event_edges.drop_duplicates(
            subset=["doc_version_id", "event_id", "fact_id"]
        ).sort_values(
            by=["doc_version_id", "tx_time", "fact_id"],
            ascending=[True, False, False],
        )

    event_ids = set(event_edges["event_id"].tolist())
    event_artifacts = _latest_meta_fact_records(facts, subject_ids=event_ids)
    result: dict[str, tuple[str, str]] = {}

    for doc_version_id in sorted(subject_ids):
        matching_edges = event_edges[event_edges["doc_version_id"] == doc_version_id]
        for _, edge in matching_edges.iterrows():
            event_id = str(edge["event_id"])
            event_record = event_artifacts.get(event_id)
            if event_record is None:
                continue
            event_artifact_id, _ = event_record
            event = _try_load_world_event(cas, event_artifact_id)
            if event is None or event.event_id != event_id:
                continue

            output_world_ids = {ref.world_id for ref in event.outputs if ref.world_id is not None}
            input_world_ids = {ref.world_id for ref in event.inputs if ref.world_id is not None}
            fetch_binding = event.event_kind == EventKind.FETCH_DOC and {
                doc_source_id,
                doc_version_id,
            }.issubset(output_world_ids)
            legal_meta_update_binding = (
                event.event_kind == EventKind.VALIDATE
                and event.props.get("pipeline") == "lex.corpus.ingest_v1"
                and doc_version_id in input_world_ids
            )
            structure_meta_update_binding = (
                event.event_kind == EventKind.STRUCTURE_DOC
                and event.props.get("pipeline") == "lex.corpus.structure_v1"
                and doc_version_id in input_world_ids
            )
            if not (fetch_binding or legal_meta_update_binding or structure_meta_update_binding):
                continue

            artifact_outputs = {
                ref.artifact_id for ref in event.outputs if ref.artifact_id is not None
            }
            meta_artifact_ids: list[str] = []
            for artifact_id in sorted(artifact_outputs):
                meta = _try_load_doc_meta(cas, artifact_id)
                if meta is None:
                    continue
                if (
                    meta.doc_source_id == doc_source_id
                    and meta.doc_version_id == doc_version_id
                    and (not fetch_binding or str(meta.raw_ref) in artifact_outputs)
                ):
                    meta_artifact_ids.append(artifact_id)
            if len(meta_artifact_ids) != 1:
                continue
            meta_artifact_id = meta_artifact_ids[0]
            if structure_meta_update_binding:
                output_meta = _try_load_doc_meta(cas, meta_artifact_id)
                input_artifact_ids = {
                    ref.artifact_id for ref in event.inputs if ref.artifact_id is not None
                }
                input_meta_matches = []
                for input_artifact_id in sorted(input_artifact_ids):
                    input_meta = _try_load_doc_meta(cas, input_artifact_id)
                    if (
                        input_meta is not None
                        and input_meta.doc_source_id == doc_source_id
                        and input_meta.doc_version_id == doc_version_id
                    ):
                        input_meta_matches.append(input_meta)
                if output_meta is None or len(input_meta_matches) != 1:
                    continue
                input_meta = input_meta_matches[0]
                lex_props = output_meta.props.get("lex")
                lex_props = lex_props if isinstance(lex_props, dict) else {}
                provision_index_ref = lex_props.get("provision_index_ref")
                if (
                    output_meta.normalized_ref is None
                    or output_meta.normalized_ref != input_meta.normalized_ref
                    or output_meta.normalized_ref not in input_artifact_ids
                    or not isinstance(provision_index_ref, str)
                    or provision_index_ref not in artifact_outputs
                ):
                    continue
            result[doc_version_id] = (meta_artifact_id, str(edge["tx_time"]))
            break

        if doc_version_id in result:
            continue
        direct_record = direct.get(doc_version_id)
        if direct_record is None:
            continue
        artifact_id, known_at = direct_record
        meta = _try_load_doc_meta(cas, artifact_id)
        if meta is None:
            continue
        if meta.doc_source_id == doc_source_id and meta.doc_version_id == doc_version_id:
            result[doc_version_id] = (artifact_id, known_at)

    return result


def _read_doc_meta_binding(
    cas: FileSystemCAS,
    *,
    doc_source_id: str,
    doc_version_id: str,
    doc_meta_artifact_id: str,
) -> tuple[DocMeta | None, str | None, list[str]]:
    """Read exact DocMeta and verify its content-addressed raw input lineage."""
    issues: list[str] = []
    try:
        meta = load_doc_meta_artifact(cas, doc_meta_artifact_id, error_cls=LexValidationError)
    except Exception:
        return None, None, [f"unreadable_doc_meta:{doc_version_id}"]

    if meta.doc_source_id != doc_source_id:
        issues.append(f"doc_source_id_mismatch:{doc_version_id}")
    if meta.doc_version_id != doc_version_id:
        issues.append(f"doc_version_id_mismatch:{doc_version_id}")
    try:
        validate_doc_meta_ids(meta)
    except Exception:
        issues.append(f"doc_meta_identity_invalid:{doc_version_id}")

    raw_ref = str(meta.raw_ref)
    try:
        meta_id = ArtifactID.model_validate(doc_meta_artifact_id)
        raw_id = ArtifactID.model_validate(raw_ref)
        meta_manifest = cas.get_manifest(meta_id)
        raw_manifest = cas.get_manifest(raw_id)
        meta_report = cas.verify(meta_id)
        raw_report = cas.verify(raw_id)
        if (
            meta_manifest.artifact_id != meta_id
            or meta_manifest.kind != "fabric.world.doc_meta"
            or not meta_report.ok
        ):
            issues.append(f"doc_meta_artifact_unverified:{doc_version_id}")
        if raw_manifest.artifact_id != raw_id or not raw_report.ok:
            issues.append(f"raw_artifact_unverified:{doc_version_id}")
        if not any(
            ref.artifact_id == raw_id and ref.role == "raw_ref" for ref in meta_manifest.inputs
        ):
            issues.append(f"raw_ref_lineage_mismatch:{doc_version_id}")
    except Exception:
        issues.append(f"artifact_lineage_unavailable:{doc_version_id}")
    return meta, raw_ref, issues


def _metadata_value(meta: DocMeta, field: str) -> object:
    """Read a temporal value from its nested owner location before the legacy flat field."""
    lex_props = meta.props.get("lex") if isinstance(meta.props, dict) else None
    lex = lex_props if isinstance(lex_props, dict) else {}
    temporal = lex.get("temporal") if isinstance(lex.get("temporal"), dict) else {}
    if field in temporal and temporal[field] is not None:
        return temporal[field]
    return lex.get(field)


def _metadata_text(
    value: object,
    *,
    field: str,
    doc_version_id: str,
    issues: list[str],
) -> str | None:
    """Preserve malformed source values as text while recording a typed quality issue."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    issues.append(f"invalid_iso:{field}:{doc_version_id}")
    return str(value)


def _temporal_metadata(
    meta: DocMeta,
    *,
    doc_version_id: str,
) -> tuple[str | None, str | None, str | None, str, str | None, list[str]]:
    """Return source dates, explicit end semantics, temporal status, and issues."""
    issues: list[str] = []
    published_at = _metadata_text(
        _metadata_value(meta, "published_at"),
        field="published_at",
        doc_version_id=doc_version_id,
        issues=issues,
    )
    effective_from = _metadata_text(
        _metadata_value(meta, "effective_from"),
        field="effective_from",
        doc_version_id=doc_version_id,
        issues=issues,
    )
    effective_to = _metadata_text(
        _metadata_value(meta, "effective_to"),
        field="effective_to",
        doc_version_id=doc_version_id,
        issues=issues,
    )
    temporal_resolution_value = _metadata_value(meta, "temporal_resolution_status")
    temporal_resolution_status = (
        str(temporal_resolution_value).strip().lower()
        if temporal_resolution_value is not None
        else None
    )
    raw_end_status = _metadata_value(meta, "effective_to_status")
    if raw_end_status is None or raw_end_status == "":
        effective_to_status = "unknown"
    elif isinstance(raw_end_status, str) and raw_end_status in {"open", "bounded", "unknown"}:
        effective_to_status = str(raw_end_status)
    else:
        effective_to_status = "unknown"
        issues.append(f"invalid_effective_to_status:{doc_version_id}")

    _, invalid_to = parse_version_date(effective_to)
    if invalid_to:
        issues.append(f"invalid_iso:effective_to:{doc_version_id}")
        effective_to_status = "unknown"
    elif effective_to is not None and effective_to.strip():
        if effective_to_status == "open":
            issues.append(f"effective_to_status_conflicts_with_date:{doc_version_id}")
            effective_to_status = "unknown"
        else:
            effective_to_status = "bounded"
    elif effective_to_status == "bounded":
        issues.append(f"bounded_effective_to_missing_date:{doc_version_id}")
        effective_to_status = "unknown"

    return (
        published_at,
        effective_from,
        effective_to,
        effective_to_status,
        temporal_resolution_status,
        issues,
    )


def _load_world_facts(fact_log_root: Path) -> pd.DataFrame:
    return load_world_facts(
        fact_log_root,
        columns=_FACT_COLUMNS,
        read_error_cls=LexVersioningError,
    )


def _entry_sort_key(
    entry: VersionEntryV2,
    parsed_effective_from: dict[str, date | None],
    parsed_published_at: dict[str, date | None],
) -> tuple[str, str, str]:
    temporal = parsed_effective_from.get(entry.doc_version_id)
    if temporal is None:
        temporal = parsed_published_at.get(entry.doc_version_id)
    temporal_key = temporal.isoformat() if temporal is not None else "9999-12-31"
    return (temporal_key, entry.doc_version_id, entry.doc_meta_artifact_id or "")


def _has_overlaps(
    entries: list[VersionEntryV2],
    parsed_effective_from: dict[str, date | None],
    parsed_effective_to: dict[str, date | None],
) -> bool:
    ranged: list[tuple[date, date]] = []
    for entry in entries:
        start = parsed_effective_from.get(entry.doc_version_id)
        if start is None:
            continue
        if entry.effective_to_status == "open":
            end = date.max
        elif entry.effective_to_status == "bounded":
            end = parsed_effective_to.get(entry.doc_version_id)
            if end is None:
                continue
        else:
            continue
        if end < start:
            continue
        ranged.append((start, end))

    ranged.sort(key=lambda item: item[0])
    for idx in range(len(ranged)):
        start_i, end_i = ranged[idx]
        for jdx in range(idx + 1, len(ranged)):
            start_j, end_j = ranged[jdx]
            if start_j > end_i:
                break
            if start_i <= end_j and start_j <= end_i:
                return True
    return False


def build_version_index(
    *,
    cas: FileSystemCAS,
    fact_log_root: Path,
    doc_source_id: str,
    options: LexVersionIndexOptions | None = None,
    segment_name: str | None = None,
) -> LexVersionIndexResult:
    """Persist a version-selection index for every known revision of one legal source.

    Args:
        cas: Artifact store containing per-revision ``DocMeta`` payloads.
        fact_log_root: Fact-log root where ``DOC_HAS_VERSION`` and latest ``WORLD_ARTIFACT_ID``
            facts are read and where pointer/event facts are appended.
        doc_source_id: Shared source id whose revisions should be indexed.
        options: Optional selection policy and provenance settings.
        segment_name: Optional world segment name prefix.

    Returns:
        Version-index artifact id, source-properties pointer artifact id, emitted provenance
        references, revision count, and quality warnings such as unresolved temporal metadata.

    Raises:
        LexVersioningError: If no revisions exist for ``doc_source_id`` or persistence fails.
        LexValidationError: If temporal metadata violates the expected contract.
    """
    opts = options or LexVersionIndexOptions()

    try:
        facts = _load_world_facts(fact_log_root)

        has_version_rows = facts[
            (facts["predicate_id"] == rel(EdgeKind.DOC_HAS_VERSION))
            & (facts["subject_id"] == doc_source_id)
            & (facts["target_id"].notna())
        ]
        doc_version_ids = sorted({str(value) for value in has_version_rows["target_id"].tolist()})
        if not doc_version_ids:
            raise LexVersioningError(
                "no doc versions found for doc_source_id",
                doc_source_id=doc_source_id,
            )

        latest_meta = _source_meta_fact_records(
            facts,
            cas=cas,
            doc_source_id=doc_source_id,
            subject_ids=set(doc_version_ids),
        )
        quality_issues: list[str] = []
        entries: list[VersionEntryV2] = []
        parsed_effective_from: dict[str, date | None] = {}
        parsed_effective_to: dict[str, date | None] = {}
        parsed_published_at: dict[str, date | None] = {}

        for doc_version_id in doc_version_ids:
            latest_record = latest_meta.get(doc_version_id)
            if latest_record is None:
                issue = f"missing_meta_artifact:{doc_version_id}"
                quality_issues.append(issue)
                entries.append(
                    VersionEntryV2(
                        doc_version_id=doc_version_id,
                        doc_meta_artifact_id=None,
                        raw_ref=None,
                        effective_to_status="unknown",
                        confidence="0.3",
                        quality_issues=[issue],
                    )
                )
                parsed_effective_from[doc_version_id] = None
                parsed_effective_to[doc_version_id] = None
                parsed_published_at[doc_version_id] = None
                continue

            meta_artifact_id, known_at_raw = latest_record
            entry_issues: list[str] = []
            meta, raw_ref, binding_issues = _read_doc_meta_binding(
                cas,
                doc_source_id=doc_source_id,
                doc_version_id=doc_version_id,
                doc_meta_artifact_id=meta_artifact_id,
            )
            entry_issues.extend(binding_issues)
            known_at_value = parse_iso_datetime(known_at_raw)
            known_at = to_iso_utc(known_at_value) if known_at_value is not None else None
            if known_at is None:
                entry_issues.append(f"invalid_known_at:{doc_version_id}")

            if meta is None:
                entry = VersionEntryV2(
                    doc_version_id=doc_version_id,
                    doc_meta_artifact_id=meta_artifact_id,
                    raw_ref=None,
                    known_at=known_at,
                    effective_to_status="unknown",
                    confidence="0.3",
                    quality_issues=sorted(set(entry_issues)),
                )
                parsed_effective_from[doc_version_id] = None
                parsed_effective_to[doc_version_id] = None
                parsed_published_at[doc_version_id] = None
                entries.append(entry)
                quality_issues.extend(entry.quality_issues)
                continue

            (
                published_at,
                effective_from,
                effective_to,
                effective_to_status,
                temporal_resolution_status,
                temporal_issues,
            ) = _temporal_metadata(meta, doc_version_id=doc_version_id)
            entry_issues.extend(temporal_issues)
            parsed_pub = _parse_iso_date(
                published_at,
                field="published_at",
                issues=entry_issues,
                doc_version_id=doc_version_id,
            )
            parsed_from = _parse_iso_date(
                effective_from,
                field="effective_from",
                issues=entry_issues,
                doc_version_id=doc_version_id,
            )
            parsed_to = _parse_iso_date(
                effective_to,
                field="effective_to",
                issues=entry_issues,
                doc_version_id=doc_version_id,
            )
            if effective_from is None or not effective_from.strip():
                entry_issues.append(f"missing_effective_from:{doc_version_id}")
            if effective_to_status == "unknown":
                entry_issues.append(f"unknown_effective_to:{doc_version_id}")
            if temporal_resolution_status and temporal_resolution_status != "resolved":
                entry_issues.append(f"unresolved_temporal:{doc_version_id}")
            if parsed_from is not None and parsed_to is not None and parsed_to < parsed_from:
                entry_issues.append(f"invalid_effective_interval:{doc_version_id}")

            try:
                retrieved_at = to_iso_utc(meta.retrieved_at)
            except (TypeError, ValueError):
                retrieved_at = None
                entry_issues.append(f"invalid_retrieved_at:{doc_version_id}")

            confidence = (
                "1.0"
                if parsed_from is not None
                and effective_to_status in {"open", "bounded"}
                and not entry_issues
                else "0.3"
            )
            entry = VersionEntryV2(
                doc_version_id=doc_version_id,
                doc_meta_artifact_id=meta_artifact_id,
                official_id=meta.official_id,
                canonical_url=meta.canonical_url,
                raw_ref=raw_ref,
                published_at=published_at,
                effective_from=effective_from,
                effective_to=effective_to,
                effective_to_status=effective_to_status,
                retrieved_at=retrieved_at,
                known_at=known_at,
                temporal_resolution_status=temporal_resolution_status,
                confidence=confidence,
                quality_issues=sorted(set(entry_issues)),
            )
            entries.append(entry)
            quality_issues.extend(entry.quality_issues)
            parsed_published_at[doc_version_id] = parsed_pub
            parsed_effective_from[doc_version_id] = parsed_from
            parsed_effective_to[doc_version_id] = parsed_to

        entries = sorted(
            entries,
            key=lambda entry: _entry_sort_key(entry, parsed_effective_from, parsed_published_at),
        )

        if _has_overlaps(entries, parsed_effective_from, parsed_effective_to):
            quality_issues.append("overlapping_effective_ranges")

        version_index = VersionIndexV2(
            doc_source_id=doc_source_id,
            selection_policy_id=opts.selection_policy_id,
            versions=entries,
            quality_issues=sorted(set(quality_issues)),
            notes=[],
        )
        version_index_artifact_id = persist_version_index(cas, version_index)

        doc_source_props = DocSourcePropsV1(
            doc_source_id=doc_source_id,
            version_index_ref=version_index_artifact_id,
            updated_at_iso=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            notes=[],
        )
        doc_source_props_artifact_id = persist_doc_source_props(cas, doc_source_props)

        stable_prov = stable_world_provenance_v1()
        facts_out = []
        if opts.write_doc_source_props_pointer:
            facts_out.extend(
                emit_world_node_facts(
                    node_id=doc_source_id,
                    kind=NodeKind.DOC_SOURCE,
                    label=None,
                    artifact_id=None,
                    props_ref=doc_source_props_artifact_id,
                    provenance=stable_prov,
                )
            )

        input_refs = [WorldObjectRef(world_id=doc_source_id)]
        input_refs.extend(
            WorldObjectRef(world_id=doc_version_id) for doc_version_id in doc_version_ids
        )
        input_refs.extend(
            WorldObjectRef(artifact_id=entry.doc_meta_artifact_id) for entry in entries
        )
        output_refs = [
            WorldObjectRef(artifact_id=version_index_artifact_id),
            WorldObjectRef(artifact_id=doc_source_props_artifact_id),
        ]
        event = build_deterministic_world_event(
            event_kind=EventKind.VALIDATE,
            agent_id=opts.lex_agent_id,
            agent_type=ProvAgentType.SYSTEM,
            agent_label="Lex Corpus",
            activity_id=opts.lex_activity_id,
            activity_type=ProvActivityType.VALIDATE,
            activity_label="Build legal version index",
            activity_parameters={
                "pipeline": "lex.corpus.versioning_v1",
                "selection_policy_id": opts.selection_policy_id,
                "versions_count": len(entries),
            },
            inputs=input_refs,
            outputs=output_refs,
            props={
                "pipeline": "lex.corpus.versioning_v1",
                "selection_policy_id": opts.selection_policy_id,
            },
        )
        event_id = event.event_id
        event_artifact_id = persist_world_event_with_facts(
            cas=cas,
            event=event,
            facts=facts_out,
        )

        segment_base = segment_name or "lex_version_index"
        segment_suffix = event_id.split("sha256_", 1)[-1][:12]
        manifest = write_world_fact_segment(
            facts_out,
            fact_log_root=fact_log_root,
            segment_name=f"{segment_base}_{segment_suffix}",
        )
        append_world_segment_index(manifest, fact_log_root=fact_log_root)

        return LexVersionIndexResult(
            doc_source_id=doc_source_id,
            version_index_artifact_id=version_index_artifact_id,
            doc_source_props_artifact_id=doc_source_props_artifact_id,
            world_event_id=event_id,
            world_event_artifact_id=event_artifact_id,
            world_segment_manifest=manifest,
            versions_count=len(entries),
            quality_issues=version_index.quality_issues,
        )
    except LexError:
        raise
    except Exception as exc:
        raise LexVersioningError(
            f"failed to build version index: {exc}",
            doc_source_id=doc_source_id,
        ) from exc


def _latest_props_ref(
    facts: pd.DataFrame,
    *,
    doc_source_id: str,
) -> str | None:
    subset = facts[
        (facts["subject_id"] == doc_source_id)
        & (facts["predicate_id"] == WORLD_PROPS_REF)
        & (facts["object_value"].notna())
    ].copy()
    if subset.empty:
        return None
    subset["tx_time"] = subset["tx_time"].fillna("").astype(str)
    subset["fact_id"] = subset["fact_id"].fillna("").astype(str)
    subset = subset.sort_values(by=["tx_time", "fact_id"], ascending=[False, False])
    return str(subset.iloc[0]["object_value"])


def _candidate_rank(
    candidate: dict[str, str | None],
    *,
    parsed_effective_from: dict[str, date | None],
    parsed_published_at: dict[str, date | None],
) -> tuple[date, date, str]:
    doc_version_id = str(candidate["doc_version_id"])
    return (
        parsed_effective_from.get(doc_version_id) or date.min,
        parsed_published_at.get(doc_version_id) or date.min,
        doc_version_id,
    )


def _entry_candidates(entries: list[VersionEntryV2]) -> list[dict[str, str | None]]:
    """Expose every version candidate with separate source-time semantics."""
    return [
        {
            "doc_version_id": entry.doc_version_id,
            "doc_meta_artifact_id": entry.doc_meta_artifact_id,
            "official_id": entry.official_id,
            "canonical_url": entry.canonical_url,
            "raw_ref": entry.raw_ref,
            "published_at": entry.published_at,
            "effective_from": entry.effective_from,
            "effective_to": entry.effective_to,
            "effective_to_status": entry.effective_to_status,
            "retrieved_at": entry.retrieved_at,
            "known_at": entry.known_at,
            "temporal_resolution_status": entry.temporal_resolution_status,
        }
        for entry in entries
    ]


def _entry_readback_issues(
    cas: FileSystemCAS,
    *,
    doc_source_id: str,
    entry: VersionEntryV2,
) -> list[str]:
    """Reconcile one stored candidate against its exact current DocMeta and raw artifact."""
    if entry.doc_meta_artifact_id is None:
        return [f"missing_meta_artifact:{entry.doc_version_id}"]
    meta, raw_ref, issues = _read_doc_meta_binding(
        cas,
        doc_source_id=doc_source_id,
        doc_version_id=entry.doc_version_id,
        doc_meta_artifact_id=entry.doc_meta_artifact_id,
    )
    if meta is None:
        return issues
    if raw_ref != entry.raw_ref:
        issues.append(f"version_index_raw_ref_mismatch:{entry.doc_version_id}")
    if meta.official_id != entry.official_id or meta.canonical_url != entry.canonical_url:
        issues.append(f"version_index_source_identity_mismatch:{entry.doc_version_id}")
    try:
        retrieved_at = to_iso_utc(meta.retrieved_at)
    except (TypeError, ValueError):
        retrieved_at = None
    if retrieved_at != entry.retrieved_at:
        issues.append(f"version_index_retrieved_at_mismatch:{entry.doc_version_id}")
    (
        published_at,
        effective_from,
        effective_to,
        effective_to_status,
        temporal_resolution_status,
        temporal_issues,
    ) = _temporal_metadata(meta, doc_version_id=entry.doc_version_id)
    if temporal_issues:
        issues.extend(temporal_issues)
    if (
        published_at != entry.published_at
        or effective_from != entry.effective_from
        or effective_to != entry.effective_to
        or effective_to_status != entry.effective_to_status
        or temporal_resolution_status != entry.temporal_resolution_status
    ):
        issues.append(f"version_index_temporal_metadata_mismatch:{entry.doc_version_id}")
    return sorted(set(issues))


def _current_world_issues(
    facts: pd.DataFrame,
    *,
    cas: FileSystemCAS,
    doc_source_id: str,
    index: VersionIndexV2,
) -> list[str]:
    """Reject stale or incomplete indexes against the exact current fact-log candidate set."""
    version_rows = facts[
        (facts["predicate_id"] == rel(EdgeKind.DOC_HAS_VERSION))
        & (facts["subject_id"] == doc_source_id)
        & (facts["target_id"].notna())
    ]
    current_version_ids = {str(value) for value in version_rows["target_id"].tolist()}
    indexed_version_ids = {entry.doc_version_id for entry in index.versions}
    issues: list[str] = []
    if current_version_ids != indexed_version_ids:
        issues.append("version_index_candidate_census_mismatch")

    latest = _source_meta_fact_records(
        facts,
        cas=cas,
        doc_source_id=doc_source_id,
        subject_ids=current_version_ids,
    )
    by_version = {entry.doc_version_id: entry for entry in index.versions}
    for doc_version_id in sorted(current_version_ids.union(indexed_version_ids)):
        entry = by_version.get(doc_version_id)
        record = latest.get(doc_version_id)
        if entry is None:
            issues.append(f"version_index_candidate_missing:{doc_version_id}")
            continue
        if record is None:
            if entry.doc_meta_artifact_id is not None:
                issues.append(f"version_index_doc_meta_pointer_stale:{doc_version_id}")
            continue
        meta_artifact_id, known_at_raw = record
        if meta_artifact_id != entry.doc_meta_artifact_id:
            issues.append(f"version_index_doc_meta_pointer_stale:{doc_version_id}")
        known_at_value = parse_iso_datetime(known_at_raw)
        known_at = to_iso_utc(known_at_value) if known_at_value is not None else None
        if known_at is None or known_at != entry.known_at:
            issues.append(f"version_index_known_at_mismatch:{doc_version_id}")
    return sorted(set(issues))


def resolve_active_version(
    *,
    cas: FileSystemCAS,
    doc_source_id: str,
    as_of_iso: str,
    strategy: ActiveVersionStrategy | None = None,
) -> ActiveVersionResult:
    """Resolve a legal rendition only from a current, identity-bound V2 version index.

    Legacy V1 indexes remain readable for history but return an unresolved result and must be
    rebuilt. Missing or malformed end dates never become open intervals. The current candidate
    set, exact DocMeta/raw lineage, and temporal fields are reconciled before a rendition can be
    selected.
    """
    strat = strategy or ActiveVersionStrategy()

    try:
        if strat.mode != "by_version_index_v1":
            raise LexValidationError(f"unsupported resolve mode: {strat.mode}")
        if strat.as_of_semantics != "date_inclusive":
            raise LexValidationError(f"unsupported as_of_semantics: {strat.as_of_semantics}")
        if strat.tie_breaker != "effective_from_then_published_then_doc_version_id":
            raise LexValidationError(f"unsupported tie_breaker: {strat.tie_breaker}")

        explanation: list[str] = []
        as_of_date, invalid_as_of = parse_version_date(as_of_iso)
        if invalid_as_of or as_of_date is None:
            raise LexValidationError(f"invalid as_of_iso: {as_of_iso}")
        as_of_norm = as_of_date.isoformat()
        explanation.append(f"as_of_normalized={as_of_norm}")

        fact_log_root = strat.fact_log_root or Path(cas.root).parent
        facts = _load_world_facts(fact_log_root)
        if strat.version_index_artifact_id is not None:
            version_index_artifact_id = strat.version_index_artifact_id
            explanation.append("using explicit strategy.version_index_artifact_id")
        else:
            explanation.append(f"using fact_log_root={fact_log_root}")
            props_ref = _latest_props_ref(facts, doc_source_id=doc_source_id)
            if props_ref is None:
                raise LexNotReadyError(
                    (
                        "version index pointer not found; run build_version_index "
                        "or pass version_index_artifact_id"
                    ),
                    doc_source_id=doc_source_id,
                )
            doc_source_props = load_doc_source_props(cas, props_ref)
            version_index_artifact_id = doc_source_props.version_index_ref
            explanation.append(f"resolved props_ref={props_ref}")

        index = load_version_index(cas, version_index_artifact_id)
        if index.doc_source_id != doc_source_id:
            raise LexValidationError(
                "version index doc_source_id mismatch",
                doc_source_id=doc_source_id,
                details={"index_doc_source_id": index.doc_source_id},
            )
        if isinstance(index, VersionIndexV1):
            legacy_candidates = [
                {
                    "doc_version_id": entry.doc_version_id,
                    "doc_meta_artifact_id": entry.doc_meta_artifact_id,
                    "published_at": entry.published_at,
                    "effective_from": entry.effective_from,
                    "effective_to": entry.effective_to,
                    "effective_to_status": "unknown",
                    "raw_ref": None,
                    "retrieved_at": None,
                    "known_at": None,
                }
                for entry in index.versions
            ]
            explanation.append("legacy_v1_index_requires_v2_rebuild")
            return ActiveVersionResult(
                doc_source_id=doc_source_id,
                as_of_iso=as_of_norm,
                selected_doc_version_id=None,
                selected_doc_meta_artifact_id=None,
                selection_policy_id=index.selection_policy_id,
                used_version_index_artifact_id=version_index_artifact_id,
                explanation=explanation,
                candidates=legacy_candidates,
                resolution_status="unresolved",
            )

        entries = index.versions
        candidates = _entry_candidates(entries)
        explanation.append(f"versions_total={len(candidates)}")
        resolution_issues = list(index.quality_issues)
        resolution_issues.extend(
            _current_world_issues(facts, cas=cas, doc_source_id=doc_source_id, index=index)
        )

        parsed_effective_from: dict[str, date | None] = {}
        parsed_effective_to: dict[str, date | None] = {}
        parsed_published_at: dict[str, date | None] = {}
        for entry in entries:
            resolution_issues.extend(entry.quality_issues)
            resolution_issues.extend(
                _entry_readback_issues(cas, doc_source_id=doc_source_id, entry=entry)
            )
            issues: list[str] = []
            parsed_from = _parse_iso_date(
                entry.effective_from,
                field="effective_from",
                issues=issues,
                doc_version_id=entry.doc_version_id,
            )
            parsed_to = _parse_iso_date(
                entry.effective_to,
                field="effective_to",
                issues=issues,
                doc_version_id=entry.doc_version_id,
            )
            parsed_published = _parse_iso_date(
                entry.published_at,
                field="published_at",
                issues=issues,
                doc_version_id=entry.doc_version_id,
            )
            resolution_issues.extend(issues)
            parsed_effective_from[entry.doc_version_id] = parsed_from
            parsed_effective_to[entry.doc_version_id] = parsed_to
            parsed_published_at[entry.doc_version_id] = parsed_published
            if parsed_from is None:
                resolution_issues.append(f"unresolved_effective_from:{entry.doc_version_id}")
            if entry.effective_to_status == "unknown":
                resolution_issues.append(f"unresolved_effective_to:{entry.doc_version_id}")
            if entry.effective_to_status == "bounded" and parsed_to is None:
                resolution_issues.append(f"invalid_bounded_effective_to:{entry.doc_version_id}")
            if entry.temporal_resolution_status and entry.temporal_resolution_status != "resolved":
                resolution_issues.append(f"unresolved_temporal:{entry.doc_version_id}")

        if _has_overlaps(entries, parsed_effective_from, parsed_effective_to):
            resolution_issues.append("overlapping_effective_ranges")
        resolution_issues = sorted(set(resolution_issues))
        if resolution_issues:
            explanation.extend(f"unresolved:{issue}" for issue in resolution_issues)
            return ActiveVersionResult(
                doc_source_id=doc_source_id,
                as_of_iso=as_of_norm,
                selected_doc_version_id=None,
                selected_doc_meta_artifact_id=None,
                selection_policy_id=index.selection_policy_id,
                used_version_index_artifact_id=version_index_artifact_id,
                explanation=explanation,
                candidates=candidates,
                resolution_status="unresolved",
            )

        effective_candidates = [
            entry
            for entry in entries
            if parsed_effective_from[entry.doc_version_id] <= as_of_date
            and (
                entry.effective_to_status == "open"
                or (
                    entry.effective_to_status == "bounded"
                    and parsed_effective_to[entry.doc_version_id] is not None
                    and as_of_date <= parsed_effective_to[entry.doc_version_id]
                )
            )
        ]
        explanation.append(f"effective_candidates={len(effective_candidates)}")
        selected = max(
            effective_candidates,
            key=lambda entry: _candidate_rank(
                {
                    "doc_version_id": entry.doc_version_id,
                    "effective_from": entry.effective_from,
                    "published_at": entry.published_at,
                },
                parsed_effective_from=parsed_effective_from,
                parsed_published_at=parsed_published_at,
            ),
            default=None,
        )
        if selected is None:
            explanation.append("no_resolved_temporal_candidate")
            resolution_status: Literal["selected", "not_effective", "unresolved"] = "not_effective"
            selected_effective_from = None
            selected_effective_to = None
            selected_end_status: Literal["open", "bounded", "unknown"] | None = None
        else:
            explanation.append(
                "selected via effective range with tie-break: "
                "effective_from, published_at, doc_version_id"
            )
            resolution_status = "selected"
            selected_effective_from = selected.effective_from
            selected_effective_to = selected.effective_to
            selected_end_status = selected.effective_to_status

        return ActiveVersionResult(
            doc_source_id=doc_source_id,
            as_of_iso=as_of_norm,
            selected_doc_version_id=(None if selected is None else selected.doc_version_id),
            selected_doc_meta_artifact_id=(
                None if selected is None else selected.doc_meta_artifact_id
            ),
            selection_policy_id=index.selection_policy_id,
            used_version_index_artifact_id=version_index_artifact_id,
            explanation=explanation,
            candidates=candidates if strat.include_candidates else [],
            resolution_status=resolution_status,
            effective_from=selected_effective_from,
            effective_to=selected_effective_to,
            effective_to_status=selected_end_status,
        )
    except LexError:
        raise
    except Exception as exc:
        raise LexVersioningError(
            f"failed to resolve active version: {exc}",
            doc_source_id=doc_source_id,
        ) from exc


__all__ = ["build_version_index", "parse_version_date", "resolve_active_version"]
