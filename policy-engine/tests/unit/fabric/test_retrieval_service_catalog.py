from __future__ import annotations

import json
import os
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from polisyos.core.contracts.control import (
    DataNeed,
    DataResolveRequest,
    DiscoveryCandidate,
    FetchPlan,
    FetchPlanFallback,
    MetricCandidate,
)
from polisyos.data_forge.domains.catalog.batch.config import DatasetBatchConfig
from polisyos.data_forge.domains.catalog.batch.graph_builder import build_graph
from polisyos.data_forge.domains.catalog.batch.pipeline import (
    run_content_stage_with_receipt,
)
from polisyos.data_forge.domains.catalog.knowledge.search import DatasetCatalogGraph
from polisyos.data_forge.domains.catalog.knowledge.types import (
    DatasetCoverage,
    DatasetRecord,
    DatasetSearchResult,
    DistributionRecord,
    MetricBindingMatch,
    ResolvedFetchTarget,
)
from polisyos.fabric.catalog.contract import (
    DataContract,
    DataContractCollection,
    DataType,
    Granularity,
    PIITier,
)
from polisyos.fabric.catalog.resolver_fast_lane import (
    CatalogCandidatePage,
    FastLaneResolutionPolicy,
    FastLaneResolver,
    FastLaneResolveResult,
)
from polisyos.fabric.catalog.search import DEFAULT_CATALOG_SEARCH_PAGE_SIZE
from polisyos.fabric.catalog.source_bindings import MetricSourceMapping, SourceBindingCollection
from polisyos.fabric.connectors.base import ConnectionConfig, FetchRequest, FetchResult
from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry
from polisyos.fabric.retrieval.executor import FetchExecutor
from polisyos.fabric.retrieval.explore_lane import (
    ExploreLaneDiscoverResult,
    ExploreLaneDiscovery,
)
from polisyos.fabric.retrieval.providers import RetrievalProviders
from polisyos.fabric.retrieval.service import DiscoverOutcome, RetrievalService
from polisyos.ir.connectors import DataVersion, QualityTier, VersionStrategy


class _BindingCatalog:
    def resolve_metric_bindings(self, metric_name: str, *, top_k: int = 20):
        if metric_name != "gdp":
            return []
        return [
            MetricBindingMatch(
                metric_id="gdp",
                catalog_dataset_id="catalog-gdp",
                distribution_id="dist-gdp-1",
                connector_id="worldbank.wdi",
                profile_id="worldbank_wdi",
                request_dataset_id="NY.GDP.MKTP.CD",
                confidence=0.92,
                execution_tier="fetchable",
                source="worldbank",
                title="GDP per capita",
            )
        ]


class _ScopedBindingCatalog:
    def __init__(
        self,
        *,
        countries: list[str],
        time_start: str | None,
        time_end: str | None,
        regions: list[str] | None = None,
    ) -> None:
        self._coverage = DatasetCoverage(
            countries=countries,
            regions=regions or [],
            time_start=time_start,
            time_end=time_end,
        )

    def resolve_metric_bindings(self, metric_name: str, *, top_k: int | None = 20):
        if metric_name != "scope_metric":
            return []
        return [
            MetricBindingMatch(
                metric_id="scope_metric",
                catalog_dataset_id="catalog-scope",
                distribution_id="dist-scope",
                connector_id="worldbank.wdi",
                profile_id="worldbank_wdi",
                request_dataset_id="scope_dataset",
                confidence=0.92,
                execution_tier="fetchable",
                source="worldbank",
                title="Scoped fixture",
            )
        ]

    def reconciled_metric_binding_population(self, metric_name: str):
        return self.resolve_metric_bindings(metric_name, top_k=None)

    def get_dataset(self, dataset_id: str):
        if dataset_id != "catalog-scope":
            return None
        return DatasetSearchResult(
            id=dataset_id,
            title="Scoped fixture",
            coverage=self._coverage,
        )


class _RequestIdCollisionCatalog(_ScopedBindingCatalog):
    def get_dataset(self, dataset_id: str):
        if dataset_id in {"scope_dataset", "forged-catalog"}:
            return DatasetSearchResult(
                id=dataset_id,
                title="Identifier collision row",
                coverage=DatasetCoverage(
                    countries=["DEU"],
                    time_start="2020",
                    time_end="2030",
                ),
            )
        return super().get_dataset(dataset_id)


class _WrongConnectorScopeCatalog(_ScopedBindingCatalog):
    def resolve_metric_bindings(self, metric_name: str, *, top_k: int | None = 20):
        bindings = super().resolve_metric_bindings(metric_name, top_k=top_k)
        return [
            binding.model_copy(update={"connector_id": "other.connector"}) for binding in bindings
        ]

    def reconciled_metric_binding_population(self, metric_name: str):
        return self.resolve_metric_bindings(metric_name, top_k=None)


class _SelectedPlanFastLane:
    def __init__(self, plan: FetchPlan) -> None:
        self._plan = plan

    def resolve(self, data_needs: list[DataNeed]) -> FastLaneResolveResult:
        return FastLaneResolveResult(
            fetch_plans=(self._plan,),
            candidates=(),
            warnings=(),
        )


def _selected_scope_plan(*, metadata: dict[str, object] | None = None) -> FetchPlan:
    return FetchPlan(
        plan_id="selected-scope-plan",
        metric_id="scope_metric",
        connector_id="worldbank.wdi",
        dataset_id="scope_dataset",
        profile_id="worldbank_wdi",
        source_lane="fastlane",
        metadata=metadata or {},
    )


def _install_builtin_worldbank_profile_scope(monkeypatch) -> SourceProfileRegistry:
    """Install one actual built-in profile as this controlled fixture's full scope."""
    from polisyos.fabric.connectors.profiles.builtin_profiles import BUILTIN_PROFILES
    from polisyos.fabric.connectors.profiles.resolver import resolve_connection_config

    builtin = next(
        (profile for profile in BUILTIN_PROFILES if profile.profile_id == "worldbank_wdi"),
        None,
    )
    assert builtin is not None
    profile = builtin.model_copy(deep=True)
    connection = resolve_connection_config(profile)
    assert connection.headers == {}
    assert connection.auth_method is None
    assert connection.auth_credentials == {}

    registry = SourceProfileRegistry()
    registry.register(profile)
    assert registry.list_all() == [profile]
    monkeypatch.setattr(SourceProfileRegistry, "_instance", registry)
    assert SourceProfileRegistry.get_instance() is registry
    return registry


def _scope_catalog_record(coverage: DatasetCoverage | None = None) -> DatasetRecord:
    """Share one WDI row across the graph-only and fully published owner tests."""
    return DatasetRecord(
        id="catalog-scope",
        title="Scoped GDP",
        source="worldbank",
        source_dataset_id="scope_dataset",
        polisyos_metrics=["scope_metric"],
        execution_tier="fetchable",
        distributions=[
            DistributionRecord(
                id="dist-scope",
                connector_type="worldbank.wdi",
                source_locator="scope_dataset",
                profile_id="worldbank_wdi",
                machine_readable=True,
                parser_supported=True,
            )
        ],
        preferred_distribution_id="dist-scope",
        coverage=coverage
        if coverage is not None
        else DatasetCoverage(countries=["DEU"], time_start="2020", time_end="2030"),
    )


def _actual_scope_catalog(
    tmp_path: Path,
    *,
    coverage: DatasetCoverage | None = None,
    profile_registry: SourceProfileRegistry | None = None,
    additional_records: tuple[DatasetRecord, ...] = (),
) -> DatasetCatalogGraph:
    if profile_registry is not None:
        from polisyos.fabric.connectors.profiles.builtin_profiles import BUILTIN_PROFILES

        assert SourceProfileRegistry.get_instance() is profile_registry
        selected_profiles = profile_registry.list_all()
        assert [profile.profile_id for profile in selected_profiles] == ["worldbank_wdi"]
        builtin = next(
            profile for profile in BUILTIN_PROFILES if profile.profile_id == "worldbank_wdi"
        )
        assert selected_profiles[0] == builtin

    registry_path = tmp_path / "registry.yaml"
    registry_path.write_text(
        "\n".join(
            [
                "version: 1",
                "sources:",
                "  - name: worldbank",
                "    family: worldbank",
                "    wave: A",
                "    endpoint: https://example.test/worldbank",
                "    enabled: true",
                "    execution_tier: transport_ready",
                "    run_lane: empirical",
                "    publish_blocking: true",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    config = DatasetBatchConfig(snapshot_root=tmp_path / "snapshot", registry_path=registry_path)
    build_graph(
        records=iter(
            [
                _scope_catalog_record(coverage),
                *additional_records,
            ]
        ),
        db_path=config.db_path,
    )
    config.merged_records_path.write_text('{"title":"Scoped GDP"}\n', encoding="utf-8")
    config.duplicates_report_path.write_text("dataset_id,duplicate_id\n", encoding="utf-8")
    return DatasetCatalogGraph(
        config.db_path,
        config.index_dir,
        overlay_path=tmp_path / "missing-overlay.duckdb",
    )


class _OneCandidateExplore:
    def discover(self, data_needs, *, limits=None):
        del data_needs, limits
        return ExploreLaneDiscoverResult(
            candidates=[
                DiscoveryCandidate(
                    candidate_id="explore-scope",
                    metric_id="scope_metric",
                    connector_id="worldbank.wdi",
                    dataset_id="scope_dataset",
                    profile_id="worldbank_wdi",
                    confidence=0.9,
                )
            ],
            docs_fetched_total=1,
            warnings=[],
        )


def _resolve_scoped_need(
    tmp_path, catalog, need: DataNeed, *, profiles: SourceProfileRegistry | None = None
):
    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    service = RetrievalService(curated_dir=curated_dir, dataset_catalog=catalog, profiles=profiles)
    return service.resolve(
        DataResolveRequest(
            data_needs=[need],
            mode="fastlane",
            allow_explore_fallback=False,
        ),
        run_profile="prod_full",
    )


class _RollingWindowBindingCatalog:
    def resolve_metric_bindings(self, metric_name: str, *, top_k: int = 20):
        if metric_name != "health_outcomes":
            return []
        return [
            MetricBindingMatch(
                metric_id="health_outcomes",
                catalog_dataset_id="catalog-openaq",
                distribution_id="dist-openaq-1",
                connector_id="rest.json",
                profile_id="openaq_v2",
                request_dataset_id="openaq_air_quality_city_day",
                confidence=0.88,
                execution_tier="fetchable",
                source="openaq_v2",
                title="OpenAQ city-day air quality aggregates",
            )
        ]


class _NoneProfileBindingCatalog:
    def resolve_metric_bindings(self, metric_name: str, *, top_k: int = 20):
        if metric_name != "gdp":
            return []

        class _Binding:
            metric_id = "gdp"
            catalog_dataset_id = "catalog-gdp"
            distribution_id = "dist-gdp-1"
            connector_id = "worldbank.wdi"
            profile_id = None
            request_dataset_id = "NY.GDP.MKTP.CD"
            confidence = 0.92
            execution_tier = "fetchable"
            source = "worldbank"
            title = "GDP per capita"

        return [_Binding()]


class _CatalogOnlyBindingCatalog:
    def resolve_metric_bindings(self, metric_name: str, *, top_k: int = 20):
        if metric_name != "gdp":
            return []
        return [
            MetricBindingMatch(
                metric_id="gdp",
                catalog_dataset_id="catalog-gdp",
                distribution_id="dist-gdp-catalog-only",
                connector_id="worldbank.wdi",
                profile_id="worldbank_wdi",
                request_dataset_id="NY.GDP.MKTP.CD",
                confidence=0.99,
                execution_tier="catalog",
                title="GDP catalog metadata only",
            )
        ]


class _TargetCatalog:
    def find_by_polisyos_metric(self, metric_name: str, *, top_k: int = 20):
        if metric_name != "gdp":
            return []
        return [
            DatasetSearchResult(
                id="catalog-gdp",
                title="GDP per capita",
                polisyos_metrics=["gdp"],
                similarity=1.0,
            )
        ]

    def resolve_fetch_target(self, dataset_id: str):
        if dataset_id != "catalog-gdp":
            return None
        return ResolvedFetchTarget(
            catalog_dataset_id="catalog-gdp",
            connector_id="worldbank.wdi",
            profile_id="worldbank_wdi",
            request_dataset_id="NY.GDP.MKTP.CD",
            distribution_id="dist-gdp-1",
            parser_supported=False,
        )


def test_catalog_resolution_uses_request_dataset_id(tmp_path) -> None:
    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    service = RetrievalService(curated_dir=curated_dir, dataset_catalog=_BindingCatalog())
    plans, candidates = service._resolve_via_catalog_rows(
        [DataNeed(metric="gdp")],
        run_profile="prod_full",
        source_currentness="current",
        source_reason="logic_only_mapper_test",
        plan_admission=lambda _row: (True, "logic_only_mapper_test"),
    )
    assert len(plans) == 1
    assert plans[0].dataset_id == "NY.GDP.MKTP.CD"
    assert plans[0].connector_id == "worldbank.wdi"
    assert plans[0].metadata["catalog_dataset_id"] == "catalog-gdp"
    assert candidates[0].dataset_id == "NY.GDP.MKTP.CD"


def test_catalog_resolution_skips_unfetchable_targets(tmp_path) -> None:
    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    service = RetrievalService(curated_dir=curated_dir, dataset_catalog=_TargetCatalog())
    plans, candidates = service._resolve_via_catalog_rows(
        [DataNeed(metric="gdp")],
        run_profile="prod_full",
        source_currentness="current",
        source_reason="logic_only_mapper_test",
        plan_admission=lambda _row: (True, "logic_only_mapper_test"),
    )
    assert plans == []
    assert candidates == []


def test_catalog_resolution_rejects_catalog_only_metric_bindings(tmp_path) -> None:
    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    service = RetrievalService(
        curated_dir=curated_dir,
        dataset_catalog=_CatalogOnlyBindingCatalog(),
    )

    plans, candidates = service._resolve_via_catalog_rows(
        [DataNeed(metric="gdp")],
        run_profile="prod_full",
        source_currentness="current",
        source_reason="logic_only_mapper_test",
        plan_admission=lambda _row: (True, "logic_only_mapper_test"),
    )

    assert plans == []
    assert candidates == []


def test_catalog_resolution_applies_rolling_window_defaults_for_rest_sources(
    tmp_path,
) -> None:
    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    service = RetrievalService(
        curated_dir=curated_dir, dataset_catalog=_RollingWindowBindingCatalog()
    )
    plans, candidates = service._resolve_via_catalog_rows(
        [DataNeed(metric="health_outcomes")],
        run_profile="prod_full",
        source_currentness="current",
        source_reason="logic_only_mapper_test",
        plan_admission=lambda _row: (True, "logic_only_mapper_test"),
    )

    assert len(plans) == 1
    assert len(candidates) == 1
    assert plans[0].connector_id == "rest.json"
    assert plans[0].date_start is not None
    assert plans[0].date_end is not None
    assert plans[0].metadata["history_policy"] == "rolling_window"
    assert plans[0].metadata["default_lookback_days"] == 90


def test_catalog_resolution_preserves_none_profile_id(tmp_path) -> None:
    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    service = RetrievalService(
        curated_dir=curated_dir, dataset_catalog=_NoneProfileBindingCatalog()
    )

    plans, candidates = service._resolve_via_catalog_rows(
        [DataNeed(metric="gdp")],
        run_profile="prod_full",
        source_currentness="current",
        source_reason="logic_only_mapper_test",
        plan_admission=lambda _row: (True, "logic_only_mapper_test"),
    )

    assert len(plans) == 1
    assert len(candidates) == 1
    assert plans[0].profile_id is None
    assert candidates[0].profile_id is None


def test_catalog_resolution_keeps_country_and_year_compatible_candidate(
    tmp_path, monkeypatch
) -> None:
    profile_registry = _install_builtin_worldbank_profile_scope(monkeypatch)
    catalog = _actual_scope_catalog(tmp_path, profile_registry=profile_registry)
    try:
        outcome = _resolve_scoped_need(
            tmp_path,
            catalog,
            DataNeed(
                metric="scope_metric",
                geography="DEU",
                time_start="2025",
                time_end="2025",
            ),
            profiles=profile_registry,
        )
    finally:
        catalog.close()

    assert outcome.fetch_plans == []
    assert len(outcome.candidates) == 1
    assert outcome.candidates[0].metadata["source_currentness"] == "not_established"
    assert not any(item.startswith("catalog_scope_") for item in outcome.warnings)


def test_catalog_resolution_excludes_known_country_mismatch(tmp_path) -> None:
    catalog = _ScopedBindingCatalog(
        countries=["UKR"],
        time_start="2020",
        time_end="2030",
    )
    outcome = _resolve_scoped_need(
        tmp_path,
        catalog,
        DataNeed(
            metric="scope_metric",
            geography="DEU",
            time_start="2025",
            time_end="2025",
        ),
    )

    assert outcome.fetch_plans == []
    assert outcome.candidates == []
    assert "catalog_scope_incompatible:scope_metric:catalog-scope" in outcome.warnings


def test_catalog_resolution_excludes_known_year_mismatch(tmp_path) -> None:
    catalog = _ScopedBindingCatalog(
        countries=["DEU"],
        time_start="2020",
        time_end="2024",
    )
    outcome = _resolve_scoped_need(
        tmp_path,
        catalog,
        DataNeed(
            metric="scope_metric",
            geography="DEU",
            time_start="2025",
            time_end="2025",
        ),
    )

    assert outcome.fetch_plans == []
    assert outcome.candidates == []
    assert "catalog_scope_incompatible:scope_metric:catalog-scope" in outcome.warnings


def test_catalog_resolution_keeps_unknown_coverage_declared_unknown(tmp_path, monkeypatch) -> None:
    profile_registry = _install_builtin_worldbank_profile_scope(monkeypatch)
    catalog = _actual_scope_catalog(
        tmp_path, coverage=DatasetCoverage(), profile_registry=profile_registry
    )
    try:
        outcome = _resolve_scoped_need(
            tmp_path,
            catalog,
            DataNeed(
                metric="scope_metric",
                geography="DEU",
                time_start="2025",
                time_end="2025",
            ),
            profiles=profile_registry,
        )
    finally:
        catalog.close()

    assert outcome.fetch_plans == []
    assert len(outcome.candidates) == 1
    assert outcome.candidates[0].metadata["source_currentness"] == "not_established"
    assert any(
        item.startswith("catalog_scope_unverified:scope_metric:") for item in outcome.warnings
    )


def test_catalog_resolution_does_not_default_malformed_time_scope(tmp_path, monkeypatch) -> None:
    profile_registry = _install_builtin_worldbank_profile_scope(monkeypatch)
    catalog = _actual_scope_catalog(tmp_path, profile_registry=profile_registry)
    try:
        outcome = _resolve_scoped_need(
            tmp_path,
            catalog,
            DataNeed(
                metric="scope_metric",
                geography="DEU",
                time_start="not-a-date",
                time_end="2025",
            ),
            profiles=profile_registry,
        )
    finally:
        catalog.close()

    assert outcome.fetch_plans == []
    assert len(outcome.candidates) == 1
    assert outcome.candidates[0].metadata["source_currentness"] == "not_established"
    assert any(
        item.startswith("catalog_scope_unverified:scope_metric:") for item in outcome.warnings
    )


def test_explore_lane_cannot_reselect_known_incompatible_catalog_target(
    tmp_path,
) -> None:
    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    catalog = _ScopedBindingCatalog(
        countries=["UKR"],
        time_start="2020",
        time_end="2024",
    )
    service = RetrievalService(
        curated_dir=curated_dir,
        dataset_catalog=catalog,
        explore=_OneCandidateExplore(),
    )
    outcome = service.resolve(
        DataResolveRequest(
            data_needs=[
                DataNeed(
                    metric="scope_metric",
                    geography="DEU",
                    time_start="2025",
                    time_end="2025",
                )
            ],
            mode="explorelane",
        ),
        run_profile="prod_full",
    )

    assert outcome.fetch_plans == []
    assert outcome.candidates == []
    assert "catalog_scope_incompatible:scope_metric:catalog-scope" in outcome.warnings


def test_fastlane_cannot_bypass_known_catalog_scope_mismatch(tmp_path) -> None:
    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    (curated_dir / "source_bindings.json").write_text(
        """{
          "schema_version": "1.0",
          "bindings": [{
            "metric_id": "scope_metric",
            "connector_id": "worldbank.wdi",
            "dataset_id": "scope_dataset",
            "profile_id": "worldbank_wdi",
            "geography_patterns": ["*"],
            "granularity": ["annual"],
            "priority": 10,
            "trust": 0.9,
            "filters_template": {},
            "tags": [],
            "aliases": []
          }]
        }""",
        encoding="utf-8",
    )
    catalog = _ScopedBindingCatalog(
        countries=["UKR"],
        time_start="2020",
        time_end="2024",
    )
    service = RetrievalService(curated_dir=curated_dir, dataset_catalog=catalog)
    outcome = service.resolve(
        DataResolveRequest(
            data_needs=[
                DataNeed(
                    metric="scope_metric",
                    geography="DEU",
                    time_start="2025",
                    time_end="2025",
                )
            ],
            mode="fastlane",
            allow_explore_fallback=False,
        ),
        run_profile="prod_full",
    )

    assert outcome.fetch_plans == []
    assert outcome.candidates == []
    assert "catalog_scope_incompatible:scope_metric:catalog-scope" in outcome.warnings


@pytest.mark.parametrize(
    ("time_start", "time_end"),
    [("2019", "2025"), ("2015", "2022"), ("2022", "2028")],
)
def test_catalog_resolution_keeps_partial_time_overlap_unverified(
    tmp_path, monkeypatch, time_start: str, time_end: str
) -> None:
    profile_registry = _install_builtin_worldbank_profile_scope(monkeypatch)
    catalog = _actual_scope_catalog(
        tmp_path,
        coverage=DatasetCoverage(countries=["DEU"], time_start="2020", time_end="2024"),
        profile_registry=profile_registry,
    )
    try:
        outcome = _resolve_scoped_need(
            tmp_path,
            catalog,
            DataNeed(
                metric="scope_metric",
                geography="DEU",
                time_start=time_start,
                time_end=time_end,
            ),
            profiles=profile_registry,
        )
    finally:
        catalog.close()

    assert outcome.fetch_plans == []
    assert len(outcome.candidates) == 1
    assert outcome.candidates[0].metadata["source_currentness"] == "not_established"
    assert any(
        item == "catalog_scope_unverified:scope_metric:time_coverage_partial_overlap"
        for item in outcome.warnings
    )
    assert not any(item.startswith("catalog_scope_incompatible:") for item in outcome.warnings)


@pytest.mark.parametrize(
    "metadata",
    [{"catalog_dataset_id": "forged-catalog"}, {}],
    ids=["metadata-self-label", "request-id-string-collision"],
)
def test_fastlane_scope_identity_uses_reconciled_binding_not_metadata_or_id_spelling(
    tmp_path, metadata: dict[str, object]
) -> None:
    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    catalog = _RequestIdCollisionCatalog(
        countries=["UKR"],
        time_start="2020",
        time_end="2024",
    )
    service = RetrievalService(
        curated_dir=curated_dir,
        dataset_catalog=catalog,
        fastlane=_SelectedPlanFastLane(_selected_scope_plan(metadata=metadata)),
    )
    outcome = service.resolve(
        DataResolveRequest(
            data_needs=[
                DataNeed(
                    metric="scope_metric",
                    geography="DEU",
                    time_start="2025",
                    time_end="2025",
                )
            ],
            mode="fastlane",
            allow_explore_fallback=False,
        ),
        run_profile="prod_full",
    )

    assert outcome.fetch_plans == []
    assert "catalog_scope_incompatible:scope_metric:catalog-scope" in outcome.warnings


def test_fastlane_scope_identity_does_not_accept_wrong_connector_binding(
    tmp_path,
) -> None:
    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    catalog = _WrongConnectorScopeCatalog(
        countries=["UKR"],
        time_start="2020",
        time_end="2024",
    )
    service = RetrievalService(
        curated_dir=curated_dir,
        dataset_catalog=catalog,
        fastlane=_SelectedPlanFastLane(
            _selected_scope_plan(metadata={"catalog_dataset_id": "catalog-scope"})
        ),
    )
    outcome = service.resolve(
        DataResolveRequest(
            data_needs=[
                DataNeed(
                    metric="scope_metric",
                    geography="DEU",
                    time_start="2025",
                    time_end="2025",
                )
            ],
            mode="fastlane",
            allow_explore_fallback=False,
        ),
        run_profile="prod_full",
    )

    assert len(outcome.fetch_plans) == 1
    assert any(
        item == "catalog_scope_unverified:scope_metric:catalog_identity_unresolved"
        for item in outcome.warnings
    )


@pytest.mark.parametrize(
    "needs",
    [
        [
            DataNeed(
                metric="scope_metric",
                geography="UKR",
                time_start="2025",
                time_end="2025",
            ),
            DataNeed(metric="scope_metric"),
        ],
        [
            DataNeed(metric="scope_metric"),
            DataNeed(
                metric="scope_metric",
                geography="UKR",
                time_start="2025",
                time_end="2025",
            ),
        ],
        [
            DataNeed(
                metric="scope_metric",
                geography="DEU",
                time_start="2020",
                time_end="2024",
            ),
            DataNeed(
                metric="scope_metric",
                geography="UKR",
                time_start="2025",
                time_end="2025",
            ),
        ],
    ],
    ids=["scoped-then-unscoped", "unscoped-then-scoped", "two-conflicting-scopes"],
)
def test_same_metric_need_occurrences_are_not_collapsed_to_last_scope(
    tmp_path, needs: list[DataNeed]
) -> None:
    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    service = RetrievalService(
        curated_dir=curated_dir,
        dataset_catalog=_ScopedBindingCatalog(
            countries=["DEU"],
            time_start="2020",
            time_end="2024",
        ),
    )

    retained, warnings = service._filter_known_incompatible_catalog_targets(
        [_selected_scope_plan()],
        needs,
        run_profile="prod_full",
    )

    assert retained == [_selected_scope_plan()]
    assert "catalog_scope_incompatible:scope_metric:catalog-scope" in warnings
    assert "catalog_scope_unverified:scope_metric:duplicate_need_scope_ambiguous" in warnings


def test_actual_catalog_route_does_not_publish_incompatible_candidate(
    tmp_path, monkeypatch
) -> None:
    profile_registry = _install_builtin_worldbank_profile_scope(monkeypatch)
    catalog = _actual_scope_catalog(tmp_path, profile_registry=profile_registry)
    try:
        outcome = _resolve_scoped_need(
            tmp_path,
            catalog,
            DataNeed(
                metric="scope_metric",
                geography="UKR",
                time_start="2040",
                time_end="2040",
            ),
            profiles=profile_registry,
        )
    finally:
        catalog.close()

    assert outcome.fetch_plans == []
    assert outcome.candidates == []
    assert any(
        item.startswith("catalog_scope_incompatible:scope_metric:") for item in outcome.warnings
    )


def test_two_explicitly_incompatible_need_occurrences_publish_no_candidate(
    tmp_path,
) -> None:
    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    service = RetrievalService(
        curated_dir=curated_dir,
        dataset_catalog=_ScopedBindingCatalog(
            countries=["DEU"],
            time_start="2020",
            time_end="2024",
        ),
    )
    outcome = service.resolve(
        DataResolveRequest(
            data_needs=[
                DataNeed(
                    metric="scope_metric",
                    geography="DEU",
                    time_start="2025",
                    time_end="2025",
                ),
                DataNeed(
                    metric="scope_metric",
                    geography="UKR",
                    time_start="2025",
                    time_end="2025",
                ),
            ],
            mode="fastlane",
            allow_explore_fallback=False,
        ),
        run_profile="prod_full",
    )

    assert outcome.fetch_plans == []
    assert outcome.candidates == []
    assert any(
        item.startswith("catalog_scope_incompatible:scope_metric:") for item in outcome.warnings
    )


def test_resolve_filters_explore_candidates_and_preserves_raw_index(tmp_path) -> None:
    """Keep raw discovery indexed while applying each request before ResolveOutcome emission."""
    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    service = RetrievalService(
        curated_dir=curated_dir,
        dataset_catalog=_ScopedBindingCatalog(
            countries=["UKR"],
            time_start="2020",
            time_end="2024",
        ),
        explore=_OneCandidateExplore(),
    )
    incompatible = service.resolve(
        DataResolveRequest(
            data_needs=[
                DataNeed(
                    metric="scope_metric",
                    geography="DEU",
                    time_start="2025",
                    time_end="2025",
                )
            ],
            mode="explorelane",
        ),
        run_profile="prod_full",
    )

    assert incompatible.fetch_plans == []
    assert incompatible.candidates == []
    assert service.get_index_stats().index_docs_total == 1

    compatible = service.resolve(
        DataResolveRequest(
            data_needs=[
                DataNeed(
                    metric="scope_metric",
                    geography="UKR",
                    time_start="2022",
                    time_end="2023",
                )
            ],
            mode="explorelane",
        ),
        run_profile="prod_full",
    )

    assert compatible.fetch_plans
    assert any(item.dataset_id == "scope_dataset" for item in compatible.candidates)
    assert service.get_index_stats().index_docs_total == 1


def test_fallback_with_alternate_metric_uses_parent_request_scope(tmp_path) -> None:
    class _AlternateMetricFallbackCatalog:
        _bindings = {
            "scope_metric": [("catalog-primary", "primary-dataset")],
            "metric.corrected": [
                ("catalog-fallback-bad", "fallback-bad"),
                ("catalog-fallback-good", "fallback-good"),
            ],
        }
        _coverage = {
            "catalog-primary": DatasetCoverage(
                countries=["DEU"], time_start="2020", time_end="2030"
            ),
            "catalog-fallback-bad": DatasetCoverage(
                countries=["UKR"], time_start="2020", time_end="2024"
            ),
            "catalog-fallback-good": DatasetCoverage(
                countries=["DEU"], time_start="2020", time_end="2030"
            ),
        }

        def reconciled_metric_binding_population(self, metric_name: str):
            return [
                MetricBindingMatch(
                    metric_id=metric_name,
                    catalog_dataset_id=catalog_id,
                    distribution_id=f"dist-{request_dataset_id}",
                    connector_id="worldbank.wdi",
                    profile_id="worldbank_wdi",
                    request_dataset_id=request_dataset_id,
                    execution_tier="fetchable",
                    source="worldbank",
                )
                for catalog_id, request_dataset_id in self._bindings.get(metric_name, [])
            ]

        def get_dataset(self, dataset_id: str):
            coverage = self._coverage.get(dataset_id)
            if coverage is None:
                return None
            return DatasetSearchResult(id=dataset_id, title=dataset_id, coverage=coverage)

    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    plan = FetchPlan(
        plan_id="scope-with-alternate-metric-fallbacks",
        metric_id="scope_metric",
        connector_id="worldbank.wdi",
        dataset_id="primary-dataset",
        profile_id="worldbank_wdi",
        fallbacks=[
            FetchPlanFallback(
                connector_id="worldbank.wdi",
                dataset_id="fallback-bad",
                metric_id="metric.corrected",
                profile_id="worldbank_wdi",
            ),
            FetchPlanFallback(
                connector_id="worldbank.wdi",
                dataset_id="fallback-good",
                metric_id="metric.corrected",
                profile_id="worldbank_wdi",
            ),
        ],
    )
    service = RetrievalService(
        curated_dir=curated_dir,
        dataset_catalog=_AlternateMetricFallbackCatalog(),
        fastlane=_SelectedPlanFastLane(plan),
    )

    outcome = service.resolve(
        DataResolveRequest(
            data_needs=[
                DataNeed(
                    metric="scope_metric",
                    geography="DEU",
                    time_start="2025",
                    time_end="2025",
                )
            ],
            mode="fastlane",
            allow_explore_fallback=False,
        ),
        run_profile="prod_full",
    )

    assert len(outcome.fetch_plans) == 1
    assert [fallback.dataset_id for fallback in outcome.fetch_plans[0].fallbacks] == [
        "fallback-good"
    ]
    assert "catalog_scope_incompatible:scope_metric:catalog-fallback-bad" in outcome.warnings


def test_unrequested_legacy_plan_is_omitted_but_requested_unknown_fallback_remains(
    tmp_path,
) -> None:
    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    plan = FetchPlan(
        plan_id="unrequested-metric-plan",
        metric_id="unrequested_metric",
        connector_id="worldbank.wdi",
        dataset_id="primary-dataset",
        fallbacks=[
            FetchPlanFallback(
                connector_id="worldbank.wdi",
                dataset_id="fallback-dataset",
                metric_id="metric.corrected",
            )
        ],
    )
    service = RetrievalService(
        curated_dir=curated_dir,
        fastlane=_SelectedPlanFastLane(plan),
    )

    request = DataResolveRequest(
        data_needs=[
            DataNeed(
                metric="scope_metric",
                geography="DEU",
                time_start="2025",
                time_end="2025",
            )
        ],
        mode="fastlane",
        allow_explore_fallback=False,
    )
    outcome = service.resolve(request, run_profile="prod_full")

    assert outcome.fetch_plans == []
    assert outcome.candidates == []
    assert "fastlane_occurrence_not_established:unrequested_metric" in outcome.warnings

    # A fallback may use an alternate metric without a direct need of its own:
    # the requested primary supplies its scope, while unknown catalog coverage
    # remains advisory instead of dropping the fallback.
    matching_service = RetrievalService(
        curated_dir=curated_dir,
        fastlane=_SelectedPlanFastLane(plan.model_copy(update={"metric_id": "scope_metric"})),
    )
    matching_outcome = matching_service.resolve(request, run_profile="prod_full")

    assert len(matching_outcome.fetch_plans) == 1
    assert [fallback.dataset_id for fallback in matching_outcome.fetch_plans[0].fallbacks] == [
        "fallback-dataset"
    ]
    assert (
        "catalog_scope_unverified:scope_metric:catalog_identity_unresolved"
        in matching_outcome.warnings
    )


def test_known_incompatible_fallback_is_removed_but_unknown_fallback_remains(
    tmp_path,
) -> None:
    class _FallbackCatalog:
        def reconciled_metric_binding_population(self, metric_name: str):
            if metric_name != "scope_metric":
                return []
            return [
                MetricBindingMatch(
                    metric_id="scope_metric",
                    catalog_dataset_id=catalog_id,
                    distribution_id=f"dist-{request_id}",
                    connector_id="worldbank.wdi",
                    profile_id="worldbank_wdi",
                    request_dataset_id=request_id,
                    execution_tier="fetchable",
                    source="worldbank",
                )
                for request_id, catalog_id in (
                    ("primary-dataset", "catalog-primary"),
                    ("bad-dataset", "catalog-bad"),
                    ("good-dataset", "catalog-good"),
                )
            ]

        def get_dataset(self, dataset_id: str):
            coverage = {
                "catalog-primary": DatasetCoverage(
                    countries=["DEU"], time_start="2020", time_end="2030"
                ),
                "catalog-bad": DatasetCoverage(
                    countries=["UKR"], time_start="2020", time_end="2024"
                ),
                "catalog-good": DatasetCoverage(
                    countries=["DEU"], time_start="2020", time_end="2030"
                ),
            }.get(dataset_id)
            if coverage is None:
                return None
            return DatasetSearchResult(id=dataset_id, title=dataset_id, coverage=coverage)

    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    service = RetrievalService(curated_dir=curated_dir, dataset_catalog=_FallbackCatalog())
    plan = FetchPlan(
        plan_id="scope-with-fallbacks",
        metric_id="scope_metric",
        connector_id="worldbank.wdi",
        dataset_id="primary-dataset",
        profile_id="worldbank_wdi",
        fallbacks=[
            FetchPlanFallback(
                connector_id="worldbank.wdi",
                dataset_id="bad-dataset",
                metric_id="scope_metric",
                profile_id="worldbank_wdi",
            ),
            FetchPlanFallback(
                connector_id="worldbank.wdi",
                dataset_id="good-dataset",
                metric_id="scope_metric",
                profile_id="worldbank_wdi",
            ),
            FetchPlanFallback(
                connector_id="worldbank.wdi",
                dataset_id="unknown-dataset",
                metric_id="scope_metric",
                profile_id="worldbank_wdi",
            ),
        ],
    )

    retained, warnings = service._filter_known_incompatible_catalog_targets(
        [plan],
        [
            DataNeed(
                metric="scope_metric",
                geography="DEU",
                time_start="2025",
                time_end="2025",
            )
        ],
        run_profile="prod_full",
    )

    assert [fallback.dataset_id for fallback in retained[0].fallbacks] == [
        "good-dataset",
        "unknown-dataset",
    ]
    assert "catalog_scope_incompatible:scope_metric:catalog-bad" in warnings
    assert "catalog_scope_unverified:scope_metric:catalog_identity_unresolved" in warnings


def test_actual_catalog_route_uses_reconciled_binding_and_exact_dataset_reader(
    tmp_path, monkeypatch
) -> None:
    profile_registry = _install_builtin_worldbank_profile_scope(monkeypatch)
    catalog = _actual_scope_catalog(tmp_path, profile_registry=profile_registry)
    try:
        outcome = _resolve_scoped_need(
            tmp_path,
            catalog,
            DataNeed(
                metric="scope_metric",
                geography="DEU",
                time_start="2025",
                time_end="2025",
            ),
            profiles=profile_registry,
        )
    finally:
        catalog.close()

    assert outcome.fetch_plans == []
    assert len(outcome.candidates) == 1
    assert outcome.candidates[0].metadata["catalog_dataset_id"] == "catalog-scope"
    assert outcome.candidates[0].metadata["source_currentness"] == "not_established"
    assert not any(item.startswith("catalog_scope_") for item in outcome.warnings)


def test_unpublished_catalog_route_keeps_rows_candidate_only_after_registry_drift(
    tmp_path, monkeypatch
) -> None:
    profile_registry = _install_builtin_worldbank_profile_scope(monkeypatch)
    catalog = _actual_scope_catalog(tmp_path, profile_registry=profile_registry)
    registry_path = tmp_path / "registry.yaml"
    try:
        before = registry_path.stat()
        original = registry_path.read_bytes()
        changed = original.replace(b"wave: A", b"wave: B", 1)
        assert changed != original and len(changed) == len(original)
        registry_path.write_bytes(changed)
        os.utime(registry_path, ns=(before.st_atime_ns, before.st_mtime_ns))
        outcome = _resolve_scoped_need(
            tmp_path,
            catalog,
            DataNeed(
                metric="scope_metric",
                geography="DEU",
                time_start="2025",
                time_end="2025",
            ),
            profiles=profile_registry,
        )
    finally:
        catalog.close()
    assert outcome.fetch_plans == []
    assert len(outcome.candidates) == 1
    assert outcome.candidates[0].metadata["source_currentness"] == "not_established"
    assert any(item.startswith("catalog_source_not_established:") for item in outcome.warnings)


@pytest.mark.parametrize(
    "refusal",
    ["reconciliation", "dataset_read"],
)
def test_actual_catalog_refusals_are_not_downgraded_to_scope_warnings(
    tmp_path, monkeypatch, refusal: str
) -> None:
    profile_registry = _install_builtin_worldbank_profile_scope(monkeypatch)
    catalog = _actual_scope_catalog(tmp_path, profile_registry=profile_registry)
    try:
        if refusal == "reconciliation":

            def refuse_population(_metric_name: str):
                raise ValueError("catalog_metric_binding_population_identity_drift")

            monkeypatch.setattr(catalog, "reconciled_metric_binding_population", refuse_population)
            expected = "catalog_metric_binding_population_identity_drift"
        else:
            monkeypatch.setattr(catalog, "get_dataset", lambda _dataset_id: None)
            expected = "catalog_dataset_identity_unresolved"

        curated_dir = tmp_path / "curated"
        curated_dir.mkdir()
        service = RetrievalService(
            curated_dir=curated_dir,
            dataset_catalog=catalog,
            profiles=profile_registry,
        )
        with pytest.raises((ValueError, RuntimeError), match=expected):
            service.resolve(
                DataResolveRequest(
                    data_needs=[
                        DataNeed(
                            metric="scope_metric",
                            geography="DEU",
                            time_start="2025",
                            time_end="2025",
                        )
                    ],
                    mode="fastlane",
                    allow_explore_fallback=False,
                ),
                run_profile="prod_full",
            )
    finally:
        catalog.close()


def test_retrieval_service_bounds_local_index_docs(tmp_path) -> None:
    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    service = RetrievalService(curated_dir=curated_dir, max_local_index_docs=2)

    service._update_local_index(
        [
            DiscoveryCandidate(
                candidate_id="c1",
                metric_id="gdp",
                connector_id="worldbank",
                dataset_id="ds1",
                confidence=0.9,
            ),
            DiscoveryCandidate(
                candidate_id="c2",
                metric_id="inflation",
                connector_id="imf",
                dataset_id="ds2",
                confidence=0.8,
            ),
            DiscoveryCandidate(
                candidate_id="c3",
                metric_id="population",
                connector_id="un",
                dataset_id="ds3",
                confidence=0.7,
            ),
        ]
    )

    stats = service.get_index_stats()
    assert stats.index_docs_total == 2
    assert stats.index_size_bytes > 0
    assert list(service._local_index_docs.keys()) == ["imf:ds2", "un:ds3"]


def test_retrieval_service_bounds_promotion_queue(tmp_path) -> None:
    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    service = RetrievalService(curated_dir=curated_dir, max_promotion_candidates=2)

    for idx in range(3):
        created = datetime(2026, 1, idx + 1, tzinfo=UTC)
        plan = FetchPlan(
            plan_id=f"plan-{idx}",
            metric_id=f"metric-{idx}",
            connector_id=f"connector-{idx}",
            dataset_id=f"dataset-{idx}",
            source_lane="explorelane",
            quality_min=0.5,
            metadata={"confidence": 0.9, "created_for_test": created.isoformat()},
        )
        assert service._emit_promotion_candidate(plan=plan, completeness=1.0) == 1

    candidates = service.list_promotion_candidates()
    assert len(candidates) == 2
    assert {item.metric_id for item in candidates} == {"metric-1", "metric-2"}


def test_retrieval_service_reports_resolution_route_breakdown(tmp_path) -> None:
    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    service = RetrievalService(curated_dir=curated_dir)
    service._fastlane.resolve = lambda needs: FastLaneResolveResult(
        fetch_plans=(
            FetchPlan(
                plan_id="plan-1",
                metric_id="gdp",
                connector_id="worldbank.wdi",
                dataset_id="NY.GDP.MKTP.CD",
                metadata={"resolution_route": "semantic"},
            ),
        ),
        candidates=(
            MetricCandidate(
                candidate_id="cand-semantic",
                metric_id="gdp",
                connector_id="worldbank.wdi",
                dataset_id="NY.GDP.MKTP.CD",
                confidence=0.91,
                metadata={"resolution_route": "semantic"},
            ),
            MetricCandidate(
                candidate_id="cand-manual",
                metric_id="gdp",
                connector_id="manual.csv",
                dataset_id="gdp_backup",
                confidence=0.55,
                metadata={"resolution_route": "manual_binding"},
            ),
        ),
        warnings=(),
    )

    outcome = service.resolve(
        DataResolveRequest(data_needs=[DataNeed(metric="gdp")], mode="fastlane")
    )

    assert outcome.telemetry["resolution_routes"]["candidates"] == {
        "manual_binding": 1,
        "semantic": 1,
    }
    assert outcome.telemetry["resolution_routes"]["selected"] == {"semantic": 1}


@pytest.fixture
def labour_curated_dir(tmp_path: Path) -> tuple[Path, str, str]:
    adult = "local.labour.adult"
    youth = "local.labour.youth"
    curated_metrics = (
        (adult, "Adult labor force share", ["survey employment", "adult participation"]),
        (
            youth,
            "Youth labor force share",
            ["survey employment", "adult indicator proxy", "school enrollment"],
        ),
    )
    contracts = DataContractCollection(
        schema_version="1.0",
        contracts=[
            DataContract(
                metric_id=metric_id,
                display_name=display_name,
                description="Curated example labour measure",
                dtype=DataType.FLOAT,
                unit="ratio",
                granularity=Granularity.YEARLY,
                source_system="example",
                source_table="series",
                source_column="value",
                pii_tier=PIITier.NONE,
                aliases=aliases,
            )
            for metric_id, display_name, aliases in curated_metrics
        ],
    )
    bindings = SourceBindingCollection(
        bindings=[
            MetricSourceMapping(
                metric_id=metric_id,
                connector_id="worldbank.wdi",
                dataset_id=dataset_id,
                trust=0.7,
                priority=priority,
            )
            for metric_id, dataset_id, priority in (
                (adult, "adult-primary", 10),
                (adult, "adult-fallback", 20),
                (youth, "youth-primary", 5),
            )
        ]
    )
    (tmp_path / "data_contracts.json").write_text(contracts.model_dump_json(), encoding="utf-8")
    (tmp_path / "source_bindings.json").write_text(bindings.model_dump_json(), encoding="utf-8")
    return tmp_path, adult, youth


def test_fastlane_retains_unselected_candidates_without_planning_their_fetch(
    labour_curated_dir, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the same selected curated owner through FastLane and RetrievalService."""
    monkeypatch.setenv("POLISYOS_RETRIEVAL_FASTLANE_ENABLED", "true")
    tmp_path, adult, youth = labour_curated_dir
    fastlane = FastLaneResolver(curated_dir=tmp_path)
    retrieval = RetrievalService(curated_dir=tmp_path, cas_root=tmp_path / "cas", fastlane=fastlane)

    adult_bindings = {(adult, "adult-primary"), (adult, "adult-fallback")}
    for query, expected_bindings in (
        ("survey employment", adult_bindings | {(youth, "youth-primary")}),
        ("participation context", adult_bindings),
    ):
        expected_metric_ids = {metric_id for metric_id, _dataset_id in expected_bindings}
        need = DataNeed(metric=query)
        preview = fastlane.search_catalog(metric_query=query)
        assert {item.metric_id for item in preview} == expected_metric_ids
        for candidate_limit in (1, 5):
            limited = fastlane.resolve([need], max_candidates_per_need=candidate_limit)
            assert not limited.fetch_plans
            assert len(limited.occurrences) == 1
            occurrence = limited.occurrences[0]
            assert occurrence.clarification_required
            assert occurrence.selected_metric_id is None
            assert occurrence.plan is None
            bindings = {(item.metric_id, item.dataset_id) for item in occurrence.candidates}
            assert len(bindings) == len(occurrence.candidates)
            assert len(bindings) == min(candidate_limit, len(expected_bindings))
            assert bindings <= expected_bindings
            assert occurrence.warning == (
                f"FastLane metric '{query}' needs clarification before execution"
            )

            service = RetrievalService(
                curated_dir=tmp_path,
                cas_root=tmp_path / "cas",
                fastlane_resolution_policy=FastLaneResolutionPolicy(
                    max_candidates_per_need=candidate_limit
                ),
            )
            served_with_limit = service.resolve(
                DataResolveRequest(
                    data_needs=[need],
                    mode="hybrid",
                    allow_explore_fallback=False,
                )
            )
            assert not served_with_limit.fetch_plans
            assert len(served_with_limit.candidates) == min(candidate_limit, len(expected_bindings))
            assert {candidate.source_lane for candidate in served_with_limit.candidates} == {
                "fastlane"
            }
            assert f"FastLane metric '{query}' needs clarification before execution" in (
                served_with_limit.warnings
            )
        served = retrieval.resolve(
            DataResolveRequest(data_needs=[need], mode="fastlane", allow_explore_fallback=False)
        )
        assert not served.fetch_plans
        assert {item.metric_id for item in served.candidates} == expected_metric_ids
        assert f"FastLane metric '{query}' needs clarification before execution" in served.warnings

    for query in (adult, "adult participation", "indicator adult participation"):
        observed = retrieval.resolve(
            DataResolveRequest(data_needs=[DataNeed(metric=query)], mode="fastlane")
        )
        assert len(observed.fetch_plans) == 1
        plan = observed.fetch_plans[0]
        assert (plan.metric_id, plan.dataset_id) == (adult, "adult-primary")
        assert [(fallback.metric_id, fallback.dataset_id) for fallback in plan.fallbacks] == [
            (adult, "adult-fallback")
        ]
    assert {item.metric_id for item in observed.candidates} == {adult, youth}

    first_page = retrieval.search_catalog_page(metric_query="participation context", limit=1)
    assert len(first_page.candidates) == 1
    assert first_page.next_cursor is not None
    assert first_page.results_reach == "partial"
    second_page = retrieval.search_catalog_page(
        metric_query="participation context",
        limit=1,
        cursor=first_page.next_cursor,
    )
    assert len(second_page.candidates) == 1
    assert second_page.page_offset == 1
    assert second_page.next_cursor is None
    assert second_page.results_reach == "partial"
    all_page_candidates = [*first_page.candidates, *second_page.candidates]
    assert {(item.metric_id, item.dataset_id) for item in all_page_candidates} == adult_bindings
    assert len({item.candidate_id for item in all_page_candidates}) == len(all_page_candidates)
    full_page = retrieval.search_catalog_page(metric_query="participation context", limit=10)
    assert len(full_page.candidates) == len(adult_bindings)
    assert full_page.page_offset == 0
    assert full_page.next_cursor is None
    assert full_page.results_reach == "complete"
    with pytest.raises(ValueError, match="catalog_candidate_suffix_cannot_be_complete"):
        CatalogCandidatePage(
            candidates=(),
            needs_disambiguation=True,
            next_cursor=None,
            search_reach="complete",
            results_reach="complete",
            coverage_scope="lexical",
            matching_metrics=1,
            page_offset=1,
        )
    with pytest.raises(
        ValueError,
        match="incomplete_catalog_search_cannot_have_complete_results",
    ):
        CatalogCandidatePage(
            candidates=(),
            needs_disambiguation=True,
            next_cursor=None,
            search_reach="unknown",
            results_reach="complete",
            coverage_scope="lexical",
            matching_metrics=None,
            page_offset=0,
        )


def test_retrieval_catalog_page_preserves_cursor_across_unbound_metric(
    tmp_path: Path,
) -> None:
    """An empty binding fanout still returns the metric continuation to callers."""
    contracts = DataContractCollection(
        contracts=[
            DataContract(
                metric_id=metric_id,
                display_name=f"Shared measure {suffix}",
                description="Small fixture for catalog pagination.",
                dtype=DataType.FLOAT,
                unit="ratio",
                granularity=Granularity.YEARLY,
                source_system="example",
                source_table="series",
                source_column="value",
                pii_tier=PIITier.NONE,
                aliases=["shared catalog measure"],
            )
            for metric_id, suffix in (
                ("local.catalog.alpha", "alpha"),
                ("local.catalog.zeta", "zeta"),
            )
        ]
    )
    bindings = SourceBindingCollection(
        bindings=[
            MetricSourceMapping(
                metric_id="local.catalog.zeta",
                connector_id="worldbank.wdi",
                dataset_id="zeta-series",
                trust=0.7,
                priority=10,
            )
        ]
    )
    (tmp_path / "data_contracts.json").write_text(contracts.model_dump_json(), encoding="utf-8")
    (tmp_path / "source_bindings.json").write_text(bindings.model_dump_json(), encoding="utf-8")
    service = RetrievalService(curated_dir=tmp_path, cas_root=tmp_path / "cas")

    first = service.search_catalog_page(metric_query="shared catalog measure", limit=1)
    assert not first.candidates
    assert first.needs_disambiguation
    assert first.next_cursor is not None
    assert first.results_reach == "partial"
    assert first.matching_metrics == 2

    second = service.search_catalog_page(
        metric_query="shared catalog measure",
        limit=1,
        cursor=first.next_cursor,
    )
    assert [(item.metric_id, item.dataset_id) for item in second.candidates] == [
        ("local.catalog.zeta", "zeta-series")
    ]
    assert second.needs_disambiguation
    assert second.next_cursor is None
    assert second.results_reach == "complete"
    assert second.page_offset == 0
    all_candidates = [*first.candidates, *second.candidates]
    assert len({item.candidate_id for item in all_candidates}) == len(all_candidates)


def test_retrieval_catalog_page_refuses_binding_score_drift(
    labour_curated_dir, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_path, _adult, _youth = labour_curated_dir
    resolver = FastLaneResolver(curated_dir=tmp_path)
    first = resolver.search_catalog_page(metric_query="participation context", limit=1)
    assert first.next_cursor is not None

    original_score = resolver._score_binding

    def _changed_score(*, binding, metric_match, need, scoring_time=None):
        scores = original_score(
            binding=binding,
            metric_match=metric_match,
            need=need,
            scoring_time=scoring_time,
        )
        if binding.dataset_id == "adult-fallback":
            return (scores[0] - 0.05, *scores[1:])
        return scores

    monkeypatch.setattr(resolver, "_score_binding", _changed_score)
    with pytest.raises(ValueError, match="catalog_candidate_cursor_binding_snapshot_changed"):
        resolver.search_catalog_page(
            metric_query="participation context",
            limit=1,
            cursor=first.next_cursor,
        )


def test_retrieval_service_refuses_conflicting_fastlane_resolver_policy(
    labour_curated_dir,
) -> None:
    tmp_path, _adult, _youth = labour_curated_dir
    fastlane = FastLaneResolver(curated_dir=tmp_path)

    with pytest.raises(ValueError, match="^retrieval_service_fastlane_policy_resolver_conflict$"):
        RetrievalService(
            curated_dir=tmp_path,
            cas_root=tmp_path / "cas",
            fastlane=fastlane,
            fastlane_resolution_policy=FastLaneResolutionPolicy(max_candidates_per_need=1),
        )


@pytest.fixture
def scoped_alias_retrieval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    profile_registry = _install_builtin_worldbank_profile_scope(monkeypatch)
    alternate = DatasetRecord(
        id="catalog-alternate",
        title="Scoped GDP in France",
        source="worldbank",
        source_dataset_id="alternate_dataset",
        polisyos_metrics=["scope_metric"],
        execution_tier="fetchable",
        distributions=[
            DistributionRecord(
                id="dist-alternate",
                connector_type="worldbank.wdi",
                source_locator="alternate_dataset",
                profile_id="worldbank_wdi",
                machine_readable=True,
                parser_supported=True,
            )
        ],
        preferred_distribution_id="dist-alternate",
        coverage=DatasetCoverage(countries=["FRA"], time_start="2020", time_end="2024"),
    )
    catalog = _actual_scope_catalog(
        tmp_path,
        coverage=DatasetCoverage(countries=["DEU"], time_start="2020", time_end="2024"),
        profile_registry=profile_registry,
        additional_records=(alternate,),
    )
    curated = tmp_path / "curated"
    curated.mkdir()
    contracts = DataContractCollection(
        schema_version="1.0",
        contracts=[
            DataContract(
                metric_id="scope_metric",
                display_name="Scoped GDP",
                description="GDP per country in the selected calendar interval",
                dtype=DataType.FLOAT,
                unit="USD",
                granularity=Granularity.YEARLY,
                source_system="example",
                source_table="series",
                source_column="value",
                pii_tier=PIITier.NONE,
                aliases=["scoped economy"],
            )
        ],
    )
    bindings = SourceBindingCollection(
        bindings=[
            MetricSourceMapping(
                metric_id="scope_metric",
                connector_id="worldbank.wdi",
                dataset_id=dataset_id,
                profile_id="worldbank_wdi",
                geography_patterns=["*"],
                granularity=["annual"],
                priority=priority,
            )
            for dataset_id, priority in (("scope_dataset", 10), ("alternate_dataset", 20))
        ]
    )
    (curated / "data_contracts.json").write_text(contracts.model_dump_json(), encoding="utf-8")
    (curated / "source_bindings.json").write_text(bindings.model_dump_json(), encoding="utf-8")
    try:
        yield RetrievalService(
            curated_dir=curated, dataset_catalog=catalog, profiles=profile_registry
        )
    finally:
        catalog.close()


def test_real_alias_uses_canonical_coverage_for_its_request_scope(scoped_alias_retrieval) -> None:
    service = scoped_alias_retrieval
    for metric in ("scope_metric", "scoped economy"):
        for geography, start, end, expected_warning in (
            ("DEU", "2022", "2022", None),
            ("UKR", "2022", "2022", "incompatible"),
            ("DEU", "2030", "2030", "incompatible"),
            ("DEU", "2019", "2022", "partial_overlap"),
        ):
            outcome = service.resolve(
                DataResolveRequest(
                    data_needs=[
                        DataNeed(metric=metric, geography=geography, time_start=start, time_end=end)
                    ],
                    mode="fastlane",
                    allow_explore_fallback=False,
                ),
                run_profile="prod_full",
            )
            assert not any("request_scope_unmatched" in warning for warning in outcome.warnings)
            if expected_warning == "incompatible":
                assert outcome.fetch_plans == []
                assert outcome.candidates == []
                assert f"catalog_scope_incompatible:{metric}:catalog-scope" in outcome.warnings
                continue
            (plan,) = outcome.fetch_plans
            assert (plan.metric_id, plan.dataset_id) == ("scope_metric", "scope_dataset")
            assert plan.filters["geo"] == [geography]
            assert (plan.date_start, plan.date_end) == (start, end)
            assert plan.fallbacks == []
            assert [candidate.dataset_id for candidate in outcome.candidates] == ["scope_dataset"]
            if expected_warning == "partial_overlap":
                assert (
                    f"catalog_scope_unverified:{metric}:time_coverage_partial_overlap"
                    in outcome.warnings
                )
            else:
                assert not any(
                    "catalog_scope_unverified:" in warning for warning in outcome.warnings
                )


def test_real_repeated_needs_keep_scopes_and_unresolved_occurrences(
    scoped_alias_retrieval, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = scoped_alias_retrieval
    discoveries: list[list[DataNeed]] = []

    def record_unresolved(*, data_needs):
        discoveries.append(list(data_needs))
        return DiscoverOutcome(candidates=[], docs_fetched_total=0, warnings=[])

    monkeypatch.setattr(service, "discover", record_unresolved)
    ancestor = DataNeed(
        metric="scoped economy", geography="DEU", time_start="2021", time_end="2021"
    )
    disjoint = ancestor.model_copy(update={"time_start": "2030", "time_end": "2030"})
    newer = ancestor.model_copy(update={"time_start": "2023", "time_end": "2023"})
    identical_contact = ancestor.model_copy(
        update={"time_start": "2021-01-01", "time_end": "2021-01-01"}
    )
    baseline = service.resolve(
        DataResolveRequest(data_needs=[ancestor], mode="hybrid"), run_profile="prod_full"
    )
    (baseline_plan,) = baseline.fetch_plans
    legacy_plan = service._fastlane.resolve([ancestor]).fetch_plans[0]
    assert baseline_plan.plan_id == legacy_plan.plan_id
    assert discoveries == []
    same_contact = service.resolve(
        DataResolveRequest(data_needs=[ancestor, identical_contact], mode="hybrid"),
        run_profile="prod_full",
    )
    assert [plan.plan_id for plan in same_contact.fetch_plans] == [baseline_plan.plan_id] * 2
    assert discoveries == []

    needs = [ancestor, disjoint, newer, identical_contact]
    ids_by_start: dict[str | None, str] = {}
    for order in (needs, list(reversed(needs))):
        outcome = service.resolve(
            DataResolveRequest(data_needs=order, mode="hybrid"), run_profile="prod_full"
        )
        assert discoveries[-1] == [disjoint]
        assert [plan.date_start for plan in outcome.fetch_plans] == [
            need.time_start for need in order if need != disjoint
        ]
        assert len(outcome.candidates) == 3
        assert len({candidate.candidate_id for candidate in outcome.candidates}) == 3
        plans = {plan.date_start: plan.plan_id for plan in outcome.fetch_plans}
        assert plans["2021"] == plans["2021-01-01"] != plans["2023"]
        assert all(plan.fallbacks == [] for plan in outcome.fetch_plans)
        if ids_by_start:
            assert plans == ids_by_start
        ids_by_start = plans
        fastlane_phase = next(
            phase for phase in outcome.telemetry["phases"] if phase["phase"] == "resolve_fast_lane"
        )
        assert fastlane_phase["candidates_selected"] == 3
    assert discoveries == [[disjoint], [disjoint]]

    delimiter_scopes = [
        ancestor.model_copy(update={"time_start": "2022|2023", "time_end": "2024"}),
        ancestor.model_copy(update={"time_start": "2022", "time_end": "2023|2024"}),
    ]
    before_scoping = service._fastlane.resolve(delimiter_scopes).candidates
    assert (
        len({item.candidate_id for item in before_scoping if item.dataset_id == "scope_dataset"})
        == 1
    )
    outcome = service.resolve(
        DataResolveRequest(data_needs=delimiter_scopes, mode="fastlane"), run_profile="prod_full"
    )
    candidate_ids = [
        candidate.candidate_id
        for candidate in outcome.candidates
        if candidate.dataset_id == "scope_dataset"
    ]
    assert len(candidate_ids) == len(set(candidate_ids)) == 2


class _RecordedRouteRegistry:
    def __init__(
        self,
        descriptors: dict[str, str],
        *,
        connector_id: str = "worldbank.wdi",
        rejected_previews: tuple[str, ...] = (),
    ) -> None:
        self.descriptors = descriptors
        self.connector_id = connector_id
        self.rejected_previews = rejected_previews
        self.browse_calls: list[str] = []
        self.requests: list[FetchRequest] = []

    async def list_datasets(self, handle: str):
        self.browse_calls.append(handle)
        for dataset_id, name in self.descriptors.items():
            yield SimpleNamespace(
                dataset_id=dataset_id, name=name, description="", tags=(), supports_filters=("geo",)
            )

    async def get_dataset_schema(self, handle: str, dataset_id: str):
        assert handle == self.connector_id
        assert dataset_id in self.descriptors
        return {}

    async def fetch(self, handle: str, request: FetchRequest) -> FetchResult[dict[str, object]]:
        assert handle == self.connector_id
        self.requests.append(request)
        stamp = datetime(2026, 1, 1, tzinfo=UTC)
        return FetchResult(
            data=[{"value": 1}],
            row_count=1,
            schema_id="schema.recorded",
            schema_version="1.0",
            version=DataVersion(
                strategy=VersionStrategy.TIMESTAMP, value="recorded", timestamp=stamp
            ),
            fetched_at=stamp,
            completeness=0.1 if request.dataset_id in self.rejected_previews else 1.0,
            quality_tier=QualityTier.SILVER,
            quality_flags=[],
        )

    def query_entries(self, *, capabilities):
        return [
            SimpleNamespace(
                short_id=self.connector_id,
                metadata=SimpleNamespace(
                    namespace=self.connector_id.split(".", 1)[0], observed_latency_ms=20
                ),
            )
        ]

    def get(self, connector_id: str, *, enable_cache: bool = False):
        assert connector_id == self.connector_id
        return self

    def get_default_config(self, connector_id: str) -> ConnectionConfig:
        return ConnectionConfig(url="https://example.test/recorded-data")

    async def get_connection(self, connector_id: str, config: ConnectionConfig) -> str:
        return connector_id

    async def release_connection(self, connector_id: str, handle: str) -> None:
        assert connector_id == handle


def test_hybrid_keeps_clarification_through_catalog_and_live_discovery(
    labour_curated_dir, monkeypatch: pytest.MonkeyPatch
) -> None:
    curated, adult, youth = labour_curated_dir
    monkeypatch.setenv("POLISYOS_RETRIEVAL_FASTLANE_ENABLED", "true")
    monkeypatch.setenv("POLISYOS_RETRIEVAL_EXPLORE_ENABLED", "true")
    profiles = _install_builtin_worldbank_profile_scope(monkeypatch)
    catalog = _actual_scope_catalog(curated, profile_registry=profiles)
    registry = _RecordedRouteRegistry(
        {"scope_dataset": "Survey employment adult participation context volcanic tephra"}
    )
    catalog_queries: list[str] = []
    read_bindings = catalog.resolve_metric_bindings

    def observe_bindings(metric_name: str, *, top_k: int | None = 20):
        catalog_queries.append(metric_name)
        return read_bindings(metric_name, top_k=top_k)

    monkeypatch.setattr(catalog, "resolve_metric_bindings", observe_bindings)
    service = RetrievalService(
        curated_dir=curated,
        dataset_catalog=catalog,
        profiles=profiles,
        registry=registry,  # type: ignore[arg-type]
    )
    ambiguous = DataNeed(metric="survey employment")
    below_threshold = DataNeed(metric="participation context")
    unmatched = DataNeed(metric="volcanic tephra")
    try:
        result = service.resolve(
            DataResolveRequest(data_needs=[ambiguous, below_threshold, unmatched])
        )
        assert result.fetch_plans == []
        assert catalog_queries == [unmatched.metric]
        assert registry.browse_calls == ["worldbank.wdi"]
        assert {item.metric_id for item in result.candidates if item.source_lane == "fastlane"} == {
            adult,
            youth,
        }
        assert [
            (item.metric_id, item.dataset_id)
            for item in result.candidates
            if item.source_lane == "explorelane"
        ] == [(unmatched.metric, "scope_dataset")]
        for need in (ambiguous, below_threshold):
            assert f"FastLane metric '{need.metric}' needs clarification before execution" in (
                result.warnings
            )

        disabled = service.resolve(
            DataResolveRequest(data_needs=[unmatched], allow_explore_fallback=False)
        )
        assert disabled.candidates == disabled.fetch_plans == []
        assert registry.browse_calls == ["worldbank.wdi"]
        explicit = service.resolve(DataResolveRequest(data_needs=[unmatched], mode="explorelane"))
        assert [item.dataset_id for item in explicit.fetch_plans] == ["scope_dataset"]
        assert registry.browse_calls == ["worldbank.wdi"] * 2

        no_bindings = RetrievalService(
            curated_dir=curated,
            dataset_catalog=catalog,
            profiles=profiles,
            registry=registry,  # type: ignore[arg-type]
            fastlane=FastLaneResolver(
                curated_dir=curated,
                bindings_filename="no_bindings.json",
                connector_registry=registry,  # type: ignore[arg-type]
            ),
        )
        catalog_queries.clear()
        no_transport = no_bindings.resolve(DataResolveRequest(data_needs=[ambiguous]))
        assert no_transport.candidates == no_transport.fetch_plans == []
        assert f"FastLane metric '{ambiguous.metric}' needs clarification before execution" in (
            no_transport.warnings
        )
        assert catalog_queries == []
        assert registry.browse_calls == ["worldbank.wdi"] * 2

        selected = DataNeed(metric="adult participation")
        unbound = no_bindings.resolve(DataResolveRequest(data_needs=[selected]))
        assert unbound.fetch_plans == []
        assert [(item.metric_id, item.source_lane) for item in unbound.candidates] == [
            (selected.metric, "explorelane")
        ]
        assert catalog_queries == [adult]
        assert registry.browse_calls == ["worldbank.wdi"] * 3
        assert registry.requests == []
    finally:
        catalog.close()


@pytest.mark.parametrize("include_conflicting_templates", [False, True])
def test_fastlane_preview_fallback_keeps_exact_requested_geography_and_dates(
    labour_curated_dir,
    include_conflicting_templates: bool,
) -> None:
    curated, metric, _ = labour_curated_dir
    connector_id = "recorded.labour"
    source_templates = [("primary", {"country": ["DE"], "estimate": ["primary"]})]
    if include_conflicting_templates:
        source_templates.extend(
            [
                ("foreign", {"country": ["FRA"], "estimate": ["wrong"]}),
                ("multi_country", {"country": ["DEU", "FRA"], "estimate": ["broad"]}),
                ("unknown_country", {"country": ["Atlantis"], "estimate": ["unverified"]}),
            ]
        )
    source_templates.append(("fallback", {"estimate": ["secondary"]}))
    bindings = SourceBindingCollection(
        bindings=[
            MetricSourceMapping(
                metric_id=metric,
                connector_id=connector_id,
                dataset_id=dataset_id,
                filters_template=filters,
                priority=priority,
            )
            for priority, (dataset_id, filters) in enumerate(source_templates, start=1)
        ]
    )
    (curated / "source_bindings.json").write_text(bindings.model_dump_json(), encoding="utf-8")
    registry = _RecordedRouteRegistry({}, connector_id=connector_id, rejected_previews=("primary",))
    service = RetrievalService(curated_dir=curated, registry=registry)  # type: ignore[arg-type]
    need = DataNeed(metric=metric, geography="DEU", time_start="2022-01-01", time_end="2022-12-31")
    outcome = service.resolve(DataResolveRequest(data_needs=[need], mode="fastlane"))
    (plan,) = outcome.fetch_plans
    assert plan.metric_id == metric
    assert [fallback.metric_id for fallback in plan.fallbacks] == [metric]
    assert [fallback.dataset_id for fallback in plan.fallbacks] == ["fallback"]

    strict = service.preview(plan, allow_fallback=False)
    assert not strict.preview.coverage_ok and not strict.fallback_used
    assert [request.dataset_id for request in registry.requests] == ["primary"]
    registry.requests.clear()

    selected = service.preview(plan)
    assert selected.fallback_used and selected.preview.coverage_ok
    assert selected.used_plan.metric_id == metric
    assert [request.dataset_id for request in registry.requests] == ["primary", "fallback"]
    assert [dict(request.filters) for request in registry.requests] == [
        {"country": ("DE",), "estimate": ("primary",)},
        {"geo": ("DEU",), "estimate": ("secondary",)},
    ]
    assert all(
        (request.date_start, request.date_end)
        == (datetime(2022, 1, 1, tzinfo=UTC), datetime(2022, 12, 31, tzinfo=UTC))
        for request in registry.requests
    )


def test_worldbank_preview_fallback_fills_declared_empty_country_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.fabric.connectors.registry import ConnectorRegistry
    from polisyos.fabric.connectors.sources.world_bank import WorldBankConnector

    metric = "fixture.worldbank.nominal_gdp_per_capita"
    indicator = "NY.GDP.PCAP.CD"
    bindings = SourceBindingCollection(
        bindings=[
            MetricSourceMapping(
                metric_id=metric,
                connector_id="worldbank.wdi",
                dataset_id=indicator,
                filters_template={"country": countries, "frequency": ["Y"], "mrnev": [limit]},
                priority=priority,
            )
            for priority, (countries, limit) in enumerate(((["DE"], "1"), ([], "2")), start=1)
        ]
    )
    (tmp_path / "source_bindings.json").write_text(bindings.model_dump_json(), encoding="utf-8")
    contacts: list[tuple[str, str, str, str]] = []

    async def replay_json(self, handle, url: str, *, params: dict[str, str]):
        rows = []
        if "page" in params:
            contacts.append((url, params["date"], params["frequency"], params["mrnev"]))
            if params["mrnev"] == "1":
                refusal = {"message": "recorded provider refusal"}
                return refusal, {}, json.dumps(refusal).encode("utf-8")
            rows.append(
                {
                    "indicator": {"id": indicator, "value": "GDP per capita (current US$)"},
                    "country": {"id": "DE", "value": "Germany"},
                    "countryiso3code": "DEU",
                    "date": "2022",
                    "value": 42.0,
                    "unit": "",
                    "obs_status": "",
                    "decimal": 1,
                }
            )
        body = [{"page": 1, "pages": 1, "total": len(rows)}, rows]
        return body, {}, json.dumps(body).encode("utf-8")

    monkeypatch.setattr(WorldBankConnector, "_resilient_request_json", replay_json)
    registry = ConnectorRegistry()
    endpoint = "https://example.test/worldbank"
    registry.register(WorldBankConnector, config=ConnectionConfig(url=endpoint))
    service = RetrievalService(curated_dir=tmp_path, registry=registry)
    first_source_page = service.search_catalog_page(
        metric_query=metric,
        geography="DE",
        limit=1,
    )
    assert len(first_source_page.candidates) == 1
    assert first_source_page.next_cursor is not None
    second_source_page = service.search_catalog_page(
        metric_query=metric,
        geography="DE",
        limit=1,
        cursor=first_source_page.next_cursor,
    )
    paged_sources = [*first_source_page.candidates, *second_source_page.candidates]
    assert {candidate.metadata["priority"] for candidate in paged_sources} == {1, 2}
    assert len({candidate.candidate_id for candidate in paged_sources}) == 2
    assert second_source_page.next_cursor is None

    outcome = service.resolve(
        DataResolveRequest(
            mode="fastlane",
            data_needs=[
                DataNeed(
                    metric=metric, geography="DE", time_start="2022-01-01", time_end="2022-12-31"
                )
            ],
        )
    )
    (plan,) = outcome.fetch_plans
    result = service.preview(plan)
    assert result.preview.coverage_ok and result.fallback_used
    assert result.preview.row_count == 1
    assert (result.used_plan.metric_id, result.used_plan.dataset_id) == (metric, indicator)
    assert contacts == [
        (f"{endpoint}/country/DE/indicator/{indicator}", "2022:2022", "Y", limit)
        for limit in ("1", "2")
    ]


def test_real_explore_descriptor_uses_selected_canonical_catalog_scope(
    scoped_alias_retrieval,
) -> None:
    scoped = scoped_alias_retrieval
    curated = scoped._fastlane.binding_registry.curated_dir
    registry = _RecordedRouteRegistry(
        {
            "scope_dataset": "Scoped economy scope metric",
            "alternate_dataset": "Scoped economy scope metric",
        }
    )
    service = RetrievalService(
        curated_dir=curated,
        dataset_catalog=scoped._dataset_catalog,
        profiles=scoped._profiles,
        registry=registry,  # type: ignore[arg-type]
        fastlane=FastLaneResolver(
            curated_dir=curated,
            bindings_filename="no_bindings.json",
            connector_registry=registry,  # type: ignore[arg-type]
        ),
    )
    for metric in ("scope_metric", "scoped economy"):
        for geography in ("DEU", "UKR"):
            outcome = service.resolve(
                DataResolveRequest(
                    data_needs=[
                        DataNeed(
                            metric=metric, geography=geography, time_start="2022", time_end="2022"
                        )
                    ],
                    mode="hybrid",
                ),
                run_profile="prod_full",
            )
            explore_candidates = [
                candidate
                for candidate in outcome.candidates
                if candidate.source_lane == "explorelane"
            ]
            assert f"catalog_scope_incompatible:{metric}:catalog-alternate" in outcome.warnings
            assert not any("catalog_identity_unresolved" in warning for warning in outcome.warnings)
            if geography == "UKR":
                assert f"catalog_scope_incompatible:{metric}:catalog-scope" in outcome.warnings
                assert outcome.fetch_plans == explore_candidates == []
                continue
            (plan,) = outcome.fetch_plans
            assert plan.source_lane == "explorelane"
            assert (plan.metric_id, plan.connector_id, plan.dataset_id, plan.profile_id) == (
                "scope_metric",
                "worldbank.wdi",
                "scope_dataset",
                "worldbank_wdi",
            )
            assert (plan.date_start, plan.date_end, plan.fallbacks) == ("2022", "2022", [])
            assert [(item.metric_id, item.dataset_id) for item in explore_candidates] == [
                (metric, "scope_dataset")
            ]
            if metric != plan.metric_id:
                assert plan.metadata["matched_alias"] == metric
    assert registry.browse_calls == ["worldbank.wdi"] * 4


def test_legacy_fastlane_result_does_not_adopt_a_disputed_occurrence(tmp_path: Path) -> None:
    plan = _selected_scope_plan()
    resolver = RetrievalService(curated_dir=tmp_path, fastlane=_SelectedPlanFastLane(plan))
    need = DataNeed(metric="scope_metric", geography="DEU")
    single = resolver.resolve(DataResolveRequest(data_needs=[need], mode="fastlane"))
    assert single.fetch_plans == [plan]
    duplicate = resolver.resolve(
        DataResolveRequest(
            data_needs=[need, need.model_copy(update={"geography": "UKR"})], mode="fastlane"
        )
    )
    assert duplicate.fetch_plans == []
    assert "fastlane_occurrence_not_established:scope_metric" in duplicate.warnings


def test_fallback_to_plan_updates_metric_id_and_analytics() -> None:
    plan = FetchPlan(
        plan_id="plan-primary",
        metric_id="metric.primary",
        connector_id="connector.primary",
        dataset_id="dataset.primary",
        metadata={"resolution_route": "semantic"},
        fallbacks=[
            FetchPlanFallback(
                connector_id="connector.fallback",
                dataset_id="dataset.fallback",
                metric_id="metric.corrected",
                metadata={
                    "resolution_route": "manual_binding",
                    "fallback_reason": "operator_override",
                },
            )
        ],
    )

    fallback = FetchExecutor._fallback_to_plan(plan, plan.fallbacks[0])

    assert fallback.metric_id == "metric.corrected"
    assert fallback.metadata["resolution_route"] == "manual_binding"
    assert fallback.metadata["fallback_reason"] == "operator_override"
    assert fallback.metadata["fallback_history"][0]["from_metric_id"] == "metric.primary"


class _RecordingTracer:
    def __init__(self) -> None:
        self.spans: list[tuple[str, dict[str, object]]] = []

    def start_as_current_span(
        self,
        name: str,
        *,
        attributes: dict[str, object] | None = None,
    ):
        self.spans.append((name, dict(attributes or {})))
        return nullcontext()


class _RecordingMetrics:
    def __init__(self) -> None:
        self.query_calls: list[dict[str, object]] = []
        self.fetch_calls: list[dict[str, object]] = []

    def record_fabric_query(self, **kwargs: object) -> None:
        self.query_calls.append(dict(kwargs))

    def record_fabric_connector_fetch(self, **kwargs: object) -> None:
        self.fetch_calls.append(dict(kwargs))


def test_fetch_executor_uses_injected_registry_profiles_and_observability(
    monkeypatch,
) -> None:
    tracer = _RecordingTracer()
    metrics = _RecordingMetrics()

    class _FakeConnector:
        async def fetch(
            self,
            handle: object,
            request: FetchRequest,
        ) -> FetchResult[dict[str, object]]:
            del handle, request
            return FetchResult(
                data=[{"value": 1}],
                row_count=1,
                schema_id="schema.test",
                schema_version="1.0",
                version=DataVersion(
                    strategy=VersionStrategy.TIMESTAMP,
                    value="version-1",
                    timestamp=datetime(2026, 1, 1, tzinfo=UTC),
                ),
                fetched_at=datetime(2026, 1, 1, tzinfo=UTC),
                completeness=1.0,
                quality_tier=QualityTier.SILVER,
                quality_flags=[],
            )

    class _FakeRegistry:
        def get(
            self,
            connector_id: str,
            *,
            enable_cache: bool = False,
        ) -> _FakeConnector:
            del connector_id, enable_cache
            return _FakeConnector()

        def get_default_config(self, connector_id: str) -> ConnectionConfig:
            del connector_id
            return ConnectionConfig(url="https://example.test/data")

        async def get_connection(
            self,
            connector_id: str,
            config: ConnectionConfig | None,
        ) -> object:
            del connector_id, config
            return object()

        async def release_connection(self, connector_id: str, handle: object) -> None:
            del connector_id, handle

    class _FakeProfiles:
        def get(self, profile_id: str) -> None:
            del profile_id
            return None

    def _unexpected(*args, **kwargs):
        raise AssertionError("global provider lookup should not be used")

    monkeypatch.setattr(
        "polisyos.fabric.retrieval.providers.ConnectorRegistry.get_instance",
        _unexpected,
    )
    monkeypatch.setattr(
        "polisyos.fabric.retrieval.providers.SourceProfileRegistry.get_instance",
        _unexpected,
    )
    monkeypatch.setattr(
        "polisyos.fabric.retrieval.providers.get_tracer",
        _unexpected,
    )
    monkeypatch.setattr(
        "polisyos.fabric.retrieval.providers.get_metrics",
        _unexpected,
    )

    executor = FetchExecutor(
        registry=_FakeRegistry(),
        profiles=_FakeProfiles(),
        tracer=tracer,
        metrics=metrics,
    )

    outcome = executor.execute(
        FetchPlan(
            plan_id="plan.test",
            metric_id="metric.test",
            connector_id="demo.connector",
            dataset_id="dataset.test",
            quality_min=0.5,
        )
    )

    assert outcome.metric is not None
    assert metrics.fetch_calls[0]["status"] == "success"
    assert tracer.spans[0][0] == "fabric.connector.fetch"


def test_explore_lane_uses_injected_registry_and_profiles(monkeypatch) -> None:
    class _FakeDescriptor:
        dataset_id = "dataset.demo"
        name = "Demo dataset"
        description = "demo metric coverage"
        tags = ("demo", "metric")
        supports_filters = ("country",)

    class _FakeConnector:
        async def list_datasets(self, handle: object):
            del handle
            yield _FakeDescriptor()

    class _FakeRegistry:
        def query_entries(self, *, capabilities: object):
            del capabilities
            return [
                SimpleNamespace(
                    short_id="demo.connector",
                    metadata=SimpleNamespace(
                        namespace="demo",
                        observed_latency_ms=25,
                    ),
                )
            ]

        def get(
            self,
            connector_id: str,
            *,
            enable_cache: bool = False,
        ) -> _FakeConnector:
            del connector_id, enable_cache
            return _FakeConnector()

        def get_default_config(self, connector_id: str) -> ConnectionConfig:
            del connector_id
            return ConnectionConfig(url="https://example.test/discover")

        async def get_connection(
            self,
            connector_id: str,
            config: ConnectionConfig | None,
        ) -> object:
            del connector_id, config
            return object()

        async def release_connection(self, connector_id: str, handle: object) -> None:
            del connector_id, handle

    class _FakeProfiles:
        def list_by_family(self, family: str):
            del family
            return [SimpleNamespace(profile_id="profile.demo")]

    def _unexpected(*args, **kwargs):
        del args, kwargs
        raise AssertionError("unexpected singleton lookup")

    monkeypatch.setattr(
        "polisyos.fabric.retrieval.providers.ConnectorRegistry.get_instance",
        _unexpected,
    )
    monkeypatch.setattr(
        "polisyos.fabric.retrieval.providers.SourceProfileRegistry.get_instance",
        _unexpected,
    )

    discovery = ExploreLaneDiscovery(
        registry=_FakeRegistry(),
        profiles=_FakeProfiles(),
    )
    result = discovery.discover([DataNeed(metric="demo metric")])

    assert len(result.candidates) == 1
    assert result.candidates[0].profile_id == "profile.demo"


def test_retrieval_service_discover_uses_injected_executor_explore_and_observability(
    tmp_path,
    monkeypatch,
) -> None:
    tracer = _RecordingTracer()
    metrics = _RecordingMetrics()

    class _FakeExplore:
        def discover(
            self,
            data_needs: list[DataNeed],
            *,
            limits: object,
        ) -> ExploreLaneDiscoverResult:
            del data_needs, limits
            return ExploreLaneDiscoverResult(
                candidates=[
                    DiscoveryCandidate(
                        candidate_id="disc-1",
                        metric_id="gdp",
                        connector_id="demo.connector",
                        dataset_id="dataset.demo",
                        profile_id="profile.demo",
                        confidence=0.8,
                    )
                ],
                docs_fetched_total=3,
                warnings=[],
            )

    class _FakeExecutor:
        artifact_store = None

        def preview(self, plan: FetchPlan, *, allow_fallback: bool = True):
            del plan, allow_fallback
            raise AssertionError("preview should not be called")

    class _FakeFastLane:
        def search_catalog(
            self,
            *,
            metric_query: str,
            geography: str | None = None,
            limit: int = DEFAULT_CATALOG_SEARCH_PAGE_SIZE,
        ):
            del metric_query, geography, limit
            return []

    def _unexpected(*args, **kwargs):
        raise AssertionError("global provider lookup should not be used")

    monkeypatch.setattr(
        "polisyos.fabric.retrieval.providers.ConnectorRegistry.get_instance",
        _unexpected,
    )
    monkeypatch.setattr(
        "polisyos.fabric.retrieval.providers.SourceProfileRegistry.get_instance",
        _unexpected,
    )
    monkeypatch.setattr(
        "polisyos.fabric.retrieval.providers.get_tracer",
        _unexpected,
    )
    monkeypatch.setattr(
        "polisyos.fabric.retrieval.providers.get_metrics",
        _unexpected,
    )

    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    service = RetrievalService(
        curated_dir=curated_dir,
        registry=SimpleNamespace(),
        profiles=SimpleNamespace(),
        tracer=tracer,
        metrics=metrics,
        fastlane=_FakeFastLane(),
        executor=_FakeExecutor(),
        explore=_FakeExplore(),
    )

    outcome = service.discover(data_needs=[DataNeed(metric="gdp")])

    assert outcome.docs_fetched_total == 3
    assert metrics.query_calls[0]["operation"] == "discover"
    assert tracer.spans[0][0] == "fabric.retrieval.discover"


def test_retrieval_service_provider_bundle_builds_nested_components_without_singletons(
    tmp_path,
    monkeypatch,
) -> None:
    tracer = _RecordingTracer()
    metrics = _RecordingMetrics()

    class _FakeDescriptor:
        dataset_id = "dataset.demo"
        name = "demo metric dataset"
        description = "demo metric coverage"
        tags = ("demo", "metric")
        supports_filters = ("country",)

    class _FakeConnector:
        async def list_datasets(self, handle: object):
            del handle
            yield _FakeDescriptor()

        async def fetch(
            self,
            handle: object,
            request: FetchRequest,
        ) -> FetchResult[list[dict[str, object]]]:
            del handle, request
            return FetchResult(
                data=[{"value": 1}],
                row_count=1,
                schema_id="schema.demo",
                schema_version="1.0",
                version=DataVersion(
                    strategy=VersionStrategy.TIMESTAMP,
                    value="version-demo",
                    timestamp=datetime(2026, 1, 1, tzinfo=UTC),
                ),
                fetched_at=datetime(2026, 1, 1, tzinfo=UTC),
                completeness=1.0,
                quality_tier=QualityTier.SILVER,
                quality_flags=[],
            )

        async def get_dataset_schema(
            self,
            handle: object,
            dataset_id: str,
        ) -> dict[str, object]:
            del handle, dataset_id
            return {"fields": ["value"]}

    class _FakeRegistry:
        def query_entries(self, *, capabilities: object):
            del capabilities
            return [
                SimpleNamespace(
                    short_id="demo.connector",
                    metadata=SimpleNamespace(
                        namespace="demo",
                        observed_latency_ms=25,
                    ),
                )
            ]

        def get(
            self,
            connector_id: str,
            *,
            enable_cache: bool = False,
        ) -> _FakeConnector:
            del connector_id, enable_cache
            return _FakeConnector()

        def get_default_config(self, connector_id: str) -> ConnectionConfig:
            del connector_id
            return ConnectionConfig(url="https://example.test/demo")

        async def get_connection(
            self,
            connector_id: str,
            config: ConnectionConfig | None,
        ) -> object:
            del connector_id, config
            return object()

        async def release_connection(self, connector_id: str, handle: object) -> None:
            del connector_id, handle

    class _FakeProfiles:
        def get(self, profile_id: str) -> None:
            del profile_id
            return None

        def list_by_family(self, family: str):
            del family
            return [SimpleNamespace(profile_id="profile.demo")]

    def _unexpected(*args, **kwargs):
        raise AssertionError("global provider lookup should not be used")

    monkeypatch.setattr(
        "polisyos.fabric.retrieval.service.resolve_retrieval_providers",
        _unexpected,
    )
    monkeypatch.setattr(
        "polisyos.fabric.retrieval.executor.resolve_retrieval_providers",
        _unexpected,
    )
    monkeypatch.setattr(
        "polisyos.fabric.retrieval.explore_lane.resolve_retrieval_providers",
        _unexpected,
    )
    monkeypatch.setattr(
        "polisyos.fabric.catalog.providers._default_connector_registry",
        _unexpected,
    )

    curated_dir = tmp_path / "curated"
    curated_dir.mkdir()
    service = RetrievalService(
        curated_dir=curated_dir,
        providers=RetrievalProviders(
            registry=_FakeRegistry(),  # type: ignore[arg-type]
            profiles=_FakeProfiles(),  # type: ignore[arg-type]
            tracer=tracer,  # type: ignore[arg-type]
            metrics=metrics,  # type: ignore[arg-type]
        ),
    )

    discover = service.discover(data_needs=[DataNeed(metric="demo metric")])
    preview = service.preview(
        FetchPlan(
            plan_id="plan.demo",
            metric_id="metric.demo",
            connector_id="demo.connector",
            dataset_id="dataset.demo",
            quality_min=0.5,
        )
    )

    assert discover.docs_fetched_total == 1
    assert preview.preview.coverage_ok is True
    assert any(call["operation"] == "discover" for call in metrics.query_calls)
    assert any(call["status"] == "success" for call in metrics.fetch_calls)
    assert {span[0] for span in tracer.spans} >= {
        "fabric.retrieval.discover",
        "fabric.connector.fetch",
    }


def test_excluded_profile_value_change_is_not_current_or_reusable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.data_forge.domains.catalog.batch.pipeline import (
        _should_skip_stage,
        current_catalog_report_basis,
        current_content_stage_receipt,
    )
    from polisyos.fabric.connectors.profiles.resolver import resolve_connection_config

    registry = _install_builtin_worldbank_profile_scope(monkeypatch)
    profile = registry.get("worldbank_wdi")
    assert profile is not None
    baseline = resolve_connection_config(profile)
    assert not baseline.headers
    assert baseline.auth_method is None
    assert not baseline.auth_credentials

    catalog = None
    try:
        catalog = _actual_scope_catalog(tmp_path, profile_registry=registry)
        config = DatasetBatchConfig(
            snapshot_root=tmp_path / "snapshot",
            registry_path=tmp_path / "registry.yaml",
            resume=True,
            fail_fast_qc=False,
        )
        run_content_stage_with_receipt(config, "benchmark")
        run_content_stage_with_receipt(config, "qc")
        baseline_basis = current_catalog_report_basis(config)
        assert baseline_basis["state"] == "current"

        profile_a = profile.model_copy(
            update={"headers": {"X-PolicyOS-Fixture": "fixture-header-A"}}, deep=True
        )
        registry.register(profile_a, override=True)
        assert not _should_skip_stage(config, "benchmark")
        stale_basis = current_catalog_report_basis(config)
        assert stale_basis["state"] == "stale"
        benchmark_receipt = current_content_stage_receipt(config, "benchmark")
        assert benchmark_receipt is None

        with pytest.raises(RuntimeError, match="benchmark/QC report basis"):
            run_content_stage_with_receipt(config, "publish")
        assert not config.consumer_readiness_path.exists()
        assert not config.publish_manifest_path.exists()

        run_content_stage_with_receipt(config, "benchmark")
        run_content_stage_with_receipt(config, "qc")
        unversioned_basis = current_catalog_report_basis(config)
        assert unversioned_basis["state"] == "not_established"
        assert unversioned_basis["reason"] == "profile_private_inputs_unversioned"

        profile_b = profile.model_copy(
            update={"headers": {"X-PolicyOS-Fixture": "fixture-header-B"}}, deep=True
        )
        registry.register(profile_b, override=True)
        assert not _should_skip_stage(config, "benchmark")
        assert current_catalog_report_basis(config)["state"] == "not_established"
        saved_state = json.loads(config.stage_state_path.read_text(encoding="utf-8"))
        assert "fixture-header-A" not in json.dumps(saved_state)
        assert "fixture-header-B" not in json.dumps(saved_state)

        outcome = _resolve_scoped_need(
            tmp_path,
            catalog,
            DataNeed(
                metric="scope_metric",
                geography="DEU",
                time_start="2025",
                time_end="2025",
            ),
        )
    finally:
        if catalog is not None:
            catalog.close()
        registry.register(profile, override=True)

    assert outcome.fetch_plans == []
    assert len(outcome.candidates) == 1
    assert outcome.candidates[0].metadata["source_currentness"] == "not_established"
    assert any(item.startswith("catalog_source_not_established:") for item in outcome.warnings)


def test_profile_removal_does_not_promote_unpublished_catalog_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.fabric.connectors.profiles.resolver import resolve_connection_config

    registry = _install_builtin_worldbank_profile_scope(monkeypatch)
    profile = registry.get("worldbank_wdi")
    assert profile is not None
    baseline = resolve_connection_config(profile)
    assert not baseline.headers
    assert baseline.auth_method is None
    assert not baseline.auth_credentials

    catalog = None
    try:
        registry.register(
            profile.model_copy(
                update={"headers": {"X-PolicyOS-Fixture": "fixture-only-value"}},
                deep=True,
            ),
            override=True,
        )
        config_with_private_input = DatasetBatchConfig(
            snapshot_root=tmp_path / "private-input-snapshot",
        )
        from polisyos.data_forge.domains.catalog.batch.config import _producer_config_snapshot

        profile_coverage = _producer_config_snapshot(config_with_private_input)[
            "resolved_profile_input_coverage"
        ]
        assert profile_coverage["profiles"] == {"worldbank_wdi": "excluded_present"}

        registry.register(profile, override=True)
        catalog = _actual_scope_catalog(tmp_path, profile_registry=registry)
        outcome = _resolve_scoped_need(
            tmp_path,
            catalog,
            DataNeed(
                metric="scope_metric",
                geography="DEU",
                time_start="2025",
                time_end="2025",
            ),
        )
    finally:
        if catalog is not None:
            catalog.close()
        registry.register(profile, override=True)

    assert outcome.fetch_plans == []
    assert len(outcome.candidates) == 1
    assert outcome.candidates[0].metadata["source_currentness"] == "not_established"
    assert any(item.startswith("catalog_source_not_established:") for item in outcome.warnings)


def test_catalog_plan_requires_generation_profile_input_coverage(
    tmp_path: Path,
) -> None:
    service = RetrievalService(curated_dir=tmp_path / "curated")
    none_coverage = {
        "schema_version": "policyos.catalog.profile_input_coverage.v1",
        "profiles": {"fixture_profile": "none"},
    }
    excluded_coverage = {
        "schema_version": "policyos.catalog.profile_input_coverage.v1",
        "profiles": {"fixture_profile": "excluded_present"},
    }

    assert service._catalog_profile_plan_admission("fixture_profile", none_coverage) == (
        True,
        "catalog_profile_inputs_covered",
    )
    assert service._catalog_profile_plan_admission("fixture_profile", excluded_coverage) == (
        False,
        "catalog_profile_inputs_not_established",
    )
    assert service._catalog_profile_plan_admission("fixture_profile", None) == (
        False,
        "catalog_profile_input_coverage_unknown",
    )
    assert service._catalog_profile_plan_admission(
        "fixture_profile", {"schema_version": "wrong", "profiles": {}}
    ) == (False, "catalog_profile_input_coverage_malformed")


def test_real_harvest_currentness_recomputes_and_fresh_catalog_consumer_sees_new_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bind real producer material to its persisted catalog and fresh reader."""
    import hashlib
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from urllib.parse import urlsplit

    from polisyos.data_forge.domains.catalog import registry as catalog_registry
    from polisyos.data_forge.domains.catalog.batch.pipeline import (
        _should_skip_stage,
        current_catalog_publish_receipt,
        current_catalog_report_basis,
        current_content_stage_receipt,
        run_dataset_pipeline_sync,
    )
    from polisyos.data_forge.read_api import catalog as catalog_read_api

    profile_registry = _install_builtin_worldbank_profile_scope(monkeypatch)
    registry_path = tmp_path / "source_registry.yaml"

    def write_registry(endpoint: str) -> None:
        registry_path.write_text(
            "\n".join(
                (
                    "version: 1",
                    "sources:",
                    "  - name: worldbank",
                    "    family: worldbank",
                    "    wave: B",
                    f"    endpoint: {endpoint}",
                    "    connector_id: worldbank.wdi",
                    "    profile_id: worldbank_wdi",
                    "    execution_tier: transport_ready",
                    "    run_lane: empirical",
                    "    publish_blocking: true",
                    "    metrics_required: true",
                    "    enabled: true",
                    "",
                )
            ),
            encoding="utf-8",
        )

    served_routes: list[str] = []

    class WorldBankFixtureHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            route = urlsplit(self.path).path.rsplit("/", maxsplit=1)[-1]
            served_routes.append(route)
            title = "GDP per capita baseline" if route == "a" else "GDP per capita revised"
            payload = json.dumps(
                [
                    {"page": 1, "pages": 1, "per_page": "1000", "total": 1},
                    [
                        {
                            "id": "NY.GDP.PCAP.PP.CD",
                            "name": title,
                            "sourceNote": "GDP gross domestic product per capita",
                            "source": {"value": "World Development Indicators"},
                        }
                    ],
                ]
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, _format: str, *args: object) -> None:
            del _format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), WorldBankFixtureHandler)
    server_thread = Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    endpoint_root = f"http://127.0.0.1:{server.server_port}"
    endpoint_before = f"{endpoint_root}/a"
    endpoint_after = f"{endpoint_root}/b"
    assert len(endpoint_before) == len(endpoint_after)

    try:
        write_registry(endpoint_before)
        original_registry_bytes = registry_path.read_bytes()
        monkeypatch.setattr(
            catalog_read_api,
            "load_catalog_source_registry",
            lambda: catalog_registry.load_catalog_source_registry(registry_path),
        )
        from polisyos.data_forge.domains.catalog._resources import (
            catalog_default_resource_path,
        )

        default_metrics_path = catalog_default_resource_path("metrics_map.yaml")
        assert default_metrics_path.is_file()
        default_resource_config = DatasetBatchConfig(
            snapshot_root=tmp_path / "default-resource-check"
        )
        assert default_resource_config.metrics_map_path == default_metrics_path
        assert default_resource_config.resolved_metrics_map_path == default_metrics_path
        original_metrics_map = default_metrics_path.read_text(encoding="utf-8")
        indicator_pair = 'worldbank_indicators: ["NY.GDP.PCAP.CD", "NY.GDP.PCAP.PP.CD"]'
        assert original_metrics_map.count(indicator_pair) == 1
        metrics_map_path = tmp_path / "metrics_map.yaml"
        metrics_map_path.write_text(
            original_metrics_map.replace(
                indicator_pair, 'worldbank_indicators: ["NY.GDP.PCAP.CD"]', 1
            ),
            encoding="utf-8",
        )
        config = DatasetBatchConfig(
            snapshot_root=tmp_path / "snapshot",
            registry_path=registry_path,
            metrics_map_path=metrics_map_path,
            run_profile="prod_core_blocking",
            wave="B",
            stages=frozenset(
                {"harvest", "normalize", "merge_dedup", "graph_load", "benchmark", "qc"}
            ),
            resume=True,
            max_datasets_per_source=1,
            fail_fast_qc=False,
        )
        assert config.resolved_metrics_map_path == metrics_map_path.resolve()

        def _assert_harvest_inventory_matches_independent_oracle() -> None:
            receipt = current_content_stage_receipt(config, "harvest")
            assert receipt is not None and receipt["state"] == "current"
            basis = receipt["input_basis"]
            inputs = basis["inputs"]
            registry_record = inputs["source_registry"]["records"][0]
            assert (
                registry_record["sha256"] == hashlib.sha256(registry_path.read_bytes()).hexdigest()
            )
            selected = config.load_registry().enabled_sources(
                wave=config.wave,
                run_profile=config.run_profile,
            )
            assert [source.name for source in selected] == ["worldbank"]
            inventory = receipt["output_inventory"]
            assert inventory["selected_sources"] == [source.name for source in selected]
            entries = inventory["entries"]
            expected_paths = {
                config.manifests_dir / "harvest.json",
                config.harvest_checkpoint_path,
                config.raw_dir / "worldbank" / config.snapshot_root.name / "payload.jsonl",
                config.raw_dir / "worldbank" / config.snapshot_root.name / "manifest.json",
            }
            assert {Path(entry["path"]) for entry in entries} == {
                path.resolve() for path in expected_paths
            }
            for entry in entries:
                artifact = Path(entry["path"])
                assert entry["kind"] == "file" and entry["exists"] is True
                assert entry["size"] == artifact.stat().st_size
                assert entry["sha256"] == hashlib.sha256(artifact.read_bytes()).hexdigest()

        first_run = run_dataset_pipeline_sync(config)
        assert first_run.metrics["harvest_records"] == 1
        assert served_routes == ["a"]
        _assert_harvest_inventory_matches_independent_oracle()
        unchanged_run = run_dataset_pipeline_sync(config)
        assert {
            "harvest",
            "normalize",
            "merge_dedup",
            "graph_load",
            "benchmark",
        }.issubset(set(unchanged_run.skipped_stages))
        # QC deliberately re-runs because its readiness probes are volatile.
        # The resulting reports still require bound producer receipts.
        assert unchanged_run.metrics["qc_passed"] == 0
        assert served_routes == ["a"]
        _assert_harvest_inventory_matches_independent_oracle()
        refreshed_basis = current_catalog_report_basis(config)
        assert refreshed_basis["state"] == "current"
        first_basis = current_catalog_report_basis(config)
        assert first_basis["state"] == "current"
        assert first_basis["evaluation_mode"] == "full-eval"
        first_digest = first_basis["digest"]
        first_inventory = first_basis["benchmark_stage"]["output_inventory_digest"]
        publish_receipt = current_catalog_publish_receipt(
            config.db_path, run_profile=config.run_profile
        )
        assert publish_receipt["state"] == "not_established"
        assert publish_receipt["reason"] == "publish_lineage_absent"

        def open_consumer(label: str) -> tuple[DatasetCatalogGraph, RetrievalService]:
            catalog = DatasetCatalogGraph(
                config.db_path,
                config.index_dir,
                overlay_path=tmp_path / f"missing-{label}-overlay.duckdb",
            )
            service = RetrievalService(
                curated_dir=tmp_path / f"curated-{label}",
                dataset_catalog=catalog,
                profiles=profile_registry,
            )
            return catalog, service

        request = DataResolveRequest(
            data_needs=[DataNeed(metric="gdp_per_capita")],
            mode="fastlane",
            allow_explore_fallback=False,
        )
        catalog, warm_service = open_consumer("warm")
        try:
            initial = warm_service.resolve(request, run_profile=config.run_profile)
            assert initial.fetch_plans == []
            assert any("catalog_source_not_established" in warning for warning in initial.warnings)

            old_stat = registry_path.stat()
            write_registry(endpoint_after)
            os.utime(registry_path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
            changed_stat = registry_path.stat()
            assert changed_stat.st_size == old_stat.st_size
            assert changed_stat.st_mtime_ns == old_stat.st_mtime_ns
            assert registry_path.read_bytes() != original_registry_bytes
            assert _should_skip_stage(config, "harvest") is False

            stale_basis = current_catalog_report_basis(config)
            assert stale_basis["state"] == "stale"
            stale_receipt = current_catalog_publish_receipt(
                config.db_path, run_profile=config.run_profile
            )
            assert stale_receipt["state"] == "not_established"
            stale = warm_service.resolve(request, run_profile=config.run_profile)
            assert stale.fetch_plans == []

            # Removal control: if the currentness gate is removed, the warm
            # reader emits the stale baseline plan. This tests the property,
            # rather than a marker or exit code.
            saved_stage_state = json.loads(config.stage_state_path.read_text(encoding="utf-8"))
            saved_profile_coverage = saved_stage_state["qc"]["input_basis"]["config"][
                "effective_producer_config"
            ]["resolved_profile_input_coverage"]
            assert saved_profile_coverage["profiles"] == {"worldbank_wdi": "none"}
            monkeypatch.setattr(
                warm_service,
                "_catalog_publish_admission",
                lambda _catalog, _run_profile: (
                    "current",
                    "removed_currentness_gate_control",
                    saved_profile_coverage,
                ),
            )
            stale_without_gate = warm_service.resolve(request, run_profile=config.run_profile)
            assert len(stale_without_gate.fetch_plans) == 1
            persisted_titles = {result.title for result in catalog.search_datasets("gdp", top_k=10)}
            assert stale_without_gate.fetch_plans[0].metadata["catalog_title"] in persisted_titles
        finally:
            catalog.close()

        second_run = run_dataset_pipeline_sync(config)
        assert served_routes == ["a", "b"]
        assert not {
            "harvest",
            "normalize",
            "merge_dedup",
            "graph_load",
            "benchmark",
            "qc",
        }.intersection(second_run.skipped_stages)
        second_basis = current_catalog_report_basis(config)
        assert second_basis["state"] == "current"
        assert second_basis["digest"] != first_digest
        assert second_basis["benchmark_stage"]["output_inventory_digest"] != first_inventory
        second_receipt = current_catalog_publish_receipt(
            config.db_path, run_profile=config.run_profile
        )
        assert second_receipt["state"] == "not_established"

        fresh_catalog = DatasetCatalogGraph(
            config.db_path,
            config.index_dir,
            overlay_path=tmp_path / "missing-fresh-overlay.duckdb",
        )
        try:
            fresh_service = RetrievalService(
                curated_dir=tmp_path / "curated-fresh",
                dataset_catalog=fresh_catalog,
                profiles=profile_registry,
            )
            fresh = fresh_service.resolve(request, run_profile=config.run_profile)
            assert fresh.fetch_plans == []
            assert any("catalog_source_not_established" in warning for warning in fresh.warnings)
            search_results = fresh_catalog.search_datasets("GDP per capita", top_k=10)
            assert any("revised" in result.title.lower() for result in search_results)
        finally:
            fresh_catalog.close()
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)
