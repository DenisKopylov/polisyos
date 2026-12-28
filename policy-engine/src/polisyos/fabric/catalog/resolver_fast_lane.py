"""Deterministic FastLane resolver for metric -> fetch plan mapping."""

from __future__ import annotations

import base64
import hashlib
import heapq
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

from polisyos.common.logger import get_logger
from polisyos.core.contracts.control import (
    DataNeed,
    FetchPlan,
    FetchPlanFallback,
    MetricCandidate,
)
from polisyos.data_forge.read_api import catalog as catalog_read_api
from polisyos.fabric.catalog.providers import resolve_catalog_providers
from polisyos.fabric.catalog.registry import DataContractRegistry
from polisyos.fabric.catalog.search import (
    DEFAULT_CATALOG_SEARCH_PAGE_SIZE,
    MAX_CATALOG_SEARCH_CURSOR_CHARS,
    MAX_METRIC_SEARCH_CURSOR_CHARS,
    MetricSearcher,
    SearchResponse,
)
from polisyos.fabric.catalog.source_bindings import MetricSourceMapping, SourceBindingRegistry
from polisyos.ir.connectors import TrustLevel

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from polisyos.fabric.connectors.registry import ConnectorRegistry

logger = get_logger(__name__)


class _DigestSink(Protocol):
    """Minimal hashing surface used while streaming a candidate snapshot."""

    def update(self, data: bytes) -> None:
        """Add bytes to the digest."""

    def hexdigest(self) -> str:
        """Return the current lowercase hexadecimal digest."""


def _stable_id(prefix: str, *parts: str) -> str:
    raw = "|".join(parts).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:16]
    return f"{prefix}_{digest}"


def _source_binding_identity(binding: MetricSourceMapping) -> str:
    """Bind a resolved candidate identity to the exact source mapping."""
    payload = json.dumps(
        binding.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _metric_candidate_rank_key(
    candidate: MetricCandidate,
) -> tuple[float, float, int, str, str, str]:
    return (
        -candidate.confidence,
        -candidate.trust_score,
        candidate.latency_estimate_ms if candidate.latency_estimate_ms is not None else 1_000_000,
        candidate.connector_id,
        candidate.dataset_id,
        candidate.candidate_id,
    )


def _trust_level_score(level: TrustLevel | None) -> float:
    if level is None:
        return 0.5
    mapping = {
        TrustLevel.UNVERIFIED: 0.2,
        TrustLevel.LOW: 0.35,
        TrustLevel.MEDIUM: 0.6,
        TrustLevel.HIGH: 0.8,
        TrustLevel.AUTHORITATIVE: 1.0,
    }
    return float(mapping.get(level, 0.5))


def _freshness_score(last_updated: datetime | None, *, now: datetime | None = None) -> float:
    if last_updated is None:
        return 0.5
    stamp = last_updated
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    reference_time = now or datetime.now(UTC)
    age_hours = max(0.0, (reference_time - stamp).total_seconds() / 3600.0)
    # 24h half-life.
    return float(max(0.05, min(1.0, 0.5 ** (age_hours / 24.0))))


@dataclass(frozen=True, slots=True)
class _FastLaneOccurrence:
    """Selected route and ranked outputs for one original need in input order."""

    selected_metric_id: str | None
    candidates: tuple[MetricCandidate, ...]
    plan: FetchPlan | None = None
    warning: str | None = None
    clarification_required: bool = False


@dataclass(frozen=True)
class FastLaneResolveResult:
    """Ranked FastLane candidates plus concrete fetch plans for a retrieval request."""

    fetch_plans: tuple[FetchPlan, ...]
    candidates: tuple[MetricCandidate, ...]
    warnings: tuple[str, ...]
    occurrences: tuple[_FastLaneOccurrence, ...] = field(default=(), compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class CatalogCandidatePage:
    """Metric-ranked source page whose cursor spans metric and binding rows.

    ``page_offset`` and ``matching_metrics`` describe the position and full
    metric denominator. A terminal page with a nonzero offset is only a suffix.
    """

    candidates: tuple[MetricCandidate, ...]
    needs_disambiguation: bool
    next_cursor: str | None
    search_reach: Literal["complete", "partial", "unknown"]
    results_reach: Literal["complete", "partial", "unknown"]
    coverage_scope: Literal["none", "exact_alias", "semantic", "lexical", "direct_metric_id"]
    matching_metrics: int | None
    page_offset: int

    def __post_init__(self) -> None:
        if self.next_cursor is not None and self.results_reach == "complete":
            raise ValueError("complete_catalog_candidate_page_cannot_have_cursor")
        if self.search_reach != "complete" and self.results_reach == "complete":
            raise ValueError("incomplete_catalog_search_cannot_have_complete_results")
        if self.page_offset > 0 and self.results_reach == "complete":
            raise ValueError("catalog_candidate_suffix_cannot_be_complete")


@dataclass(frozen=True, slots=True)
class FastLaneResolutionPolicy:
    """Bound the amount of FastLane candidate and fallback-plan output."""

    max_candidates_per_need: int = 5
    max_fallbacks: int = 2

    def __post_init__(self) -> None:
        if (
            type(self.max_candidates_per_need) is not int
            or not 1 <= self.max_candidates_per_need <= 50
        ):
            raise ValueError("fastlane_candidate_limit_out_of_range")
        if type(self.max_fallbacks) is not int or not 0 <= self.max_fallbacks <= 50:
            raise ValueError("fastlane_fallback_limit_out_of_range")


@dataclass(frozen=True)
class ResolvedMetricCandidate:
    """Intermediate metric-resolution candidate with explainable routing metadata."""

    metric_id: str
    confidence: float
    route: str
    match_reason: str
    metadata: dict[str, Any]


def _copy_filters_template(filters_template: dict[str, list[str]]) -> dict[str, list[str]]:
    return {str(key): list(values) for key, values in filters_template.items()}


class FastLaneResolver:
    """Rank sources and plan fetches for a selected metric."""

    def __init__(
        self,
        *,
        curated_dir: Path,
        bindings_filename: str = SourceBindingRegistry.DEFAULT_FILENAME,
        connector_registry: ConnectorRegistry | None = None,
        resolution_policy: FastLaneResolutionPolicy | None = None,
    ) -> None:
        self._bindings = SourceBindingRegistry(
            curated_dir, filename=bindings_filename, strict=False
        )
        self._contracts = DataContractRegistry(curated_dir, strict=False)
        self._searcher = MetricSearcher(
            list(self._contracts),
            bindings=self._bindings.all_bindings(),
            threshold=0.45,
            max_results=12,
        )
        self._connector_registry = resolve_catalog_providers(
            connector_registry=connector_registry,
        ).connector_registry
        self._resolution_policy = resolution_policy or FastLaneResolutionPolicy()

    @property
    def binding_registry(self) -> SourceBindingRegistry:
        return self._bindings

    @property
    def resolution_policy(self) -> FastLaneResolutionPolicy:
        """Return the immutable candidate-output bounds used by default calls."""

        return self._resolution_policy

    def refresh_search_index(self) -> list[str]:
        """Refresh lexical/semantic search state after binding or contract updates."""

        return self._searcher.refresh_semantic_index(
            list(self._contracts),
            bindings=self._bindings.all_bindings(),
        )

    def resolve(
        self,
        data_needs: list[DataNeed],
        *,
        max_candidates_per_need: int | None = None,
        max_fallbacks: int | None = None,
    ) -> FastLaneResolveResult:
        policy = self._resolution_policy
        candidate_limit = (
            policy.max_candidates_per_need
            if max_candidates_per_need is None
            else max_candidates_per_need
        )
        fallback_limit = policy.max_fallbacks if max_fallbacks is None else max_fallbacks
        occurrences = tuple(
            self._resolve_occurrence(
                need, max_candidates=candidate_limit, max_fallbacks=fallback_limit
            )
            for need in data_needs
        )
        return FastLaneResolveResult(
            fetch_plans=tuple(item.plan for item in occurrences if item.plan is not None),
            candidates=tuple(candidate for item in occurrences for candidate in item.candidates),
            warnings=tuple(item.warning for item in occurrences if item.warning is not None),
            occurrences=occurrences,
        )

    def _resolve_occurrence(
        self, need: DataNeed, *, max_candidates: int, max_fallbacks: int
    ) -> _FastLaneOccurrence:
        selected_metric, candidates, clarification_required, _ = self._rank_candidates_for_need(
            need, max_candidates=max_candidates, prioritize_selected=True
        )
        ranked = tuple(candidate.model_copy(deep=True) for candidate in candidates)
        if clarification_required:
            return _FastLaneOccurrence(
                None,
                ranked,
                warning=f"FastLane metric '{need.metric}' needs clarification before execution",
                clarification_required=True,
            )
        if not ranked:
            return _FastLaneOccurrence(
                selected_metric,
                ranked,
                warning=f"No FastLane candidates for metric '{need.metric}'",
            )
        executable = [
            (item, filters)
            for item in candidates
            if item.metric_id == selected_metric
            and (filters := self._build_filters(need=need, candidate=item)) is not None
        ]
        if not executable:
            return _FastLaneOccurrence(
                selected_metric,
                ranked,
                warning=f"No FastLane binding for selected metric '{selected_metric}'",
            )
        primary, primary_filters = executable[0]
        fallbacks = [
            FetchPlanFallback(
                connector_id=item.connector_id,
                dataset_id=item.dataset_id,
                metric_id=item.metric_id,
                profile_id=item.profile_id,
                filters=filters,
                metadata={
                    "match_reason": item.match_reason,
                    "resolution_route": str(item.metadata.get("resolution_route", "")),
                    "confidence": item.confidence,
                    "rank": item.rank,
                },
            )
            for item, filters in executable[1 : max_fallbacks + 1]
        ]
        plan = FetchPlan(
            plan_id=_stable_id("plan", need.metric, primary.connector_id, primary.dataset_id),
            metric_id=primary.metric_id,
            connector_id=primary.connector_id,
            dataset_id=primary.dataset_id,
            profile_id=primary.profile_id,
            filters=primary_filters,
            date_start=need.time_start,
            date_end=need.time_end,
            granularity=need.granularity,
            quality_min=need.quality_min,
            source_lane="fastlane",
            fallbacks=fallbacks,
            metadata={
                "purpose": need.purpose,
                "match_reason": primary.match_reason,
                "confidence": primary.confidence,
                "resolution_route": primary.metadata.get("resolution_route", "manual_binding"),
                "search_plan": primary.metadata.get("search_plan", []),
                "search_explanations": primary.metadata.get("search_explanations", []),
                "matched_alias": primary.metadata.get("matched_alias"),
                "catalog_search": primary.metadata.get("catalog_search"),
            },
        )
        return _FastLaneOccurrence(selected_metric, ranked, plan.model_copy(deep=True))

    def search_catalog(
        self,
        *,
        metric_query: str,
        geography: str | None = None,
        limit: int = DEFAULT_CATALOG_SEARCH_PAGE_SIZE,
        cursor: str | None = None,
    ) -> list[MetricCandidate]:
        need = DataNeed(metric=metric_query, geography=geography)
        return self.resolve_candidates_for_need(need, max_candidates=limit, cursor=cursor)

    def search_catalog_page(
        self,
        *,
        metric_query: str,
        geography: str | None = None,
        limit: int = DEFAULT_CATALOG_SEARCH_PAGE_SIZE,
        cursor: str | None = None,
    ) -> CatalogCandidatePage:
        """Return a bounded source page across metric and binding continuations."""
        if type(limit) is not int or limit < 1:
            raise ValueError("metric_search_page_size_must_be_positive")
        query = metric_query.strip()
        metric_cursor: str | None = None
        active_metric_id: str | None = None
        after_candidate_id: str | None = None
        after_rank: tuple[float, float, int, str, str, str] | None = None
        active_candidate_revision: str | None = None
        scoring_time = datetime.now(UTC)
        page_offset = 0
        if cursor is not None:
            state = self._decode_catalog_candidate_cursor(
                cursor,
                query=query,
                geography=geography,
                page_size=limit,
            )
            metric_cursor = cast("str | None", state["metric_cursor"])
            active_metric_id = cast("str | None", state["active_metric_id"])
            after_candidate_id = cast("str | None", state["after_candidate_id"])
            active_candidate_revision = cast("str | None", state["active_candidate_revision"])
            raw_rank = state["after_rank"]
            after_rank = cast(
                "tuple[float, float, int, str, str, str] | None",
                tuple(raw_rank) if isinstance(raw_rank, list) else None,
            )
            try:
                scoring_time = datetime.fromisoformat(cast("str", state["scoring_time"]))
            except ValueError as exc:
                raise ValueError("catalog_candidate_cursor_invalid") from exc
            if scoring_time.tzinfo is None:
                raise ValueError("catalog_candidate_cursor_invalid")
            page_offset = cast("int", state["candidate_offset"])

        candidates: list[MetricCandidate] = []
        needs_disambiguation = False
        search_reach: Literal["complete", "partial", "unknown"] = "unknown"
        coverage_scope: Literal[
            "none", "exact_alias", "semantic", "lexical", "direct_metric_id"
        ] = "none"
        matching_metrics: int | None = None
        next_cursor: str | None = None

        if query:
            while len(candidates) < limit:
                direct_binding = (
                    (cursor is None or active_metric_id == query)
                    and query in self._bindings.list_metric_ids()
                    and query not in self._contracts
                )
                if direct_binding:
                    metric_page = None
                    metric_id = query
                    metric_candidate = ResolvedMetricCandidate(
                        metric_id=query,
                        confidence=1.0,
                        route="manual_binding",
                        match_reason="source_binding_metric_id_exact",
                        metadata={
                            "search_plan": [],
                            "search_explanations": [],
                            "matched_alias": query,
                        },
                    )
                    search_reach = "complete"
                    coverage_scope = "direct_metric_id"
                    matching_metrics = 1
                else:
                    metric_page = self._searcher.search(query, limit=1, cursor=metric_cursor)
                    search_reach = metric_page.search_reach
                    coverage_scope = metric_page.coverage_scope
                    matching_metrics = metric_page.matching_candidates
                    needs_disambiguation = needs_disambiguation or metric_page.needs_disambiguation
                    if not metric_page.results:
                        break
                    result = metric_page.results[0]
                    metric_id = result.contract.metric_id
                    if active_metric_id is not None and active_metric_id != metric_id:
                        raise ValueError("catalog_candidate_cursor_metric_boundary_mismatch")
                    metric_candidate = ResolvedMetricCandidate(
                        metric_id=metric_id,
                        confidence=result.confidence,
                        route=result.route,
                        match_reason=f"{result.route}_catalog_search",
                        metadata={
                            "search_plan": list(metric_page.plan_steps),
                            "search_explanations": list(result.explanations),
                            "matched_alias": result.matched_alias,
                            "score_breakdown": dict(result.score_breakdown),
                            "vector_metadata": dict(result.vector_metadata),
                            "catalog_search": {
                                "scope": metric_page.catalog_scope,
                                "coverage_scope": metric_page.coverage_scope,
                                "reach": metric_page.search_reach,
                                "results_reach": metric_page.results_reach,
                                "catalog_size": metric_page.total_candidates,
                                "matching_candidates": metric_page.matching_candidates,
                                "page_offset": metric_page.page_offset,
                                "next_cursor": metric_page.next_cursor,
                            },
                        },
                    )

                source_candidates = self._iter_source_candidates_for_metric(
                    DataNeed(metric=query, geography=geography),
                    metric_candidate,
                    scoring_time=scoring_time,
                )
                boundary_seen = after_candidate_id is None
                candidate_snapshot = hashlib.sha256()
                boundary_state = {"seen": boundary_seen}

                def _after_boundary(
                    source_candidates: Iterator[MetricCandidate] = source_candidates,
                    candidate_snapshot: _DigestSink = candidate_snapshot,
                    boundary_id: str | None = after_candidate_id,
                    boundary_rank: tuple[float, float, int, str, str, str] | None = after_rank,
                    boundary_state: dict[str, bool] = boundary_state,
                ) -> Iterator[MetricCandidate]:
                    for candidate in source_candidates:
                        candidate_snapshot.update(
                            json.dumps(
                                (
                                    candidate.candidate_id,
                                    candidate.confidence,
                                    candidate.trust_score,
                                    candidate.freshness_score,
                                    candidate.latency_estimate_ms,
                                ),
                                sort_keys=True,
                                separators=(",", ":"),
                            ).encode("utf-8")
                        )
                        candidate_snapshot.update(b"\n")
                        rank = _metric_candidate_rank_key(candidate)
                        if candidate.candidate_id == boundary_id:
                            if rank != boundary_rank:
                                raise ValueError(
                                    "catalog_candidate_cursor_binding_boundary_changed"
                                )
                            boundary_state["seen"] = True
                            continue
                        if boundary_rank is None or rank > boundary_rank:
                            yield candidate

                remaining = limit - len(candidates)
                window = heapq.nsmallest(
                    remaining + 1, _after_boundary(), key=_metric_candidate_rank_key
                )
                if not boundary_state["seen"]:
                    raise ValueError("catalog_candidate_cursor_binding_boundary_not_found")
                current_candidate_revision = candidate_snapshot.hexdigest()
                if (
                    active_candidate_revision is not None
                    and active_candidate_revision != current_candidate_revision
                ):
                    raise ValueError("catalog_candidate_cursor_binding_snapshot_changed")
                has_more_bindings = len(window) > remaining
                page_candidates = window[:remaining]
                candidate_rank_offset = page_offset + len(candidates)
                candidates.extend(
                    candidate.model_copy(
                        update={"rank": candidate_rank_offset + index},
                        deep=True,
                    )
                    for index, candidate in enumerate(page_candidates, start=1)
                )

                if has_more_bindings:
                    last = page_candidates[-1]
                    next_cursor = self._encode_catalog_candidate_cursor(
                        query=query,
                        geography=geography,
                        page_size=limit,
                        metric_cursor=metric_cursor,
                        active_metric_id=metric_id,
                        after_candidate_id=last.candidate_id,
                        after_rank=_metric_candidate_rank_key(last),
                        candidate_offset=page_offset + len(candidates),
                        scoring_time=scoring_time,
                        active_candidate_revision=current_candidate_revision,
                    )
                    break

                if len(candidates) >= limit:
                    if metric_page is not None and metric_page.next_cursor is not None:
                        next_cursor = self._encode_catalog_candidate_cursor(
                            query=query,
                            geography=geography,
                            page_size=limit,
                            metric_cursor=metric_page.next_cursor,
                            active_metric_id=None,
                            after_candidate_id=None,
                            after_rank=None,
                            candidate_offset=page_offset + len(candidates),
                            scoring_time=scoring_time,
                            active_candidate_revision=None,
                        )
                    break
                if not page_candidates and not candidates:
                    if metric_page is not None and metric_page.next_cursor is not None:
                        next_cursor = self._encode_catalog_candidate_cursor(
                            query=query,
                            geography=geography,
                            page_size=limit,
                            metric_cursor=metric_page.next_cursor,
                            active_metric_id=None,
                            after_candidate_id=None,
                            after_rank=None,
                            candidate_offset=page_offset,
                            scoring_time=scoring_time,
                            active_candidate_revision=None,
                        )
                    break

                after_candidate_id = None
                after_rank = None
                active_metric_id = None
                if metric_page is None or metric_page.next_cursor is None:
                    break
                metric_cursor = metric_page.next_cursor

        results_reach: Literal["complete", "partial", "unknown"] = (
            "unknown"
            if search_reach == "unknown"
            else "partial"
            if next_cursor is not None or page_offset > 0
            else "complete"
        )
        return CatalogCandidatePage(
            candidates=tuple(candidates),
            needs_disambiguation=needs_disambiguation,
            next_cursor=next_cursor,
            search_reach=search_reach,
            results_reach=results_reach,
            coverage_scope=coverage_scope,
            matching_metrics=matching_metrics,
            page_offset=page_offset,
        )

    def _encode_catalog_candidate_cursor(
        self,
        *,
        query: str,
        geography: str | None,
        page_size: int,
        metric_cursor: str | None,
        active_metric_id: str | None,
        after_candidate_id: str | None,
        after_rank: tuple[float, float, int, str, str, str] | None,
        candidate_offset: int,
        scoring_time: datetime,
        active_candidate_revision: str | None,
    ) -> str:
        payload = {
            "version": "catalog-candidate-page.v3",
            "catalog_revision": self._searcher.catalog_revision,
            "query_sha256": hashlib.sha256(query.lower().encode("utf-8")).hexdigest(),
            "geography": geography,
            "page_size": page_size,
            "metric_cursor": metric_cursor,
            "active_metric_id": active_metric_id,
            "after_candidate_id": after_candidate_id,
            "after_rank": list(after_rank) if after_rank is not None else None,
            "candidate_offset": candidate_offset,
            "scoring_time": scoring_time.isoformat(timespec="microseconds"),
            "active_candidate_revision": active_candidate_revision,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        encoded = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        if len(encoded) > MAX_CATALOG_SEARCH_CURSOR_CHARS:
            raise ValueError("catalog_candidate_cursor_too_large")
        return encoded

    def _decode_catalog_candidate_cursor(
        self,
        cursor: str,
        *,
        query: str,
        geography: str | None,
        page_size: int,
    ) -> dict[str, object]:
        if (
            not isinstance(cursor, str)
            or not cursor
            or len(cursor) > MAX_CATALOG_SEARCH_CURSOR_CHARS
        ):
            raise ValueError("catalog_candidate_cursor_invalid")
        try:
            padded = cursor + "=" * (-len(cursor) % 4)
            raw = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
            payload = json.loads(raw)
        except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("catalog_candidate_cursor_invalid") from exc
        expected = {
            "version",
            "catalog_revision",
            "query_sha256",
            "geography",
            "page_size",
            "metric_cursor",
            "active_metric_id",
            "after_candidate_id",
            "after_rank",
            "candidate_offset",
            "scoring_time",
            "active_candidate_revision",
        }
        if type(payload) is not dict or set(payload) != expected:
            raise ValueError("catalog_candidate_cursor_invalid")
        if payload["version"] != "catalog-candidate-page.v3":
            raise ValueError("catalog_candidate_cursor_version_unsupported")
        if payload["catalog_revision"] != self._searcher.catalog_revision:
            raise ValueError("catalog_candidate_cursor_catalog_changed")
        expected_query_hash = hashlib.sha256(query.lower().encode("utf-8")).hexdigest()
        if payload["query_sha256"] != expected_query_hash:
            raise ValueError("catalog_candidate_cursor_query_changed")
        if payload["geography"] != geography:
            raise ValueError("catalog_candidate_cursor_geography_changed")
        if payload["page_size"] != page_size:
            raise ValueError("catalog_candidate_cursor_page_size_changed")
        if payload["metric_cursor"] is not None and (
            not isinstance(payload["metric_cursor"], str)
            or len(payload["metric_cursor"]) > MAX_METRIC_SEARCH_CURSOR_CHARS
        ):
            raise ValueError("catalog_candidate_cursor_invalid")
        if payload["active_metric_id"] is not None and not isinstance(
            payload["active_metric_id"], str
        ):
            raise ValueError("catalog_candidate_cursor_invalid")
        candidate_revision = payload["active_candidate_revision"]
        if payload["active_metric_id"] is None:
            if candidate_revision is not None:
                raise ValueError("catalog_candidate_cursor_invalid")
        elif (
            not isinstance(candidate_revision, str)
            or len(candidate_revision) != 64
            or any(character not in "0123456789abcdef" for character in candidate_revision)
        ):
            raise ValueError("catalog_candidate_cursor_invalid")
        if type(payload["candidate_offset"]) is not int or payload["candidate_offset"] < 0:
            raise ValueError("catalog_candidate_cursor_invalid")
        if not isinstance(payload["scoring_time"], str):
            raise ValueError("catalog_candidate_cursor_invalid")
        try:
            parsed_scoring_time = datetime.fromisoformat(payload["scoring_time"])
        except ValueError as exc:
            raise ValueError("catalog_candidate_cursor_invalid") from exc
        if parsed_scoring_time.tzinfo is None:
            raise ValueError("catalog_candidate_cursor_invalid")
        boundary_id = payload["after_candidate_id"]
        boundary_rank = payload["after_rank"]
        if (
            payload["active_metric_id"] is None
            and (boundary_id is not None or boundary_rank is not None)
        ) or (
            payload["active_metric_id"] is not None
            and (
                not isinstance(boundary_id, str)
                or not isinstance(boundary_rank, list)
                or len(boundary_rank) != 6
                or type(boundary_rank[0]) not in {int, float}
                or type(boundary_rank[1]) not in {int, float}
                or type(boundary_rank[2]) is not int
                or not all(isinstance(value, str) for value in boundary_rank[3:])
            )
        ):
            raise ValueError("catalog_candidate_cursor_invalid")
        return payload

    def resolve_candidates_for_need(
        self,
        need: DataNeed,
        *,
        max_candidates: int = 5,
        cursor: str | None = None,
    ) -> list[MetricCandidate]:
        """Return the ranked source candidates for this need."""
        _, ranked, _, _ = self._rank_candidates_for_need(
            need, max_candidates=max_candidates, metric_cursor=cursor
        )
        return ranked

    def _rank_candidates_for_need(
        self,
        need: DataNeed,
        *,
        max_candidates: int,
        prioritize_selected: bool = False,
        metric_cursor: str | None = None,
    ) -> tuple[str | None, list[MetricCandidate], bool, SearchResponse | None]:
        selected_metric, metric_candidates, clarification_required, metric_page = (
            self._resolve_metric_candidates(
                need.metric,
                cursor=metric_cursor,
                limit=max_candidates,
            )
        )
        source_candidates = (
            candidate
            for metric_candidate in metric_candidates
            for candidate in self._iter_source_candidates_for_metric(need, metric_candidate)
        )
        page_candidates = heapq.nsmallest(
            max_candidates,
            source_candidates,
            key=lambda item: (
                prioritize_selected and item.metric_id != selected_metric,
                *_metric_candidate_rank_key(item),
            ),
        )
        return (
            selected_metric,
            [
                candidate.model_copy(update={"rank": rank}, deep=True)
                for rank, candidate in enumerate(page_candidates, start=1)
            ],
            clarification_required,
            metric_page,
        )

    def _iter_source_candidates_for_metric(
        self,
        need: DataNeed,
        metric_candidate: ResolvedMetricCandidate,
        *,
        scoring_time: datetime | None = None,
    ) -> Iterator[MetricCandidate]:
        """Score source bindings without retaining an unbounded candidate list."""
        seen_ids: set[str] = set()
        for binding in self._bindings.bindings_for_metric(
            metric_candidate.metric_id, geography=need.geography
        ):
            confidence, trust_score, freshness_score, latency_ms, reason = self._score_binding(
                binding=binding,
                metric_match=metric_candidate.confidence,
                need=need,
                scoring_time=scoring_time,
            )
            candidate = MetricCandidate(
                candidate_id=_stable_id(
                    "cand",
                    metric_candidate.metric_id,
                    binding.connector_id,
                    binding.dataset_id,
                    need.geography or "*",
                    _source_binding_identity(binding),
                ),
                metric_id=metric_candidate.metric_id,
                connector_id=binding.connector_id,
                dataset_id=binding.dataset_id,
                profile_id=binding.profile_id,
                source_lane="fastlane",
                confidence=confidence,
                rank=1,
                trust_score=trust_score,
                freshness_score=freshness_score,
                coverage_estimate=None,
                latency_estimate_ms=latency_ms,
                filters_template=_copy_filters_template(binding.filters_template),
                match_reason=metric_candidate.match_reason or reason,
                metadata={
                    "priority": binding.priority,
                    "tags": list(binding.tags),
                    "metric_match": metric_candidate.confidence,
                    "binding_reason": reason,
                    "resolution_route": metric_candidate.route,
                    "search_plan": metric_candidate.metadata.get("search_plan", []),
                    "search_explanations": metric_candidate.metadata.get("search_explanations", []),
                    "matched_alias": metric_candidate.metadata.get("matched_alias"),
                    "catalog_search": metric_candidate.metadata.get("catalog_search"),
                },
            )
            if candidate.candidate_id not in seen_ids:
                seen_ids.add(candidate.candidate_id)
                yield candidate

    def _resolve_metric_candidates(
        self,
        metric_query: str,
        *,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> tuple[str | None, list[ResolvedMetricCandidate], bool, SearchResponse | None]:
        query = metric_query.strip()
        if not query:
            return None, [], False, None
        if query in self._bindings.list_metric_ids():
            return (
                query,
                [
                    ResolvedMetricCandidate(
                        metric_id=query,
                        confidence=1.0,
                        route="manual_binding",
                        match_reason="source_binding_metric_id_exact",
                        metadata={
                            "search_plan": [
                                {
                                    "step": "binding_registry_exact",
                                    "route": "manual_binding",
                                    "status": "matched",
                                    "candidate_count": 1,
                                }
                            ],
                            "search_explanations": [
                                "Metric resolved directly from curated source binding registry."
                            ],
                            "matched_alias": query,
                        },
                    )
                ],
                False,
                None,
            )
        if query in self._contracts:
            return (
                query,
                [
                    ResolvedMetricCandidate(
                        metric_id=query,
                        confidence=1.0,
                        route="lexical",
                        match_reason="contract_metric_id_exact",
                        metadata={
                            "search_plan": [
                                {
                                    "step": "contract_metric_exact",
                                    "route": "lexical",
                                    "status": "matched",
                                    "candidate_count": 1,
                                }
                            ],
                            "search_explanations": [
                                "Metric resolved directly from contract metric_id."
                            ],
                            "matched_alias": query,
                        },
                    )
                ],
                False,
                None,
            )
        response = self._searcher.search(query, limit=limit, cursor=cursor)
        catalog_search = {
            "scope": response.catalog_scope,
            "coverage_scope": response.coverage_scope,
            "reach": response.search_reach,
            "results_reach": response.results_reach,
            "catalog_size": response.total_candidates,
            "matching_candidates": response.matching_candidates,
            "page_offset": response.page_offset,
            "next_cursor": response.next_cursor,
        }
        ranked = [
            ResolvedMetricCandidate(
                metric_id=result.contract.metric_id,
                confidence=result.confidence,
                route=result.route,
                match_reason=f"{result.route}_catalog_search",
                metadata={
                    "search_plan": list(response.plan_steps),
                    "search_explanations": list(result.explanations),
                    "matched_alias": result.matched_alias,
                    "score_breakdown": dict(result.score_breakdown),
                    "vector_metadata": dict(result.vector_metadata),
                    "catalog_search": catalog_search,
                },
            )
            for result in response.results
        ]
        if ranked:
            selected = response.best_match if not response.needs_disambiguation else None
            return (
                selected.contract.metric_id if selected else None,
                ranked,
                selected is None,
                response,
            )
        wildcard_bindings = self._bindings.search(query, limit=10)
        seen: set[str] = set()
        fallback: list[ResolvedMetricCandidate] = []
        for item in wildcard_bindings:
            if item.metric_id in seen:
                continue
            seen.add(item.metric_id)
            fallback.append(
                ResolvedMetricCandidate(
                    metric_id=item.metric_id,
                    confidence=0.55,
                    route="manual_binding",
                    match_reason="source_binding_wildcard_match",
                    metadata={
                        "search_plan": [
                            {
                                "step": "binding_registry_wildcard",
                                "route": "manual_binding",
                                "status": "matched",
                                "candidate_count": len(wildcard_bindings),
                            }
                        ],
                        "search_explanations": [
                            "Semantic and lexical catalog search missed; "
                            "binding registry wildcard fallback applied."
                        ],
                        "matched_alias": query,
                    },
                )
            )
        return None, fallback, bool(fallback), response

    def _score_binding(
        self,
        *,
        binding: MetricSourceMapping,
        metric_match: float,
        need: DataNeed,
        scoring_time: datetime | None = None,
    ) -> tuple[float, float, float, int | None, str]:
        metadata = self._get_connector_metadata(binding.connector_id)
        trust_score = max(binding.trust, _trust_level_score(metadata.get("trust_level")))
        freshness_score = _freshness_score(metadata.get("last_updated"), now=scoring_time)
        latency_ms = metadata.get("latency_ms")

        granularity_score = 0.7
        if not binding.granularity:
            granularity_score = 0.7
        elif need.granularity.lower() in binding.granularity:
            granularity_score = 1.0
        else:
            granularity_score = 0.35

        geography_score = 1.0 if binding.matches_geography(need.geography) else 0.15
        priority_score = 1.0 / (1.0 + (binding.priority / 25.0))

        confidence = (
            0.30 * max(0.0, min(1.0, metric_match))
            + 0.20 * trust_score
            + 0.18 * freshness_score
            + 0.18 * granularity_score
            + 0.08 * geography_score
            + 0.06 * priority_score
        )
        confidence = max(0.0, min(1.0, confidence))

        reason = (
            f"metric={metric_match:.2f}, trust={trust_score:.2f}, "
            f"freshness={freshness_score:.2f}, granularity={granularity_score:.2f}"
        )
        return confidence, trust_score, freshness_score, latency_ms, reason

    def _get_connector_metadata(self, connector_id: str) -> dict[str, Any]:
        try:
            meta = self._connector_registry.get_metadata(connector_id)
        except Exception:
            logger.debug(
                "Failed to get connector metadata for %s",
                connector_id,
                exc_info=True,
            )
            return {"trust_level": None, "last_updated": None, "latency_ms": None}
        return {
            "trust_level": meta.trust_level,
            "last_updated": meta.last_updated,
            "latency_ms": int(meta.observed_latency_ms) if meta.observed_latency_ms else None,
        }

    @staticmethod
    def _build_filters(
        *, need: DataNeed, candidate: MetricCandidate
    ) -> dict[str, list[str]] | None:
        filters = {key: list(values) for key, values in candidate.filters_template.items()}
        geography = (need.geography or "").strip()
        if not geography:
            return filters
        geography_keys = [key for key in ("geo", "country") if key in filters]
        if not geography_keys:
            filters["geo"] = [geography]
            return filters
        normalize_country = cast("Callable[[object], str]", catalog_read_api.normalize_country_code)
        requested_country = normalize_country(geography)
        for key in geography_keys:
            declared_values = [value for value in filters[key] if value.strip()]
            if not declared_values:
                filters[key] = [geography]
            elif requested_country and any(
                normalize_country(value) != requested_country for value in declared_values
            ):
                return None
        return filters
