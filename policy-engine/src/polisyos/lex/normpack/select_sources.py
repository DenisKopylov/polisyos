"""Public normpack select sources module API."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any, Literal, overload

from polisyos.common import timestamps as _common_timestamps_facade
from polisyos.common.logger import get_logger
from polisyos.core.artifacts import ArtifactID
from polisyos.data_forge.read_api import legal as legal_read_api
from polisyos.fabric.world import load_world_facts
from polisyos.ir.world.abi import EdgeKind
from polisyos.ir.world.predicates import WORLD_ARTIFACT_ID, WORLD_KIND, rel
from polisyos.lex.exception_taxonomy import (
    LexNotReadyError,
    LexValidationError,
    LexVersioningError,
)
from polisyos.lex.normpack.artifact_readers import load_doc_meta_artifact
from polisyos.lex.normpack.types import (
    ActiveVersionStrategy,
    NormPackBuildRequest,
    SelectedDocVersion,
)

if TYPE_CHECKING:
    from pathlib import Path

    import pandas as pd

    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.ir.world.doc import DocMeta

latest_object_by_subject = _common_timestamps_facade.latest_object_by_subject
parse_iso_date = _common_timestamps_facade.parse_iso_date
del _common_timestamps_facade


logger = get_logger(__name__)

_FACT_COLUMNS = [
    "fact_id",
    "subject_id",
    "predicate_id",
    "object_value",
    "target_id",
    "tx_time",
]


def _load_world_facts(fact_log_root: Path) -> pd.DataFrame:
    return load_world_facts(fact_log_root, columns=_FACT_COLUMNS)


DocSourceSelectionStatus = Literal["complete", "limited", "not_established"]
DocSourceSelectionBasis = Literal["explicit_request", "world_fact_log"]
DocSourceRejectionCode = Literal[
    "missing_doc_versions",
    "missing_meta_artifact",
    "unreadable_doc_meta",
]


@dataclass(frozen=True)
class DocSourceRejection:
    """Explain why an observed source could not be classified for NormPack selection."""

    doc_source_id: str
    reason_code: DocSourceRejectionCode
    doc_version_id: str | None = None


@dataclass(frozen=True)
class DocSourceSelection:
    """Record the exact candidate census and any `max_docs` truncation."""

    selected: tuple[str, ...]
    candidate_ids: tuple[str, ...]
    candidate_total: int
    omitted_ids: tuple[str, ...]
    rejection_reasons: tuple[DocSourceRejection, ...]
    census_status: DocSourceSelectionStatus
    census_basis: DocSourceSelectionBasis

    def __post_init__(self) -> None:
        """Reject a ledger whose IDs, denominator, or status disagree."""
        for name, values in (
            ("selected", self.selected),
            ("candidate_ids", self.candidate_ids),
            ("omitted_ids", self.omitted_ids),
        ):
            if tuple(sorted(set(values))) != values or any(not value for value in values):
                raise ValueError(f"doc_source_selection_{name}_invalid")
        if type(self.candidate_total) is not int or self.candidate_total != len(self.candidate_ids):
            raise ValueError("doc_source_selection_candidate_denominator_mismatch")
        if set(self.selected).intersection(self.omitted_ids):
            raise ValueError("doc_source_selection_partition_overlap")
        if set(self.selected).union(self.omitted_ids) != set(self.candidate_ids):
            raise ValueError("doc_source_selection_partition_incomplete")
        if self.census_status == "complete" and self.rejection_reasons:
            raise ValueError("doc_source_selection_complete_with_rejections")
        if self.census_status == "limited" and not self.rejection_reasons:
            raise ValueError("doc_source_selection_limited_without_rejections")
        if self.census_status == "not_established" and (
            not self.rejection_reasons or self.candidate_ids
        ):
            raise ValueError("doc_source_selection_not_established_without_basis")


def _classify_lex_corpus_doc(cas: FileSystemCAS, artifact_id: str) -> bool | None:
    """Return true/false for a readable membership label, or None when unreadable."""
    try:
        meta = load_doc_meta_artifact(cas, artifact_id, payload_label="doc meta artifact")
    except Exception:
        logger.debug("Failed to load doc meta artifact %s", artifact_id)
        return None
    lex_props = meta.props.get("lex") if isinstance(meta.props, dict) else None
    if not isinstance(lex_props, dict):
        return False
    corpus = lex_props.get("corpus")
    return isinstance(corpus, str) and corpus.casefold() == "lex.corpus"


def normalize_as_of(as_of: str) -> str:
    """Normalize as of helper."""
    parsed = parse_iso_date(as_of)
    if parsed is None:
        raise LexValidationError(f"invalid as_of ISO value: {as_of}")
    return parsed.isoformat()


@overload
def select_doc_sources(
    *,
    cas: FileSystemCAS,
    fact_log_root: Path,
    request: NormPackBuildRequest,
    selection_ledger: Literal[False] = False,
) -> list[str]: ...


@overload
def select_doc_sources(
    *,
    cas: FileSystemCAS,
    fact_log_root: Path,
    request: NormPackBuildRequest,
    selection_ledger: Literal[True],
) -> DocSourceSelection: ...


def select_doc_sources(
    *,
    cas: FileSystemCAS,
    fact_log_root: Path,
    request: NormPackBuildRequest,
    selection_ledger: bool = False,
) -> list[str] | DocSourceSelection:
    """Select legal document sources and optionally return their same-pass census.

    The ledger denominator is the explicitly requested IDs or the readable ``lex.corpus``
    source IDs found in this fact-log read. It is not an official or independently verified
    LegalCorpusProfile. Missing versions or unreadable metadata degrade census status and remain
    visible as rejection reasons.
    """
    rejection_reasons: list[DocSourceRejection] = []
    if request.doc_source_ids is not None:
        candidate_doc_source_ids = sorted(set(request.doc_source_ids))
        census_basis: DocSourceSelectionBasis = "explicit_request"
    else:
        facts = _load_world_facts(fact_log_root)
        kinds = facts[
            (facts["predicate_id"] == WORLD_KIND)
            & (facts["object_value"] == "doc.source")
            & (facts["subject_id"].notna())
        ]
        observed_doc_source_ids = sorted({str(value) for value in kinds["subject_id"].tolist()})
        version_rows = facts[
            (facts["predicate_id"] == rel(EdgeKind.DOC_HAS_VERSION))
            & (facts["subject_id"].isin(observed_doc_source_ids))
            & (facts["target_id"].notna())
        ]
        versions_by_source: dict[str, set[str]] = {}
        for _, row in version_rows.iterrows():
            source_id = str(row["subject_id"])
            versions_by_source.setdefault(source_id, set()).add(str(row["target_id"]))

        all_versions = {
            version_id for version_ids in versions_by_source.values() for version_id in version_ids
        }
        latest_meta_by_version = latest_object_by_subject(
            facts,
            subject_ids=all_versions,
            predicate_id=WORLD_ARTIFACT_ID,
        )

        candidate_sources: list[str] = []
        for doc_source_id in observed_doc_source_ids:
            version_ids = sorted(versions_by_source.get(doc_source_id, set()))
            if not version_ids:
                rejection_reasons.append(
                    DocSourceRejection(
                        doc_source_id=doc_source_id,
                        reason_code="missing_doc_versions",
                    )
                )
                continue

            is_lex_corpus_source = False
            for doc_version_id in version_ids:
                meta_artifact_id = latest_meta_by_version.get(doc_version_id)
                if meta_artifact_id is None:
                    rejection_reasons.append(
                        DocSourceRejection(
                            doc_source_id=doc_source_id,
                            doc_version_id=doc_version_id,
                            reason_code="missing_meta_artifact",
                        )
                    )
                    continue
                membership = _classify_lex_corpus_doc(cas, meta_artifact_id)
                if membership is None:
                    rejection_reasons.append(
                        DocSourceRejection(
                            doc_source_id=doc_source_id,
                            doc_version_id=doc_version_id,
                            reason_code="unreadable_doc_meta",
                        )
                    )
                elif membership:
                    is_lex_corpus_source = True
            if is_lex_corpus_source:
                candidate_sources.append(doc_source_id)

        candidate_doc_source_ids = candidate_sources
        census_basis = "world_fact_log"

    candidate_ids = tuple(sorted(set(candidate_doc_source_ids)))
    max_docs = request.budgets.max_docs
    if max_docs is not None and max_docs < 0:
        raise LexValidationError("max_docs_must_be_non_negative")
    selected_ids = candidate_ids if max_docs is None else candidate_ids[:max_docs]
    omitted_ids = tuple(sorted(set(candidate_ids) - set(selected_ids)))
    rejection_tuple = tuple(
        sorted(
            set(rejection_reasons),
            key=lambda item: (item.doc_source_id, item.doc_version_id or "", item.reason_code),
        )
    )
    census_status: DocSourceSelectionStatus = (
        "not_established"
        if rejection_tuple and not candidate_ids
        else "limited"
        if rejection_tuple
        else "complete"
    )
    ledger = DocSourceSelection(
        selected=selected_ids,
        candidate_ids=candidate_ids,
        candidate_total=len(candidate_ids),
        omitted_ids=omitted_ids,
        rejection_reasons=rejection_tuple,
        census_status=census_status,
        census_basis=census_basis,
    )
    return ledger if selection_ledger else list(ledger.selected)


def _fallback_select_active_version(
    *,
    cas: FileSystemCAS,
    facts: pd.DataFrame,
    doc_source_id: str,
    as_of_norm: str,
) -> tuple[dict[str, str | None] | None, list[str]]:
    """Resolve from raw source metadata only when no version-index pointer exists."""
    explanations: list[str] = ["selected_via=fallback"]
    as_of_date = date.fromisoformat(as_of_norm)
    version_rows = facts[
        (facts["predicate_id"] == rel(EdgeKind.DOC_HAS_VERSION))
        & (facts["subject_id"] == doc_source_id)
        & (facts["target_id"].notna())
    ]
    doc_version_ids = sorted({str(value) for value in version_rows["target_id"].tolist()})
    explanations.append(f"fallback_versions_total={len(doc_version_ids)}")
    if not doc_version_ids:
        explanations.append("fallback_no_candidates")
        return None, explanations

    latest_meta_by_version = latest_object_by_subject(
        facts,
        subject_ids=set(doc_version_ids),
        predicate_id=WORLD_ARTIFACT_ID,
    )
    candidates: list[dict[str, Any]] = []
    unresolved: list[str] = []
    for doc_version_id in doc_version_ids:
        artifact_id = latest_meta_by_version.get(doc_version_id)
        if artifact_id is None:
            unresolved.append(f"missing_meta_artifact:{doc_version_id}")
            candidates.append(
                {
                    "doc_version_id": doc_version_id,
                    "doc_meta_artifact_id": None,
                    "effective_from": None,
                    "effective_to": None,
                    "effective_to_status": "unknown",
                    "published_at": None,
                    "parsed_from": None,
                    "parsed_to": None,
                    "parsed_published": None,
                }
            )
            continue
        try:
            meta = load_doc_meta_artifact(
                cas,
                artifact_id,
                payload_label="doc meta artifact",
                validate_ids=True,
            )
        except Exception:
            logger.debug(
                "Failed to load or validate doc meta artifact %s in fallback selection", artifact_id
            )
            unresolved.append(f"unreadable_doc_meta:{doc_version_id}")
            candidates.append(
                {
                    "doc_version_id": doc_version_id,
                    "doc_meta_artifact_id": artifact_id,
                    "effective_from": None,
                    "effective_to": None,
                    "effective_to_status": "unknown",
                    "published_at": None,
                    "parsed_from": None,
                    "parsed_to": None,
                    "parsed_published": None,
                }
            )
            continue
        if meta.doc_source_id != doc_source_id or meta.doc_version_id != doc_version_id:
            unresolved.append(f"doc_meta_identity_mismatch:{doc_version_id}")

        meta_id = ArtifactID.model_validate(artifact_id)
        raw_id = ArtifactID.model_validate(meta.raw_ref)
        try:
            meta_manifest = cas.get_manifest(meta_id)
            raw_manifest = cas.get_manifest(raw_id)
            if (
                not cas.verify(meta_id).ok
                or meta_manifest.kind != "fabric.world.doc_meta"
                or meta_manifest.artifact_id != meta_id
            ):
                unresolved.append(f"doc_meta_artifact_unverified:{doc_version_id}")
            if not cas.verify(raw_id).ok or raw_manifest.artifact_id != raw_id:
                unresolved.append(f"raw_artifact_unverified:{doc_version_id}")
            if not any(
                ref.artifact_id == raw_id and ref.role == "raw_ref" for ref in meta_manifest.inputs
            ):
                unresolved.append(f"raw_ref_lineage_mismatch:{doc_version_id}")
        except Exception:
            unresolved.append(f"artifact_lineage_unavailable:{doc_version_id}")

        lex_props = meta.props.get("lex") if isinstance(meta.props, dict) else None
        lex_props = lex_props if isinstance(lex_props, dict) else {}
        temporal_props = (
            lex_props.get("temporal") if isinstance(lex_props.get("temporal"), dict) else {}
        )

        def _value(name: str) -> object:
            value = temporal_props.get(name)
            return value if value is not None else lex_props.get(name)

        raw_values = {
            name: _value(name) for name in ("published_at", "effective_from", "effective_to")
        }
        parsed: dict[str, date | None] = {}
        for name, value in raw_values.items():
            parsed_value, invalid = legal_read_api.parse_version_date(value)
            parsed[name] = parsed_value
            if invalid:
                unresolved.append(f"invalid_iso:{name}:{doc_version_id}")
        effective_to_status_raw = _value("effective_to_status")
        effective_to_raw = raw_values["effective_to"]
        if effective_to_raw is not None and (
            not isinstance(effective_to_raw, str) or effective_to_raw.strip()
        ):
            effective_to_status = "bounded" if parsed["effective_to"] is not None else "unknown"
            if effective_to_status_raw == "open":
                unresolved.append(f"effective_to_status_conflicts_with_date:{doc_version_id}")
        elif effective_to_status_raw == "open":
            effective_to_status = "open"
        elif effective_to_status_raw == "bounded":
            effective_to_status = "unknown"
            unresolved.append(f"bounded_effective_to_missing_date:{doc_version_id}")
        else:
            effective_to_status = "unknown"
            unresolved.append(f"unknown_effective_to:{doc_version_id}")
        if parsed["effective_from"] is None:
            unresolved.append(f"missing_or_invalid_effective_from:{doc_version_id}")
        temporal_status = _value("temporal_resolution_status")
        if temporal_status not in (None, "", "resolved"):
            unresolved.append(f"unresolved_temporal:{doc_version_id}")
        candidates.append(
            {
                "doc_version_id": doc_version_id,
                "doc_meta_artifact_id": artifact_id,
                "effective_from": (
                    raw_values["effective_from"]
                    if isinstance(raw_values["effective_from"], str)
                    else None
                ),
                "effective_to": (
                    raw_values["effective_to"]
                    if isinstance(raw_values["effective_to"], str)
                    else None
                ),
                "effective_to_status": effective_to_status,
                "published_at": (
                    raw_values["published_at"]
                    if isinstance(raw_values["published_at"], str)
                    else None
                ),
                "parsed_from": parsed["effective_from"],
                "parsed_to": parsed["effective_to"],
                "parsed_published": parsed["published_at"],
            }
        )

    def _date_ord(value: date | None) -> int:
        return value.toordinal() if value is not None else date.min.toordinal()

    if not unresolved:
        intervals = [
            (
                row["parsed_from"],
                date.max if row["effective_to_status"] == "open" else row["parsed_to"],
            )
            for row in candidates
        ]
        bounded_intervals = [
            (start, end)
            for start, end in intervals
            if start is not None and end is not None and end >= start
        ]
        bounded_intervals.sort(key=lambda item: item[0])
        if any(
            bounded_intervals[left + 1][0] <= bounded_intervals[left][1]
            for left in range(len(bounded_intervals) - 1)
        ):
            unresolved.append("overlapping_effective_ranges")

    for row in candidates:
        explanations.append(
            "fallback_candidate:"
            f"{row['doc_version_id']}:effective_from={row['effective_from']}:"
            f"effective_to={row['effective_to']}:effective_to_status={row['effective_to_status']}"
        )
    if unresolved:
        explanations.extend(f"fallback_unresolved:{issue}" for issue in sorted(set(unresolved)))
        return None, explanations

    effective_candidates = [
        row
        for row in candidates
        if row["parsed_from"] is not None
        and row["parsed_from"] <= as_of_date
        and (
            row["effective_to_status"] == "open"
            or (
                row["effective_to_status"] == "bounded"
                and row["parsed_to"] is not None
                and as_of_date <= row["parsed_to"]
            )
        )
    ]
    explanations.append(f"fallback_effective_candidates={len(effective_candidates)}")
    if not effective_candidates:
        explanations.append("fallback_no_resolved_temporal_candidate")
        return None, explanations
    selected = sorted(
        effective_candidates,
        key=lambda row: (
            -_date_ord(row["parsed_from"]),
            -_date_ord(row["parsed_published"]),
            str(row["doc_version_id"]),
        ),
    )[0]
    explanations.append(
        "selected via effective range with tie-break: effective_from desc, "
        "published_at desc, doc_version_id asc"
    )
    return {
        "doc_version_id": str(selected["doc_version_id"]),
        "doc_meta_artifact_id": str(selected["doc_meta_artifact_id"]),
        "effective_from": selected["effective_from"],
        "effective_to": selected["effective_to"],
        "effective_to_status": str(selected["effective_to_status"]),
    }, explanations


def _matches_jurisdiction(
    *,
    doc_source_id: str,
    meta: DocMeta,
    jurisdiction_norm: str,
    warnings: list[str],
) -> bool:
    values: list[str] = []
    if meta.jurisdiction:
        values.append(meta.jurisdiction)

    lex_props = meta.props.get("lex") if isinstance(meta.props, dict) else None
    if isinstance(lex_props, dict):
        lex_jurisdiction = lex_props.get("jurisdiction")
        if isinstance(lex_jurisdiction, str) and lex_jurisdiction.strip():
            values.append(lex_jurisdiction)

    if not values:
        warnings.append(f"warning:doc_jurisdiction_missing:{doc_source_id}")
        return True

    return any(value.strip().casefold() == jurisdiction_norm for value in values)


def select_active_doc_versions(
    *,
    cas: FileSystemCAS,
    fact_log_root: Path,
    request: NormPackBuildRequest,
    jurisdiction_norm: str,
    as_of_norm: str,
    doc_source_ids: list[str],
) -> tuple[list[SelectedDocVersion], list[str]]:
    """Select only source-bound active versions; fallback runs only for a missing index."""
    selected: list[SelectedDocVersion] = []
    warnings: list[str] = []
    facts = _load_world_facts(fact_log_root)

    for doc_source_id in sorted(set(doc_source_ids)):
        chosen_doc_version_id: str | None = None
        chosen_doc_meta_artifact_id: str | None = None
        used_version_index_artifact_id: str | None = None
        selected_effective_from: str | None = None
        selected_effective_to: str | None = None
        selected_effective_to_status: Literal["open", "bounded", "unknown"] = "unknown"
        explanation: list[str] = []
        fallback_allowed = False

        try:
            from polisyos.lex.api import resolve_active_version

            resolved = resolve_active_version(
                cas=cas,
                doc_source_id=doc_source_id,
                as_of_iso=as_of_norm,
                strategy=ActiveVersionStrategy(fact_log_root=fact_log_root),
            )
            explanation.extend(resolved.explanation)
            if resolved.resolution_status == "selected":
                if (
                    resolved.selected_doc_version_id is None
                    or resolved.selected_doc_meta_artifact_id is None
                    or resolved.effective_to_status not in {"open", "bounded"}
                ):
                    warnings.append(f"warning:active_version_contract_incomplete:{doc_source_id}")
                    continue
                chosen_doc_version_id = resolved.selected_doc_version_id
                chosen_doc_meta_artifact_id = resolved.selected_doc_meta_artifact_id
                used_version_index_artifact_id = resolved.used_version_index_artifact_id
                selected_effective_from = resolved.effective_from
                selected_effective_to = resolved.effective_to
                selected_effective_to_status = resolved.effective_to_status
                if resolved.selection_policy_id != request.selection_policy_id:
                    warnings.append(
                        "warning:selection_policy_mismatch:"
                        f"{doc_source_id}:{resolved.selection_policy_id}"
                    )
            elif resolved.resolution_status == "unresolved":
                warnings.append(f"warning:active_version_unresolved:{doc_source_id}")
                continue
            else:
                warnings.append(f"warning:no_active_version:{doc_source_id}")
                continue
        except LexNotReadyError:
            explanation.append("primary_path_not_ready")
            fallback_allowed = True
        except (LexValidationError, LexVersioningError) as exc:
            warnings.append(
                f"warning:active_version_unresolved:{doc_source_id}:{type(exc).__name__}"
            )
            continue

        if fallback_allowed:
            fallback_selected, fallback_explanation = _fallback_select_active_version(
                cas=cas,
                facts=facts,
                doc_source_id=doc_source_id,
                as_of_norm=as_of_norm,
            )
            explanation.extend(fallback_explanation)
            if fallback_selected is None:
                warnings.append(f"warning:no_active_version:{doc_source_id}")
                continue
            chosen_doc_version_id = fallback_selected["doc_version_id"]
            chosen_doc_meta_artifact_id = fallback_selected["doc_meta_artifact_id"]
            selected_effective_from = fallback_selected["effective_from"]
            selected_effective_to = fallback_selected["effective_to"]
            selected_effective_to_status = fallback_selected["effective_to_status"]  # type: ignore[assignment]
            used_version_index_artifact_id = None

        if chosen_doc_version_id is None or chosen_doc_meta_artifact_id is None:
            warnings.append(f"warning:no_active_version:{doc_source_id}")
            continue

        try:
            meta = load_doc_meta_artifact(
                cas,
                chosen_doc_meta_artifact_id,
                payload_label="doc meta artifact",
                validate_ids=True,
            )
        except Exception:
            logger.debug("Failed to validate selected doc meta for source %s", doc_source_id)
            warnings.append(f"warning:doc_meta_not_loadable:{doc_source_id}")
            continue
        if meta.doc_source_id != doc_source_id or meta.doc_version_id != chosen_doc_version_id:
            warnings.append(f"warning:doc_meta_identity_mismatch:{doc_source_id}")
            continue
        if selected_effective_to_status not in {"open", "bounded"}:
            warnings.append(f"warning:effective_to_unresolved:{doc_source_id}")
            continue

        if not _matches_jurisdiction(
            doc_source_id=doc_source_id,
            meta=meta,
            jurisdiction_norm=jurisdiction_norm,
            warnings=warnings,
        ):
            continue

        selected.append(
            SelectedDocVersion(
                doc_source_id=doc_source_id,
                doc_version_id=chosen_doc_version_id,
                doc_meta_artifact_id=chosen_doc_meta_artifact_id,
                selection_policy_id=request.selection_policy_id,
                used_version_index_artifact_id=used_version_index_artifact_id,
                explanation=explanation,
                effective_from=selected_effective_from,
                effective_to=selected_effective_to,
                effective_to_status=selected_effective_to_status,
            )
        )

    selected.sort(key=lambda row: row.doc_source_id)
    return selected, sorted(set(warnings))


__all__ = [
    "normalize_as_of",
    "select_active_doc_versions",
    "select_doc_sources",
]
