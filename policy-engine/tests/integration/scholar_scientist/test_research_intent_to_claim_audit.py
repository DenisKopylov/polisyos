from __future__ import annotations

import json

import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.canon import content_hash
from polisyos.runtime.quality.scholar_academic_evidence import (
    build_scholar_academic_evidence_boundary_record,
)
from polisyos.scholar.search.cache import UrlFetchCache
from polisyos.scholar.search.fetcher import _extract_title_and_text
from polisyos.scholar.search.jobs import DeepResearchJobManager
from polisyos.scholar.search.models import (
    FetchResult,
    ResearchJobStatus,
    SearchBudgetControls,
    SearchConstraints,
    WebSearchHit,
)
from polisyos.scholar.search.providers import ProviderFailoverPolicy
from polisyos.scholar.search.security import sanitize_untrusted_text
from polisyos.scholar.search.service import ScholarDeepSearchService

pytestmark = pytest.mark.integration

_PAGE = (
    b"<html><head><title>Agency wage review</title></head><body>"
    b"Minimum wage earnings increased for low-wage workers after the policy."
    b"</body></html>"
)


class _FixtureProvider:
    name = "fixture-academic"

    async def search(
        self,
        query: str,
        *,
        constraints: SearchConstraints,
        max_results: int,
        timeout_s: float,
    ) -> list[WebSearchHit]:
        del constraints, timeout_s
        return [
            WebSearchHit(
                url="https://agency.gov/study-a",
                title="Agency wage review A",
                snippet="Minimum wage earnings increased.",
                provider=self.name,
                query=query,
                rank=1,
                source_type="government",
            ),
            WebSearchHit(
                url="https://agency.gov/study-b",
                title="Agency wage review B",
                snippet="Minimum wage earnings increased.",
                provider=self.name,
                query=query,
                rank=2,
                source_type="government",
            ),
        ][:max_results]


async def _fixture_fetch_open_page(
    url: str,
    *,
    constraints: SearchConstraints,
    cache: UrlFetchCache | None,
    timeout_s: float,
    user_agent: str,
    max_bytes: int,
    source_type_hint: str,
    persist_raw: bool,
) -> FetchResult:
    del constraints, timeout_s, user_agent, max_bytes
    title, text = _extract_title_and_text(_PAGE, mime="text/html", final_url=url)
    result = FetchResult(
        url=url,
        final_url=url,
        title=title,
        text=sanitize_untrusted_text(text),
        content_type="text/html",
        content_sha256=content_hash(_PAGE),
        byte_size=len(_PAGE),
        status="ok",
        source_type=source_type_hint,
    )
    if persist_raw:
        if cache is None:
            raise AssertionError("the integration path must provide its CAS-backed cache")
        cache.put(result, raw_bytes=_PAGE)
    return result


def _build_manager(
    tmp_path,
    *,
    persist_raw: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[FileSystemCAS, DeepResearchJobManager]:
    cas = FileSystemCAS(tmp_path / "cas")

    async def fetch(
        url: str,
        *,
        constraints: SearchConstraints,
        cache: UrlFetchCache | None,
        timeout_s: float,
        user_agent: str,
        max_bytes: int,
        source_type_hint: str,
    ) -> FetchResult:
        return await _fixture_fetch_open_page(
            url,
            constraints=constraints,
            cache=cache,
            timeout_s=timeout_s,
            user_agent=user_agent,
            max_bytes=max_bytes,
            source_type_hint=source_type_hint,
            persist_raw=persist_raw,
        )

    monkeypatch.setattr("polisyos.scholar.search.service.fetch_open_page", fetch)
    service = ScholarDeepSearchService(
        provider_policy=ProviderFailoverPolicy([_FixtureProvider()]),
        cas=cas,
    )
    manager = DeepResearchJobManager(service=service, cas=cas, status_root=tmp_path / "jobs")
    return cas, manager


async def _run_job(manager: DeepResearchJobManager) -> tuple[str, ResearchJobStatus]:
    job_id = manager.submit(
        question="Minimum wage earnings increased",
        claim_texts=["Minimum wage earnings increased for workers"],
        constraints=SearchConstraints(
            allowed_domains=["agency.gov"],
            source_types=["government"],
        ),
        budgets=SearchBudgetControls(
            max_search_queries=1,
            max_fetch_pages=2,
            max_parallel_queries=1,
            max_parallel_fetches=1,
            max_depth=0,
        ),
    )
    return job_id, await manager.wait(job_id, deadline_s=10)


@pytest.mark.asyncio
async def test_cas_research_support_reaches_audit_and_legacy_report_stays_blocked(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    cas, manager = _build_manager(tmp_path, persist_raw=True, monkeypatch=monkeypatch)
    job_id, status = await _run_job(manager)

    assert status.status == "completed", status.error
    assert status.checkpoint_artifact_id
    assert status.scholar_academic_evidence_artifact_id
    bundle = status.result_bundle
    assert bundle is not None and bundle.snippets and bundle.claim_supports
    graph_node_ids = {node.node_id for node in bundle.query_graph.nodes}
    snippets_by_id = {snippet.snippet_id: snippet for snippet in bundle.snippets}
    claim = bundle.claim_supports[0]
    assert claim.snippet_ids
    assert all(snippets_by_id[item].query_node_id in graph_node_ids for item in claim.snippet_ids)
    assert all(snippets_by_id[item].source_id in claim.source_ids for item in claim.snippet_ids)
    assert all(source.raw_artifact_ref is not None for source in bundle.sources)
    assert all(
        source.raw_artifact_ref is not None
        and source.raw_artifact_ref.manifest_profile_sha256 is not None
        for source in bundle.sources
    )

    report = json.loads(cas.get_bytes(status.scholar_academic_evidence_artifact_id))
    assert report["status"] == "pass"
    assert report["source_binding_status"] == "recomputed"
    assert report["citations"]
    assert report["duplicate_markers"]
    assert report["conflict_links"]

    replay = manager.read_current_support(job_id)
    assert replay["source_binding_status"] == "recomputed"
    assert replay["citations"] == report["citations"]
    assert build_scholar_academic_evidence_boundary_record(replay)["status"] == "pass"

    legacy_report = dict(report)
    legacy_report.pop("source_binding_status")
    legacy_boundary = build_scholar_academic_evidence_boundary_record(legacy_report)
    assert legacy_report["status"] == "pass"
    assert legacy_boundary["status"] == "blocked"
    assert legacy_boundary["source_binding_status"] == "not_established"
    assert "policy_design_scholar_source_binding_unverified" in {
        item["code"] for item in legacy_boundary["blockers"]
    }


@pytest.mark.asyncio
async def test_unresolved_source_bytes_block_persisted_report_and_current_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    cas, manager = _build_manager(tmp_path, persist_raw=False, monkeypatch=monkeypatch)
    _job_id, status = await _run_job(manager)

    assert status.status == "completed", status.error
    assert status.scholar_academic_evidence_artifact_id
    report = json.loads(cas.get_bytes(status.scholar_academic_evidence_artifact_id))
    assert report["source_binding_status"] == "not_established"
    assert report["status"] == "blocked"
    boundary = build_scholar_academic_evidence_boundary_record(report)
    assert boundary["status"] == "blocked"
    assert "policy_design_scholar_source_binding_unverified" in {
        item["code"] for item in boundary["blockers"]
    }

    with pytest.raises(ValueError, match="scholar_support_source_binding_unverified"):
        manager.read_current_support(status.job_id)
