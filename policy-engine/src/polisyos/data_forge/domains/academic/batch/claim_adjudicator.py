"""Authority-neutral transport for academic claim adjudication.

Data Forge freezes extraction bytes and materializes a verified Scientist
receipt. It deliberately does not decide whether a claim is publishable.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactWriteOptions,
    FileSystemCAS,
    InputRef,
    ProducerInfo,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.canon import CanonSpec
from polisyos.data_forge.domains.academic.batch.claim_adjudication_verifier import (
    ClaimAdjudicationVerifier,
    require_selected_artifact_ref,
    selected_artifact_ref_for_input,
)
from polisyos.data_forge.domains.academic.batch.claim_ids import stable_claim_id
from polisyos.data_forge.kernel.io import atomic_write_json, atomic_write_text
from polisyos.data_forge.kernel.pipeline.manifests import write_stage_manifest
from polisyos.ir.analytics.literature import (
    AdmittedClaimAdjudicationBatch,
    ArticleExtractionResult,
    CausalClaim,
    ClaimAdjudicationInputBatch,
    ClaimAdjudicationInputItem,
)

if TYPE_CHECKING:
    from pathlib import Path

    import duckdb

    from polisyos.core.artifacts import CoreJSONArtifactStore
    from polisyos.data_forge.domains.academic.batch.config import AcademicBatchConfig

_INPUT_KIND = "data_forge.academic.claim_adjudication.input_batch"
_INPUT_SCHEMA = "polisyos.ir.analytics.literature.ClaimAdjudicationInputBatch"
_SOURCE_KIND = "data_forge.academic.claim_adjudication.extraction_source"
_RETRACTION_KIND = "data_forge.academic.claim_adjudication.retraction_source"
_STATUS_REPLAY_KIND = "data_forge.academic.claim_adjudication.status_replay"
_STATUS_REPLAY_SCHEMA = "polisyos.data_forge.academic.ClaimAdjudicationStatusReplay"
_RESULT_KIND = "scientist.claim_adjudication.admitted_batch"
_RESULT_SCHEMA = "polisyos.ir.analytics.literature.AdmittedClaimAdjudicationBatch"
_INPUT_PRODUCER = "polisyos.data_forge.domains.academic.batch.claim_adjudicator"
_RESULT_PRODUCER = "polisyos.scientist.methods.autotune.claim_adjudication_runtime"
_PublicationStatus = Literal["active", "retracted", "unknown"]
_STATUS_EVENT_OUTCOME: dict[str, _PublicationStatus] = {
    "active": "active",
    "reinstatement": "active",
    "retracted": "retracted",
    "retraction": "retracted",
    "correction": "unknown",
    "expression_of_concern": "unknown",
    "unknown": "unknown",
}


class _PublicationStatusReplay(BaseModel):
    """Retained scoped replay receipt for claim-adjudication status events."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    authority_purpose: Literal["candidate_evidence_recalculation"]
    source_input_ref: ArtifactRef
    status_source_ref: ArtifactRef
    effective_at: datetime
    publication_statuses: dict[str, _PublicationStatus]
    replayed_batch: ClaimAdjudicationInputBatch


def _active_store(
    config: AcademicBatchConfig,
    store: FileSystemCAS | None,
) -> FileSystemCAS:
    return store or FileSystemCAS(config.claim_adjudication_cas_root)


def _source_path(config: AcademicBatchConfig) -> Path:
    if config.resolve_extract_final_results_path.exists():
        return config.resolve_extract_final_results_path
    return config.article_extraction_results_path


def _put_bytes(
    store: FileSystemCAS,
    data: bytes,
    *,
    kind: str,
    schema_name: str,
) -> ArtifactRef:
    ref = store.put_bytes(
        data,
        ArtifactWriteOptions(
            kind=kind,
            media_type="application/x-ndjson",
            schema=SchemaInfo(name=schema_name, version="1.0"),
            producer=ProducerInfo(component=_INPUT_PRODUCER, version="1.0"),
        ),
        return_selected_profile=True,
    )
    return require_selected_artifact_ref(ref, field=kind)


def _parse_article_results(data: bytes) -> list[ArticleExtractionResult]:
    rows: list[ArticleExtractionResult] = []
    for line_number, raw_line in enumerate(data.decode("utf-8").splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            rows.append(ArticleExtractionResult.model_validate_json(raw_line))
        except Exception as exc:
            raise ValueError(f"invalid article extraction at line {line_number}") from exc
    return rows


def _publication_status_from_row(
    row: dict[str, Any],
    *,
    line_number: int,
    publication_status_as_of: datetime | None = None,
) -> _PublicationStatus:
    """Return conservative work status from the latest event effective at the selected time."""
    event_payloads = row.get("publication_status_events")
    if publication_status_as_of is not None and event_payloads is None:
        # A current boolean snapshot has no historical effective-time semantics.
        return "unknown"
    if event_payloads is not None:
        if not isinstance(event_payloads, list) or not event_payloads:
            raise ValueError(f"publication status events at line {line_number} must be nonempty")
        by_event_id: dict[str, tuple[datetime, str, _PublicationStatus, str]] = {}
        for event in event_payloads:
            if not isinstance(event, dict):
                raise ValueError(
                    f"publication status event at line {line_number} must be an object"
                )
            event_id = event.get("event_id")
            event_type = event.get("event_type")
            effective_at = event.get("effective_at")
            source_ref = event.get("source_ref")
            if not all(
                isinstance(value, str) and value.strip() for value in (event_id, event_type)
            ):
                raise ValueError(f"publication status event identity missing at line {line_number}")
            if not isinstance(effective_at, str) or not effective_at.strip():
                raise ValueError(f"publication status event time missing at line {line_number}")
            try:
                occurred_at = datetime.fromisoformat(effective_at.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError(
                    f"publication status event time invalid at line {line_number}"
                ) from exc
            if occurred_at.tzinfo is None:
                raise ValueError(
                    f"publication status event time must be timezone-aware at line {line_number}"
                )
            occurred_at = occurred_at.astimezone(UTC)
            normalized_type = event_type.strip().casefold().replace("-", "_").replace(" ", "_")
            event_status = _STATUS_EVENT_OUTCOME.get(normalized_type, "unknown")
            basis_ref = source_ref.strip() if isinstance(source_ref, str) else ""
            if not basis_ref:
                event_status = "unknown"
            identity = (occurred_at, normalized_type, event_status, basis_ref)
            prior = by_event_id.get(event_id.strip())
            if prior is not None and prior != identity:
                raise ValueError(f"publication status event id conflict at line {line_number}")
            by_event_id[event_id.strip()] = identity
        candidates = tuple(by_event_id.values())
        if publication_status_as_of is not None:
            selected_time = publication_status_as_of.astimezone(UTC)
            candidates = tuple(event for event in candidates if event[0] <= selected_time)
        if not candidates:
            return "unknown"
        latest_time = max(event[0] for event in candidates)
        latest_outcomes = {
            status
            for occurred_at, _kind, status, _basis in candidates
            if occurred_at == latest_time
        }
        return next(iter(latest_outcomes)) if len(latest_outcomes) == 1 else "unknown"

    metadata = row.get("metadata")
    metadata_status = metadata.get("is_retracted") if isinstance(metadata, dict) else None
    flags = [value for value in (row.get("is_retracted"), metadata_status) if value is not None]
    if flags and any(type(value) is not bool for value in flags):
        return "unknown"
    if flags and len(set(flags)) > 1:
        return "unknown"
    retracted_status: _PublicationStatus | None = None
    if flags:
        retracted_status = "retracted" if flags[0] else "active"
    declared_status = row.get("publication_status")
    if declared_status is None:
        return retracted_status or "unknown"
    if not isinstance(declared_status, str):
        return "unknown"
    normalized = declared_status.strip().casefold().replace("-", "_").replace(" ", "_")
    explicit_status = _STATUS_EVENT_OUTCOME.get(normalized, "unknown")
    if retracted_status is not None and explicit_status != retracted_status:
        return "unknown"
    return explicit_status


def _parse_publication_statuses(
    data: bytes,
    *,
    publication_status_as_of: datetime | None = None,
) -> dict[str, _PublicationStatus]:
    """Parse status records, optionally bounded by event effective time."""
    if publication_status_as_of is not None and publication_status_as_of.tzinfo is None:
        raise ValueError("publication status replay time must be timezone-aware")
    statuses: dict[str, _PublicationStatus] = {}
    for line_number, raw_line in enumerate(data.decode("utf-8").splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            row = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid merged record at line {line_number}") from exc
        if not isinstance(row, dict):
            raise ValueError(f"merged record at line {line_number} must be an object")
        work_id = row.get("id") or row.get("openalex_id")
        if not isinstance(work_id, str) or not work_id.strip():
            continue
        normalized_id = work_id.strip()
        status = _publication_status_from_row(
            row, line_number=line_number, publication_status_as_of=publication_status_as_of
        )
        prior_status = statuses.get(normalized_id)
        statuses[normalized_id] = status if prior_status in {None, status} else "unknown"
    return statuses


def _claim_id(result: ArticleExtractionResult, claim: CausalClaim) -> str:
    return claim.claim_id or stable_claim_id(
        work_id=result.openalex_id,
        cause=claim.cause_variable,
        effect=claim.effect_variable,
        claim_text=claim.claim_text,
        direction=claim.direction.value,
        supporting_span_ids=tuple(claim.supporting_span_ids),
    )


def _input_items(
    rows: list[ArticleExtractionResult],
    *,
    retracted_ids: set[str],
    unknown_status_ids: set[str] | None = None,
) -> list[ClaimAdjudicationInputItem]:
    unknown_ids = unknown_status_ids or set()
    claims: list[tuple[ArticleExtractionResult, CausalClaim, str]] = []
    directions: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    for result in rows:
        if result.openalex_id in retracted_ids or result.openalex_id in unknown_ids:
            continue
        for claim in result.causal_claims:
            claim_id = _claim_id(result, claim)
            claims.append((result, claim, claim_id))
            directions[(result.openalex_id, claim.cause_variable, claim.effect_variable)].add(
                claim.direction.value
            )

    items: list[ClaimAdjudicationInputItem] = []
    for result, claim, claim_id in claims:
        direction_set = directions[
            (result.openalex_id, claim.cause_variable, claim.effect_variable)
        ]
        items.append(
            ClaimAdjudicationInputItem(
                claim_id=claim_id,
                openalex_id=result.openalex_id,
                title=result.title,
                methodology=result.methodology,
                methodology_enum=result.methodology_enum,
                source_basis=claim.source_basis,
                text_quality=result.text_quality,
                claim_text=claim.claim_text,
                cause_variable=claim.cause_variable,
                effect_variable=claim.effect_variable,
                direction=claim.direction,
                claim_type_hint=claim.claim_type,
                claim_explicitness=claim.claim_explicitness,
                design_family_hint=claim.design_family_hint,
                effect_size=claim.effect_size,
                scope_conditions=claim.scope_conditions,
                supporting_spans=claim.supporting_spans,
                method_spans=claim.method_spans,
                extraction_model=result.extraction_model,
                extraction_timestamp=result.extraction_timestamp,
                extraction_confidence=float(
                    claim.claim_extraction_confidence
                    if claim.claim_extraction_confidence is not None
                    else result.extraction_confidence
                ),
                intra_paper_contradiction=(
                    "positive" in direction_set and "negative" in direction_set
                ),
            )
        )
    return items


def _to_claim_row(
    result: ArticleExtractionResult,
    claim: CausalClaim,
    *,
    topic_ids: list[str],
    topic_display_names: list[str],
) -> dict[str, Any]:
    subjects = _input_items([result], retracted_ids=set())
    # The current article supplies the complete subject, never an admitted row.
    subject = next(
        item
        for original, item in zip(result.causal_claims, subjects, strict=True)
        if original == claim
    )
    return {
        **subject.model_dump(mode="json"),
        "claim_id": subject.claim_id,
        "work_id": result.openalex_id,
        "title": result.title,
        "year": result.year,
        "topic_ids": topic_ids,
        "topic_display_names": topic_display_names,
        "source_basis": claim.source_basis.value,
        "claim_text": claim.claim_text,
        "claim_type": claim.claim_type.value,
        "cause_text": claim.cause_variable,
        "effect_text": claim.effect_variable,
        "direction": claim.direction.value,
        "design_family_hint": claim.design_family_hint.value,
        "supporting_span_ids": list(claim.supporting_span_ids),
        "method_span_ids": list(claim.method_span_ids),
        "supporting_spans": [span.model_dump(mode="json") for span in claim.supporting_spans],
        "method_spans": [span.model_dump(mode="json") for span in claim.method_spans],
        "supporting_text": "\n".join(span.text for span in claim.supporting_spans),
        "strong_design_evidence": claim.strong_design_evidence,
        "design_quality_tier": claim.design_quality_tier,
        "span_contamination_detected": claim.span_contamination_detected,
        "publish_to_graph": claim.publish_to_graph,
        "publish_blockers": list(claim.publish_blockers),
        "claim_extraction_confidence": float(
            claim.claim_extraction_confidence or result.extraction_confidence
        ),
    }


def _write_ref(path: Path, ref: ArtifactRef) -> None:
    atomic_write_json(path, ref.model_dump(mode="json"))


def _read_ref(path: Path) -> ArtifactRef:
    if not path.exists():
        raise FileNotFoundError(f"missing claim-adjudication receipt pointer: {path}")
    return ArtifactRef.model_validate_json(path.read_text(encoding="utf-8"))


def _strict_lineage(inputs: tuple[InputRef, ...] | list[InputRef]) -> dict[str, str]:
    """Return lineage only when every role occurs exactly once."""
    lineage = {item.role: str(item.artifact_id) for item in inputs}
    if len(lineage) != len(inputs):
        raise ValueError("claim-adjudication lineage contains duplicate roles")
    return lineage


def _strict_selected_lineage(
    store: CoreJSONArtifactStore,
    inputs: tuple[InputRef, ...] | list[InputRef],
) -> dict[str, ArtifactRef]:
    """Resolve each unique result edge by the profile selected at production."""
    _strict_lineage(inputs)
    return {item.role: selected_artifact_ref_for_input(store, item) for item in inputs}


def _input_batch_from_sources(
    source_ref: ArtifactRef,
    retraction_ref: ArtifactRef | None,
    source_bytes: bytes,
    retraction_bytes: bytes,
    *,
    publication_status_as_of: datetime | None = None,
) -> ClaimAdjudicationInputBatch:
    """Recompute a claim denominator from retained extraction and status source bytes."""
    article_results = _parse_article_results(source_bytes)
    publication_statuses = (
        _parse_publication_statuses(
            retraction_bytes, publication_status_as_of=publication_status_as_of
        )
        if retraction_ref is not None
        else {}
    )
    if article_results and retraction_ref is None:
        raise ValueError("claim-adjudication publication status unavailable")
    extracted_work_ids = {result.openalex_id for result in article_results}
    if extracted_work_ids - set(publication_statuses):
        raise ValueError("claim-adjudication publication status missing for extracted works")
    retracted_ids = {work for work, status in publication_statuses.items() if status == "retracted"}
    unknown_ids = {work for work, status in publication_statuses.items() if status == "unknown"}
    return ClaimAdjudicationInputBatch(
        source_artifact_ref=str(source_ref.artifact_id),
        retraction_artifact_ref=str(retraction_ref.artifact_id) if retraction_ref else None,
        items=_input_items(
            article_results, retracted_ids=retracted_ids, unknown_status_ids=unknown_ids
        ),
    )


def _publication_status_snapshot_from_sources(
    source_bytes: bytes,
    status_bytes: bytes,
    *,
    effective_at: datetime,
) -> dict[str, _PublicationStatus]:
    """Select the replayed status of each work in the retained extraction source."""
    article_results = _parse_article_results(source_bytes)
    extracted_work_ids = {result.openalex_id for result in article_results}
    statuses = _parse_publication_statuses(status_bytes, publication_status_as_of=effective_at)
    missing_ids = extracted_work_ids - set(statuses)
    if missing_ids:
        raise ValueError("claim-adjudication publication status missing for extracted works")
    return {work_id: statuses[work_id] for work_id in sorted(extracted_work_ids)}


def produce_claim_adjudication_input(
    config: AcademicBatchConfig,
    *,
    store: FileSystemCAS | None = None,
) -> ArtifactRef:
    """Freeze producer bytes and persist an authority-neutral input batch."""
    started_at = datetime.now(UTC).isoformat()
    active_store = _active_store(config, store)
    source_path = _source_path(config)
    source_bytes = source_path.read_bytes() if source_path.exists() else b""
    source_ref = _put_bytes(
        active_store,
        source_bytes,
        kind=_SOURCE_KIND,
        schema_name="polisyos.ir.analytics.literature.ArticleExtractionResult.ndjson",
    )

    retraction_ref: ArtifactRef | None = None
    retraction_bytes = b""
    if config.merged_records_path.exists():
        retraction_bytes = config.merged_records_path.read_bytes()
        retraction_ref = _put_bytes(
            active_store,
            retraction_bytes,
            kind=_RETRACTION_KIND,
            schema_name="polisyos.data_forge.academic.MergedRecord.ndjson",
        )
    input_batch = _input_batch_from_sources(
        source_ref, retraction_ref, source_bytes, retraction_bytes
    )
    inputs = [input_ref_from_artifact_ref(source_ref, role="extraction_source")]
    if retraction_ref is not None:
        inputs.append(input_ref_from_artifact_ref(retraction_ref, role="retraction_source"))
    input_ref = active_store.put_json(
        input_batch,
        ArtifactWriteOptions(
            kind=_INPUT_KIND,
            media_type="application/json",
            schema=SchemaInfo(name=_INPUT_SCHEMA, version=input_batch.schema_version),
            producer=ProducerInfo(component=_INPUT_PRODUCER, version="1.0"),
            inputs=inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    require_selected_artifact_ref(input_ref, field="raw_input")
    _write_ref(config.claim_adjudication_input_ref_path, input_ref)
    write_stage_manifest(
        manifest_path=config.manifests_dir / "claim_adjudicate.json",
        stage="claim_adjudicate",
        status="input_ready",
        metrics={"claims": len(input_batch.items)},
        artifacts=[config.claim_adjudication_input_ref_path],
        started_at=started_at,
    )
    return input_ref


def validate_claim_adjudication_input_batch(
    store: CoreJSONArtifactStore,
    ref: ArtifactRef,
) -> ClaimAdjudicationInputBatch:
    """Load one raw batch through its exact selected source lineage."""
    from polisyos.core.artifacts import load_core_json_artifact

    require_selected_artifact_ref(ref, field="raw_input")
    manifest = store.get_manifest(ref)
    if manifest.kind != _INPUT_KIND:
        raise ValueError(f"unexpected claim-adjudication input kind: {manifest.kind}")
    if manifest.media_type != "application/json":
        raise ValueError("claim-adjudication input media type mismatch")
    if (
        manifest.artifact_schema is None
        or manifest.artifact_schema.name != _INPUT_SCHEMA
        or manifest.artifact_schema.version != "1.0"
    ):
        raise ValueError("claim-adjudication input schema mismatch")
    if (
        manifest.producer is None
        or str(manifest.producer.component) != _INPUT_PRODUCER
        or manifest.producer.version != "1.0"
    ):
        raise ValueError("claim-adjudication input producer mismatch")
    batch = ClaimAdjudicationInputBatch.model_validate(load_core_json_artifact(store, ref))
    if manifest.artifact_schema.version != batch.schema_version:
        raise ValueError("claim-adjudication input schema mismatch")
    selected_lineage = _strict_selected_lineage(store, manifest.inputs)
    expected_ids = {"extraction_source": batch.source_artifact_ref}
    if batch.retraction_artifact_ref is not None:
        expected_ids["retraction_source"] = batch.retraction_artifact_ref
    if {
        role: str(source_ref.artifact_id) for role, source_ref in selected_lineage.items()
    } != expected_ids:
        raise ValueError("claim-adjudication input lineage mismatch")
    expected_sources = {
        "extraction_source": (
            _SOURCE_KIND,
            "application/x-ndjson",
            "polisyos.ir.analytics.literature.ArticleExtractionResult.ndjson",
            "1.0",
        ),
        "retraction_source": (
            _RETRACTION_KIND,
            "application/x-ndjson",
            "polisyos.data_forge.academic.MergedRecord.ndjson",
            "1.0",
        ),
    }
    for role, source_ref in selected_lineage.items():
        source_manifest = store.get_manifest(source_ref)
        expected_kind, expected_media_type, expected_schema, expected_version = expected_sources[
            role
        ]
        if (
            source_manifest.kind != expected_kind
            or source_manifest.media_type != expected_media_type
            or source_manifest.artifact_schema is None
            or source_manifest.artifact_schema.name != expected_schema
            or source_manifest.artifact_schema.version != expected_version
            or source_manifest.producer is None
            or str(source_manifest.producer.component) != _INPUT_PRODUCER
            or source_manifest.producer.version != "1.0"
        ):
            raise ValueError(f"claim-adjudication input source profile mismatch:{role}")
    expected = _input_batch_from_sources(
        selected_lineage["extraction_source"],
        selected_lineage.get("retraction_source"),
        store.get_bytes(selected_lineage["extraction_source"]),
        (
            store.get_bytes(selected_lineage["retraction_source"])
            if selected_lineage.get("retraction_source") is not None
            else b""
        ),
    )
    if batch != expected:
        raise ValueError("claim-adjudication input derived content mismatch")
    return batch


def replay_claim_adjudication_input_at(
    store: CoreJSONArtifactStore,
    ref: ArtifactRef,
    *,
    effective_at: datetime,
) -> ArtifactRef:
    """Persist a scoped claim-input replay from its selected status event source."""
    from polisyos.core.artifacts import input_ref_from_artifact_ref

    if effective_at.tzinfo is None:
        raise ValueError("publication status replay time must be timezone-aware")
    validate_claim_adjudication_input_batch(store, ref)
    manifest = store.get_manifest(ref)
    selected_lineage = _strict_selected_lineage(store, manifest.inputs)
    status_ref = selected_lineage.get("retraction_source")
    if status_ref is None:
        raise ValueError("publication status replay source missing")
    extraction_bytes = store.get_bytes(selected_lineage["extraction_source"])
    status_bytes = store.get_bytes(status_ref)
    replay_time = effective_at.astimezone(UTC)
    replay = _input_batch_from_sources(
        selected_lineage["extraction_source"],
        status_ref,
        extraction_bytes,
        status_bytes,
        publication_status_as_of=replay_time,
    )
    receipt = _PublicationStatusReplay(
        authority_purpose="candidate_evidence_recalculation",
        source_input_ref=ref,
        status_source_ref=status_ref,
        effective_at=replay_time,
        publication_statuses=_publication_status_snapshot_from_sources(
            extraction_bytes, status_bytes, effective_at=replay_time
        ),
        replayed_batch=replay,
    )
    replay_ref = store.put_json(
        receipt,
        ArtifactWriteOptions(
            kind=_STATUS_REPLAY_KIND,
            media_type="application/json",
            schema=SchemaInfo(name=_STATUS_REPLAY_SCHEMA, version=receipt.schema_version),
            producer=ProducerInfo(component=_INPUT_PRODUCER, version="1.0"),
            inputs=[
                input_ref_from_artifact_ref(ref, role="source_input"),
                input_ref_from_artifact_ref(status_ref, role="status_source"),
            ],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    return require_selected_artifact_ref(replay_ref, field="status_replay")


def _load_verified_claim_adjudication_status_replay(
    store: CoreJSONArtifactStore,
    ref: ArtifactRef,
) -> _PublicationStatusReplay:
    """Load a scoped status replay after resolving and recomputing its lineage."""
    from polisyos.core.artifacts import load_core_json_artifact

    require_selected_artifact_ref(ref, field="status_replay")
    manifest = store.get_manifest(ref)
    if (
        manifest.kind != _STATUS_REPLAY_KIND
        or manifest.media_type != "application/json"
        or manifest.artifact_schema is None
        or manifest.artifact_schema.name != _STATUS_REPLAY_SCHEMA
        or manifest.artifact_schema.version != "1.0"
        or manifest.producer is None
        or str(manifest.producer.component) != _INPUT_PRODUCER
        or manifest.producer.version != "1.0"
    ):
        raise ValueError("claim-adjudication status replay profile mismatch")
    receipt = _PublicationStatusReplay.model_validate(load_core_json_artifact(store, ref))
    if manifest.artifact_schema.version != receipt.schema_version:
        raise ValueError("claim-adjudication status replay profile mismatch")
    if receipt.effective_at.tzinfo is None:
        raise ValueError("publication status replay time must be timezone-aware")

    replay_lineage = _strict_selected_lineage(store, manifest.inputs)
    expected_replay_lineage = {
        "source_input": receipt.source_input_ref,
        "status_source": receipt.status_source_ref,
    }
    if replay_lineage != expected_replay_lineage:
        raise ValueError("claim-adjudication status replay lineage mismatch")

    validate_claim_adjudication_input_batch(store, receipt.source_input_ref)
    source_manifest = store.get_manifest(receipt.source_input_ref)
    source_lineage = _strict_selected_lineage(store, source_manifest.inputs)
    if source_lineage.get("retraction_source") != receipt.status_source_ref:
        raise ValueError("claim-adjudication status replay lineage mismatch")
    extraction_bytes = store.get_bytes(source_lineage["extraction_source"])
    status_bytes = store.get_bytes(receipt.status_source_ref)
    expected_statuses = _publication_status_snapshot_from_sources(
        extraction_bytes,
        status_bytes,
        effective_at=receipt.effective_at.astimezone(UTC),
    )
    expected_batch = _input_batch_from_sources(
        source_lineage["extraction_source"],
        receipt.status_source_ref,
        extraction_bytes,
        status_bytes,
        publication_status_as_of=receipt.effective_at.astimezone(UTC),
    )
    if receipt.publication_statuses != expected_statuses:
        raise ValueError("claim-adjudication status replay derived status mismatch")
    if receipt.replayed_batch != expected_batch:
        raise ValueError("claim-adjudication status replay derived content mismatch")
    return receipt


def read_claim_adjudication_status_replay(
    store: CoreJSONArtifactStore,
    ref: ArtifactRef,
) -> ClaimAdjudicationInputBatch:
    """Read back a replay only after resolving and recomputing its retained lineage."""
    return _load_verified_claim_adjudication_status_replay(store, ref).replayed_batch


def apply_claim_adjudication_status_replay_to_skg(
    conn: duckdb.DuckDBPyConnection,
    store: CoreJSONArtifactStore,
    ref: ArtifactRef,
) -> dict[str, object]:
    """Apply a content-checked scoped status replay to candidate SKG edges and priors."""
    from polisyos.data_forge.domains.academic.knowledge.skg_versioning import SKGVersionManager

    receipt = _load_verified_claim_adjudication_status_replay(store, ref)
    return SKGVersionManager().apply_publication_status_replay(
        conn,
        publication_statuses=receipt.publication_statuses,
        effective_at=receipt.effective_at,
        status_replay_ref=str(ref.artifact_id),
        status_source_ref=str(receipt.status_source_ref.artifact_id),
    )


def load_admitted_claim_adjudication_batch(
    config: AcademicBatchConfig,
    *,
    result_ref: ArtifactRef | None = None,
    store: FileSystemCAS | None = None,
    verifier: ClaimAdjudicationVerifier | None = None,
) -> tuple[AdmittedClaimAdjudicationBatch, ArtifactRef]:
    """Resolve and verify the authority receipt from its exact selected lineage."""
    from polisyos.core.artifacts import load_core_json_artifact

    active_store = _active_store(config, store)
    resolved_ref = result_ref or _read_ref(config.claim_adjudication_result_ref_path)
    if resolved_ref.manifest_profile_sha256 is None:
        raise ValueError("claim_adjudication_result_profile_missing")
    manifest = active_store.get_manifest(resolved_ref)
    if manifest.kind != _RESULT_KIND:
        raise ValueError(f"unexpected claim-adjudication result kind: {manifest.kind}")
    if manifest.artifact_schema is None or manifest.artifact_schema.name != _RESULT_SCHEMA:
        raise ValueError("claim-adjudication result schema mismatch")
    if manifest.producer is None or str(manifest.producer.component) != _RESULT_PRODUCER:
        raise ValueError("claim-adjudication result producer mismatch")
    batch = AdmittedClaimAdjudicationBatch.model_validate(
        load_core_json_artifact(active_store, resolved_ref)
    )
    actual_inputs = _strict_selected_lineage(active_store, manifest.inputs)
    expected_roles = {
        "raw_input",
        "candidate",
        "evaluation",
        "evaluation_receipt",
        "execution_receipt",
        "benchmark_suite",
    }
    if set(actual_inputs) != expected_roles:
        raise ValueError("claim_adjudication_independent_verification_receipts_missing")
    if (
        str(actual_inputs["raw_input"].artifact_id) != batch.raw_input_ref
        or str(actual_inputs["candidate"].artifact_id) != batch.candidate_ref
        or str(actual_inputs["evaluation"].artifact_id) != batch.evaluation_ref
    ):
        raise ValueError("claim-adjudication result lineage mismatch")
    input_batch = validate_claim_adjudication_input_batch(active_store, actual_inputs["raw_input"])
    if batch.input_claim_ids != [item.claim_id for item in input_batch.items]:
        raise ValueError("claim-adjudication result denominator mismatch")
    active_verifier = verifier or ClaimAdjudicationVerifier(
        store=active_store,
        registry_root=config.claim_adjudication_registry_root,
    )
    if type(active_verifier) is not ClaimAdjudicationVerifier:
        raise ValueError("claim_adjudication_verifier_type_invalid")
    active_verifier.verify_batch(
        batch,
        evaluation_receipt_ref=actual_inputs["evaluation_receipt"],
        execution_receipt_ref=actual_inputs["execution_receipt"],
        raw_input_ref=actual_inputs["raw_input"],
        candidate_ref=actual_inputs["candidate"],
        evaluation_ref=actual_inputs["evaluation"],
        benchmark_suite_ref=actual_inputs["benchmark_suite"],
    )
    return batch, resolved_ref


def materialize_claim_adjudication_result(
    config: AcademicBatchConfig,
    result_ref: ArtifactRef,
    *,
    store: FileSystemCAS | None = None,
    verifier: ClaimAdjudicationVerifier | None = None,
) -> dict[str, int | float]:
    """Materialize a verified Scientist receipt for compatibility consumers."""
    started_at = datetime.now(UTC).isoformat()
    active_store = _active_store(config, store)
    batch, verified_ref = load_admitted_claim_adjudication_batch(
        config,
        result_ref=result_ref,
        store=active_store,
        verifier=verifier,
    )
    _write_ref(config.claim_adjudication_result_ref_path, verified_ref)

    receipt_id = str(verified_ref.artifact_id)
    lines = [
        json.dumps(
            {
                **result.model_dump(mode="json"),
                "adjudication_receipt_id": receipt_id,
                "authority_rule_version": batch.rule_version,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        for result in batch.results
    ]
    atomic_write_text(
        config.claim_adjudications_path,
        "".join(f"{line}\n" for line in lines),
    )
    published_count = sum(result.publishable_edge for result in batch.results)
    report = {
        "schema_version": "1.0",
        "authority_source": receipt_id,
        "rule_version": batch.rule_version,
        "claims": len(batch.results),
        "published": published_count,
        "authoritative_for": list(batch.authoritative_for),
        "may_not_use_for": list(batch.may_not_use_for),
    }
    atomic_write_json(config.claim_consensus_report_path, report)
    metrics: dict[str, int | float] = {
        "claims": len(batch.results),
        "published": published_count,
    }
    manifest_metrics: dict[str, object] = {}
    manifest_metrics.update(metrics)
    write_stage_manifest(
        manifest_path=config.manifests_dir / "claim_adjudicate.json",
        stage="claim_adjudicate",
        status="ok",
        metrics=manifest_metrics,
        artifacts=[
            config.claim_adjudication_input_ref_path,
            config.claim_adjudication_result_ref_path,
            config.claim_adjudications_path,
            config.claim_consensus_report_path,
        ],
        started_at=started_at,
    )
    return metrics


__all__ = [
    "apply_claim_adjudication_status_replay_to_skg",
    "load_admitted_claim_adjudication_batch",
    "materialize_claim_adjudication_result",
    "produce_claim_adjudication_input",
    "read_claim_adjudication_status_replay",
    "replay_claim_adjudication_input_at",
]
