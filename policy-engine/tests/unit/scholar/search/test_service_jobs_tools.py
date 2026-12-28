"""Tests for deep-search orchestration, job checkpoints, and agent tool wrappers."""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
import os
import socket
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

import polisyos.scholar.search.jobs as jobs_module
import polisyos.scholar.search.providers as provider_module
import polisyos.scholar.search.service as service_module
from polisyos.core.artifacts.manifest import ProducerInfo, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import CanonSpec, from_canonical_bytes
from polisyos.core.contracts import BoundedLivenessConfig
from polisyos.scholar import build_scholar_academic_evidence_report_from_web_bundle
from polisyos.scholar.api import ScholarService
from polisyos.scholar.search import (
    MAX_PROVIDER_NAME_CHARS,
    MAX_PROVIDER_SEARCH_CURSOR_CHARS,
    MAX_PUBLIC_SEARCH_CURSOR_CHARS,
    PROVIDER_NAME_LIMIT_ENV,
    PROVIDER_SEARCH_CURSOR_LIMIT_ENV,
    PUBLIC_SEARCH_CURSOR_LIMIT_ENV,
    resolve_search_cursor_limits,
)
from polisyos.scholar.search.jobs import DeepResearchJobManager
from polisyos.scholar.search.models import (
    FetchResult,
    NoHitFrontierRecord,
    ProviderAttemptTrace,
    QueryGraph,
    QueryNode,
    ResearchBrief,
    ResearchJobCheckpoint,
    SearchBudgetControls,
    SearchConstraints,
    SearchQueryTrace,
    WebEvidenceBundle,
    WebSearchHit,
)
from polisyos.scholar.search.providers import (
    OpenAlexWorksProvider,
    ProviderFailoverPolicy,
    ProviderSearchPage,
)
from polisyos.scholar.search.service import ScholarDeepSearchService
from polisyos.scholar_requirement import ScholarSupportRequirementCompiler
from polisyos.scientist.agent.tools.scholar_search_tools import (
    build_scholar_search_tool_registry,
)


def _assert_expected_validation_error(
    error: ValidationError,
    *,
    expected_location_suffix: tuple[str | int, ...] | None = None,
    expected_error_type: str | None = None,
    expected_message: str | None = None,
) -> None:
    """Require one specific typed validation failure, not an earlier decode error."""
    errors = error.errors(include_url=False)
    assert errors
    assert (
        expected_location_suffix is not None
        or expected_error_type is not None
        or expected_message is not None
    )
    assert any(
        (
            expected_location_suffix is None
            or tuple(item["loc"][-len(expected_location_suffix) :]) == expected_location_suffix
        )
        and (expected_error_type is None or item["type"] == expected_error_type)
        and (expected_message is None or expected_message in item["msg"])
        for item in errors
    ), errors


def _assert_bundle_rejected(
    payload: object,
    *,
    expected_location_suffix: tuple[str | int, ...] | None = None,
    expected_error_type: str | None = None,
    expected_message: str | None = None,
) -> None:
    with pytest.raises(ValidationError) as exc_info:
        WebEvidenceBundle.model_validate(payload)
    _assert_expected_validation_error(
        exc_info.value,
        expected_location_suffix=expected_location_suffix,
        expected_error_type=expected_error_type,
        expected_message=expected_message,
    )


class _StaticProvider:
    name = "static"

    async def search(self, query, *, constraints, max_results, timeout_s):
        del constraints, timeout_s
        return [
            WebSearchHit(
                url="https://agency.gov/minimum-wage",
                title="Minimum wage evidence",
                snippet="Minimum wage increased earnings.",
                provider=self.name,
                query=query,
                rank=1,
                source_type="government",
            ),
            WebSearchHit(
                url="https://journal.edu/minimum-wage-study",
                title="Study on youth employment",
                snippet="Youth employment did not decrease.",
                provider=self.name,
                query=query,
                rank=2,
                source_type="academic",
            ),
        ][:max_results]


class _CapturingProvider(_StaticProvider):
    def __init__(self) -> None:
        self.seen_constraints = []

    async def search(self, query, *, constraints, max_results, timeout_s):
        self.seen_constraints.append(constraints)
        return await super().search(
            query,
            constraints=constraints,
            max_results=max_results,
            timeout_s=timeout_s,
        )


class _ArtifactStoreProxy:
    def __init__(self, delegate: FileSystemCAS) -> None:
        self._delegate = delegate

    def has(self, artifact_id):
        return self._delegate.has(artifact_id)

    def get_bytes(self, artifact_id):
        return self._delegate.get_bytes(artifact_id)

    def get_manifest(self, artifact_id):
        return self._delegate.get_manifest(artifact_id)

    def put_bytes(self, data, opts):
        return self._delegate.put_bytes(data, opts)

    def put_json(self, obj, opts, canon_spec=None):
        return self._delegate.put_json(obj, opts, canon_spec=canon_spec)

    def verify(self, artifact_id):
        return self._delegate.verify(artifact_id)

    def iter_artifact_ids(self):
        return self._delegate.iter_artifact_ids()


async def _fake_fetch_open_page(
    url,
    *,
    constraints,
    cache,
    timeout_s,
    user_agent,
    max_bytes,
    source_type_hint,
):
    del constraints, cache, timeout_s, user_agent, max_bytes
    if "agency.gov" in url:
        return FetchResult(
            url=url,
            final_url=url,
            title="Agency minimum wage report",
            text="The minimum wage policy increased earnings for low-wage workers.",
            content_type="text/html",
            status="ok",
            content_sha256="hash-agency",
            source_type=source_type_hint,
        )
    return FetchResult(
        url=url,
        final_url=url,
        title="Academic youth employment study",
        text="The study found youth employment did not decrease after the reform.",
        content_type="text/html",
        status="ok",
        content_sha256="hash-study",
        source_type=source_type_hint,
    )


@pytest.mark.asyncio
async def test_deep_search_builds_citation_ready_bundle(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "polisyos.scholar.search.service.fetch_open_page",
        _fake_fetch_open_page,
    )
    service = ScholarDeepSearchService(
        provider_policy=ProviderFailoverPolicy([_StaticProvider()]),
        cas=FileSystemCAS(tmp_path / "cas"),
    )

    bundle = await service.deep_search(
        question="minimum wage impact on low-wage workers",
        claim_texts=["minimum wage increased earnings for low-wage workers"],
        constraints=SearchConstraints(allowed_domains=["agency.gov", "journal.edu"]),
        budgets=SearchBudgetControls(
            max_search_queries=4,
            max_fetch_pages=4,
            max_parallel_fetches=2,
            max_depth=1,
            max_wall_time_s=30,
            per_page_max_bytes=100_000,
        ),
    )
    ref = service.persist_bundle(bundle)

    assert bundle.bundle_id.startswith("webkb.")
    assert bundle.schema_version == "1.3"
    assert len(bundle.query_traces) >= 1
    assert all(trace.replay_context is not None for trace in bundle.query_traces)
    assert all(
        any(context.claim_id == "claim.1" for context in node.claim_contexts)
        for node in bundle.query_graph.nodes
    )
    assert len(bundle.sources) >= 2
    assert len(bundle.snippets) >= 2
    assert bundle.claim_supports
    supporting_links = [link for link in bundle.claim_supports if link.snippet_ids]
    assert supporting_links
    assert supporting_links[0].query_context_status == "bound_from_snippets"
    assert supporting_links[0].query_node_ids
    assert set(supporting_links[0].query_node_ids) <= {
        node.node_id for node in bundle.query_graph.nodes
    }
    assert any(source.domain in {"agency.gov", "journal.edu"} for source in bundle.sources)
    assert str(ref.artifact_id).startswith("sha256:")


@pytest.mark.asyncio
async def test_deep_search_marks_unique_hits_omitted_by_fetch_budget_and_keeps_limit_on_resume(
    monkeypatch,
):
    queries = ("supporting", "counterpoint", "late-source")
    urls = {
        "blocked": "https://agency.gov/blocked",
        "first": "https://journal.edu/first",
        "second": "https://agency.gov/second",
        "late": "https://journal.edu/late",
    }

    def _hit(query: str, url: str, rank: int) -> WebSearchHit:
        return WebSearchHit(
            url=url,
            title="Minimum wage evidence",
            snippet="Minimum wage policy increased earnings for workers.",
            provider="mapped",
            query=query,
            rank=rank,
            source_type="government",
        )

    class _MappedPageProvider:
        name = "mapped"

        def __init__(self):
            self.calls: list[str] = []

        async def search_page(self, query, *, constraints, max_results, timeout_s, cursor):
            del constraints, timeout_s, cursor
            self.calls.append(query)
            return ProviderSearchPage(
                hits=tuple(pages[query][:max_results]), search_reach="complete"
            )

    pages = {
        queries[0]: (
            _hit(queries[0], urls["blocked"], 1),
            _hit(queries[0], urls["blocked"], 2),
            _hit(queries[0], urls["first"], 3),
        ),
        queries[1]: (
            _hit(queries[1], urls["blocked"], 1),
            _hit(queries[1], urls["second"], 2),
        ),
        queries[2]: (_hit(queries[2], urls["late"], 1),),
    }
    provider = _MappedPageProvider()
    fetch_calls: list[str] = []

    async def _fetch(url, *, source_type_hint, **kwargs):
        del kwargs
        fetch_calls.append(url)
        if url == urls["blocked"]:
            return FetchResult(
                url=url,
                final_url=url,
                title="",
                text="",
                content_type="text/html",
                status="blocked",
                error="blocked_domain",
                source_type=source_type_hint,
            )
        return FetchResult(
            url=url,
            final_url=url,
            title="Minimum wage evidence",
            text="Minimum wage policy increased earnings for workers.",
            content_type="text/html",
            status="ok",
            content_sha256=f"content-{url.rsplit('/', 1)[-1]}",
            source_type=source_type_hint,
        )

    monkeypatch.setattr("polisyos.scholar.search.service.fetch_open_page", _fetch)
    service = ScholarDeepSearchService(provider_policy=ProviderFailoverPolicy([provider]))
    brief = ResearchBrief(question="minimum wage policy evidence")
    graph = QueryGraph(
        brief=brief,
        nodes=[
            QueryNode(node_id=f"q{index}", query=query, perspective="supporting")
            for index, query in enumerate(queries)
        ],
    )
    constraints = SearchConstraints()
    budgets = SearchBudgetControls(
        max_search_queries=3,
        max_search_pages=3,
        search_page_size=10,
        max_fetch_pages=2,
        max_parallel_queries=2,
        max_parallel_fetches=2,
        max_depth=0,
        max_wall_time_s=30,
    )

    bundle = await service.deep_search(
        brief=brief,
        claim_texts=["Minimum wage policy increased earnings for workers."],
        query_graph=graph,
        constraints=constraints,
        budgets=budgets,
    )

    assert provider.calls == list(queries)
    assert fetch_calls == [urls["blocked"], urls["first"]]
    assert len(bundle.sources) == 2
    assert {source.fetch_status for source in bundle.sources} == {"blocked", "ok"}
    coverage = bundle.fetch_coverage_invocations[0]
    assert coverage.started_fetch_count == 2
    assert coverage.successful_fetch_count == 1
    assert coverage.failed_fetch_count == 1
    assert coverage.remaining_unique_omission_count == 2
    assert coverage.duplicate_candidate_hit_count == 2
    assert bundle.partial
    assert bundle.search_reach == "partial"
    assert bundle.query_graph.nodes[-1].status == "searched"
    assert bundle.query_graph.nodes[-1].search_reach == "complete"
    assert "stopped:max_fetch_pages" not in bundle.uncertainty_notes
    assert "source_fetch_omitted_search_candidates" in bundle.uncertainty_notes
    support = bundle.claim_supports[0]
    assert support.metadata["support_status"] == "limited"
    assert support.metadata["source_coverage_status"] == "partial"
    assert "source_fetch_omitted_search_candidates" in (support.uncertainty_note or "")

    resumed = await service.deep_search(
        brief=brief,
        claim_texts=["Minimum wage policy increased earnings for workers."],
        query_graph=bundle.query_graph,
        constraints=constraints,
        budgets=budgets,
        resume_bundle=bundle,
    )
    assert resumed.partial
    assert resumed.search_reach == "partial"
    assert "source_fetch_omitted_search_candidates" in resumed.uncertainty_notes
    assert resumed.uncertainty_notes.count("source_fetch_omitted_search_candidates") == 1
    assert resumed.uncertainty_notes.count("source_fetch_failed_candidates") == 1
    assert resumed.fetch_coverage_history_status == "complete"
    assert len(resumed.fetch_coverage_invocations) == 2
    assert resumed.fetch_coverage_invocations[0] == coverage
    assert resumed.fetch_coverage_invocations[1].started_fetch_count == 0
    assert resumed.fetch_coverage_invocations[1].remaining_unique_omission_count == 0
    assert fetch_calls == [urls["blocked"], urls["first"]]


@pytest.mark.asyncio
async def test_deep_search_deduplicates_hits_before_an_exact_fetch_budget(monkeypatch):
    queries = ("supporting", "counterpoint", "context")
    urls = {
        "first": "https://agency.gov/first",
        "second": "https://journal.edu/second",
        "third": "https://agency.gov/third",
    }

    def _hit(query: str, url: str, rank: int) -> WebSearchHit:
        return WebSearchHit(
            url=url,
            title="Minimum wage evidence",
            snippet="Minimum wage policy increased earnings for workers.",
            provider="mapped",
            query=query,
            rank=rank,
            source_type="government",
        )

    pages = {
        queries[0]: (
            _hit(queries[0], urls["first"], 1),
            _hit(queries[0], urls["first"], 2),
            _hit(queries[0], urls["second"], 3),
        ),
        queries[1]: (
            _hit(queries[1], urls["first"], 1),
            _hit(queries[1], urls["third"], 2),
        ),
        queries[2]: (
            _hit(queries[2], urls["third"], 1),
            _hit(queries[2], urls["second"], 2),
        ),
    }

    class _MappedPageProvider:
        name = "mapped"

        async def search_page(self, query, *, constraints, max_results, timeout_s, cursor):
            del constraints, timeout_s, cursor
            return ProviderSearchPage(
                hits=tuple(pages[query][:max_results]), search_reach="complete"
            )

    fetch_calls: list[str] = []

    async def _fetch(url, *, source_type_hint, **kwargs):
        del kwargs
        fetch_calls.append(url)
        return FetchResult(
            url=url,
            final_url=url,
            title="Minimum wage evidence",
            text="Minimum wage policy increased earnings for workers.",
            content_type="text/html",
            status="ok",
            content_sha256=f"content-{url.rsplit('/', 1)[-1]}",
            source_type=source_type_hint,
        )

    monkeypatch.setattr("polisyos.scholar.search.service.fetch_open_page", _fetch)
    brief = ResearchBrief(question="minimum wage policy evidence")
    graph = QueryGraph(
        brief=brief,
        nodes=[
            QueryNode(node_id=f"q{index}", query=query, perspective="supporting")
            for index, query in enumerate(queries)
        ],
    )
    service = ScholarDeepSearchService(
        provider_policy=ProviderFailoverPolicy([_MappedPageProvider()])
    )
    bundle = await service.deep_search(
        brief=brief,
        query_graph=graph,
        constraints=SearchConstraints(),
        budgets=SearchBudgetControls(
            max_search_queries=3,
            max_search_pages=3,
            search_page_size=10,
            max_fetch_pages=3,
            max_parallel_queries=2,
            max_parallel_fetches=3,
            max_depth=0,
            max_wall_time_s=30,
        ),
    )

    assert set(fetch_calls) == set(urls.values())
    assert len(fetch_calls) == 3
    assert len(bundle.sources) == 3
    assert not bundle.partial
    assert bundle.search_reach == "complete"
    assert "source_fetch_omitted_search_candidates" not in bundle.uncertainty_notes
    assert "source_fetch_failed_candidates" not in bundle.uncertainty_notes
    coverage = bundle.fetch_coverage_invocations[0]
    assert coverage.started_fetch_count == 3
    assert coverage.successful_fetch_count == 3
    assert coverage.remaining_unique_omission_count == 0
    assert coverage.duplicate_candidate_hit_count == 4


@pytest.mark.parametrize("successful_fetches", [0, 1])
@pytest.mark.asyncio
async def test_failed_source_fetch_is_partial_without_counting_as_omitted(
    monkeypatch, successful_fetches
):
    query = "minimum wage policy evidence"
    urls = ("https://agency.gov/failed-one", "https://agency.gov/failed-two")

    class _MappedPageProvider:
        name = "mapped"

        async def search_page(self, search_query, *, constraints, max_results, timeout_s, cursor):
            del constraints, max_results, timeout_s, cursor
            return ProviderSearchPage(
                hits=tuple(
                    WebSearchHit(
                        url=url,
                        title="Minimum wage evidence",
                        snippet="Minimum wage policy increased earnings for workers.",
                        provider="mapped",
                        query=search_query,
                        rank=index + 1,
                        source_type="government",
                    )
                    for index, url in enumerate(urls)
                ),
                search_reach="complete",
            )

    async def _fetch(url, *, source_type_hint, **kwargs):
        del kwargs
        if urls.index(url) < successful_fetches:
            return FetchResult(
                url=url,
                final_url=url,
                title="Minimum wage evidence",
                text="Minimum wage policy increased earnings for workers.",
                content_type="text/html",
                status="ok",
                content_sha256=f"content-{url.rsplit('/', 1)[-1]}",
                source_type=source_type_hint,
            )
        return FetchResult(
            url=url,
            final_url=url,
            title="",
            text="",
            content_type="text/html",
            status="error",
            error="fixture_fetch_error",
            source_type=source_type_hint,
        )

    monkeypatch.setattr("polisyos.scholar.search.service.fetch_open_page", _fetch)
    service = ScholarDeepSearchService(
        provider_policy=ProviderFailoverPolicy([_MappedPageProvider()])
    )
    brief = ResearchBrief(question=query)
    progress_snapshots: list[dict[str, object]] = []

    async def _capture_progress(event, candidate):
        del event
        progress_snapshots.append(candidate.model_dump(mode="json", exclude_none=True))

    bundle = await service.deep_search(
        brief=brief,
        query_graph=QueryGraph(
            brief=brief,
            nodes=[QueryNode(node_id="q0", query=query, perspective="supporting")],
        ),
        claim_texts=["Minimum wage policy increased earnings for workers."],
        constraints=SearchConstraints(),
        budgets=SearchBudgetControls(
            max_search_queries=1,
            max_search_pages=1,
            search_page_size=2,
            max_fetch_pages=2,
            max_parallel_queries=1,
            max_parallel_fetches=2,
            max_depth=0,
            max_wall_time_s=30,
        ),
        progress_callback=_capture_progress,
    )

    coverage = bundle.fetch_coverage_invocations[0]
    assert coverage.started_fetch_count == 2
    assert coverage.successful_fetch_count == successful_fetches
    assert coverage.failed_fetch_count == 2 - successful_fetches
    assert coverage.remaining_unique_omission_count == 0
    assert bundle.partial
    assert bundle.search_reach == "partial"
    assert "source_fetch_omitted_search_candidates" not in bundle.uncertainty_notes
    assert "source_fetch_failed_candidates" in bundle.uncertainty_notes
    if successful_fetches:
        assert "source_fetch_failed_without_retrieval" not in bundle.uncertainty_notes
        assert bundle.claim_supports[0].metadata["support_status"] == "limited"
    else:
        assert "source_fetch_failed_without_retrieval" in bundle.uncertainty_notes
        assert bundle.claim_supports[0].metadata["support_status"] == "unsupported"
    assert bundle.claim_supports[0].metadata["source_coverage_status"] == "partial"
    WebEvidenceBundle.model_validate(bundle.model_dump(mode="python", exclude_none=True))
    assert any(
        snapshot["partial"] and "source_fetch_failed_candidates" in snapshot["uncertainty_notes"]
        for snapshot in progress_snapshots
    )

    forged_green_snapshot = bundle.model_dump(mode="json", exclude_none=True)
    forged_green_snapshot["partial"] = False
    forged_green_snapshot["search_reach"] = "complete"
    forged_green_snapshot["uncertainty_notes"] = [
        note
        for note in forged_green_snapshot["uncertainty_notes"]
        if note
        not in {
            "source_fetch_failed_candidates",
            "source_fetch_failed_without_retrieval",
        }
    ]
    for support in forged_green_snapshot["claim_supports"]:
        support["metadata"]["support_status"] = "supported"
        support["metadata"].pop("source_coverage_status", None)
        support["uncertainty_note"] = None
    with pytest.raises(ValidationError):
        WebEvidenceBundle.model_validate(forged_green_snapshot)

    forged_outcomes = bundle.model_dump(mode="json", exclude_none=True)
    for observation in forged_outcomes["fetch_coverage_invocations"]:
        observation["successful_fetch_count"] = observation["started_fetch_count"]
        observation["failed_fetch_count"] = 0
        for page in observation["query_pages"]:
            page["successful_fetch_count"] = page["started_fetch_count"]
            page["failed_fetch_count"] = 0
    forged_outcomes["partial"] = False
    forged_outcomes["search_reach"] = "complete"
    forged_outcomes["uncertainty_notes"] = [
        note
        for note in forged_outcomes["uncertainty_notes"]
        if note not in {"source_fetch_failed_candidates", "source_fetch_failed_without_retrieval"}
    ]
    for support in forged_outcomes["claim_supports"]:
        support["metadata"]["support_status"] = "supported"
        support["metadata"].pop("source_coverage_status", None)
        support["uncertainty_note"] = None
    with pytest.raises(ValidationError, match="outcomes must include retained source statuses"):
        WebEvidenceBundle.model_validate(forged_outcomes)


@pytest.mark.asyncio
async def test_scholar_snapshot_exposes_fetch_coverage_and_keeps_it_on_resume(
    monkeypatch,
    tmp_path,
):
    queries = ("supporting", "counterpoint", "context")
    urls = [f"https://agency.gov/source-{index}" for index in range(30)]

    def _hit(query: str, url: str, rank: int) -> WebSearchHit:
        return WebSearchHit(
            url=url,
            title="Minimum wage evidence",
            snippet="Minimum wage policy increased earnings for workers.",
            provider="mapped",
            query=query,
            rank=rank,
            source_type="government",
        )

    pages = {
        queries[0]: tuple(
            [_hit(queries[0], urls[index], index + 1) for index in range(10)]
            + [_hit(queries[0], urls[0], 11)]
        ),
        queries[1]: tuple(
            [_hit(queries[1], urls[index], index - 9) for index in range(10, 20)]
            + [_hit(queries[1], urls[9], 11)]
        ),
        queries[2]: tuple(
            [_hit(queries[2], urls[index], index - 19) for index in range(20, 30)]
            + [_hit(queries[2], urls[10], 11)]
        ),
    }

    class _MappedPageProvider:
        name = "mapped"

        async def search_page(self, query, *, constraints, max_results, timeout_s, cursor):
            del constraints, timeout_s, cursor
            return ProviderSearchPage(
                hits=tuple(pages[query][:max_results]), search_reach="complete"
            )

    fetch_calls: list[str] = []

    async def _fetch(url, *, source_type_hint, **kwargs):
        del kwargs
        fetch_calls.append(url)
        if url == urls[0]:
            return FetchResult(
                url=url,
                final_url=url,
                title="",
                text="",
                content_type="text/html",
                status="error",
                error="fixture_fetch_error",
                source_type=source_type_hint,
            )
        return FetchResult(
            url=url,
            final_url=url,
            title="Minimum wage evidence",
            text="Minimum wage policy increased earnings for workers.",
            content_type="text/html",
            status="ok",
            content_sha256=hashlib.sha256(url.encode("utf-8")).hexdigest(),
            source_type=source_type_hint,
        )

    monkeypatch.setattr("polisyos.scholar.search.service.fetch_open_page", _fetch)
    cas = FileSystemCAS(tmp_path / "cas-fetch-coverage")
    deep_search = ScholarDeepSearchService(
        provider_policy=ProviderFailoverPolicy([_MappedPageProvider()]),
        cas=cas,
    )
    service = ScholarService(
        fact_log_root=tmp_path / "facts-fetch-coverage",
        web_search_service=deep_search,
    )
    brief = ResearchBrief(question="minimum wage policy evidence")
    graph = QueryGraph(
        brief=brief,
        nodes=[
            QueryNode(node_id=f"q{index}", query=query, perspective="supporting")
            for index, query in enumerate(queries)
        ],
    )

    job_id = service.submit(
        cas,
        brief=brief,
        query_graph=graph,
        claim_texts=["Minimum wage policy increased earnings for workers."],
        constraints=SearchConstraints(allowed_domains=["agency.gov"]),
        budgets=SearchBudgetControls(
            max_search_queries=3,
            max_search_pages=3,
            search_page_size=16,
            max_fetch_pages=24,
            max_parallel_queries=2,
            max_parallel_fetches=4,
            max_depth=0,
            max_wall_time_s=30,
        ),
    )
    status = await service.wait(cas, job_id)
    assert status.status == "completed"

    # A fresh service instance reads the public snapshot surface from the
    # persisted status index rather than inspecting the producer's local state.
    reader = ScholarService(
        fact_log_root=tmp_path / "facts-fetch-coverage",
        web_search_service=deep_search,
    )
    snapshot = reader.get_snapshot(cas, job_id)
    assert snapshot is not None
    assert snapshot.schema_version == "1.3"
    assert snapshot.fetch_coverage_history_status == "complete"
    first_invocation = snapshot.fetch_coverage_invocations[0]
    assert first_invocation.started_fetch_count == 24
    assert first_invocation.remaining_unique_omission_count == 6
    assert first_invocation.failed_fetch_count == 1
    assert first_invocation.duplicate_candidate_hit_count == 3
    assert "source_fetch_failed_candidates" in snapshot.uncertainty_notes
    assert snapshot.claim_supports[0].metadata["source_coverage_status"] == "partial"
    assert [
        (
            page.query_node_id,
            page.started_fetch_count,
            page.remaining_unique_omission_count,
        )
        for page in first_invocation.query_pages
    ] == [("q0", 10, 0), ("q1", 10, 0), ("q2", 4, 6)]
    assert first_invocation.successful_fetch_count == 23
    serialized_snapshot = snapshot.model_dump(mode="json", exclude_none=True)
    assert serialized_snapshot["fetch_coverage_invocations"][0]["started_fetch_count"] == 24
    assert (
        serialized_snapshot["fetch_coverage_invocations"][0]["remaining_unique_omission_count"] == 6
    )
    tampered_snapshot = copy.deepcopy(serialized_snapshot)
    tampered_snapshot["fetch_coverage_invocations"][0]["started_fetch_count"] = 23
    with pytest.raises(ValidationError):
        WebEvidenceBundle.model_validate(tampered_snapshot)

    forged_green_snapshot = copy.deepcopy(serialized_snapshot)
    forged_green_snapshot["partial"] = False
    forged_green_snapshot["search_reach"] = "complete"
    forged_green_snapshot["uncertainty_notes"] = [
        note
        for note in forged_green_snapshot["uncertainty_notes"]
        if note
        not in {
            "source_fetch_omitted_search_candidates",
            "source_fetch_failed_candidates",
            "source_fetch_failed_without_retrieval",
        }
    ]
    for support in forged_green_snapshot["claim_supports"]:
        support["metadata"]["support_status"] = "supported"
        support["metadata"].pop("source_coverage_status", None)
        support["uncertainty_note"] = None
    with pytest.raises(ValidationError):
        WebEvidenceBundle.model_validate(forged_green_snapshot)

    ambiguous_snapshot = copy.deepcopy(serialized_snapshot)
    for support in ambiguous_snapshot["claim_supports"]:
        support["metadata"].pop("support_status", None)
    with pytest.raises(ValidationError):
        WebEvidenceBundle.model_validate(ambiguous_snapshot)

    forged_unquantified_snapshot = copy.deepcopy(forged_green_snapshot)
    forged_unquantified_snapshot["fetch_coverage_history_status"] = "prior_invocations_unquantified"
    forged_unquantified_snapshot["fetch_coverage_invocations"] = []
    with pytest.raises(ValidationError):
        WebEvidenceBundle.model_validate(forged_unquantified_snapshot)

    legacy_snapshot = copy.deepcopy(serialized_snapshot)
    legacy_snapshot["schema_version"] = "1.2"
    legacy_snapshot.pop("fetch_coverage_history_status")
    legacy_snapshot.pop("fetch_coverage_invocations")
    legacy_snapshot["partial"] = False
    legacy_snapshot["search_reach"] = "complete"
    legacy_snapshot["uncertainty_notes"] = [
        note
        for note in legacy_snapshot["uncertainty_notes"]
        if not note.startswith("source_fetch_")
    ]
    for support in legacy_snapshot["claim_supports"]:
        support["metadata"]["support_status"] = "supported"
        support["metadata"].pop("source_coverage_status", None)
        support["uncertainty_note"] = None
    legacy_bundle = WebEvidenceBundle.model_validate(legacy_snapshot)
    upgraded_legacy_bundle = legacy_bundle._validated_schema_1_3_candidate()
    assert upgraded_legacy_bundle.partial
    assert upgraded_legacy_bundle.search_reach == "partial"
    assert upgraded_legacy_bundle.fetch_coverage_history_status == "prior_invocations_unquantified"
    assert upgraded_legacy_bundle.claim_supports[0].metadata["support_status"] == "limited"
    assert "source_fetch_prior_invocations_unquantified" in (
        upgraded_legacy_bundle.claim_supports[0].uncertainty_note or ""
    )

    assert status.checkpoint_artifact_id is not None
    resumed_job_id = await service.resume(
        cas,
        checkpoint_artifact_id=status.checkpoint_artifact_id,
    )
    resumed_status = await service.wait(cas, resumed_job_id)
    assert resumed_status.status == "completed"
    resumed_reader = ScholarService(
        fact_log_root=tmp_path / "facts-fetch-coverage",
        web_search_service=deep_search,
    )
    resumed_snapshot = resumed_reader.get_snapshot(cas, resumed_job_id)
    assert resumed_snapshot is not None
    assert resumed_snapshot.partial
    assert "source_fetch_omitted_search_candidates" in resumed_snapshot.uncertainty_notes
    assert len(resumed_snapshot.fetch_coverage_invocations) == 2
    assert resumed_snapshot.fetch_coverage_invocations[0].started_fetch_count == 24
    assert resumed_snapshot.fetch_coverage_invocations[0].successful_fetch_count == 23
    assert resumed_snapshot.fetch_coverage_invocations[0].remaining_unique_omission_count == 6
    assert resumed_snapshot.fetch_coverage_invocations[1].started_fetch_count == 0
    assert resumed_snapshot.fetch_coverage_invocations[1].successful_fetch_count == 0
    assert resumed_snapshot.fetch_coverage_invocations[1].remaining_unique_omission_count == 0
    assert resumed_snapshot.fetch_coverage_invocations[1].query_pages == []
    assert len(fetch_calls) == 24


@pytest.mark.asyncio
async def test_provider_pages_resume_after_failure_and_reach_late_deciding_source(
    monkeypatch,
    tmp_path,
):
    async def _fetch_paged(url, **kwargs):
        if url.endswith("late-decisive-source"):
            return FetchResult(
                url=url,
                final_url=url,
                title="Late decisive source",
                text="The policy changed the measured outcome.",
                content_type="text/html",
                status="ok",
                content_sha256="hash-late-decision",
                source_type=kwargs["source_type_hint"],
            )
        return await _fake_fetch_open_page(url, **kwargs)

    monkeypatch.setattr("polisyos.scholar.search.service.fetch_open_page", _fetch_paged)

    class _PagedProvider:
        name = "paged"

        def __init__(self) -> None:
            self.calls: list[str | None] = []
            self.failed_page_two = False

        async def search_page(
            self,
            query,
            *,
            constraints,
            max_results,
            timeout_s,
            cursor,
        ):
            del constraints, timeout_s
            assert max_results == 2
            self.calls.append(cursor)
            if cursor is None:
                return ProviderSearchPage(
                    hits=(
                        WebSearchHit(
                            url="https://agency.gov/page-one-a",
                            provider=self.name,
                            query=query,
                            rank=1,
                        ),
                        WebSearchHit(
                            url="https://journal.edu/page-one-b",
                            provider=self.name,
                            query=query,
                            rank=2,
                        ),
                    ),
                    next_cursor="page-two",
                    search_reach="partial",
                )
            if cursor == "page-two":
                if not self.failed_page_two:
                    self.failed_page_two = True
                    raise RuntimeError("temporary page failure")
                return ProviderSearchPage(
                    hits=(),
                    next_cursor="page-three",
                    search_reach="partial",
                )
            if cursor == "page-three":
                return ProviderSearchPage(
                    hits=(
                        WebSearchHit(
                            url="https://agency.gov/late-decisive-source",
                            title="Late decisive source",
                            snippet="The policy changed the measured outcome.",
                            provider=self.name,
                            query=query,
                            rank=1,
                        ),
                    ),
                    search_reach="complete",
                )
            raise AssertionError(f"unexpected continuation: {cursor}")

    provider = _PagedProvider()
    service = ScholarDeepSearchService(
        provider_policy=ProviderFailoverPolicy([provider]),
        cas=FileSystemCAS(tmp_path / "paged-search-cas"),
    )
    graph = QueryGraph(
        brief=ResearchBrief(question="policy effect"),
        nodes=[QueryNode(node_id="q-page", query="policy effect", perspective="root")],
        root_node_ids=["q-page"],
    )
    budgets = SearchBudgetControls(
        max_search_queries=1,
        max_search_pages=3,
        search_page_size=2,
        max_fetch_pages=8,
        max_depth=0,
        max_wall_time_s=30,
    )

    partial = await service.deep_search(
        brief=graph.brief,
        query_graph=graph,
        claim_texts=["The policy changed the measured outcome."],
        budgets=budgets,
    )

    node = partial.query_graph.nodes[0]
    assert provider.calls == [None, "page-two", "page-two"]
    assert partial.partial
    assert partial.search_reach == "partial"
    assert node.status == "pending"
    assert node.search_page_cursor == "page-three"
    assert node.search_page_size == 2
    assert node.search_reach == "partial"
    assert [trace.page_index for trace in partial.query_traces] == [0, 1, 2]
    assert partial.query_traces[1].continuation_in == "page-two"
    assert partial.query_traces[1].continuation_out == "page-two"
    assert not partial.no_hit_frontier

    broken_node = node.model_dump(mode="python")
    broken_node["search_page_cursor"] = None
    with pytest.raises(ValidationError, match="partial_query_search_requires_continuation"):
        QueryNode.model_validate(broken_node)

    changed_page_budget = budgets.model_copy(update={"search_page_size": 3})
    with pytest.raises(ValueError, match="search resume page size changed"):
        await service.deep_search(
            brief=partial.brief,
            claim_texts=["The policy changed the measured outcome."],
            resume_bundle=partial,
            budgets=changed_page_budget,
        )
    assert provider.calls[-1] == "page-two"

    resumed = await service.deep_search(
        brief=partial.brief,
        claim_texts=["The policy changed the measured outcome."],
        resume_bundle=partial,
        budgets=budgets,
    )

    assert provider.calls[-1] == "page-three"
    assert resumed.search_reach == "complete"
    assert not resumed.partial
    assert resumed.query_graph.nodes[0].status == "searched"
    assert resumed.query_graph.nodes[0].search_page_cursor is None
    assert resumed.query_graph.nodes[0].hit_count == 3
    assert [trace.page_index for trace in resumed.query_traces] == [0, 1, 2, 3]
    late_sources = [
        source for source in resumed.sources if str(source.url).endswith("late-decisive-source")
    ]
    assert len(late_sources) == 1
    late_snippet_ids = {
        snippet.snippet_id
        for snippet in resumed.snippets
        if snippet.source_id == late_sources[0].source_id
    }
    assert late_snippet_ids & set(resumed.claim_supports[0].snippet_ids)
    assert late_sources[0].source_id in resumed.claim_supports[0].source_ids
    assert not any(note.startswith("stopped:") for note in resumed.uncertainty_notes)


@pytest.mark.asyncio
async def test_deep_search_stops_cursor_cycle_across_resumed_pages(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    class _CyclingPageProvider:
        name = "cycling-pages"

        def __init__(self) -> None:
            self.calls: list[str | None] = []

        async def search_page(
            self,
            query,
            *,
            constraints,
            max_results,
            timeout_s,
            cursor,
        ):
            del constraints, max_results, timeout_s
            self.calls.append(cursor)
            next_cursor = {
                None: "cycle-a",
                "cycle-a": "cycle-b",
                "cycle-b": "cycle-a",
            }[cursor]
            return ProviderSearchPage(
                hits=(
                    WebSearchHit(
                        url="https://agency.gov/repeated-result",
                        title="Policy evidence",
                        snippet="The policy changed the measured outcome.",
                        provider=self.name,
                        query=query,
                        rank=1,
                    ),
                ),
                next_cursor=next_cursor,
                search_reach="partial",
            )

    async def _fake_fetch_open_page(
        url,
        *,
        constraints,
        cache,
        timeout_s,
        user_agent,
        max_bytes,
        source_type_hint,
    ):
        del constraints, cache, timeout_s, user_agent, max_bytes
        return FetchResult(
            url=url,
            final_url=url,
            title="Policy evidence",
            text="The policy changed the measured outcome.",
            content_type="text/html",
            status="ok",
            content_sha256="cursor-cycle-page",
            source_type=source_type_hint,
        )

    monkeypatch.setattr("polisyos.scholar.search.service.fetch_open_page", _fake_fetch_open_page)
    provider = _CyclingPageProvider()
    service = ScholarDeepSearchService(
        provider_policy=ProviderFailoverPolicy([provider]),
        cas=FileSystemCAS(tmp_path / "cycle-search-cas"),
    )
    graph = QueryGraph(
        brief=ResearchBrief(question="policy effect"),
        nodes=[QueryNode(node_id="q-cycle", query="policy effect", perspective="root")],
        root_node_ids=["q-cycle"],
    )
    budgets = SearchBudgetControls(
        max_search_queries=1,
        max_search_pages=1,
        search_page_size=2,
        max_fetch_pages=8,
        max_depth=0,
        max_wall_time_s=30,
    )

    bundle = await service.deep_search(
        brief=graph.brief,
        query_graph=graph,
        claim_texts=["The policy changed the measured outcome."],
        budgets=budgets,
    )
    bundle = await service.deep_search(
        brief=bundle.brief,
        claim_texts=["The policy changed the measured outcome."],
        resume_bundle=bundle,
        budgets=budgets,
    )
    bundle = await service.deep_search(
        brief=bundle.brief,
        claim_texts=["The policy changed the measured outcome."],
        resume_bundle=bundle,
        budgets=budgets,
    )

    node = bundle.query_graph.nodes[0]
    assert provider.calls == [None, "cycle-a", "cycle-b"]
    assert node.hit_count == 3
    assert node.search_page_cursor is None
    assert node.search_reach == "unknown"
    assert node.status == "searched"
    assert [trace.page_index for trace in bundle.query_traces] == [0, 1, 2]
    assert [trace.continuation_out for trace in bundle.query_traces] == [
        "cycle-a",
        "cycle-b",
        None,
    ]
    assert bundle.query_traces[-1].search_reach == "unknown"
    assert "search_continuation_cycle_detected" in bundle.uncertainty_notes

    resumed = await service.deep_search(
        brief=bundle.brief,
        claim_texts=["The policy changed the measured outcome."],
        resume_bundle=bundle,
        budgets=budgets,
    )
    assert provider.calls == [None, "cycle-a", "cycle-b"]
    assert resumed.query_graph.nodes[0].hit_count == 3
    assert len(resumed.query_traces) == 3


@pytest.mark.asyncio
async def test_public_search_cursor_binds_provider_query_constraints_and_page_size() -> None:
    class _PublicPagedProvider:
        name = "public-paged"

        async def search_page(
            self,
            query,
            *,
            constraints,
            max_results,
            timeout_s,
            cursor,
        ):
            del constraints, max_results, timeout_s
            if cursor is None:
                return ProviderSearchPage(
                    hits=(
                        WebSearchHit(
                            url="https://research.example/report",
                            provider=self.name,
                            query=query,
                            rank=1,
                        ),
                    ),
                    next_cursor="page-2",
                    search_reach="partial",
                )
            assert cursor == "page-2"
            return ProviderSearchPage(hits=(), search_reach="complete")

    service = ScholarDeepSearchService(
        provider_policy=ProviderFailoverPolicy([_PublicPagedProvider()])
    )
    first = await service.scholar_web_search(
        query="policy evidence",
        max_results=2,
        allowed_domains=["research.example"],
    )
    cursor = first["next_cursor"]
    assert first["search_reach"] == "partial"
    assert isinstance(cursor, str)

    with pytest.raises(ValueError, match="cursor_invalid"):
        await service.scholar_web_search(
            query="policy evidence",
            max_results=2,
            cursor="x" * (MAX_PUBLIC_SEARCH_CURSOR_CHARS + 1),
            allowed_domains=["research.example"],
        )
    constraints = SearchConstraints(allowed_domains=["research.example"])
    with pytest.raises(ValueError, match="provider_search_cursor_invalid"):
        service_module._encode_public_search_cursor(
            provider_cursor="p" * (MAX_PROVIDER_SEARCH_CURSOR_CHARS + 1),
            query="policy evidence",
            constraints=constraints,
            page_size=2,
            provider_name="public-paged",
        )
    wrapped_provider_payload = {
        "version": "scholar.search_cursor.v1",
        "query_sha256": hashlib.sha256(b"policy evidence").hexdigest(),
        "constraints_sha256": service_module._search_constraints_digest(constraints),
        "page_size": 2,
        "provider": "public-paged",
        "provider_cursor": "p" * (MAX_PROVIDER_SEARCH_CURSOR_CHARS + 1),
    }
    wrapped_provider_cursor = (
        base64.urlsafe_b64encode(
            json.dumps(wrapped_provider_payload, sort_keys=True, separators=(",", ":")).encode()
        )
        .decode()
        .rstrip("=")
    )
    assert len(wrapped_provider_cursor) <= MAX_PUBLIC_SEARCH_CURSOR_CHARS
    with pytest.raises(ValueError, match="cursor_invalid"):
        await service.scholar_web_search(
            query="policy evidence",
            max_results=2,
            cursor=wrapped_provider_cursor,
            allowed_domains=["research.example"],
        )

    with pytest.raises(ValueError, match="cursor_query_changed"):
        await service.scholar_web_search(query="different query", max_results=2, cursor=cursor)
    with pytest.raises(ValueError, match="cursor_constraints_changed"):
        await service.scholar_web_search(
            query="policy evidence",
            max_results=2,
            cursor=cursor,
            allowed_domains=["other.example"],
        )
    with pytest.raises(ValueError, match="cursor_page_size_changed"):
        await service.scholar_web_search(
            query="policy evidence",
            max_results=3,
            cursor=cursor,
            allowed_domains=["research.example"],
        )
    with pytest.raises(ValueError, match="cursor_provider_changed"):
        await service.scholar_web_search(
            query="policy evidence",
            max_results=2,
            cursor=cursor,
            provider_name="other-provider",
            allowed_domains=["research.example"],
        )

    second = await service.scholar_web_search(
        query="policy evidence",
        max_results=2,
        cursor=cursor,
        allowed_domains=["research.example"],
    )
    assert second["search_reach"] == "complete"
    assert second["next_cursor"] is None


def test_provider_cursor_limit_is_shared_with_persisted_query_contracts() -> None:
    with pytest.raises(ValueError, match="provider_search_cursor_invalid"):
        ProviderSearchPage(
            hits=(),
            next_cursor="p" * (MAX_PROVIDER_SEARCH_CURSOR_CHARS + 1),
            search_reach="partial",
        )
    with pytest.raises(ValidationError):
        QueryNode(
            node_id="oversized-cursor",
            query="policy evidence",
            perspective="root",
            provider="openalex",
            status="pending",
            search_reach="partial",
            search_page_cursor="p" * (MAX_PROVIDER_SEARCH_CURSOR_CHARS + 1),
            search_page_cursor_query_sha256=hashlib.sha256(b"policy evidence").hexdigest(),
            search_page_size=10,
        )


@pytest.mark.asyncio
async def test_oversized_provider_continuation_stays_unknown_and_unresumable() -> None:
    class _OversizedContinuationProvider:
        name = "oversized-continuation"

        async def search_page_with_diagnostics(
            self, query, *, constraints, max_results, timeout_s, cursor
        ):
            del query, constraints, max_results, timeout_s, cursor
            return provider_module._ProviderSearchOutcome(
                hits=(),
                raw_result_count=0,
                pre_filter_candidate_count=0,
                eligible_candidate_count=0,
                normalization_rejection_counts=(),
                constraint_rejection_counts=(),
                next_cursor="p" * (MAX_PROVIDER_SEARCH_CURSOR_CHARS + 1),
                search_reach="partial",
            )

    result = await ProviderFailoverPolicy(
        [_OversizedContinuationProvider()]
    ).search_page_with_attempts(
        "policy evidence",
        constraints=SearchConstraints(),
        max_results=2,
    )

    assert result.error is not None
    assert "provider_search_cursor_invalid" in result.error
    assert result.next_cursor is None
    assert result.search_reach == "unknown"


def test_operator_cursor_limits_include_public_encoding_and_reject_mismatched_settings() -> None:
    defaults = resolve_search_cursor_limits({})
    assert defaults.provider_chars == MAX_PROVIDER_SEARCH_CURSOR_CHARS == 2_048
    assert defaults.public_chars == MAX_PUBLIC_SEARCH_CURSOR_CHARS == 4_096
    assert defaults.provider_name_chars == MAX_PROVIDER_NAME_CHARS == 128

    expanded = resolve_search_cursor_limits(
        {
            PROVIDER_SEARCH_CURSOR_LIMIT_ENV: "3000",
            PROVIDER_NAME_LIMIT_ENV: "256",
        }
    )
    assert expanded.provider_chars == 3_000
    assert expanded.provider_name_chars == 256
    assert expanded.public_chars > MAX_PUBLIC_SEARCH_CURSOR_CHARS

    large = resolve_search_cursor_limits({PROVIDER_SEARCH_CURSOR_LIMIT_ENV: "100000"})
    assert large.provider_chars == 100_000
    assert large.public_chars > 12 * large.provider_chars
    with pytest.raises(ValueError, match="public_limit_out_of_range"):
        resolve_search_cursor_limits({PROVIDER_SEARCH_CURSOR_LIMIT_ENV: str(sys.maxsize)})

    with pytest.raises(ValueError, match="public_limit_below_encoded_provider"):
        resolve_search_cursor_limits(
            {
                PROVIDER_SEARCH_CURSOR_LIMIT_ENV: "3000",
                PROVIDER_NAME_LIMIT_ENV: "256",
                PUBLIC_SEARCH_CURSOR_LIMIT_ENV: "4096",
            }
        )
    with pytest.raises(ValueError, match="resource_profile_invalid"):
        resolve_search_cursor_limits({PROVIDER_SEARCH_CURSOR_LIMIT_ENV: "many"})


def test_operator_cursor_limits_roundtrip_long_provider_token_through_real_pagination() -> None:
    project_root = Path(__file__).resolve().parents[4]
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(project_root / "src")
    environment[PROVIDER_SEARCH_CURSOR_LIMIT_ENV] = "3000"
    environment[PROVIDER_NAME_LIMIT_ENV] = "256"
    environment.pop(PUBLIC_SEARCH_CURSOR_LIMIT_ENV, None)
    script = textwrap.dedent(
        """
        import asyncio
        import hashlib

        from polisyos.scholar.search.models import QueryNode, WebSearchHit
        from polisyos.scholar.search.limits import (
            MAX_PROVIDER_NAME_CHARS,
            MAX_PUBLIC_SEARCH_CURSOR_CHARS,
        )
        from polisyos.scholar.search.providers import ProviderFailoverPolicy, ProviderSearchPage
        from polisyos.scholar.search.service import ScholarDeepSearchService
        from polisyos.scientist.agent.tools.scholar_search_tools import build_scholar_search_tool_registry
        token = "😀" * 3_000
        provider_name = "🚀" * 130

        class LongCursorProvider:
            name = provider_name

            async def search_page(self, query, *, constraints, max_results, timeout_s, cursor):
                del constraints, max_results, timeout_s
                if cursor is None:
                    return ProviderSearchPage(
                        hits=(WebSearchHit(
                            url="https://research.example/report",
                            provider=self.name,
                            query=query,
                            rank=1,
                        ),),
                        next_cursor=token,
                        search_reach="partial",
                    )
                assert cursor == token
                return ProviderSearchPage(hits=(), search_reach="complete")

        async def main():
            tool_registry = build_scholar_search_tool_registry(None)
            search_tool = next(
                item for item in tool_registry.list_definitions()
                if item.name == "scholar_web_search"
            )
            assert search_tool.parameters["additionalProperties"] is False
            properties = search_tool.parameters["properties"]
            assert (
                properties["cursor"]["maxLength"] == MAX_PUBLIC_SEARCH_CURSOR_CHARS
            )
            assert properties["provider"]["maxLength"] == MAX_PROVIDER_NAME_CHARS
            assert "provider_cursor_max_chars" not in properties
            assert "public_cursor_max_chars" not in properties
            assert MAX_PUBLIC_SEARCH_CURSOR_CHARS > 4_096
            service = ScholarDeepSearchService(
                provider_policy=ProviderFailoverPolicy([LongCursorProvider()])
            )
            first = await service.scholar_web_search(
                query="policy evidence", max_results=2, allowed_domains=["research.example"]
            )
            assert first["search_reach"] == "partial"
            assert len(first["next_cursor"]) > 4_096
            assert len(first["provider"]) > 128
            second = await service.scholar_web_search(
                query="policy evidence", max_results=2, cursor=first["next_cursor"],
                allowed_domains=["research.example"]
            )
            assert second["search_reach"] == "complete"
            assert second["next_cursor"] is None
            QueryNode(
                node_id="long-cursor", query="policy evidence", perspective="root",
                provider=provider_name, status="pending", search_reach="partial",
                search_page_cursor=token,
                search_page_cursor_query_sha256=hashlib.sha256(b"policy evidence").hexdigest(),
                search_page_size=2,
            )

        asyncio.run(main())
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_root,
        env=environment,
        capture_output=True,
        check=False,
        timeout=30,
        text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
async def test_deep_search_consumes_scholar_requirement_spec(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "polisyos.scholar.search.service.fetch_open_page",
        _fake_fetch_open_page,
    )
    spec = (
        ScholarSupportRequirementCompiler()
        .compile(
            {
                "run_id": "run.scholar.search",
                "authority_level": "production",
                "claims": [
                    {
                        "claim_id": "claim.1",
                        "claim_text": "Minimum wage increased earnings.",
                        "claim_type": "causal",
                        "claim_family": "causal",
                        "claim_use": "decision_support",
                    }
                ],
            }
        )
        .requirements[0]
    )
    provider = _CapturingProvider()
    service = ScholarDeepSearchService(
        provider_policy=ProviderFailoverPolicy([provider]),
        cas=FileSystemCAS(tmp_path / "cas"),
    )

    bundle = await service.deep_search(
        question="minimum wage impact on low-wage workers",
        requirement_specs=[spec],
        constraints=SearchConstraints(allowed_domains=["agency.gov", "journal.edu"]),
        budgets=SearchBudgetControls(
            max_search_queries=2,
            max_fetch_pages=2,
            max_parallel_fetches=2,
            max_depth=1,
        ),
    )

    assert provider.seen_constraints
    assert provider.seen_constraints[0].recency_days == spec.recency_days
    assert "academic" in provider.seen_constraints[0].source_types
    assert bundle.claim_supports[0].claim_id == "claim.1"
    assert bundle.claim_supports[0].metadata["requirement_id"] == spec.requirement_id


@pytest.mark.asyncio
async def test_scholar_search_tool_registry_executes_tools(monkeypatch, tmp_path):
    # Transport is controlled below; keep its real preflight deterministic as well.
    monkeypatch.setattr(
        "polisyos.scholar.search.security.socket.getaddrinfo",
        lambda *_args, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 443))
        ],
    )
    monkeypatch.setattr(
        "polisyos.scholar.search.fetcher.fetch_open_page",
        _fake_fetch_open_page,
    )
    service = ScholarDeepSearchService(
        provider_policy=ProviderFailoverPolicy([_StaticProvider()]),
        cas=FileSystemCAS(tmp_path / "cas"),
    )
    registry = build_scholar_search_tool_registry(service)

    search_result = await registry.aexecute(
        "scholar_web_search",
        {
            "query": "minimum wage",
            "allowed_domains": ["agency.gov", "journal.edu"],
            "max_results": 5,
        },
    )
    find_result = await registry.aexecute(
        "scholar_find_in_page",
        {
            "url": "https://agency.gov/minimum-wage",
            "pattern": "earnings workers",
            "allowed_domains": ["agency.gov"],
        },
    )

    assert search_result.error is None
    assert search_result.result["results"][0]["title"] == "Minimum wage evidence"
    assert find_result.error is None
    assert find_result.result["snippets"]


class _FlakyService:
    def __init__(self, delegate: ScholarDeepSearchService):
        self._delegate = delegate
        self._calls = 0

    async def deep_search(self, **kwargs):
        self._calls += 1
        if self._calls == 1:

            async def _callback(event, bundle):
                callback = kwargs.get("progress_callback")
                if callback is not None:
                    outcome = callback(event, bundle)
                    if hasattr(outcome, "__await__"):
                        await outcome

            # Emit one checkpoint through the delegate callback, then fail.
            kwargs = dict(kwargs)
            kwargs["progress_callback"] = _callback
            bundle = await self._delegate.deep_search(**kwargs)
            del bundle
            raise RuntimeError("transient provider failure")
        return await self._delegate.deep_search(**kwargs)


class _HangingService:
    async def deep_search(self, **kwargs):
        del kwargs
        await asyncio.Event().wait()


class _CancellationResistantService:
    def __init__(self, release: asyncio.Event) -> None:
        self._release = release

    async def deep_search(self, **kwargs):
        del kwargs
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await self._release.wait()


@pytest.mark.asyncio
async def test_deep_research_job_manager_checkpoints_and_resumes(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "polisyos.scholar.search.service.fetch_open_page",
        _fake_fetch_open_page,
    )
    cas = FileSystemCAS(tmp_path / "cas")
    service = ScholarDeepSearchService(
        provider_policy=ProviderFailoverPolicy([_StaticProvider()]),
        cas=cas,
    )
    manager = DeepResearchJobManager(
        service=_FlakyService(service),
        cas=cas,
    )

    job_id = manager.submit(
        question="minimum wage",
        claim_texts=["minimum wage increased earnings"],
        constraints=SearchConstraints(allowed_domains=["agency.gov", "journal.edu"]),
        budgets=SearchBudgetControls(
            max_search_queries=2,
            max_fetch_pages=2,
            max_parallel_fetches=2,
            max_depth=1,
        ),
    )

    failed_status = await manager.wait(job_id)
    assert failed_status.status == "failed"
    assert failed_status.checkpoint_artifact_id is not None
    assert failed_status.result_bundle is not None

    resumed_job_id = await manager.resume(
        checkpoint_artifact_id=failed_status.checkpoint_artifact_id,
    )
    completed_status = await manager.wait(resumed_job_id)

    assert completed_status.status == "completed"
    assert completed_status.scholar_academic_evidence_artifact_id is not None
    assert completed_status.result_bundle is not None
    assert completed_status.result_bundle.claim_supports
    report_payload = json.loads(
        cas.get_bytes(completed_status.scholar_academic_evidence_artifact_id).decode("utf-8")
    )
    assert report_payload["schema_version"] == "policyos.scholar.academic_evidence.v1"
    assert report_payload["capability_reality_status"] == "implemented"


@pytest.mark.asyncio
async def test_deep_research_job_manager_escalates_when_producer_wait_exceeds_deadline(
    tmp_path,
):
    manager = DeepResearchJobManager(
        service=_HangingService(),
        cas=FileSystemCAS(tmp_path / "cas"),
        liveness_config=BoundedLivenessConfig(
            config_id="bounded-liveness.test.v1",
            owner="team-runtime-quality",
            version="2026-05-22",
            default_deadline_s=0.01,
            default_retry_ceiling=0,
            producer_deadline_overrides_s={"scholar.deep_research_job": 0.01},
            feature_flag="universal_pdc_bounded_liveness",
            rollback_path="restore previous governed config artifact",
            promotion_evidence_ref="artifact://bounded-liveness/evidence",
        ),
    )

    job_id = manager.submit(question="minimum wage")

    status = await manager.wait(job_id)

    assert status.status == "escalated"
    assert status.error == "bounded_liveness_deadline_exceeded:scholar.deep_research_job"
    assert manager.get_status(job_id).status == "escalated"


@pytest.mark.asyncio
async def test_deep_research_job_manager_wait_returns_even_when_producer_ignores_cancel(
    tmp_path,
):
    release = asyncio.Event()
    manager = DeepResearchJobManager(
        service=_CancellationResistantService(release),
        cas=FileSystemCAS(tmp_path / "cas"),
        liveness_config=BoundedLivenessConfig(
            config_id="bounded-liveness.test.v1",
            owner="team-runtime-quality",
            version="2026-05-22",
            default_deadline_s=0.01,
            default_retry_ceiling=0,
            producer_deadline_overrides_s={"scholar.deep_research_job": 0.01},
            feature_flag="universal_pdc_bounded_liveness",
            rollback_path="restore previous governed config artifact",
            promotion_evidence_ref="artifact://bounded-liveness/evidence",
        ),
    )
    job_id = manager.submit(question="minimum wage")

    try:
        status = await asyncio.wait_for(manager.wait(job_id), timeout=0.2)
    finally:
        release.set()

    assert status.status == "escalated"


@pytest.mark.asyncio
async def test_deep_research_job_manager_accepts_protocol_store_without_root(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(
        "polisyos.scholar.search.service.fetch_open_page",
        _fake_fetch_open_page,
    )
    backing_cas = FileSystemCAS(tmp_path / "cas")
    store = _ArtifactStoreProxy(backing_cas)
    service = ScholarDeepSearchService(
        provider_policy=ProviderFailoverPolicy([_StaticProvider()]),
        cas=store,
        cache_index_root=tmp_path / "cache",
    )
    manager = DeepResearchJobManager(
        service=service,
        cas=store,
        status_root=tmp_path / "jobs",
    )

    job_id = manager.submit(
        question="minimum wage",
        claim_texts=["minimum wage increased earnings"],
        constraints=SearchConstraints(allowed_domains=["agency.gov", "journal.edu"]),
        budgets=SearchBudgetControls(
            max_search_queries=2,
            max_fetch_pages=2,
            max_parallel_fetches=2,
            max_depth=1,
        ),
    )

    status = await manager.wait(job_id)

    assert status.status == "completed"
    assert status.result_bundle is not None
    assert (tmp_path / "jobs" / "scholar_web_jobs" / "status_index.json").exists()


@pytest.mark.asyncio
async def test_deep_research_job_manager_uses_async_artifact_store_for_checkpoint_io(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(
        "polisyos.scholar.search.service.fetch_open_page",
        _fake_fetch_open_page,
    )
    cas = FileSystemCAS(tmp_path / "cas_async")
    service = ScholarDeepSearchService(
        provider_policy=ProviderFailoverPolicy([_StaticProvider()]),
        cas=cas,
    )
    manager = DeepResearchJobManager(
        service=_FlakyService(service),
        cas=cas,
    )
    counts = {"put_json": 0, "get_bytes": 0}
    original_put_json = jobs_module.AsyncArtifactStoreAdapter.put_json
    original_get_bytes = jobs_module.AsyncArtifactStoreAdapter.get_bytes

    async def _count_put_json(self, *args, **kwargs):
        counts["put_json"] += 1
        return await original_put_json(self, *args, **kwargs)

    async def _count_get_bytes(self, *args, **kwargs):
        counts["get_bytes"] += 1
        return await original_get_bytes(self, *args, **kwargs)

    monkeypatch.setattr(
        jobs_module.AsyncArtifactStoreAdapter,
        "put_json",
        _count_put_json,
    )
    monkeypatch.setattr(
        jobs_module.AsyncArtifactStoreAdapter,
        "get_bytes",
        _count_get_bytes,
    )

    job_id = manager.submit(
        question="minimum wage",
        claim_texts=["minimum wage increased earnings"],
        constraints=SearchConstraints(allowed_domains=["agency.gov", "journal.edu"]),
        budgets=SearchBudgetControls(
            max_search_queries=2,
            max_fetch_pages=2,
            max_parallel_fetches=2,
            max_depth=1,
        ),
    )
    failed_status = await manager.wait(job_id)
    assert failed_status.checkpoint_artifact_id is not None

    resumed_job_id = await manager.resume(
        checkpoint_artifact_id=failed_status.checkpoint_artifact_id,
    )
    completed_status = await manager.wait(resumed_job_id)

    assert completed_status.status == "completed"
    assert counts["put_json"] >= 2
    assert counts["get_bytes"] >= 1


@pytest.mark.asyncio
async def test_scholar_service_exposes_resumable_job_api(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "polisyos.scholar.search.service.fetch_open_page",
        _fake_fetch_open_page,
    )
    cas = FileSystemCAS(tmp_path / "cas")
    service = ScholarService(
        fact_log_root=tmp_path / "facts",
        web_search_service=ScholarDeepSearchService(
            provider_policy=ProviderFailoverPolicy([_StaticProvider()]),
            cas=cas,
        ),
    )

    job_id = service.submit(
        cas,
        question="minimum wage",
        claim_texts=["minimum wage increased earnings"],
        constraints=SearchConstraints(allowed_domains=["agency.gov", "journal.edu"]),
        budgets=SearchBudgetControls(
            max_search_queries=2,
            max_fetch_pages=2,
            max_parallel_fetches=2,
            max_depth=1,
        ),
    )
    status = await service.wait(cas, job_id)

    assert status.status == "completed"
    assert service.get_status(cas, job_id).status == "completed"
    assert service.get_snapshot(cas, job_id) is not None


@pytest.mark.asyncio
async def test_deep_search_persists_inaccessible_text_and_budget_stop_separately(
    monkeypatch,
    tmp_path,
):
    async def _blocked_fetch(
        url,
        *,
        constraints,
        cache,
        timeout_s,
        user_agent,
        max_bytes,
        source_type_hint,
    ):
        del constraints, cache, timeout_s, user_agent, max_bytes
        return FetchResult(
            url=url,
            final_url=url,
            title="",
            text="",
            content_type="text/html",
            status="blocked",
            error="blocked_domain",
            source_type=source_type_hint,
        )

    monkeypatch.setattr(
        "polisyos.scholar.search.service.fetch_open_page",
        _blocked_fetch,
    )
    cas = FileSystemCAS(tmp_path / "scholar-attempt-cas")
    brief = ResearchBrief(question="minimum wage evidence")
    graph = QueryGraph(
        brief=brief,
        nodes=[
            QueryNode(node_id="q0", query=brief.question, perspective="root"),
            QueryNode(
                node_id="q1",
                query="minimum wage subgroup",
                perspective="subgroup",
            ),
        ],
        root_node_ids=["q0", "q1"],
    )
    service = ScholarDeepSearchService(
        provider_policy=ProviderFailoverPolicy([_StaticProvider()]),
        cas=cas,
        search_timeout_s=5,
        fetch_timeout_s=5,
    )

    bundle = await service.deep_search(
        brief=brief,
        query_graph=graph,
        constraints=SearchConstraints(),
        budgets=SearchBudgetControls(
            max_search_queries=1,
            max_fetch_pages=1,
            max_parallel_queries=1,
            max_parallel_fetches=1,
            max_depth=0,
            max_wall_time_s=5,
        ),
    )
    ref = service.persist_bundle(bundle)
    persisted = json.loads(cas.get_bytes(ref))

    assert len(persisted["query_traces"]) == 1
    assert persisted["query_traces"][0]["provider_attempts"][0]["reason"] == ("not_established")
    assert len(persisted["sources"]) == 1
    assert persisted["sources"][0]["fetch_status"] == "blocked"
    assert persisted["sources"][0]["error"] == "blocked_domain"
    assert persisted["sources"][0]["provider"] == "static"
    assert persisted["sources"][0]["search_query"] == brief.question
    assert "stopped:max_search_queries" in persisted["uncertainty_notes"]
    assert "stopped:max_fetch_pages" not in persisted["uncertainty_notes"]


@pytest.mark.parametrize(
    "round_trip",
    [True, False],
    ids=["read-v1", "attempt-requires-v1_1"],
)
def test_web_evidence_bundle_attempt_schema_is_backward_explicit(round_trip):
    brief = ResearchBrief(question="legacy web evidence")
    graph = QueryGraph(brief=brief)
    trace = SearchQueryTrace(
        query_node_id="q0",
        query="legacy web evidence",
        perspective="root",
        provider="legacy",
        provider_attempts=[
            ProviderAttemptTrace(
                attempt_index=0,
                provider="legacy",
                outcome="returned_no_hits",
                reason="not_established",
            )
        ],
    )

    if round_trip:
        legacy_trace = SearchQueryTrace(
            query_node_id="q0",
            query="legacy web evidence",
            perspective="root",
            provider="legacy",
        )
        legacy = WebEvidenceBundle(
            schema_version="1.0",
            bundle_id="legacy",
            brief=brief,
            query_graph=graph,
            query_traces=[legacy_trace],
        )
        payload = legacy.model_dump(mode="json", exclude_none=True)
        assert "provider_attempts" not in payload["query_traces"][0]
        restored = WebEvidenceBundle.model_validate(payload)
        assert restored.schema_version == "1.0"
        assert restored.query_traces[0].provider_attempts is None
    else:
        with pytest.raises(ValueError, match="provider attempts require"):
            WebEvidenceBundle(
                schema_version="1.0",
                bundle_id="invalid-legacy",
                brief=brief,
                query_graph=graph,
                query_traces=[trace],
            )


def test_query_trace_preserves_unknown_reach_with_resumable_cursor() -> None:
    trace = SearchQueryTrace(
        query_node_id="q0",
        query="unstable provider population",
        perspective="root",
        provider="openalex",
        continuation_out="openalex.page.v3:2:unknown:unknown",
        search_reach="unknown",
    )

    assert trace.search_reach == "unknown"
    assert trace.continuation_out == "openalex.page.v3:2:unknown:unknown"


@pytest.mark.asyncio
async def test_deep_search_persists_safe_provider_error_aggregate_and_rejects_tampering(
    monkeypatch,
    tmp_path,
):
    url_marker = "r4-private-url-marker"
    mailto_marker = "r4-private-mailto"
    payload_marker = "r4-private-response-payload"

    async def _raise_openalex_status(url, **kwargs):
        del kwargs
        request = httpx.Request("GET", url)
        response = httpx.Response(503, request=request, text=payload_marker)
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as status_error:
            detailed = httpx.HTTPStatusError(
                f"{status_error} response_body={payload_marker}",
                request=request,
                response=response,
            )
            assert url_marker in str(detailed)
            assert mailto_marker in str(detailed)
            assert payload_marker in str(detailed)
            raise detailed from status_error
        raise AssertionError("HTTP 503 must raise HTTPStatusError")

    monkeypatch.setattr(
        "polisyos.scholar.search.providers._read_openalex_url_text",
        _raise_openalex_status,
    )
    cas = FileSystemCAS(tmp_path / "cas-provider-error-aggregate")
    service = ScholarDeepSearchService(
        provider_policy=ProviderFailoverPolicy(
            [
                OpenAlexWorksProvider(
                    endpoint=f"https://api.openalex.test/{url_marker}",
                    mailto=f"{mailto_marker}@example.test",
                )
            ]
        ),
        cas=cas,
    )

    bundle = await service.deep_search(
        question="minimum wage effects",
        budgets=SearchBudgetControls(
            max_search_queries=1,
            max_fetch_pages=1,
            max_parallel_queries=1,
            max_parallel_fetches=1,
            max_depth=0,
            max_wall_time_s=5,
        ),
    )
    ref = service.persist_bundle(bundle)
    manifest = cas.get_manifest(ref)
    assert manifest.artifact_schema.version == "1.3"
    payload_bytes = cas.get_bytes(ref)
    payload_text = payload_bytes.decode("utf-8")
    assert all(marker not in payload_text for marker in (url_marker, mailto_marker, payload_marker))
    persisted = json.loads(payload_text)
    trace = persisted["query_traces"][0]
    attempt = trace["provider_attempts"][0]
    assert attempt["error"] == "provider_error"
    assert attempt["error_type"] == "http_status_error"
    assert trace["error"] == "provider_error"
    assert persisted["no_hit_frontier"][0]["error"] == "provider_error"

    typed_persisted = from_canonical_bytes(payload_bytes)
    validated_base = WebEvidenceBundle.model_validate(typed_persisted)
    assert validated_base.query_traces[0].provider_attempts[0].error == "provider_error"
    mutation_expectations = {
        "raw_attempt_error": {
            "expected_location_suffix": ("error",),
            "expected_error_type": "literal_error",
        },
        "raw_aggregate_error": {
            "expected_message": "query error must match the latest observed provider error"
        },
        "raw_frontier_error": {
            "expected_message": "schema 1.1 frontier errors must use a safe category"
        },
        "missing_error_type": {
            "expected_message": "error outcome requires a safe category and exception type"
        },
    }
    for mutation, expected_error in mutation_expectations.items():
        tampered = copy.deepcopy(typed_persisted)
        if mutation == "raw_attempt_error":
            tampered["query_traces"][0]["provider_attempts"][0]["error"] = url_marker
        elif mutation == "raw_aggregate_error":
            tampered["query_traces"][0]["error"] = url_marker
        elif mutation == "raw_frontier_error":
            tampered["no_hit_frontier"][0]["error"] = url_marker
        else:
            del tampered["query_traces"][0]["provider_attempts"][0]["error_type"]
        _assert_bundle_rejected(tampered, **expected_error)


@pytest.mark.asyncio
async def test_legacy_v1_bundle_resume_projects_errors_without_rewriting_old_cas(
    tmp_path,
):
    sentinel = "legacy-provider-error-private-sentinel"
    cas_root = tmp_path / "cas-legacy-bundle"
    cas = FileSystemCAS(cas_root)
    brief = ResearchBrief(question="legacy evidence query")
    graph = QueryGraph(
        brief=brief,
        nodes=[
            QueryNode(
                node_id="legacy.query.1",
                query=brief.question,
                perspective="root",
                status="failed",
                hit_count=0,
            )
        ],
        root_node_ids=["legacy.query.1"],
    )
    legacy_bundle = WebEvidenceBundle(
        schema_version="1.0",
        bundle_id="webkb.legacy-provider-error",
        brief=brief,
        query_graph=graph,
        query_traces=[
            SearchQueryTrace(
                query_node_id="legacy.query.1",
                query=brief.question,
                perspective="root",
                provider="legacy-provider",
                hit_count=0,
                error=f"legacy-provider: {sentinel}",
            )
        ],
        no_hit_frontier=[
            NoHitFrontierRecord(
                query_node_id="legacy.query.1",
                query=brief.question,
                perspective="root",
                provider="legacy-provider",
                reason="provider_error_no_hits",
                error=f"legacy-provider: {sentinel}",
            )
        ],
    )
    legacy_payload = legacy_bundle.model_dump(mode="json", exclude_none=True)
    legacy_report = build_scholar_academic_evidence_report_from_web_bundle(
        scholar_evidence_ref="sha256:" + "1" * 64,
        bundle=legacy_payload,
        corpus_snapshot_ref="corpus-snapshot:legacy-provider-error",
        lineage_ref="scholar-lineage:legacy-provider-error",
    )
    assert sentinel not in json.dumps(legacy_report, sort_keys=True)
    assert legacy_report["provider_traces"][0]["error"] == ("legacy_error_not_established")
    unversioned_payload = dict(legacy_payload)
    unversioned_payload.pop("schema_version")
    with pytest.raises(ValueError, match="unversioned provider errors"):
        build_scholar_academic_evidence_report_from_web_bundle(
            scholar_evidence_ref="sha256:" + "2" * 64,
            bundle=unversioned_payload,
            corpus_snapshot_ref="corpus-snapshot:unversioned-error",
            lineage_ref="scholar-lineage:unversioned-error",
        )
    legacy_ref = cas.put_json(
        legacy_payload,
        ArtifactWriteOptions(
            kind="scholar.web_evidence_bundle",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.scholar.web_evidence_bundle",
                version="1.0",
            ),
            producer=ProducerInfo(
                component="polisyos.scholar.search.service",
                version="1.0.0",
            ),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    legacy_bytes = cas.get_bytes(legacy_ref)
    assert cas.get_manifest(legacy_ref).artifact_schema.version == "1.0"
    assert sentinel.encode() in legacy_bytes

    legacy_checkpoint = ResearchJobCheckpoint(
        job_id="research.legacy-provider-error",
        status="failed",
        brief=brief,
        query_graph=graph,
        bundle=legacy_bundle,
    )
    checkpoint_ref = cas.put_json(
        legacy_checkpoint.model_dump(mode="json", exclude_none=True),
        ArtifactWriteOptions(
            kind="scholar.web_research_checkpoint",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.scholar.web_research_checkpoint",
                version="1.0",
            ),
            producer=ProducerInfo(
                component="polisyos.scholar.search.jobs",
                version="1.0.0",
            ),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    legacy_checkpoint_bytes = cas.get_bytes(checkpoint_ref)

    reopened_cas = FileSystemCAS(cas_root)
    assert reopened_cas.get_bytes(legacy_ref) == legacy_bytes
    assert reopened_cas.get_bytes(checkpoint_ref) == legacy_checkpoint_bytes
    reopened_checkpoint = ResearchJobCheckpoint.model_validate(
        from_canonical_bytes(legacy_checkpoint_bytes)
    )
    assert reopened_checkpoint.bundle.schema_version == "1.0"
    assert reopened_checkpoint.bundle.query_traces[0].provider_attempts is None
    assert sentinel in reopened_checkpoint.bundle.query_traces[0].error

    service = ScholarDeepSearchService(
        provider_policy=ProviderFailoverPolicy([_StaticProvider()]),
        cas=reopened_cas,
    )
    manager = DeepResearchJobManager(
        service=service,
        cas=reopened_cas,
        status_root=tmp_path / "job-status",
    )
    job_id = await manager.resume(
        checkpoint_artifact_id=str(checkpoint_ref.artifact_id),
    )
    status = await manager.wait(job_id, deadline_s=10)

    assert status.status == "completed"
    assert status.result_bundle is not None
    assert status.result_bundle.schema_version == "1.3"
    assert status.result_bundle.fetch_coverage_history_status == "prior_invocations_unquantified"
    assert status.result_bundle.partial
    assert status.result_bundle.search_reach == "partial"
    assert "source_fetch_prior_invocations_unquantified" in status.result_bundle.uncertainty_notes
    assert (
        status.result_bundle.uncertainty_notes.count("source_fetch_prior_invocations_unquantified")
        == 1
    )
    assert status.result_bundle.fetch_coverage_invocations[0].started_fetch_count == 0
    assert status.result_bundle.query_traces[0].provider_attempts is None
    assert status.result_bundle.query_traces[0].error == "legacy_error_not_established"
    assert status.result_bundle.no_hit_frontier[0].error == "legacy_error_not_established"
    assert reopened_cas.get_bytes(legacy_ref) == legacy_bytes
    assert (
        sentinel.encode()
        not in (tmp_path / "job-status" / "scholar_web_jobs" / "status_index.json").read_bytes()
    )

    direct_legacy_ref = service.persist_bundle(legacy_bundle)
    direct_legacy_bytes = reopened_cas.get_bytes(direct_legacy_ref)
    assert reopened_cas.get_manifest(direct_legacy_ref).artifact_schema.version == "1.1"
    assert sentinel.encode() not in direct_legacy_bytes
    direct_legacy_bundle = WebEvidenceBundle.model_validate(
        from_canonical_bytes(direct_legacy_bytes)
    )
    assert direct_legacy_bundle.query_traces[0].provider_attempts is None
    assert direct_legacy_bundle.query_traces[0].error == "legacy_error_not_established"

    bundle_ref = service.persist_bundle(status.result_bundle)
    bundle_bytes = reopened_cas.get_bytes(bundle_ref)
    assert reopened_cas.get_manifest(bundle_ref).artifact_schema.version == "1.3"
    assert sentinel.encode() not in bundle_bytes
    typed_bundle_payload = from_canonical_bytes(bundle_bytes)
    fresh_bundle = WebEvidenceBundle.model_validate(typed_bundle_payload)
    assert fresh_bundle.schema_version == "1.3"
    assert fresh_bundle.query_traces[0].provider_attempts is None
    assert fresh_bundle.query_traces[0].error == "legacy_error_not_established"

    completed_checkpoint_bytes = reopened_cas.get_bytes(status.checkpoint_artifact_id)
    completed_checkpoint = ResearchJobCheckpoint.model_validate(
        from_canonical_bytes(completed_checkpoint_bytes)
    )
    assert completed_checkpoint.bundle.schema_version == "1.3"
    assert completed_checkpoint.bundle.query_traces[0].provider_attempts is None
    assert sentinel.encode() not in completed_checkpoint_bytes

    report_bytes = reopened_cas.get_bytes(status.scholar_academic_evidence_artifact_id)
    report_payload = json.loads(report_bytes)
    assert sentinel.encode() not in report_bytes
    assert report_payload["provider_traces"][0]["error"] == ("legacy_error_not_established")

    malformed_query = copy.deepcopy(typed_bundle_payload)
    malformed_query["query_traces"][0].pop("provider_attempts", None)
    malformed_query["query_traces"][0]["error"] = sentinel
    _assert_bundle_rejected(
        malformed_query,
        expected_message="schema 1.1 query errors must use a safe category",
    )
    with pytest.raises(ValidationError) as report_error:
        build_scholar_academic_evidence_report_from_web_bundle(
            scholar_evidence_ref="sha256:" + "3" * 64,
            bundle=malformed_query,
            corpus_snapshot_ref="corpus-snapshot:malformed-attempts",
            lineage_ref="scholar-lineage:malformed-attempts",
        )
    _assert_expected_validation_error(
        report_error.value,
        expected_message="schema 1.1 query errors must use a safe category",
    )

    malformed_frontier = copy.deepcopy(typed_bundle_payload)
    malformed_frontier["no_hit_frontier"][0]["error"] = sentinel
    _assert_bundle_rejected(
        malformed_frontier,
        expected_message="schema 1.1 frontier errors must use a safe category",
    )

    bypassed = fresh_bundle.model_copy(
        update={
            "query_traces": [
                fresh_bundle.query_traces[0].model_copy(
                    update={"error": sentinel, "provider_attempts": None}
                )
            ],
            "no_hit_frontier": [
                fresh_bundle.no_hit_frontier[0].model_copy(update={"error": sentinel})
            ],
        }
    )
    artifacts_before = {str(item) for item in reopened_cas.iter_artifact_ids()}
    with pytest.raises(ValidationError) as persist_error:
        service.persist_bundle(bypassed)
    _assert_expected_validation_error(
        persist_error.value,
        expected_message="schema 1.1 query errors must use a safe category",
    )
    artifacts_after = {str(item) for item in reopened_cas.iter_artifact_ids()}
    assert artifacts_after == artifacts_before


@pytest.mark.asyncio
@pytest.mark.parametrize("elapsed", [0.25, 1.0, 2.0])
async def test_deep_search_final_batch_preserves_deadline_and_allowed_failover(
    monkeypatch,
    elapsed,
):
    now = [100.0]
    calls: list[tuple[str, float]] = []
    fetch_calls: list[str] = []

    class _First:
        name = "first"

        async def search(self, query, *, constraints, max_results, timeout_s):
            calls.append((self.name, timeout_s))
            now[0] += elapsed
            return []

    class _Second(_StaticProvider):
        async def search(self, query, *, constraints, max_results, timeout_s):
            calls.append((self.name, timeout_s))
            return await super().search(
                query, constraints=constraints, max_results=max_results, timeout_s=timeout_s
            )

    async def _fetch(*args, **kwargs):
        fetch_calls.append(args[0])
        return await _fake_fetch_open_page(*args, **kwargs)

    monkeypatch.setattr(service_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(provider_module, "monotonic", lambda: now[0], raising=False)
    monkeypatch.setattr(service_module, "fetch_open_page", _fetch)
    service = ScholarDeepSearchService(
        provider_policy=ProviderFailoverPolicy([_First(), _Second()])
    )
    bundle = await service.deep_search(
        question="minimum wage",
        query_graph=QueryGraph(
            brief=ResearchBrief(question="minimum wage"),
            nodes=[
                QueryNode(
                    node_id="q1",
                    query="minimum wage",
                    perspective="supporting",
                    depth=0,
                )
            ],
        ),
        budgets=SearchBudgetControls(
            max_search_queries=1,
            max_parallel_queries=1,
            max_depth=0,
            max_wall_time_s=1,
        ),
    )
    assert len(bundle.query_traces) == 1
    if elapsed < 1.0:
        assert calls == [("first", 1.0), ("static", 0.75)]
        assert len(fetch_calls) == 2
        assert len(bundle.sources) == 2
        assert not bundle.partial
        assert "stopped:max_wall_time_s" not in bundle.uncertainty_notes
        assert [item.provider for item in bundle.query_traces[0].provider_attempts] == [
            "first",
            "static",
        ]
    else:
        assert calls == [("first", 1.0)]
        assert fetch_calls == []
        assert bundle.sources == []
        assert bundle.partial
        assert bundle.uncertainty_notes == [
            "search_coverage_not_established",
            "stopped:max_wall_time_s",
        ]
        assert [item.provider for item in bundle.query_traces[0].provider_attempts] == ["first"]
        assert bundle.query_traces[0].error is None
        assert bundle.no_hit_frontier[0].reason == "search_coverage_not_established"
        assert bundle.no_hit_frontier[0].search_reach == "unknown"


@pytest.mark.asyncio
async def test_deep_search_deadline_after_only_provider_is_still_partial(monkeypatch):
    now = [100.0]
    calls = []

    class _FinalEmpty:
        name = "only"

        async def search(self, query, *, constraints, max_results, timeout_s):
            calls.append(timeout_s)
            now[0] = 101.0
            return []

    monkeypatch.setattr(service_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(provider_module, "monotonic", lambda: now[0], raising=False)
    service = ScholarDeepSearchService(provider_policy=ProviderFailoverPolicy([_FinalEmpty()]))
    bundle = await service.deep_search(
        question="minimum wage",
        query_graph=QueryGraph(
            brief=ResearchBrief(question="minimum wage"),
            nodes=[
                QueryNode(
                    node_id="q1",
                    query="minimum wage",
                    perspective="supporting",
                    depth=0,
                )
            ],
        ),
        budgets=SearchBudgetControls(max_search_queries=1, max_depth=0, max_wall_time_s=1),
    )
    assert calls == [1.0]
    assert bundle.partial
    assert bundle.uncertainty_notes == [
        "search_coverage_not_established",
        "stopped:max_wall_time_s",
    ]
    assert bundle.query_traces[0].provider_attempts[0].provider == "only"


@pytest.mark.asyncio
@pytest.mark.parametrize("expires_during_planning", [False, True])
async def test_deep_search_unstarted_queries_remain_pending_without_false_no_hit(
    monkeypatch,
    expires_during_planning,
):
    now = [100.0]
    calls: list[str] = []

    class _ExpiringEmpty:
        name = "empty"

        async def search(self, query, *, constraints, max_results, timeout_s):
            calls.append(query)
            now[0] = 101.0
            return []

    async def _progress(event, bundle):
        if expires_during_planning and event.phase == "planning":
            now[0] = 101.0

    monkeypatch.setattr(service_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(provider_module, "monotonic", lambda: now[0])
    service = ScholarDeepSearchService(provider_policy=ProviderFailoverPolicy([_ExpiringEmpty()]))
    bundle = await service.deep_search(
        question="minimum wage",
        progress_callback=_progress,
        query_graph=QueryGraph(
            brief=ResearchBrief(question="minimum wage"),
            nodes=[
                QueryNode(node_id="q1", query="first", perspective="supporting"),
                QueryNode(node_id="q2", query="second", perspective="opposing"),
            ],
        ),
        budgets=SearchBudgetControls(
            max_search_queries=2,
            max_parallel_queries=2,
            max_depth=0,
            max_wall_time_s=1,
        ),
    )
    assert bundle.partial
    assert bundle.uncertainty_notes == ["stopped:max_wall_time_s"]
    assert calls == ([] if expires_during_planning else ["first"])
    assert len(bundle.query_traces) == (0 if expires_during_planning else 1)
    assert len(bundle.no_hit_frontier) == len(bundle.query_traces)
    assert bundle.query_graph.nodes[1].status == "pending"
    if expires_during_planning:
        assert bundle.query_graph.nodes[0].status == "pending"
    else:
        assert bundle.query_traces[0].provider == "empty"
        assert bundle.query_traces[0].provider_attempts[0].returned_hit_count == 0
