from __future__ import annotations

import json
import os
from pathlib import Path

from polisyos.data_forge.domains.catalog.batch.benchmark import READINESS_THRESHOLDS
from polisyos.data_forge.domains.catalog.batch.config import DatasetBatchConfig
from polisyos.data_forge.domains.catalog.batch.graph_builder import build_graph
from polisyos.data_forge.domains.catalog.batch.pipeline import (
    _should_skip_stage,
    current_catalog_report_basis,
    run_content_stage_with_receipt,
)
from polisyos.data_forge.domains.catalog.batch.publish import run_publish
from polisyos.data_forge.domains.catalog.knowledge.types import (
    DatasetRecord,
    DistributionRecord,
)


def _write_test_registry(path: Path) -> None:
    path.write_text(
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


def _build_publish_fixture(
    config: DatasetBatchConfig,
    *,
    distribution_url: str | None = None,
    distribution_profile_id: str = "",
) -> None:
    distribution_fields: dict[str, object] = {
        "id": "dist-gdp",
        "connector_type": "worldbank.wdi",
        "source_locator": "NY.GDP.PCAP.CD",
        "parser_supported": True,
        "machine_readable": True,
    }
    if distribution_url is not None:
        distribution_fields["url"] = distribution_url
    if distribution_profile_id:
        distribution_fields["profile_id"] = distribution_profile_id
    build_graph(
        records=iter(
            [
                DatasetRecord(
                    id="ds-gdp",
                    title="GDP per capita",
                    source="worldbank",
                    dataset_id="NY.GDP.PCAP.CD",
                    source_dataset_id="NY.GDP.PCAP.CD",
                    execution_tier="transport_ready",
                    polisyos_metrics=["gdp_per_capita"],
                    preferred_distribution_id="dist-gdp",
                    distributions=[DistributionRecord(**distribution_fields)],
                )
            ]
        ),
        db_path=config.db_path,
    )


def _write_qc_and_benchmark(
    config: DatasetBatchConfig,
    *,
    search=100.0,
    retrieval=100.0,
    transport=100.0,
    foundry=100.0,
    source_preflight=100.0,
    qc_passed=True,
    source_status: str = "complete",
    evaluation_mode: str = "full-ready",
    mismatch_rate: float = 0.0,
    blocking_mismatch_sources: int = 0,
) -> None:
    with open(config.qc_report_path, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "scope": "datasets",
                "passed": qc_passed,
                "metrics": {
                    "machine_readable_distribution_pct": 100.0,
                    "parser_supported_distribution_pct": 100.0,
                    "datasets_with_metric_binding_pct": 100.0,
                    "datasets_with_schema_profile_pct": 100.0,
                    "transport_ready_var_coverage_pct": 100.0,
                    "execution_readiness_score_avg": 0.9,
                    "benchmark_search_top5_relevance_pct": search,
                    "benchmark_retrieval_ready_pct": retrieval,
                    "benchmark_transport_ready_pct": transport,
                    "benchmark_foundry_fitness_pct": foundry,
                    "benchmark_source_preflight_ready_pct": source_preflight,
                },
                "checks": [],
            },
            fh,
            ensure_ascii=False,
            indent=2,
        )

    with open(config.benchmark_report_path, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "kind": "datasets_benchmark",
                "evaluation_mode": evaluation_mode,
                "metrics": {
                    "benchmark_search_top5_relevance_pct": search,
                    "benchmark_retrieval_ready_pct": retrieval,
                    "benchmark_transport_ready_pct": transport,
                    "benchmark_foundry_fitness_pct": foundry,
                    "benchmark_source_preflight_ready_pct": source_preflight,
                    "benchmark_bulk_equivalence_mismatch_rate": mismatch_rate,
                    "benchmark_bulk_equivalence_blocking_sources_total": blocking_mismatch_sources,
                },
                "thresholds": READINESS_THRESHOLDS,
                "source_preflight": {
                    "sources": [
                        {
                            "source": "worldbank",
                            "status": source_status,
                            "ready": source_preflight
                            >= READINESS_THRESHOLDS["benchmark_source_preflight_ready_pct"],
                        }
                    ]
                },
            },
            fh,
            ensure_ascii=False,
            indent=2,
        )


def _build_publish_receipt_fixture(
    tmp_path: Path,
    monkeypatch,
    *,
    profile_headers: dict[str, str] | None = None,
    distribution_url: str | None = None,
) -> DatasetBatchConfig:
    """Build a publish fixture with an explicit effective source-profile set."""
    from polisyos.fabric.connectors.profiles.models import SourceProfile
    from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry

    # The dataset YAML does not scope the connector-profile registry used by
    # producer currentness, so keep this test's effective profile set explicit.
    profiles = SourceProfileRegistry()
    profiles.register(
        SourceProfile(
            profile_id="worldbank_wdi",
            display_name="World Bank WDI fixture",
            connector_family="worldbank",
            base_url="https://example.test/worldbank",
            headers=dict(profile_headers or {}),
        )
    )
    monkeypatch.setattr(SourceProfileRegistry, "_instance", profiles)

    registry_path = tmp_path / "registry.yaml"
    _write_test_registry(registry_path)
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snap",
        registry_path=registry_path,
        fail_fast_qc=False,
    )
    _build_publish_fixture(config, distribution_url=distribution_url)
    config.merged_records_path.write_text('{"title":"GDP"}\n', encoding="utf-8")
    config.duplicates_report_path.write_text("dataset_id,duplicate_id\n", encoding="utf-8")
    run_content_stage_with_receipt(config, "benchmark")
    run_content_stage_with_receipt(config, "qc")
    return config


def test_batch_config_canonicalizes_path_fields_before_snapshot_roundtrip(
    tmp_path: Path,
) -> None:
    from polisyos.data_forge.domains.catalog._resources import catalog_default_resource_path
    from polisyos.data_forge.domains.catalog.batch.config import _producer_config_snapshot

    canonical_root = tmp_path / "canonical"
    canonical_root.mkdir()
    aliased_root = tmp_path / "alias"
    aliased_root.symlink_to(canonical_root, target_is_directory=True)
    registry_path = aliased_root / "registry.yaml"
    _write_test_registry(registry_path)
    metrics_path = aliased_root / "metrics_map.yaml"
    metrics_path.symlink_to(catalog_default_resource_path("metrics_map.yaml"))

    config = DatasetBatchConfig(
        snapshot_root=aliased_root / "snapshot",
        registry_path=registry_path,
        metrics_map_path=metrics_path,
    )
    assert config.snapshot_root == (canonical_root / "snapshot").resolve()
    assert config.registry_path == registry_path.resolve()
    assert config.metrics_map_path == metrics_path.resolve()

    snapshot = _producer_config_snapshot(config)
    assert "profile_input_scope" not in snapshot
    material_basis = snapshot["producer_material_input_basis"]
    assert isinstance(material_basis, dict)
    assert material_basis.get("generator_rule_version") == (
        "policyos.catalog.producer_material_inputs.v1"
    )
    assert snapshot["snapshot_root"] == str(config.snapshot_root)
    assert snapshot["registry_path"] == str(config.registry_path)
    assert snapshot["metrics_map_path"] == str(config.metrics_map_path)
    restored = DatasetBatchConfig.from_producer_config_snapshot(snapshot)
    assert restored is not None
    assert restored.snapshot_root == config.snapshot_root
    assert restored.registry_path == config.registry_path
    assert restored.metrics_map_path == config.metrics_map_path

    default_config = DatasetBatchConfig(snapshot_root=aliased_root / "default-snapshot")
    assert default_config.registry_path is None
    assert default_config.metrics_map_path == default_config.default_metrics_map_path.resolve()


def test_selected_profile_scope_uses_bound_profiles_and_rejects_out_of_scope_lookups(
    monkeypatch, tmp_path: Path
) -> None:
    from polisyos.data_forge.domains.catalog.batch.config import (
        _producer_config_snapshot,
        _runtime_profile_input_currentness,
        _runtime_source_profile_snapshot_scope,
    )
    from polisyos.data_forge.domains.catalog.batch.core_sources.api import (
        _resolve_profile_config,
        _resolve_source_execution_policy,
    )
    from polisyos.fabric.connectors.profiles.models import SourceProfile
    from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry

    registry_path = tmp_path / "selected-registry.yaml"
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
                "    profile_id: worldbank_wdi",
                "    execution_tier: transport_ready",
                "    run_lane: empirical",
                "    publish_blocking: true",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    profiles = SourceProfileRegistry()
    unused_source_default = SourceProfile(
        profile_id="worldbank_wdi",
        display_name="Unused source default",
        connector_family="worldbank",
        base_url="https://example.test/worldbank-default",
        headers={"Authorization": "fixture-default-secret"},
    )
    selected_distribution = SourceProfile(
        profile_id="worldbank_alt",
        display_name="Selected distribution profile",
        connector_family="worldbank",
        base_url="https://example.test/worldbank-alt",
    )
    unused_stock = SourceProfile(
        profile_id="unused_stock",
        display_name="Unused stock profile",
        connector_family="sdmx",
        base_url="https://example.test/unused",
        headers={"Authorization": "fixture-unused-secret"},
    )
    profiles.register(unused_source_default)
    profiles.register(selected_distribution)
    profiles.register(unused_stock)
    monkeypatch.setattr(SourceProfileRegistry, "_instance", profiles)
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "selected-snapshot",
        registry_path=registry_path,
        promoted_sources=("worldbank",),
        profile_input_scope="selected_catalog_v1",
    )
    _build_publish_fixture(config, distribution_profile_id="worldbank_alt")

    snapshot = _producer_config_snapshot(config)
    assert snapshot["profile_input_scope"] == "selected_catalog_v1"
    material_basis = snapshot["producer_material_input_basis"]
    assert isinstance(material_basis, dict)
    assert material_basis.get("generator_rule_version") == (
        "policyos.catalog.producer_material_inputs.selected_catalog_v1"
    )
    assert snapshot["resolved_profile_input_coverage"] == {
        "schema_version": "policyos.catalog.profile_input_coverage.v1",
        "profiles": {"worldbank_alt": "none"},
    }
    assert "fixture-default-secret" not in json.dumps(snapshot, sort_keys=True)
    assert "fixture-unused-secret" not in json.dumps(snapshot, sort_keys=True)
    restored = DatasetBatchConfig.from_producer_config_snapshot(snapshot)
    assert restored is not None
    assert restored.profile_input_scope == "selected_catalog_v1"
    assert restored.promoted_sources == ("worldbank",)

    selected_signature = config.run_signature
    profiles.register(
        unused_stock.model_copy(
            update={"headers": {"Authorization": "changed-unselected-secret"}},
            deep=True,
        ),
        override=True,
    )
    assert config.run_signature == selected_signature
    assert _producer_config_snapshot(config) == snapshot

    profiles.register(
        selected_distribution.model_copy(
            update={"headers": {"Authorization": "selected-private-secret"}},
            deep=True,
        ),
        override=True,
    )
    selected_header_snapshot = _producer_config_snapshot(config)
    assert selected_header_snapshot["resolved_profile_input_coverage"] == {
        "schema_version": "policyos.catalog.profile_input_coverage.v1",
        "profiles": {"worldbank_alt": "excluded_present"},
    }
    assert _runtime_profile_input_currentness(config) == (
        "not_established",
        {"worldbank_alt": "excluded_present"},
    )
    assert config.run_signature != selected_signature
    assert "selected-private-secret" not in json.dumps(selected_header_snapshot, sort_keys=True)

    with _runtime_source_profile_snapshot_scope(config):
        assert _resolve_profile_config("worldbank_alt").url == selected_distribution.base_url
        for profile_id in ("worldbank_wdi", "unused_stock"):
            try:
                _resolve_profile_config(profile_id)
            except ValueError as exc:
                assert "Missing source profile" in str(exc)
            else:
                raise AssertionError(f"out-of-scope profile lookup was accepted: {profile_id}")
        try:
            _resolve_source_execution_policy(source="worldbank", profile_id="unused_stock")
        except ValueError as exc:
            assert "Missing selected source execution profile" in str(exc)
        else:
            raise AssertionError("out-of-scope execution policy lookup was accepted")


def test_selected_profile_scope_refuses_unregistered_catalog_binding(
    monkeypatch, tmp_path: Path
) -> None:
    from polisyos.data_forge.domains.catalog.batch.config import (
        _capture_runtime_source_profile_snapshot,
        _runtime_profile_input_currentness,
    )
    from polisyos.fabric.connectors.profiles.models import SourceProfile
    from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry

    registry_path = tmp_path / "selected-registry.yaml"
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
                "    profile_id: worldbank_wdi",
                "    execution_tier: transport_ready",
                "    run_lane: empirical",
                "    publish_blocking: true",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    profiles = SourceProfileRegistry()
    profiles.register(
        SourceProfile(
            profile_id="worldbank_wdi",
            display_name="World Bank WDI fixture",
            connector_family="worldbank",
            base_url="https://example.test/worldbank",
        )
    )
    monkeypatch.setattr(SourceProfileRegistry, "_instance", profiles)
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "selected-snapshot",
        registry_path=registry_path,
        promoted_sources=("worldbank",),
        profile_input_scope="selected_catalog_v1",
    )
    _build_publish_fixture(config, distribution_profile_id="unregistered_profile")

    assert _runtime_profile_input_currentness(config) == ("not_established", None)
    try:
        _capture_runtime_source_profile_snapshot(config)
    except ValueError as exc:
        assert "selected Catalog profile binding is missing from registry" in str(exc)
    else:
        raise AssertionError("unregistered Catalog profile binding was accepted")


def test_selected_profile_scope_refuses_mixed_database_source_rows(
    monkeypatch, tmp_path: Path
) -> None:
    from polisyos.data_forge.domains.catalog.batch.config import _runtime_profile_input_currentness
    from polisyos.fabric.connectors.profiles.models import SourceProfile
    from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry

    profiles = SourceProfileRegistry()
    profiles.register(
        SourceProfile(
            profile_id="worldbank_wdi",
            display_name="World Bank WDI fixture",
            connector_family="worldbank",
            base_url="https://example.test/worldbank",
        )
    )
    monkeypatch.setattr(SourceProfileRegistry, "_instance", profiles)
    registry_path = tmp_path / "selected-registry.yaml"
    _write_test_registry(registry_path)
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "selected-snapshot",
        registry_path=registry_path,
        promoted_sources=("worldbank",),
        profile_input_scope="selected_catalog_v1",
    )
    _build_publish_fixture(config, distribution_profile_id="worldbank_wdi")

    assert _runtime_profile_input_currentness(config) == (
        "established",
        {"worldbank_wdi": "none"},
    )
    build_graph(
        records=iter(
            [
                DatasetRecord(
                    id="unselected-who-dataset",
                    title="Unselected retained data",
                    source="who",
                    dataset_id="unselected-who-dataset",
                )
            ]
        ),
        db_path=config.db_path,
    )
    assert _runtime_profile_input_currentness(config) == ("not_established", None)


def test_run_publish_refuses_present_but_unbound_reports_before_emission(tmp_path) -> None:
    registry_path = tmp_path / "registry.yaml"
    _write_test_registry(registry_path)
    config = DatasetBatchConfig(snapshot_root=tmp_path / "snap", registry_path=registry_path)
    _build_publish_fixture(config)
    config.merged_records_path.write_text(
        '{"title":"GDP per capita","description":"desc"}\n', encoding="utf-8"
    )
    config.duplicates_report_path.write_text("dataset_id,duplicate_id\n", encoding="utf-8")
    _write_qc_and_benchmark(config)

    try:
        run_publish(config)
    except RuntimeError as exc:
        assert "benchmark/QC report basis not_established" in str(exc)
        assert "benchmark_producer_receipt_absent" in str(exc)
    else:
        raise AssertionError("Expected unbound report claims to be refused")

    assert not config.consumer_readiness_path.exists()
    assert not config.publish_manifest_path.exists()
    assert not config.stage_state_path.exists()


def test_run_publish_blocks_on_native_benchmark_and_qc_evidence_below_thresholds(
    tmp_path, monkeypatch
) -> None:
    config = _build_publish_receipt_fixture(tmp_path, monkeypatch)
    report_basis = current_catalog_report_basis(config)
    assert report_basis["state"] == "current"
    benchmark = report_basis["benchmark_payload"]
    qc = report_basis["qc_payload"]
    assert isinstance(benchmark, dict) and isinstance(qc, dict)
    assert benchmark["evaluation_mode"] == "full-eval"
    assert qc["passed"] is False

    try:
        run_publish(config)
    except RuntimeError as exc:
        assert "consumer readiness failed" in str(exc)
        assert "qc_ready" in str(exc)
        assert "search_ready" in str(exc)
    else:
        raise AssertionError("Expected actual native reports to remain below readiness gates")

    readiness = json.loads(config.consumer_readiness_path.read_text(encoding="utf-8"))
    assert readiness["report_basis"]["digest"] == report_basis["digest"]
    assert readiness["readiness"]["consumer_ready"] is False
    assert not config.publish_manifest_path.exists()
    assert "publish" not in json.loads(config.stage_state_path.read_text(encoding="utf-8"))


def test_published_catalog_receipt_accepts_symlinked_snapshot_identity_and_rejects_drift(
    tmp_path: Path, monkeypatch
) -> None:
    from polisyos.data_forge.domains.catalog.batch.config import DatasetBatchConfig
    from polisyos.data_forge.domains.catalog.batch.pipeline import (
        _record_stage_completion,
        _report_path_matches_config_path,
        current_catalog_publish_receipt,
        current_catalog_report_basis,
    )
    from polisyos.data_forge.kernel.pipeline.manifests import write_stage_manifest
    from tests._helpers.published_catalog_fixture import (
        build_published_catalog_fixture,
    )

    assert not _report_path_matches_config_path(
        "relative/snapshot",
        Path("relative/snapshot"),
    )

    canonical_root = tmp_path / "canonical"
    canonical_root.mkdir()
    aliased_root = tmp_path / "alias"
    aliased_root.symlink_to(canonical_root, target_is_directory=True)

    fixture = build_published_catalog_fixture(aliased_root, monkeypatch)
    try:
        assert fixture.report_basis_state == "current"
        assert fixture.publish_receipt_state == "current"
        benchmark_path = fixture.snapshot_root / "datasets" / "benchmark_report.json"
        benchmark = json.loads(benchmark_path.read_text(encoding="utf-8"))
        assert benchmark["snapshot_root"] == str(fixture.snapshot_root.resolve())
        assert benchmark["component_dir"] == str((fixture.snapshot_root / "datasets").resolve())

        saved_state = json.loads(
            (fixture.snapshot_root / "datasets" / "manifests" / "stage_state.json").read_text(
                encoding="utf-8"
            )
        )
        saved_config = saved_state["publish"]["input_basis"]["config"]["effective_producer_config"]
        reconstructed = DatasetBatchConfig.from_producer_config_snapshot(saved_config)
        assert reconstructed is not None
        assert reconstructed.snapshot_root == fixture.snapshot_root.resolve()
        assert current_catalog_report_basis(reconstructed)["state"] == "current"
        receipt = current_catalog_publish_receipt(
            reconstructed.db_path,
            run_profile="prod_full",
        )
        assert receipt["state"] == "current"

        unrelated_root = tmp_path / "unrelated-snapshot"
        unrelated_root.mkdir()
        unrelated_component = tmp_path / "unrelated-component"
        unrelated_component.mkdir()
        pristine_benchmark = json.loads(json.dumps(benchmark))
        missing = object()

        def rebind_benchmark_report() -> None:
            benchmark_path.write_text(
                json.dumps(benchmark, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            write_stage_manifest(
                manifest_path=fixture.snapshot_root / "datasets" / "manifests" / "benchmark.json",
                stage="benchmark",
                status="ok",
                metrics={
                    **benchmark["metrics"],
                    "rest_rows_by_source": benchmark.get("rest_rows_by_source", {}),
                    "rest_bytes_by_source": benchmark.get("rest_bytes_by_source", {}),
                    "history_budget_exceeded_sources": benchmark.get(
                        "history_budget_exceeded_sources", []
                    ),
                    "source_publish_blocking": benchmark.get("source_publish_blocking", {}),
                },
                artifacts=[benchmark_path],
                started_at=str(benchmark["generated_at"]),
            )
            _record_stage_completion(reconstructed, "benchmark")
            run_content_stage_with_receipt(reconstructed, "qc")

        def assert_identity_refused(name: str, value: object) -> None:
            benchmark.clear()
            benchmark.update(json.loads(json.dumps(pristine_benchmark)))
            if value is missing:
                benchmark.pop(name)
            else:
                benchmark[name] = value
            rebind_benchmark_report()
            refused = current_catalog_report_basis(reconstructed)
            assert refused["state"] == "not_established"
            assert refused["reason"] == "benchmark_report_identity_mismatch"

        for name, value in (
            ("snapshot_root", str(unrelated_root)),
            ("component_dir", str(unrelated_component)),
            ("snapshot_root", missing),
            ("component_dir", []),
            ("snapshot_root", "invalid\x00path"),
            ("component_dir", "relative/component"),
        ):
            assert_identity_refused(name, value)
    finally:
        fixture.producer_graph.close()
        fixture.close()


def test_publish_basis_refuses_a_forged_qc_passed_flag_even_when_stage_receipts_match(
    tmp_path, monkeypatch
) -> None:
    from polisyos.data_forge.domains.catalog.batch.pipeline import _record_stage_completion
    from polisyos.data_forge.kernel.pipeline.manifests import write_stage_manifest

    config = _build_publish_receipt_fixture(tmp_path, monkeypatch)
    qc_payload = json.loads(config.qc_report_path.read_text(encoding="utf-8"))
    assert any(
        check["severity"] == "critical" and check["passed"] is False
        for check in qc_payload["checks"]
    )
    qc_payload["passed"] = True
    config.qc_report_path.write_text(json.dumps(qc_payload, ensure_ascii=False, indent=2))
    write_stage_manifest(
        manifest_path=config.manifests_dir / "qc.json",
        stage="qc",
        status="ok",
        metrics={"passed": True, **qc_payload["metrics"]},
        artifacts=[config.qc_report_path],
    )
    _record_stage_completion(config, "qc")

    report_basis = current_catalog_report_basis(config)
    assert report_basis["state"] == "not_established"
    assert report_basis["reason"] == "qc_passed_not_recomputed"


def test_publish_basis_recomputes_forged_ready_reports_against_selected_graph(
    tmp_path, monkeypatch
) -> None:
    from datetime import UTC, datetime

    from polisyos.data_forge.domains.catalog.batch.pipeline import (
        _record_stage_completion,
        current_content_stage_receipt,
    )
    from polisyos.data_forge.kernel.pipeline.manifests import write_stage_manifest

    config = _build_publish_receipt_fixture(tmp_path, monkeypatch)
    benchmark = json.loads(config.benchmark_report_path.read_text(encoding="utf-8"))
    qc = json.loads(config.qc_report_path.read_text(encoding="utf-8"))
    now = datetime.now(UTC).isoformat()

    # Model a fully forged but internally coherent report set: labels, metric
    # values, critical checks, manifests, hashes, and stage-state inventories
    # all agree. Admission must still derive the observed values from the
    # selected DuckDB graph and its selected raw/source basis.
    benchmark["generated_at"] = now
    benchmark["evaluation_mode"] = "full-ready"
    benchmark["metrics"].update(dict.fromkeys(READINESS_THRESHOLDS, 100.0))
    benchmark["metrics"]["benchmark_bulk_equivalence_mismatch_rate"] = 0.0
    benchmark["metrics"]["benchmark_bulk_equivalence_blocking_sources_total"] = 0
    benchmark["source_preflight"]["sources"] = [
        {"source": "worldbank", "status": "complete", "ready": True}
    ]
    config.benchmark_report_path.write_text(
        json.dumps(benchmark, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    write_stage_manifest(
        manifest_path=config.manifests_dir / "benchmark.json",
        stage="benchmark",
        status="ok",
        metrics={
            **benchmark["metrics"],
            "rest_rows_by_source": benchmark.get("rest_rows_by_source", {}),
            "rest_bytes_by_source": benchmark.get("rest_bytes_by_source", {}),
            "history_budget_exceeded_sources": benchmark.get("history_budget_exceeded_sources", []),
            "source_publish_blocking": benchmark.get("source_publish_blocking", {}),
        },
        artifacts=[config.benchmark_report_path],
        started_at=now,
    )
    _record_stage_completion(config, "benchmark")

    qc["generated_at"] = now
    qc["passed"] = True
    qc["metrics"]["qc_evaluation_mode"] = "full-ready"
    qc["metrics"].update(benchmark["metrics"])
    qc["metrics"]["benchmark_thresholds"] = READINESS_THRESHOLDS
    for check in qc["checks"]:
        check["passed"] = True
        check["status"] = "passed"
        threshold = check.get("threshold")
        if isinstance(threshold, int | float) and not isinstance(threshold, bool):
            check["value"] = threshold
    config.qc_report_path.write_text(
        json.dumps(qc, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    write_stage_manifest(
        manifest_path=config.manifests_dir / "qc.json",
        stage="qc",
        status="ok",
        metrics={"passed": True, **qc["metrics"]},
        artifacts=[config.qc_report_path],
        started_at=now,
    )
    _record_stage_completion(config, "qc")

    assert current_content_stage_receipt(config, "benchmark") is not None
    assert current_content_stage_receipt(config, "qc") is not None
    report_basis = current_catalog_report_basis(config)
    assert report_basis["state"] == "not_established"
    assert report_basis["reason"] == "benchmark_report_not_recomputed_from_selected_catalog"
    try:
        run_publish(config)
    except RuntimeError as exc:
        assert "benchmark/QC report basis not_established" in str(exc)
        assert "benchmark_report_not_recomputed_from_selected_catalog" in str(exc)
    else:
        raise AssertionError("Expected graph-inconsistent ready reports to be refused")
    assert not config.consumer_readiness_path.exists()
    assert not config.publish_manifest_path.exists()

    # Property-removal control: retain every forged report and matching
    # receipt, but remove the semantic comparison. The same publisher must go
    # green, proving the prior refusal depended on recomputation rather than
    # report/manifest shape markers.
    from polisyos.data_forge.domains.catalog.batch import pipeline as pipeline_module

    with monkeypatch.context() as patcher:
        patcher.setattr(pipeline_module, "_report_semantic_payload", lambda _payload: {})
        removal_basis = current_catalog_report_basis(config)
        assert removal_basis["state"] == "current"
        run_publish(config)
        readiness = json.loads(config.consumer_readiness_path.read_text(encoding="utf-8"))
        assert readiness["readiness"]["consumer_ready"] is True
        assert readiness["readiness"]["full_publish_ready"] is True


def test_run_publish_refuses_forged_core_ready_fields_without_native_receipts(tmp_path) -> None:
    registry_path = tmp_path / "registry.yaml"
    _write_test_registry(registry_path)
    config = DatasetBatchConfig(snapshot_root=tmp_path / "snap", registry_path=registry_path)
    _build_publish_fixture(config)
    _write_qc_and_benchmark(config, evaluation_mode="core-ready")

    try:
        run_publish(config)
    except RuntimeError as exc:
        assert "benchmark/QC report basis not_established" in str(exc)
    else:
        raise AssertionError("Expected forged core-ready mode to be refused")
    assert not config.consumer_readiness_path.exists()
    assert not config.publish_manifest_path.exists()


def test_run_publish_refuses_partial_eval_reports_without_native_receipts(tmp_path) -> None:
    registry_path = tmp_path / "registry.yaml"
    _write_test_registry(registry_path)
    config = DatasetBatchConfig(snapshot_root=tmp_path / "snap", registry_path=registry_path)
    _build_publish_fixture(config)
    _write_qc_and_benchmark(config, evaluation_mode="partial-eval")

    try:
        run_publish(config)
    except RuntimeError as exc:
        assert "benchmark/QC report basis not_established" in str(exc)
    else:
        raise AssertionError("Expected unbound partial-eval claims to be refused")
    assert not config.consumer_readiness_path.exists()


def test_report_basis_read_is_side_effect_free_and_detects_same_stat_drift(
    tmp_path, monkeypatch
) -> None:
    config = _build_publish_receipt_fixture(tmp_path, monkeypatch)
    registry_path = config.registry_path
    assert registry_path is not None
    assert current_catalog_report_basis(config)["state"] == "current"
    from polisyos.data_forge.domains.catalog.batch import config as config_module

    def fail(*_args, **_kwargs):
        raise AssertionError("read-only report basis attempted a write")

    with monkeypatch.context() as patcher:
        patcher.setattr(config_module, "ensure_dirs", fail)
        patcher.setattr(Path, "mkdir", fail)
        patcher.setattr(Path, "write_text", fail)
        patcher.setattr(Path, "write_bytes", fail)
        assert current_catalog_report_basis(config)["state"] == "current"
    stat = registry_path.stat()
    original = registry_path.read_bytes()
    changed = original.replace(b"wave: A", b"wave: B", 1)
    assert changed != original and len(changed) == len(original)
    registry_path.write_bytes(changed)
    os.utime(registry_path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert json.loads(config.stage_state_path.read_text())["benchmark"]["status"] == "complete"
    drifted = current_catalog_report_basis(config)
    assert drifted["state"] == "stale"
    assert drifted["reason"] == "benchmark_basis_or_output_drift"


def test_qc_evaluator_reprobes_selected_distribution_url(tmp_path, monkeypatch) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from polisyos.data_forge.domains.catalog.batch.qc import evaluate_qc

    response_state = {"status": 200}

    class ReachabilityHandler(BaseHTTPRequestHandler):
        def do_HEAD(self) -> None:
            self.send_response(response_state["status"])
            self.end_headers()

        def do_GET(self) -> None:
            self.send_response(response_state["status"])
            self.end_headers()

        def log_message(self, _format: str, *args: object) -> None:
            del _format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), ReachabilityHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        endpoint = f"http://127.0.0.1:{server.server_port}/dataset"
        config = _build_publish_receipt_fixture(
            tmp_path,
            monkeypatch,
            distribution_url=endpoint,
        )
        benchmark_payload = json.loads(config.benchmark_report_path.read_text(encoding="utf-8"))
        reachable = evaluate_qc(
            config,
            benchmark_report_payload=benchmark_payload,
        )
        assert reachable.metrics["url_sample_checked"] == 1
        assert reachable.metrics["url_sample_reachable_pct"] == 100.0

        response_state["status"] = 503
        unavailable = evaluate_qc(
            config,
            benchmark_report_payload=benchmark_payload,
        )
        assert unavailable.metrics["url_sample_checked"] == 1
        assert unavailable.metrics["url_sample_reachable_pct"] == 0.0
        reachable_check = next(
            check for check in reachable.checks if check.name == "url_sample_reachability_pct"
        )
        unavailable_check = next(
            check for check in unavailable.checks if check.name == "url_sample_reachability_pct"
        )
        assert reachable_check.passed is True
        assert unavailable_check.passed is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_private_profile_values_keep_publish_receipt_not_established(
    tmp_path: Path, monkeypatch
) -> None:
    from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry
    from polisyos.fabric.connectors.profiles.resolver import resolve_connection_config

    config = _build_publish_receipt_fixture(
        tmp_path,
        monkeypatch,
        profile_headers={"X-PolicyOS-Test": "fixture-only-header-a"},
    )
    profiles = SourceProfileRegistry.get_instance()
    saved_profile = profiles.get("worldbank_wdi")
    assert saved_profile is not None
    producer_signature = config.run_signature

    first = current_catalog_report_basis(config)
    assert first["state"] == "not_established"
    assert first["reason"] == "profile_private_inputs_unversioned"
    saved_stage = json.loads(config.stage_state_path.read_text(encoding="utf-8"))
    assert saved_stage["benchmark"]["status"] == "complete"
    saved_config = saved_stage["benchmark"]["input_basis"]["config"]["effective_producer_config"]
    assert saved_config["resolved_profile_input_coverage"]["profiles"] == {
        "worldbank_wdi": "excluded_present"
    }
    saved_stage_json = json.dumps(saved_stage)
    assert "fixture-only-header-a" not in saved_stage_json
    assert "fixture-only-header-b" not in saved_stage_json
    private_fingerprint_a = resolve_connection_config(saved_profile).source_profile_fingerprint
    assert private_fingerprint_a is not None
    assert private_fingerprint_a not in saved_stage_json

    changed_profile = saved_profile.model_copy(
        update={"headers": {"X-PolicyOS-Test": "fixture-only-header-b"}},
        deep=True,
    )
    profiles.register(changed_profile, override=True)
    private_fingerprint_b = resolve_connection_config(changed_profile).source_profile_fingerprint
    assert private_fingerprint_b is not None
    assert private_fingerprint_b != private_fingerprint_a
    assert config.run_signature == producer_signature

    second = current_catalog_report_basis(config)
    assert second["state"] == "not_established"
    assert second["reason"] == "profile_private_inputs_unversioned"
    assert (
        json.loads(config.stage_state_path.read_text(encoding="utf-8"))["benchmark"]["status"]
        == "complete"
    )

    # The actual resume gate must refuse this persisted receipt while private
    # profile inputs still leave its producer currentness not established.
    config.resume = True
    assert config.stage_state_path.is_file()
    assert _should_skip_stage(config, "benchmark") is False


def test_profile_input_coverage_binds_presence_without_persisting_values(
    monkeypatch, tmp_path: Path
) -> None:
    from polisyos.data_forge.domains.catalog.batch.config import (
        _capture_runtime_source_profile_snapshot,
        _producer_config_snapshot,
    )
    from polisyos.fabric.connectors.base import ConnectionConfig
    from polisyos.fabric.connectors.profiles.models import SourceProfile
    from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry

    profiles = SourceProfileRegistry()
    profile = SourceProfile(
        profile_id="fixture_profile",
        display_name="Fixture",
        connector_family="sdmx",
        base_url="https://example.test/source",
    )
    profiles.register(profile)
    monkeypatch.setattr(SourceProfileRegistry, "_instance", profiles)
    config = DatasetBatchConfig(snapshot_root=tmp_path / "snapshot")

    no_input_signature = config.run_signature
    no_input_snapshot = _producer_config_snapshot(config)
    assert no_input_snapshot["resolved_profile_input_coverage"] == {
        "schema_version": "policyos.catalog.profile_input_coverage.v1",
        "profiles": {"fixture_profile": "none"},
    }
    malformed_snapshot = {
        **no_input_snapshot,
        "resolved_profile_input_coverage": {
            "schema_version": "policyos.catalog.profile_input_coverage.v1",
            "profiles": {"fixture_profile": "unknown"},
        },
    }
    assert DatasetBatchConfig.from_producer_config_snapshot(malformed_snapshot) is None

    headerful = profile.model_copy(
        update={"headers": {"X-PolicyOS-Test": "fixture-only-header-value"}},
        deep=True,
    )
    profiles.register(headerful, override=True)
    live_snapshot_a = _capture_runtime_source_profile_snapshot()
    connection_a = live_snapshot_a.connection_configs["fixture_profile"]
    assert isinstance(connection_a, ConnectionConfig)
    assert connection_a.source_profile_fingerprint is not None
    headerful_signature = config.run_signature
    headerful_snapshot = _producer_config_snapshot(config)
    assert headerful_signature != no_input_signature
    assert (
        headerful_snapshot["resolved_profile_input_coverage"]["profiles"]["fixture_profile"]
        == "excluded_present"
    )
    persisted_snapshot_a = json.dumps(headerful_snapshot, sort_keys=True)
    assert "fixture-only-header-value" not in persisted_snapshot_a
    assert connection_a.source_profile_fingerprint not in persisted_snapshot_a

    changed_headerful = headerful.model_copy(
        update={"headers": {"X-PolicyOS-Test": "another-fixture-value"}},
        deep=True,
    )
    profiles.register(changed_headerful, override=True)
    live_snapshot_b = _capture_runtime_source_profile_snapshot()
    connection_b = live_snapshot_b.connection_configs["fixture_profile"]
    assert isinstance(connection_b, ConnectionConfig)
    assert connection_b.source_profile_fingerprint is not None
    assert connection_b.source_profile_fingerprint != connection_a.source_profile_fingerprint
    assert connection_b.cache_scope_fingerprint != connection_a.cache_scope_fingerprint
    assert config.run_signature == headerful_signature
    changed_snapshot = _producer_config_snapshot(config)
    assert changed_snapshot == headerful_snapshot
    persisted_snapshot_b = json.dumps(changed_snapshot, sort_keys=True)
    assert "fixture-only-header-value" not in persisted_snapshot_b
    assert "another-fixture-value" not in persisted_snapshot_b
    assert connection_a.source_profile_fingerprint not in persisted_snapshot_b
    assert connection_b.source_profile_fingerprint not in persisted_snapshot_b

    profiles.register(profile, override=True)
    assert config.run_signature == no_input_signature

    authful = profile.model_copy(update={"auth_policy": "bearer"}, deep=True)
    profiles.register(authful, override=True)
    auth_signature = config.run_signature
    auth_snapshot = _producer_config_snapshot(config)
    assert auth_signature != no_input_signature
    assert (
        auth_snapshot["resolved_profile_input_coverage"]["profiles"]["fixture_profile"]
        == "excluded_present"
    )
    profiles.register(profile, override=True)
    assert config.run_signature == no_input_signature

    from polisyos.data_forge.read_api.catalog import (
        parse_profile_input_coverage,
        profile_input_coverage_currentness,
    )

    assert profile_input_coverage_currentness(
        no_input_snapshot["resolved_profile_input_coverage"]
    ) == (
        "established",
        {"fixture_profile": "none"},
    )
    assert profile_input_coverage_currentness(
        headerful_snapshot["resolved_profile_input_coverage"]
    ) == (
        "not_established",
        {"fixture_profile": "excluded_present"},
    )
    assert profile_input_coverage_currentness(None, missing=True) == (
        "legacy_unknown",
        None,
    )
    assert parse_profile_input_coverage(None, missing=True) == ("legacy_unknown", None)
    assert parse_profile_input_coverage(
        {
            "schema_version": "policyos.catalog.profile_input_coverage.v1",
            "profiles": {"fixture_profile": "unexpected"},
        }
    ) == ("malformed", None)

    unpd = SourceProfile(
        profile_id="unpd_dataportal",
        display_name="Fixture UNPD",
        connector_family="unpd",
        base_url="https://example.test/unpd",
    )
    profiles = SourceProfileRegistry()
    profiles.register(unpd)
    monkeypatch.setattr(SourceProfileRegistry, "_instance", profiles)
    monkeypatch.delenv("POLISYOS_UNPD_API_TOKEN", raising=False)
    unpd_config = DatasetBatchConfig(snapshot_root=tmp_path / "unpd-snapshot")
    no_token_signature = unpd_config.run_signature
    monkeypatch.setenv("POLISYOS_UNPD_API_TOKEN", "fixture-only-env-token")
    token_snapshot = _producer_config_snapshot(unpd_config)
    assert (
        token_snapshot["resolved_profile_input_coverage"]["profiles"]["unpd_dataportal"]
        == "excluded_present"
    )
    assert unpd_config.run_signature != no_token_signature
    assert "fixture-only-env-token" not in repr(token_snapshot)


def test_profile_snapshot_is_the_same_basis_and_runtime_connection(
    monkeypatch, tmp_path: Path
) -> None:
    from polisyos.data_forge.domains.catalog.batch.config import (
        _runtime_profile_input_currentness,
        _runtime_source_profile_snapshot_scope,
    )
    from polisyos.data_forge.domains.catalog.batch.core_sources.api import (
        _legacy_serial_mode_enabled,
        _resolve_profile_config,
    )
    from polisyos.fabric.connectors.profiles.models import SourceProfile
    from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry

    profiles = SourceProfileRegistry()
    original = SourceProfile(
        profile_id="fixture_profile",
        display_name="Fixture",
        connector_family="sdmx",
        base_url="https://example.test/source",
    )
    profiles.register(original)
    monkeypatch.setattr(SourceProfileRegistry, "_instance", profiles)
    monkeypatch.delenv("POLISYOS_UNPD_API_TOKEN", raising=False)
    monkeypatch.setenv("POLISYOS_DATASET_LEGACY_SERIAL", "0")
    config = DatasetBatchConfig(snapshot_root=tmp_path / "snapshot")

    with _runtime_source_profile_snapshot_scope():
        initial_signature = config.run_signature
        assert _legacy_serial_mode_enabled() is False
        assert _resolve_profile_config("fixture_profile").headers == {}
        assert _runtime_profile_input_currentness() == (
            "established",
            {"fixture_profile": "none"},
        )

        # A registry replacement after capture must affect the next run, while
        # the active run keeps hashing and consuming its captured profile.
        changed = original.model_copy(
            update={"headers": {"X-PolicyOS-Test": "fixture-only-secret"}},
            deep=True,
        )
        profiles.register(changed, override=True)
        monkeypatch.setenv("POLISYOS_DATASET_LEGACY_SERIAL", "yes")
        assert config.run_signature == initial_signature
        assert _legacy_serial_mode_enabled() is False
        assert _resolve_profile_config("fixture_profile").headers == {}
        assert _runtime_profile_input_currentness() == (
            "established",
            {"fixture_profile": "none"},
        )

    assert config.run_signature != initial_signature
    assert _legacy_serial_mode_enabled() is True
    assert _resolve_profile_config("fixture_profile").headers == {
        "X-PolicyOS-Test": "fixture-only-secret"
    }
    assert _runtime_profile_input_currentness() == (
        "not_established",
        {"fixture_profile": "excluded_present"},
    )


def test_core_receipt_reconciliation_uses_one_profile_snapshot(monkeypatch, tmp_path: Path) -> None:
    from polisyos.data_forge.domains.catalog.batch.config import (
        _runtime_source_profile_snapshot_scope,
    )
    from polisyos.data_forge.domains.catalog.batch.core_sources.validators import (
        _current_core_output_receipt_state,
    )
    from polisyos.fabric.connectors.profiles.models import SourceProfile
    from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry

    profiles = SourceProfileRegistry()
    original = SourceProfile(
        profile_id="fixture_profile",
        display_name="Fixture",
        connector_family="sdmx",
        base_url="https://example.test/source",
    )
    profiles.register(original)
    monkeypatch.setattr(SourceProfileRegistry, "_instance", profiles)
    config = DatasetBatchConfig(snapshot_root=tmp_path / "snapshot")

    with _runtime_source_profile_snapshot_scope():
        initial_signature = config.run_signature
        profiles.register(
            original.model_copy(
                update={"headers": {"X-PolicyOS-Test": "fixture-only-secret"}},
                deep=True,
            ),
            override=True,
        )
        receipt_state = _current_core_output_receipt_state(config)
        assert receipt_state.live_profile_input_currentness == "established"
        assert receipt_state.live_profile_input_coverage == {"fixture_profile": "none"}
        assert receipt_state.live_profile_input_basis_identity == initial_signature

    receipt_state = _current_core_output_receipt_state(config)
    assert receipt_state.live_profile_input_currentness == "not_established"
    assert receipt_state.live_profile_input_coverage == {"fixture_profile": "excluded_present"}
    assert receipt_state.live_profile_input_basis_identity != initial_signature


def test_current_publish_reader_keeps_legacy_or_malformed_coverage_unknown(
    tmp_path: Path,
) -> None:
    from polisyos.data_forge.domains.catalog.batch.pipeline import (
        current_catalog_publish_receipt,
    )

    database_path = tmp_path / "datasets" / "graph" / "dataset_catalog.duckdb"
    stage_path = tmp_path / "datasets" / "manifests" / "stage_state.json"
    stage_path.parent.mkdir(parents=True)

    def write_publish_snapshot(config: dict[str, object]) -> None:
        stage_path.write_text(
            json.dumps(
                {
                    "publish": {
                        "status": "complete",
                        "input_basis": {"config": {"effective_producer_config": config}},
                    }
                }
            ),
            encoding="utf-8",
        )

    write_publish_snapshot({})
    legacy = current_catalog_publish_receipt(database_path)
    assert legacy["state"] == "not_established"
    assert legacy["profile_input_coverage_state"] == "legacy_unknown"

    write_publish_snapshot(
        {
            "resolved_profile_input_coverage": {
                "schema_version": "wrong",
                "profiles": {"fixture_profile": "none"},
            }
        }
    )
    malformed = current_catalog_publish_receipt(database_path)
    assert malformed["state"] == "not_established"
    assert malformed["profile_input_coverage_state"] == "malformed"
