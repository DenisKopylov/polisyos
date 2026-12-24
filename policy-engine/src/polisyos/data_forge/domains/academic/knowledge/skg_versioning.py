"""SKG versioning and retraction handling utilities."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from polisyos.common.logger import get_logger
from polisyos.data_forge.domains.academic.knowledge.skg_store import (
    EVIDENCE_WEIGHTS,
    ArticleEvidence,
    aggregate_edge_confidence,
    ensure_skg_schema,
    finalize_skg_version,
    next_skg_version,
    normalize_strength,
)

if TYPE_CHECKING:
    import duckdb

logger = get_logger(__name__)

# Accepted measurement identity, not a filename/DDL/vocabulary heuristic. See HC-F01,
# HC-F12, HC-F18 and Event 23 of 2026-09-05-historical-cohorts.md. No chronology or
# historical generator invocation is inferred. This registry grants no authority.
_HISTORICAL_SNAPSHOT_SHA256 = "583233169ab729bbcf4c7189c60ff97ba98e3b5146aded44402c87eaccf3a967"


@dataclass(frozen=True)
class ConfidenceLayerOutcome:
    """Accepted retained-membership outcome for one complete measured layer."""

    table: str
    row_count: int
    current_rule_outcome: Literal["zero_confidence", "not_emitted"]


@dataclass(frozen=True)
class ConfidenceLayerVintage:
    """Content-bound limitation on a snapshot, never a per-row evidence judgment."""

    snapshot_sha256: str
    schema_version: Literal["academic.confidence_layer_vintage.v1"] = (
        "academic.confidence_layer_vintage.v1"
    )
    claim_evidence_axis: Literal["absent"] = "absent"
    confidence_reproducibility: Literal["not_reproducible_under_current_rule"] = (
        "not_reproducible_under_current_rule"
    )
    consumer_action: Literal["withhold_confidence_forwarding"] = "withhold_confidence_forwarding"
    binding_status: Literal["recomputed"] = "recomputed"
    measurement_basis: Literal["independently_reconciled"] = "independently_reconciled"
    rule_ref: str = "claim-explicit-evidence-axis/B1-B2; historical-cohorts/HC-F11-HC-F14"
    evidence_ref: str = "docs/superpowers/journals/2026-09-05-historical-cohorts.md"
    declared_on: str = "2026-09-07"
    claim_subtrees: int = 137714
    extraction_documents: int = 310829
    layers: tuple[ConfidenceLayerOutcome, ...] = (
        ConfidenceLayerOutcome("ac_skg_edges", 7607, "zero_confidence"),
        ConfidenceLayerOutcome("ac_skg_family_edges", 15945, "zero_confidence"),
        ConfidenceLayerOutcome("ac_skg_contested_edges", 723, "not_emitted"),
    )
    # Separate severity axis: these are evidence rows, not aggregate rows.
    adjudication_contradicting_evidence_rows: int = 342
    published_evidence_rows: int = 7868
    contradiction_basis: str = (
        "HC-F06/HC-F07; stored observational contradicts retained adjudication"
    )
    limitation: str = (
        "Stored values remain historical audit bytes. Outcomes describe retained memberships, "
        "not a full data-pass replay, paper truth, or the generating rule. "
        "Unregistered or rewritten databases require their own declaration; "
        "absence of this restriction is not evidence of current-rule reproducibility."
    )

    def to_payload(self) -> dict[str, Any]:
        """Emit the snapshot-level declaration for machine/audit consumers."""
        return asdict(self)


def confidence_layer_vintage(db_path: Path | str) -> ConfidenceLayerVintage | None:
    """Resolve the accepted declaration by complete file bytes, including renamed copies.

    This looks up an established measurement; it does not rerun its corpus census.
    Unregistered bytes return no known restriction, never a currentness verdict.
    Unreadable or changing input is ambiguous and cannot silently return no restriction.
    """
    path = Path(db_path)
    try:
        before = path.stat()
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        after = path.stat()
        if (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise OSError("snapshot changed during vintage binding")
    except OSError as exc:
        raise ValueError("confidence_layer_vintage: ambiguous snapshot bytes") from exc
    return confidence_layer_vintage_for_snapshot_digest(digest)


def confidence_layer_vintage_for_snapshot_digest(
    digest: str,
) -> ConfidenceLayerVintage | None:
    """Classify a digest already recomputed by the source-byte owner.

    This owner operation lets a caller that already streamed the source bytes
    reuse the established historical-snapshot rule without reopening and
    hashing the same database a second time.
    """
    try:
        digest_bytes = bytes.fromhex(digest)
    except ValueError as exc:
        raise ValueError("confidence_layer_vintage: malformed source digest") from exc
    if len(digest_bytes) != 32:
        raise ValueError("confidence_layer_vintage: malformed source digest")
    if digest != _HISTORICAL_SNAPSHOT_SHA256:
        return None
    return ConfidenceLayerVintage(snapshot_sha256=digest)


def require_forwardable_confidence(db_path: Path | str) -> None:
    """Refuse forwarding registered historical confidence without replacing stored values."""
    declaration = confidence_layer_vintage(db_path)
    if declaration is not None:
        raise ValueError(json.dumps({"confidence_layer_vintage": declaration.to_payload()}))


_STATUS_REPLAY_VERSION_KIND = "academic_publication_status_replay.v1"


def _status_replay_head(description: str | None) -> tuple[datetime, str] | None:
    """Read a previous status-replay time and receipt from an SKG version description."""
    if not description:
        return None
    try:
        payload = json.loads(description)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or payload.get("kind") != _STATUS_REPLAY_VERSION_KIND:
        return None
    effective_at = payload.get("effective_at")
    replay_ref = payload.get("status_replay_ref")
    if not isinstance(effective_at, str) or not isinstance(replay_ref, str) or not replay_ref:
        raise ValueError("publication status replay head invalid")
    try:
        parsed_time = datetime.fromisoformat(effective_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("publication status replay head invalid") from exc
    if parsed_time.tzinfo is None:
        raise ValueError("publication status replay head invalid")
    return parsed_time.astimezone(UTC), replay_ref


@dataclass(frozen=True)
class RetractionReport:
    """Retraction report data model."""

    affected_edges: list[str]
    removed_edges: list[str]


class SKGVersionManager:
    """Manage reproducible SKG versions and retraction updates."""

    def create_version(
        self,
        conn: duckdb.DuckDBPyConnection,
        description: str = "",
    ) -> int:
        return next_skg_version(conn, description=description)

    def finalize_version(
        self,
        conn: duckdb.DuckDBPyConnection,
        *,
        version_id: int,
        n_articles: int,
        n_edges: int,
        n_variables: int,
    ) -> None:
        finalize_skg_version(
            conn,
            version_id=version_id,
            n_articles=n_articles,
            n_edges=n_edges,
            n_variables=n_variables,
        )

    def check_retractions(
        self,
        conn: duckdb.DuckDBPyConnection,
        openalex_client: Any,
    ) -> list[str]:
        """Check statuses and apply only when every response states a boolean result.

        A missing field, malformed response, or provider failure is unknown. All
        statuses are collected before writes, so a partial failed check cannot
        leave a half-applied retraction batch.
        """
        ensure_skg_schema(conn)
        articles = [
            (str(row[0]), bool(row[1]))
            for row in conn.execute(
                "SELECT openalex_id, retracted FROM ac_skg_articles ORDER BY openalex_id"
            ).fetchall()
        ]

        statuses = [
            (openalex_id, was_retracted, self._query_retracted_status(openalex_client, openalex_id))
            for openalex_id, was_retracted in articles
        ]
        unknown_ids = [
            openalex_id for openalex_id, _was_retracted, status in statuses if status is None
        ]
        if unknown_ids:
            raise ValueError("publication status unknown: " + ", ".join(sorted(unknown_ids)))

        retracted_ids: list[str] = []
        for openalex_id, was_retracted, is_retracted in statuses:
            if is_retracted:
                self.handle_retraction(conn, openalex_id)
                if not was_retracted:
                    retracted_ids.append(openalex_id)
            elif was_retracted:
                self.handle_reinstatement(conn, openalex_id)
        return retracted_ids

    def _query_retracted_status(self, openalex_client: Any, openalex_id: str) -> bool | None:
        # Preferred API: get_work(id) -> dict
        if hasattr(openalex_client, "get_work"):
            try:
                payload = openalex_client.get_work(openalex_id)
                if isinstance(payload, dict) and type(payload.get("is_retracted")) is bool:
                    return payload["is_retracted"]
            except Exception as exc:
                logger.debug(
                    "Retraction check failed for %s: %s",
                    openalex_id,
                    exc,
                )

        # Absence of a typed source status must never mean active.
        return None

    def handle_retraction(
        self,
        conn: duckdb.DuckDBPyConnection,
        openalex_id: str,
    ) -> dict[str, list[str]]:
        """Atomically exclude one retracted work and rebuild its affected edges."""
        ensure_skg_schema(conn)
        conn.execute("BEGIN TRANSACTION")
        try:
            article_row = conn.execute(
                "SELECT retracted FROM ac_skg_articles WHERE openalex_id = ?",
                [openalex_id],
            ).fetchone()
            if article_row is None:
                raise ValueError(f"publication status work not found: {openalex_id}")
            if bool(article_row[0]) and not self._edge_refs_work(conn, openalex_id):
                conn.execute("COMMIT")
                return {"affected_edges": [], "removed_edges": []}
            conn.execute(
                "UPDATE ac_skg_articles SET retracted = TRUE WHERE openalex_id = ?",
                [openalex_id],
            )
            report = self._recompute_publication_edges(conn, openalex_id)
            conn.execute("COMMIT")
            return report
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def handle_reinstatement(
        self,
        conn: duckdb.DuckDBPyConnection,
        openalex_id: str,
    ) -> dict[str, list[str]]:
        """Atomically restore one reinstated work and rebuild its affected edges."""
        ensure_skg_schema(conn)
        conn.execute("BEGIN TRANSACTION")
        try:
            article_row = conn.execute(
                "SELECT retracted FROM ac_skg_articles WHERE openalex_id = ?",
                [openalex_id],
            ).fetchone()
            if article_row is None:
                raise ValueError(f"publication status work not found: {openalex_id}")
            if not bool(article_row[0]):
                conn.execute("COMMIT")
                return {"affected_edges": [], "removed_edges": []}
            conn.execute(
                "UPDATE ac_skg_articles SET retracted = FALSE WHERE openalex_id = ?",
                [openalex_id],
            )
            report = self._recompute_publication_edges(conn, openalex_id)
            conn.execute("COMMIT")
            return report
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def apply_publication_status_replay(
        self,
        conn: duckdb.DuckDBPyConnection,
        *,
        publication_statuses: Mapping[str, Literal["active", "retracted", "unknown"]],
        effective_at: datetime,
        status_replay_ref: str,
        status_source_ref: str,
    ) -> dict[str, object]:
        """Apply an ordered scoped candidate snapshot and rebuild changed work edges.

        ``unknown`` is stored as SQL NULL so edge and prior consumers withhold it
        without presenting it as a confirmed retraction. The last replay time and
        selected receipt are recorded in ``ac_skg_versions`` and linked from each
        updated article, which makes older or same-time conflicting replays refuse.
        """
        if effective_at.tzinfo is None:
            raise ValueError("publication status replay time must be timezone-aware")
        if not status_replay_ref.strip() or not status_source_ref.strip():
            raise ValueError("publication status replay lineage missing")
        if not isinstance(publication_statuses, Mapping):
            raise ValueError("publication status replay must be a mapping")

        selected: dict[str, Literal["active", "retracted", "unknown"]] = {}
        for work_id, status in publication_statuses.items():
            if not isinstance(work_id, str) or not work_id.strip() or work_id.strip() != work_id:
                raise ValueError("publication status replay work id invalid")
            if status not in {"active", "retracted", "unknown"}:
                raise ValueError("publication status replay outcome invalid")
            selected[work_id] = status

        target_retracted: dict[str, bool | None] = {
            "active": False,
            "retracted": True,
            "unknown": None,
        }
        replay_time = effective_at.astimezone(UTC)
        replay_time_text = replay_time.isoformat()
        updated_work_ids: list[str] = []
        replayed_work_ids: list[str] = []
        affected_edges: set[str] = set()
        removed_edges: set[str] = set()
        version_id: int | None = None
        ensure_skg_schema(conn)
        conn.execute("BEGIN TRANSACTION")
        try:
            planned_updates: list[tuple[str, bool | None, bool]] = []
            for work_id, status in sorted(selected.items()):
                row = conn.execute(
                    "SELECT retracted, skg_version FROM ac_skg_articles WHERE openalex_id = ?",
                    [work_id],
                ).fetchone()
                if row is None:
                    raise ValueError(f"publication status work not found: {work_id}")
                current_status = row[0]
                current_version = conn.execute(
                    "SELECT description FROM ac_skg_versions WHERE version_id = ?",
                    [int(row[1])],
                ).fetchone()
                prior_head = _status_replay_head(
                    str(current_version[0]) if current_version is not None else None
                )
                target = target_retracted[status]
                if prior_head is not None:
                    prior_time, prior_ref = prior_head
                    if replay_time < prior_time:
                        raise ValueError(f"publication status replay stale for work: {work_id}")
                    if replay_time == prior_time:
                        if prior_ref != status_replay_ref:
                            raise ValueError(
                                f"publication status replay equal-time conflict for work: {work_id}"
                            )
                        if current_status != target:
                            raise ValueError(f"publication status replay head mismatch: {work_id}")
                        continue
                status_changed = current_status != target
                planned_updates.append((work_id, target, status_changed))

            if planned_updates:
                version_description = json.dumps(
                    {
                        "kind": _STATUS_REPLAY_VERSION_KIND,
                        "authority_purpose": "candidate_evidence_recalculation",
                        "effective_at": replay_time_text,
                        "status_replay_ref": status_replay_ref,
                        "status_source_ref": status_source_ref,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                next_version = conn.execute(
                    """
                    SELECT GREATEST(
                        COALESCE((SELECT MAX(version_id) FROM ac_skg_versions), 0),
                        COALESCE((SELECT MAX(skg_version) FROM ac_skg_articles), 0),
                        COALESCE((SELECT MAX(skg_version) FROM ac_skg_edge_evidence), 0)
                    ) + 1
                    """
                ).fetchone()
                version_id = int(next_version[0])
                conn.execute(
                    """
                    INSERT INTO ac_skg_versions(
                        version_id, created_ts, n_articles, n_edges, n_variables, description
                    ) VALUES (?, ?, 0, 0, 0, ?)
                    """,
                    [version_id, datetime.now(UTC).isoformat(), version_description],
                )
                for work_id, target, status_changed in planned_updates:
                    conn.execute(
                        """
                        UPDATE ac_skg_articles
                        SET retracted = ?, skg_version = ?
                        WHERE openalex_id = ?
                        """,
                        [target, version_id, work_id],
                    )
                    replayed_work_ids.append(work_id)
                    if status_changed:
                        updated_work_ids.append(work_id)

                report = self._recompute_publication_edges_for_works(
                    conn,
                    set(replayed_work_ids),
                    status_replay={
                        "status_replay_ref": status_replay_ref,
                        "status_source_ref": status_source_ref,
                        "effective_at": replay_time_text,
                    },
                )
                affected_edges.update(report["affected_edges"])
                removed_edges.update(report["removed_edges"])
                n_articles = int(conn.execute("SELECT COUNT(*) FROM ac_skg_articles").fetchone()[0])
                n_edges = int(conn.execute("SELECT COUNT(*) FROM ac_skg_edges").fetchone()[0])
                n_variables = int(
                    conn.execute("SELECT COUNT(*) FROM ac_skg_variables").fetchone()[0]
                )
                conn.execute(
                    """
                    UPDATE ac_skg_versions
                    SET n_articles = ?, n_edges = ?, n_variables = ?
                    WHERE version_id = ?
                    """,
                    [n_articles, n_edges, n_variables, version_id],
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        return {
            "status_replay_ref": status_replay_ref,
            "status_source_ref": status_source_ref,
            "effective_at": replay_time_text,
            "version_id": version_id,
            "replayed_work_ids": replayed_work_ids,
            "updated_work_ids": updated_work_ids,
            "unknown_work_ids": sorted(
                work_id for work_id, status in selected.items() if status == "unknown"
            ),
            "affected_edges": sorted(affected_edges),
            "removed_edges": sorted(removed_edges),
        }

    @staticmethod
    def _recompute_publication_edges(
        conn: duckdb.DuckDBPyConnection,
        openalex_id: str,
        *,
        status_replay: dict[str, str] | None = None,
    ) -> dict[str, list[str]]:
        """Recompute one work's affected edges from retained work-level evidence."""
        return SKGVersionManager._recompute_publication_edges_for_works(
            conn, {openalex_id}, status_replay=status_replay
        )

    @staticmethod
    def _recompute_publication_edges_for_works(
        conn: duckdb.DuckDBPyConnection,
        openalex_ids: set[str],
        *,
        status_replay: dict[str, str] | None = None,
    ) -> dict[str, list[str]]:
        """Recompute the unique edge set for a bounded set of changed works."""
        if not openalex_ids:
            return {"affected_edges": [], "removed_edges": []}
        evidence_edges = {
            str(row[0])
            for row in conn.execute(
                "SELECT DISTINCT edge_id FROM ac_skg_edge_evidence "
                "WHERE list_contains(?, openalex_id)",
                [sorted(openalex_ids)],
            ).fetchall()
        }
        edge_rows = conn.execute("SELECT edge_id, article_refs FROM ac_skg_edges").fetchall()
        for edge_id, article_refs_json in edge_rows:
            try:
                refs = json.loads(str(article_refs_json or "[]"))
            except json.JSONDecodeError:
                refs = []
            if isinstance(refs, list) and openalex_ids.intersection({str(ref) for ref in refs}):
                evidence_edges.add(str(edge_id))

        affected_edges: list[str] = []
        removed_edges: list[str] = []
        for edge_id in sorted(evidence_edges):
            evidence_rows = conn.execute(
                """
                SELECT e.openalex_id, e.src, e.dst, e.direction, e.evidence_strength,
                       e.confidence, a.year, a.retracted
                FROM ac_skg_edge_evidence AS e
                LEFT JOIN ac_skg_articles AS a ON a.openalex_id = e.openalex_id
                WHERE e.edge_id = ?
                ORDER BY e.openalex_id, e.claim_id
                """,
                [edge_id],
            ).fetchall()
            if not evidence_rows:
                continue

            by_work: dict[str, tuple[str, float, int | None]] = {}
            unknown_work_ids: set[str] = set()
            for (
                work_id,
                _src,
                _dst,
                _direction,
                raw_strength,
                raw_confidence,
                raw_year,
                raw_retracted,
            ) in evidence_rows:
                normalized_work_id = str(work_id or "").strip()
                if not normalized_work_id:
                    continue
                if raw_retracted is None:
                    unknown_work_ids.add(normalized_work_id)
                    continue
                if bool(raw_retracted):
                    continue
                strength = normalize_strength(raw_strength)
                if EVIDENCE_WEIGHTS.get(strength, 0.0) <= 0.0:
                    continue
                confidence = max(0.0, min(1.0, float(raw_confidence or 0.0)))
                year = int(raw_year) if raw_year not in (None, "") else None
                existing = by_work.get(normalized_work_id)
                if existing is None or (EVIDENCE_WEIGHTS.get(strength, 0.0), confidence) > (
                    EVIDENCE_WEIGHTS.get(existing[0], 0.0),
                    existing[1],
                ):
                    by_work[normalized_work_id] = (strength, confidence, year)

            active_work_ids = sorted(by_work)
            current = conn.execute(
                "SELECT src, dst, direction, quality_signals_json "
                "FROM ac_skg_edges WHERE edge_id = ?",
                [edge_id],
            ).fetchone()
            if not active_work_ids:
                if current is not None:
                    conn.execute("DELETE FROM ac_skg_edges WHERE edge_id = ?", [edge_id])
                    removed_edges.append(edge_id)
                    affected_edges.append(edge_id)
                continue

            per_work_evidence = [
                ArticleEvidence(
                    strength=strength,
                    extraction_confidence=confidence,
                    publication_year=year,
                )
                for strength, confidence, year in by_work.values()
            ]
            strongest_strength = max(
                (evidence.strength for evidence in per_work_evidence),
                key=lambda strength: EVIDENCE_WEIGHTS.get(strength, 0.0),
            )
            recalculated = aggregate_edge_confidence(per_work_evidence)
            quality_signals: dict[str, Any] = {}
            if current is not None:
                try:
                    decoded_quality = json.loads(str(current[3] or "{}"))
                    if isinstance(decoded_quality, dict):
                        quality_signals = decoded_quality
                except json.JSONDecodeError:
                    quality_signals = {}
            quality_signals.update(
                {
                    "publication_status_recomputed_from_work_evidence": True,
                    "publication_status_unknown_work_ids": sorted(unknown_work_ids),
                }
            )
            if status_replay is not None:
                quality_signals.update(
                    {
                        "publication_status_replay_ref": status_replay["status_replay_ref"],
                        "publication_status_source_ref": status_replay["status_source_ref"],
                        "publication_status_effective_at": status_replay["effective_at"],
                    }
                )
            payload = [
                json.dumps(active_work_ids, ensure_ascii=False),
                len(active_work_ids),
                recalculated,
                strongest_strength,
                json.dumps(quality_signals, ensure_ascii=False, sort_keys=True),
            ]
            if current is None:
                source_values = {(str(row[1]), str(row[2]), str(row[3])) for row in evidence_rows}
                if len(source_values) != 1:
                    raise ValueError(f"inconsistent edge evidence identity: {edge_id}")
                src, dst, direction = next(iter(source_values))
                conn.execute(
                    """
                    INSERT INTO ac_skg_edges(
                        edge_id, src, dst, direction, n_articles, article_refs,
                        evidence_strength, confidence, quality_signals_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [edge_id, src, dst, direction, *payload],
                )
            else:
                conn.execute(
                    """
                    UPDATE ac_skg_edges
                    SET article_refs = ?, n_articles = ?, confidence = ?, evidence_strength = ?,
                        quality_signals_json = ?
                    WHERE edge_id = ?
                    """,
                    [*payload, edge_id],
                )
            affected_edges.append(edge_id)

        return {"affected_edges": affected_edges, "removed_edges": removed_edges}

    @staticmethod
    def _edge_refs_work(conn: duckdb.DuckDBPyConnection, openalex_id: str) -> bool:
        """Return whether an active edge snapshot still lists the work."""
        for _edge_id, article_refs_json in conn.execute(
            "SELECT edge_id, article_refs FROM ac_skg_edges"
        ).fetchall():
            try:
                refs = json.loads(str(article_refs_json or "[]"))
            except json.JSONDecodeError:
                continue
            if isinstance(refs, list) and openalex_id in {str(ref) for ref in refs}:
                return True
        return False


__all__ = ["RetractionReport", "SKGVersionManager"]
