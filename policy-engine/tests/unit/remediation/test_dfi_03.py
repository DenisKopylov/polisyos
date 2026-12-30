"""Behavioral witnesses for the DFI-03 batch-resume contract."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import types
from dataclasses import fields, replace
from pathlib import Path

import duckdb
import numpy as np
import pytest

from polisyos.data_forge.domains.catalog.batch import (
    embedder as catalog_embedder,
)
from polisyos.data_forge.domains.catalog.batch import (
    harvester as catalog_harvester,
)
from polisyos.data_forge.domains.catalog.batch import (
    normalizer as catalog_normalizer,
)
from polisyos.data_forge.domains.catalog.batch import (
    pipeline as catalog_pipeline,
)
from polisyos.data_forge.domains.catalog.batch import qc as catalog_qc
from polisyos.data_forge.domains.catalog.batch.checkpoints import (
    save_stage_state,
    stage_can_skip,
)
from polisyos.data_forge.domains.catalog.batch.config import DatasetBatchConfig
from polisyos.data_forge.domains.catalog.batch.pipeline import (
    _record_stage_completion,
    _should_skip_stage,
    _stage_input_basis,
    _stage_input_fingerprint,
    current_content_stage_receipt,
    run_content_stage_with_receipt,
    run_dataset_pipeline_sync,
)
from polisyos.data_forge.domains.catalog.batch.source_registry import SourceRegistry, SourceSpec
from polisyos.data_forge.kernel.embeddings import build_embedding_generation
from polisyos.data_forge.kernel.pipeline.manifests import write_raw_manifest, write_stage_manifest


def _restore_stat(path: Path, stat_result: os.stat_result) -> None:
    os.utime(path, ns=(stat_result.st_atime_ns, stat_result.st_mtime_ns))


def _save_state(config: DatasetBatchConfig, stage: str, outputs: list[Path]) -> None:
    del outputs
    _record_stage_completion(config, stage)


def _assert_current_alignment_review_basis(
    config: DatasetBatchConfig,
    *,
    dataset_id: str,
    raw_variable: str,
    evidence_prefix: str,
) -> list[tuple[str, str]]:
    """Recompute sidecar basis and unchanged producer evidence from real inputs."""
    from polisyos.data_forge.domains.catalog.batch.checkpoints import hash_payload
    from polisyos.data_forge.domains.catalog.batch.config import (
        _producer_config_snapshot,
        parse_profile_input_coverage,
    )
    from polisyos.data_forge.domains.catalog.batch.core_sources import api as core_api
    from polisyos.data_forge.domains.catalog.batch.core_sources import registry as core_registry

    with duckdb.connect(str(config.db_path), read_only=True) as connection:
        datasets = core_api._load_catalog_transport_datasets(connection, config)
        persisted = connection.execute(
            "SELECT canonical_var, evidence FROM ds_variable_alignments "
            "WHERE dataset_id = ? AND raw_variable = ? ORDER BY canonical_var",
            [dataset_id, raw_variable],
        ).fetchall()
        stored_basis = connection.execute(
            "SELECT basis_version, basis_json, basis_sha256 FROM ds_alignment_review_basis "
            "WHERE dataset_id = ? AND raw_variable = ?",
            [dataset_id, raw_variable],
        ).fetchone()
    selected = [dataset for dataset in datasets if dataset.catalog_dataset_id == dataset_id]
    assert len(selected) == 1
    dataset = selected[0]
    alignments = core_api._build_catalog_alignments(
        datasets,
        core_api._seed_alignments_path(),
    )
    group = sorted(
        (
            alignment
            for alignment in alignments
            if alignment.dataset_id == dataset_id and alignment.dataset_var == raw_variable
        ),
        key=lambda alignment: alignment.canonical_var,
    )
    assert group

    producer_config = _producer_config_snapshot(config)
    profile_coverage_value = producer_config.get("resolved_profile_input_coverage")
    coverage_state, profile_coverage = parse_profile_input_coverage(
        profile_coverage_value,
        missing="resolved_profile_input_coverage" not in producer_config,
    )
    assert coverage_state == "established"
    assert profile_coverage is not None
    assert profile_coverage.get(dataset.profile_id) == "none"
    material_identity = hash_payload({"producer_config": producer_config})
    basis_payload = {
        "version": core_registry._ALIGNMENT_REVIEW_BASIS_VERSION,
        "profile_material_input_identity": material_identity,
        "profile_input_coverage_state": "none",
        "selected_profile_id": dataset.profile_id,
        "selected_dataset": {item.name: getattr(dataset, item.name) for item in fields(dataset)},
        "alignment_group": [item.model_dump(mode="json") for item in group],
    }
    assert stored_basis is not None
    basis_record = core_registry._AlignmentReviewBasisRecord(
        dataset_id=dataset_id,
        raw_variable=raw_variable,
        basis_version=stored_basis[0],
        basis_json=stored_basis[1],
        basis_sha256=stored_basis[2],
    )
    assert core_registry._alignment_review_basis_record_is_valid(basis_record)
    assert json.loads(basis_record.basis_json) == json.loads(
        core_registry._canonical_alignment_review_basis_json(basis_payload)
    )
    expected = [(item.canonical_var, item.evidence) for item in group]
    assert persisted == expected
    assert all(evidence.startswith(evidence_prefix) for _, evidence in persisted)
    return persisted


def _stub_complete_harvest_receipt(
    monkeypatch: pytest.MonkeyPatch, config: DatasetBatchConfig
) -> None:
    selected = config.load_registry().enabled_sources(
        wave=config.wave,
        run_profile=config.run_profile,
    )
    names = [spec.name for spec in selected]
    outcomes = {name: {"status": "ok"} for name in names}
    monkeypatch.setattr(
        catalog_pipeline,
        "_harvest_stage_receipt",
        lambda _config: (names, outcomes, []),
    )


def _install_non_private_profile_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give resume tests a real, credential-free profile-input denominator."""
    from polisyos.fabric.connectors.profiles.models import SourceProfile
    from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry

    profiles = SourceProfileRegistry()
    profiles.register(
        SourceProfile(
            profile_id="worldbank_wdi",
            display_name="Fixture World Bank",
            connector_family="worldbank",
            base_url="https://example.test/worldbank",
        )
    )
    monkeypatch.setattr(SourceProfileRegistry, "_instance", profiles)


def _finite_harvest_fixture(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    *,
    payload_rows: int = 1,
) -> tuple[DatasetBatchConfig, list[tuple[str, int]]]:
    """Use the real finite harvest producer with a counted provider boundary."""
    _install_non_private_profile_registry(monkeypatch)
    registry_path = root / "registry.yaml"
    registry_path.write_text(
        "version: 1\nsources:\n"
        "  - name: worldbank\n"
        "    family: worldbank\n"
        "    wave: A\n"
        "    endpoint: https://example.test/first\n"
        "    connector_id: worldbank.wdi\n"
        "    profile_id: worldbank_wdi\n"
        "    execution_tier: transport_ready\n"
        "    run_lane: empirical\n"
        "    publish_blocking: true\n",
        encoding="utf-8",
    )
    config = DatasetBatchConfig(
        snapshot_root=root / "snapshot",
        registry_path=registry_path,
        stages=frozenset({"harvest"}),
        run_profile="prod_core_blocking",
        max_datasets_per_source=10,
        resume=True,
        resume_mode="smart",
    )
    calls: list[tuple[str, int]] = []

    async def controlled_harvest(endpoint: str, limit: int, _timeout: int) -> list[dict]:
        calls.append((endpoint, limit))
        return [
            {"id": f"item-{index}", "name": "fixture", "revision": len(calls)}
            for index in range(payload_rows)
        ]

    monkeypatch.setattr(catalog_harvester, "_harvest_worldbank", controlled_harvest)
    monkeypatch.setattr(catalog_harvester, "load_metrics_map", lambda _path: {})
    return config, calls


@pytest.mark.parametrize("count_owner", ["raw_manifest", "checkpoint", "outcome"])
@pytest.mark.parametrize(
    ("payload_rows", "invalid_count"),
    [(1, "garbage"), (1, -1), (0, False), (1, True), (1, 1.5), (1, "1"), (1, 1.0)],
)
def test_malformed_harvest_receipt_count_is_miss_and_reacquires(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    count_owner: str,
    payload_rows: int,
    invalid_count: object,
) -> None:
    config, calls = _finite_harvest_fixture(monkeypatch, tmp_path, payload_rows=payload_rows)
    run_dataset_pipeline_sync(config)
    assert len(calls) == 1
    assert catalog_pipeline._harvest_stage_receipt(config) is not None
    assert current_content_stage_receipt(config, "harvest") is not None
    assert _should_skip_stage(config, "harvest")
    stage_path = config.manifests_dir / "harvest.json"
    stage = json.loads(stage_path.read_text(encoding="utf-8"))
    outcome = stage["metrics"]["source_outcomes"]["worldbank"]
    if count_owner == "raw_manifest":
        changed_path = Path(outcome["manifest_path"])
        changed = json.loads(changed_path.read_text(encoding="utf-8"))
        changed["count"] = invalid_count
    elif count_owner == "checkpoint":
        changed_path = config.harvest_checkpoint_path
        changed = json.loads(changed_path.read_text(encoding="utf-8"))
        changed["worldbank"]["records_fetched"] = invalid_count
    else:
        changed_path = stage_path
        changed = stage
        outcome["records_fetched"] = invalid_count
    changed_path.write_text(json.dumps(changed), encoding="utf-8")

    assert catalog_pipeline._harvest_stage_receipt(config) is None
    assert not _should_skip_stage(config, "harvest")
    run_dataset_pipeline_sync(config)

    assert len(calls) == 2
    receipt = catalog_pipeline._harvest_stage_receipt(config)
    assert receipt is not None
    assert receipt[1]["worldbank"]["records_fetched"] == payload_rows
    assert current_content_stage_receipt(config, "harvest") is not None


@pytest.mark.parametrize("route", ["pipeline", "cli"])
@pytest.mark.parametrize(
    ("resume_mode", "change", "expected_calls"),
    [
        ("smart", "unchanged", 1),
        ("off", "unchanged", 2),
        ("smart", "endpoint", 2),
        ("smart", "limit", 2),
        ("smart", "missing_receipt", 2),
        ("smart", "malformed_receipt", 2),
    ],
)
def test_direct_harvest_cli_and_pipeline_share_current_resume_admission(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    route: str,
    resume_mode: str,
    change: str,
    expected_calls: int,
) -> None:
    from polisyos.data_forge.domains.catalog.batch import cli as catalog_cli

    config, calls = _finite_harvest_fixture(monkeypatch, tmp_path)
    run_dataset_pipeline_sync(config)
    assert len(calls) == 1
    assert current_content_stage_receipt(config, "harvest") is not None
    stage_path = config.manifests_dir / "harvest.json"
    stage = json.loads(stage_path.read_text(encoding="utf-8"))
    outcome = stage["metrics"]["source_outcomes"]["worldbank"]
    payload_path = Path(outcome["payload_path"])
    original_payload = payload_path.read_bytes()
    if change == "endpoint":
        assert config.registry_path is not None
        original_stat = config.registry_path.stat()
        config.registry_path.write_bytes(
            config.registry_path.read_bytes().replace(b"/first", b"/other")
        )
        _restore_stat(config.registry_path, original_stat)
    elif change == "limit":
        config.max_datasets_per_source = 11
    elif change == "missing_receipt":
        stage_path.unlink()
    elif change == "malformed_receipt":
        outcome["records_fetched"] = "garbage"
        stage_path.write_text(json.dumps(stage), encoding="utf-8")
    assert payload_path.read_bytes() == original_payload
    config.resume_mode = resume_mode

    if route == "pipeline":
        run_dataset_pipeline_sync(config)
    else:
        args = catalog_cli._build_parser().parse_args(
            [
                "harvest",
                "--snapshot-root",
                str(config.snapshot_root),
                "--registry-path",
                str(config.registry_path),
                "--run-profile",
                config.run_profile,
                "--country-scope",
                config.country_scope,
                "--max-datasets-per-source",
                str(config.max_datasets_per_source),
                "--resume",
                "--resume-mode",
                resume_mode,
            ]
        )
        asyncio.run(catalog_cli._run_single_stage(args, "harvest"))

    assert len(calls) == expected_calls
    assert current_content_stage_receipt(config, "harvest") is not None
    completed = json.loads(config.stage_state_path.read_text(encoding="utf-8"))
    assert set(completed) == {"harvest"}
    fresh_stage = json.loads(stage_path.read_text(encoding="utf-8"))
    fresh_outcome = fresh_stage["metrics"]["source_outcomes"]["worldbank"]
    fresh_payload = Path(fresh_outcome["payload_path"])
    payload_rows = [json.loads(line) for line in fresh_payload.read_text().splitlines()]
    assert payload_rows[0]["revision"] == expected_calls
    if change == "endpoint":
        assert calls[-1][0] == "https://example.test/other"
    if change == "limit":
        assert calls[-1][1] > calls[0][1]


def _create_empty_embedding_database(config: DatasetBatchConfig) -> None:
    with duckdb.connect(str(config.db_path)) as con:
        con.execute(
            "CREATE TABLE ds_datasets (id VARCHAR, title VARCHAR, description VARCHAR, "
            "keywords VARCHAR[], variables VARCHAR[])"
        )
        con.execute("CHECKPOINT")


class _MutableEncoderTokenizer:
    revision = 0

    def get_vocab(self) -> dict[str, int]:
        return {"<unk>": 0, f"revision-{self.revision}": 1}

    @property
    def special_tokens_map(self) -> dict[str, str]:
        return {"unk_token": "<unk>"}

    def get_added_vocab(self) -> dict[str, int]:
        return {}


class _MutableSentenceTransformer:
    asset_revision = 0

    def __init__(self, model_name: str, device: str | None = None) -> None:
        self.config = {"model_name": model_name, "revision": type(self).asset_revision}
        self.tokenizer = _MutableEncoderTokenizer()
        self.tokenizer.revision = type(self).asset_revision
        self.device = device

    def state_dict(self) -> dict[str, np.ndarray]:
        return {"encoder.weight": np.asarray([type(self).asset_revision, 1.0], dtype=np.float32)}

    def modules(self) -> list[_MutableSentenceTransformer]:
        return [self]

    def encode(
        self,
        texts: list[str],
        batch_size: int = 32,
        show_progress_bar: bool = False,
        normalize_embeddings: bool = True,
    ) -> np.ndarray:
        del batch_size, show_progress_bar, normalize_embeddings
        return np.tile(np.asarray([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32), (len(texts), 1))


def test_same_stat_changed_manifest_bytes_do_not_reuse_normalize_stage(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _install_non_private_profile_registry(monkeypatch)
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"normalize"}),
        resume=True,
    )
    _stub_complete_harvest_receipt(monkeypatch, config)
    manifest = config.raw_dir / "source" / "manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_bytes(b'{"row": 1}\n')
    config.normalized_dir.mkdir(parents=True, exist_ok=True)
    (config.normalized_dir / "records.jsonl").write_text("record\n", encoding="utf-8")
    _save_state(config, "normalize", [config.normalized_dir])

    assert _should_skip_stage(config, "normalize")
    previous_stat = manifest.stat()
    manifest.write_bytes(b'{"row": 2}\n')
    _restore_stat(manifest, previous_stat)

    assert not _should_skip_stage(config, "normalize")


def test_mtime_only_manifest_change_keeps_normalize_stage_reusable(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _install_non_private_profile_registry(monkeypatch)
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"normalize"}),
        resume=True,
    )
    _stub_complete_harvest_receipt(monkeypatch, config)
    manifest = config.raw_dir / "source" / "manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_bytes(b'{"row": 1}\n')
    config.normalized_dir.mkdir(parents=True, exist_ok=True)
    (config.normalized_dir / "records.jsonl").write_text("record\n", encoding="utf-8")
    _save_state(config, "normalize", [config.normalized_dir])

    original = manifest.stat()
    os.utime(manifest, ns=(original.st_atime_ns, original.st_mtime_ns + 1_000_000))

    assert _should_skip_stage(config, "normalize")


def test_harvest_resume_rejects_preflight_limit_change(monkeypatch, tmp_path) -> None:
    _install_non_private_profile_registry(monkeypatch)
    registry = SourceRegistry(
        version=1,
        sources=(
            SourceSpec(
                name="worldbank_fixture",
                family="worldbank",
                wave="A",
                endpoint="https://example.test/worldbank",
                execution_tier="transport_ready",
                run_lane="empirical",
                publish_blocking=True,
            ),
        ),
    )
    monkeypatch.setattr(DatasetBatchConfig, "load_registry", lambda _self: registry)
    monkeypatch.setattr(catalog_harvester, "load_metrics_map", lambda _path: {})
    limits: list[int] = []

    async def fake_worldbank(_endpoint: str, limit: int, _timeout: int) -> list[dict]:
        limits.append(limit)
        return []

    monkeypatch.setattr(catalog_harvester, "_harvest_worldbank", fake_worldbank)
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"harvest"}),
        run_profile="prod_full",
        max_datasets_per_source=100_000,
    )

    asyncio.run(catalog_harvester.harvest_sources(config))
    _record_stage_completion(config, "harvest")
    config.resume = True
    assert _should_skip_stage(config, "harvest")

    config.preflight_only = True
    assert not _should_skip_stage(config, "harvest")
    config.resume = False
    asyncio.run(catalog_harvester.harvest_sources(config))

    assert limits == [100_000, 300]


def test_embed_resume_rejects_changed_loaded_encoder_assets(monkeypatch, tmp_path) -> None:
    from polisyos.data_forge.kernel.embeddings import derive_encoder_identity

    _install_non_private_profile_registry(monkeypatch)
    _MutableSentenceTransformer.asset_revision = 0
    _MutableEncoderTokenizer.revision = 0
    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(SentenceTransformer=_MutableSentenceTransformer),
    )
    local_model = tmp_path / "cached-model"
    local_model.mkdir()
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"embed"}),
        resume=True,
        embedding_model=str(local_model),
        embedding_device="cpu",
        embedding_dimension=4,
    )
    config.db_path.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(config.db_path)) as con:
        con.execute(
            "CREATE TABLE ds_datasets (id VARCHAR, title VARCHAR, description VARCHAR, "
            "keywords VARCHAR[], variables VARCHAR[])"
        )
        con.execute("INSERT INTO ds_datasets VALUES ('ds-1', 'Title', 'Description', [], [])")
        con.execute("CHECKPOINT")

    catalog_embedder.run_embed(config)
    _record_stage_completion(config, "embed")
    saved_identity = derive_encoder_identity(_MutableSentenceTransformer(str(local_model)))
    assert _should_skip_stage(config, "embed")

    _MutableSentenceTransformer.asset_revision = 1
    _MutableEncoderTokenizer.revision = 1
    current_identity = derive_encoder_identity(_MutableSentenceTransformer(str(local_model)))
    assert current_identity.content_identity != saved_identity.content_identity
    assert not _should_skip_stage(config, "embed")


@pytest.mark.parametrize("stage", ["graph_load", "graph_index"])
def test_graph_resume_rejects_same_stat_changed_input(
    stage: str, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_non_private_profile_registry(monkeypatch)
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({stage}),
        resume=True,
    )
    input_path = config.merged_records_path if stage == "graph_load" else config.db_path
    input_path.parent.mkdir(parents=True, exist_ok=True)
    input_path.write_bytes(b"before\n")
    if stage == "graph_load":
        config.db_path.parent.mkdir(parents=True, exist_ok=True)
        config.db_path.write_bytes(b"graph\n")
    _record_stage_completion(config, stage)
    assert _should_skip_stage(config, stage)

    previous_stat = input_path.stat()
    input_path.write_bytes(b"after!\n")
    _restore_stat(input_path, previous_stat)

    assert not _should_skip_stage(config, stage)


def test_graph_receipts_bind_database_after_selected_downstream_writers(
    monkeypatch, tmp_path
) -> None:
    from polisyos.data_forge.domains.catalog.batch import graph_builder
    from polisyos.data_forge.domains.catalog.batch.core_sources import api as core_api

    _install_non_private_profile_registry(monkeypatch)
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"graph_load", "graph_index", "core_sources_ingest"}),
    )
    config.merged_records_path.parent.mkdir(parents=True, exist_ok=True)
    config.merged_records_path.write_text("input\n", encoding="utf-8")

    def load_graph(stage_config):
        stage_config.db_path.write_bytes(b"graph-load")
        return types.SimpleNamespace(datasets=1, distributions=0)

    def index_graph(stage_config):
        stage_config.db_path.write_bytes(b"graph-index")

    async def ingest_core(stage_config):
        stage_config.db_path.write_bytes(b"core-ingest")
        return types.SimpleNamespace(
            registry_datasets=0,
            variable_alignments=0,
            observations=0,
            observations_attempted=0,
            observations_inserted=0,
            observations_replaced=0,
            failures=0,
        )

    monkeypatch.setattr(graph_builder, "run_graph_load", load_graph)
    monkeypatch.setattr(graph_builder, "run_graph_index", index_graph)
    monkeypatch.setattr(core_api, "run_core_sources_ingest_async", ingest_core)

    run_dataset_pipeline_sync(config)
    assert config.db_path.read_bytes() == b"core-ingest"
    config.resume = True
    assert _should_skip_stage(config, "graph_load")
    assert _should_skip_stage(config, "graph_index")

    previous_stat = config.db_path.stat()
    config.db_path.write_bytes(b"CORE-INGEST")
    _restore_stat(config.db_path, previous_stat)

    assert not _should_skip_stage(config, "graph_load")
    assert not _should_skip_stage(config, "graph_index")


def test_pipeline_preserves_current_core_producer_progress_for_benchmark(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from datetime import UTC, datetime

    import pandas as pd

    from polisyos.data_forge.domains.catalog.batch.graph_builder import build_graph
    from polisyos.data_forge.domains.catalog.knowledge.types import (
        DatasetRecord,
        DistributionRecord,
    )
    from polisyos.fabric.connectors.base import DatasetCapabilitySnapshot
    from polisyos.fabric.connectors.sources.world_bank import WorldBankConnector

    _install_non_private_profile_registry(monkeypatch)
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
                "    connector_id: worldbank.wdi",
                "    profile_id: worldbank_wdi",
                "    enabled: true",
                "    execution_tier: transport_ready",
                "    run_lane: empirical",
                "    publish_blocking: true",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        registry_path=registry_path,
        stages=frozenset({"core_sources_ingest", "benchmark"}),
        run_profile="preflight_core",
        promoted_sources=("worldbank",),
        preflight_sources=("worldbank",),
        active_countries=("UA",),
        active_year_window=(2020, 2020),
        observation_mode="core",
        max_datasets_per_source=1,
    )
    record = DatasetRecord(
        id="wb-gdp",
        title="GDP per capita",
        description="GDP per capita",
        source="worldbank",
        source_portal="worldbank",
        dataset_id="NY.GDP.PCAP.PP.CD",
        source_dataset_id="NY.GDP.PCAP.PP.CD",
        execution_tier="transport_ready",
        update_frequency="annual",
        polisyos_metrics=["gdp_per_capita"],
        variables=["NY.GDP.PCAP.PP.CD"],
        preferred_distribution_id="dist-wb",
        distributions=[
            DistributionRecord(
                id="dist-wb",
                connector_type="worldbank.wdi",
                profile_id="worldbank_wdi",
                source_locator="NY.GDP.PCAP.PP.CD",
                parser_supported=True,
                machine_readable=True,
            )
        ],
    )
    build_graph(records=[record], db_path=config.db_path)

    async def _describe_dataset(
        _connector: WorldBankConnector, _handle: object, dataset_id: str
    ) -> DatasetCapabilitySnapshot:
        return DatasetCapabilitySnapshot(
            source="worldbank",
            dataset_id=dataset_id,
            resolved_dataset_id=dataset_id,
            last_checked_at=datetime.now(UTC),
        )

    fetch_state = {"fail": False, "calls": 0}

    async def _fetch_dataset(
        _connector: WorldBankConnector, _handle: object, _request: object
    ) -> object:
        fetch_state["calls"] += 1
        if fetch_state["fail"]:
            raise RuntimeError("fixture World Bank fetch failure")
        return type(
            "WorldBankFixtureResult",
            (),
            {"data": pd.DataFrame([{"country_code": "UA", "year": 2020, "value": 1.1}])},
        )()

    monkeypatch.setattr(WorldBankConnector, "describe_dataset", _describe_dataset)
    monkeypatch.setattr(WorldBankConnector, "fetch", _fetch_dataset)

    stats = run_dataset_pipeline_sync(config)

    assert stats.metrics["core_observations"] == 1
    state = json.loads(config.stage_state_path.read_text(encoding="utf-8"))["core_sources_ingest"]
    producer_manifest = json.loads(
        (config.manifests_dir / "core_sources_ingest.json").read_text(encoding="utf-8")
    )
    benchmark = json.loads(config.benchmark_report_path.read_text(encoding="utf-8"))

    assert producer_manifest["status"] == "ok"
    assert producer_manifest["metrics"]["completed_shards"] == 1
    assert state["metadata"]["publishable_core_complete"] is True
    assert state["metadata"]["publishable_core_pending"] == 0
    assert state["metadata"]["source_core_completion_pct"] == {"worldbank": 100.0}
    assert state["status"] == "complete"
    assert state.get("input_basis") is None
    assert state.get("output_inventory") is None
    assert benchmark["evaluation_mode"] == "full-ready"

    retry_config = DatasetBatchConfig(
        snapshot_root=tmp_path / "retry-snapshot",
        registry_path=registry_path,
        stages=frozenset({"core_sources_ingest", "benchmark"}),
        run_profile="preflight_core",
        promoted_sources=("worldbank",),
        preflight_sources=("worldbank",),
        active_countries=("UA",),
        active_year_window=(2020, 2020),
        observation_mode="core",
        max_datasets_per_source=1,
        resume=True,
        resume_mode="force",
    )
    build_graph(records=[record], db_path=retry_config.db_path)
    retry_config.stage_state_path.parent.mkdir(parents=True, exist_ok=True)
    retry_config.stage_state_path.write_text(
        json.dumps({"core_sources_ingest": state}), encoding="utf-8"
    )

    fetch_state["fail"] = True
    failed_stats = run_dataset_pipeline_sync(retry_config)
    failed_state = json.loads(retry_config.stage_state_path.read_text(encoding="utf-8"))[
        "core_sources_ingest"
    ]
    failed_manifest = json.loads(
        (retry_config.manifests_dir / "core_sources_ingest.json").read_text(encoding="utf-8")
    )
    deferred_shards = json.loads(
        (retry_config.manifests_dir / "deferred_observation_plans.json").read_text(encoding="utf-8")
    )
    failed_benchmark = json.loads(retry_config.benchmark_report_path.read_text(encoding="utf-8"))
    failed_checkpoint = json.loads(
        retry_config.observation_ingest_checkpoint_path.read_text(encoding="utf-8")
    )
    with duckdb.connect(str(retry_config.db_path), read_only=True) as con:
        failed_observation_count = con.execute(
            "SELECT count(*) FROM ds_observations WHERE dataset_id = 'wb-gdp'"
        ).fetchone()[0]

    successful_shards = json.loads(
        (config.manifests_dir / "completed_observation_shards.json").read_text(encoding="utf-8")
    )
    assert failed_stats.metrics["core_failures"] == 1
    assert failed_manifest["status"] == "warning"
    assert failed_state["status"] == "warning"
    assert failed_state["metadata"]["publishable_core_complete"] is False
    assert failed_state["metadata"]["publishable_core_pending"] == 1
    assert failed_state["metadata"]["source_core_completion_pct"] == {"worldbank": 0.0}
    assert failed_state["metadata"]["subphases"]["publishable_core"] == {
        "status": "running",
        "remaining": 1,
    }
    assert deferred_shards[0]["shard_id"] == successful_shards[0]["shard_id"]
    assert failed_checkpoint["deferred"][deferred_shards[0]["shard_id"]]["status"] == "deferred"
    assert deferred_shards[0]["shard_id"] not in failed_checkpoint["completed"]
    assert failed_observation_count == 0
    assert failed_benchmark["evaluation_mode"] == "partial-eval"

    fetch_state["fail"] = False
    retried_stats = run_dataset_pipeline_sync(retry_config)
    retried_state = json.loads(retry_config.stage_state_path.read_text(encoding="utf-8"))[
        "core_sources_ingest"
    ]
    retried_shards = json.loads(
        (retry_config.manifests_dir / "completed_observation_shards.json").read_text(
            encoding="utf-8"
        )
    )
    retried_benchmark = json.loads(retry_config.benchmark_report_path.read_text(encoding="utf-8"))
    retried_checkpoint = json.loads(
        retry_config.observation_ingest_checkpoint_path.read_text(encoding="utf-8")
    )
    with duckdb.connect(str(retry_config.db_path), read_only=True) as con:
        persisted_observations = con.execute(
            "SELECT dataset_id, raw_variable, country_code, year, value "
            "FROM ds_observations WHERE dataset_id = 'wb-gdp'"
        ).fetchall()

    assert retried_stats.metrics["core_failures"] == 0
    assert retried_state["status"] == "complete"
    assert retried_state["metadata"]["publishable_core_complete"] is True
    assert retried_state["metadata"]["publishable_core_pending"] == 0
    assert retried_shards[0]["shard_id"] == deferred_shards[0]["shard_id"]
    assert (
        retried_checkpoint["completed"][retried_shards[0]["shard_id"]]["status"]
        == "complete_with_rows"
    )
    assert retried_shards[0]["shard_id"] not in retried_checkpoint["deferred"]
    assert persisted_observations == [("wb-gdp", "NY.GDP.PCAP.PP.CD", "UA", 2020, 1.1)]
    assert retried_benchmark["evaluation_mode"] == "full-ready"

    calls_before_valid_resume = fetch_state["calls"]
    valid_resume_stats = run_dataset_pipeline_sync(retry_config)
    valid_resume_benchmark = json.loads(
        retry_config.benchmark_report_path.read_text(encoding="utf-8")
    )
    assert fetch_state["calls"] == calls_before_valid_resume
    assert valid_resume_stats.metrics["core_failures"] == 0
    assert valid_resume_benchmark["evaluation_mode"] == "full-ready"

    completed_checkpoint = json.loads(
        retry_config.observation_ingest_checkpoint_path.read_text(encoding="utf-8")
    )
    completed_shard_id = retried_shards[0]["shard_id"]
    stale_checkpoint = json.loads(json.dumps(completed_checkpoint))
    stale_result = stale_checkpoint["completed"].pop(completed_shard_id)
    stale_checkpoint["deferred"][completed_shard_id] = {
        **stale_result,
        "status": "deferred",
    }
    retry_config.observation_ingest_checkpoint_path.write_text(
        json.dumps(stale_checkpoint), encoding="utf-8"
    )

    from polisyos.data_forge.domains.catalog.batch.benchmark import run_benchmark

    run_benchmark(retry_config)
    marker_only_report = json.loads(retry_config.benchmark_report_path.read_text(encoding="utf-8"))
    assert marker_only_report["evaluation_mode"] == "partial-eval"
    assert marker_only_report["metrics"]["benchmark_partial_eval"] == 1

    retry_config.observation_ingest_checkpoint_path.write_text(
        json.dumps(completed_checkpoint), encoding="utf-8"
    )
    with duckdb.connect(str(retry_config.db_path)) as con:
        con.execute("DELETE FROM ds_observations WHERE dataset_id = 'wb-gdp'")
        con.execute("CHECKPOINT")

    prior_green_stage = json.loads(retry_config.stage_state_path.read_text(encoding="utf-8"))[
        "core_sources_ingest"
    ]
    assert prior_green_stage["status"] == "complete"
    assert prior_green_stage["metadata"]["core_output_receipt"] is not None
    removed_output_benchmark = run_benchmark(retry_config)
    removed_output_report = json.loads(
        retry_config.benchmark_report_path.read_text(encoding="utf-8")
    )
    assert removed_output_benchmark.metrics["benchmark_partial_eval"] == 1
    assert removed_output_report["evaluation_mode"] == "partial-eval"

    before_missing_output_retry = fetch_state["calls"]
    fetch_state["fail"] = True
    missing_output_stats = run_dataset_pipeline_sync(retry_config)
    missing_output_state = json.loads(retry_config.stage_state_path.read_text(encoding="utf-8"))[
        "core_sources_ingest"
    ]
    missing_output_benchmark = json.loads(
        retry_config.benchmark_report_path.read_text(encoding="utf-8")
    )
    with duckdb.connect(str(retry_config.db_path), read_only=True) as con:
        missing_output_rows = con.execute(
            "SELECT count(*) FROM ds_observations WHERE dataset_id = 'wb-gdp'"
        ).fetchone()[0]

    assert fetch_state["calls"] == before_missing_output_retry + 1
    assert missing_output_stats.metrics["core_failures"] == 1
    assert missing_output_state["status"] == "warning"
    assert missing_output_state["metadata"]["publishable_core_complete"] is False
    assert missing_output_rows == 0
    assert missing_output_benchmark["evaluation_mode"] == "partial-eval"

    fetch_state["fail"] = False
    repaired_stats = run_dataset_pipeline_sync(retry_config)
    repaired_benchmark = json.loads(retry_config.benchmark_report_path.read_text(encoding="utf-8"))
    with duckdb.connect(str(retry_config.db_path), read_only=True) as con:
        repaired_rows = con.execute(
            "SELECT dataset_id, raw_variable, country_code, year, value "
            "FROM ds_observations WHERE dataset_id = 'wb-gdp'"
        ).fetchall()

    assert repaired_stats.metrics["core_failures"] == 0
    assert fetch_state["calls"] == before_missing_output_retry + 2
    assert repaired_rows == [("wb-gdp", "NY.GDP.PCAP.PP.CD", "UA", 2020, 1.1)]
    assert repaired_benchmark["evaluation_mode"] == "full-ready"

    with duckdb.connect(str(retry_config.db_path)) as con:
        con.execute(
            "UPDATE ds_variable_alignments SET confidence = confidence + 0.01 "
            "WHERE dataset_id = 'wb-gdp'"
        )
        con.execute("CHECKPOINT")

    altered_alignment_benchmark = run_benchmark(retry_config)
    altered_alignment_report = json.loads(
        retry_config.benchmark_report_path.read_text(encoding="utf-8")
    )
    assert altered_alignment_benchmark.metrics["benchmark_partial_eval"] == 1
    assert altered_alignment_report["evaluation_mode"] == "partial-eval"

    before_alignment_retry = fetch_state["calls"]
    fetch_state["fail"] = True
    altered_alignment_retry = run_dataset_pipeline_sync(retry_config)
    assert fetch_state["calls"] == before_alignment_retry + 1
    assert altered_alignment_retry.metrics["core_failures"] == 1

    calls_before_changed_plan = fetch_state["calls"]
    fetch_state["fail"] = False
    with duckdb.connect(str(retry_config.db_path)) as con:
        con.execute("UPDATE ds_datasets SET title = 'Changed plan input' WHERE id = 'wb-gdp'")
        con.execute("CHECKPOINT")
    changed_plan_stats = run_dataset_pipeline_sync(retry_config)
    changed_plan_benchmark = json.loads(
        retry_config.benchmark_report_path.read_text(encoding="utf-8")
    )
    assert fetch_state["calls"] == calls_before_changed_plan + 1
    assert changed_plan_stats.metrics["core_failures"] == 0
    assert changed_plan_benchmark["evaluation_mode"] == "full-ready"

    checkpoint_for_cache = json.loads(
        retry_config.observation_ingest_checkpoint_path.read_text(encoding="utf-8")
    )
    complete_for_cache = next(iter(checkpoint_for_cache["completed"]))
    deferred_for_cache = json.loads(json.dumps(checkpoint_for_cache))
    deferred_result = deferred_for_cache["completed"].pop(complete_for_cache)
    deferred_for_cache["deferred"][complete_for_cache] = {
        **deferred_result,
        "status": "deferred",
    }
    stage_state_before_cache_probe = retry_config.stage_state_path.read_bytes()
    benchmark_before_cache_probe = retry_config.benchmark_report_path.read_bytes()
    calls_before_cache_probe = fetch_state["calls"]
    retry_config.observation_ingest_checkpoint_path.write_text(
        json.dumps(deferred_for_cache), encoding="utf-8"
    )
    assert retry_config.stage_state_path.read_bytes() == stage_state_before_cache_probe
    assert retry_config.benchmark_report_path.read_bytes() == benchmark_before_cache_probe

    benchmark_only = replace(retry_config, stages=frozenset({"benchmark"}))
    cached_benchmark_stats = run_dataset_pipeline_sync(benchmark_only)
    cached_benchmark_report = json.loads(
        retry_config.benchmark_report_path.read_text(encoding="utf-8")
    )
    assert "benchmark" not in cached_benchmark_stats.skipped_stages
    assert cached_benchmark_stats.metrics["benchmark_partial_eval"] == 1
    assert cached_benchmark_report["evaluation_mode"] == "partial-eval"
    assert fetch_state["calls"] == calls_before_cache_probe
    partial_benchmark_receipt = current_content_stage_receipt(benchmark_only, "benchmark")
    assert partial_benchmark_receipt is not None
    benchmark_basis_config = partial_benchmark_receipt["input_basis"]["config"]
    core_receipt_basis_state = benchmark_basis_config["core_output_receipt_state"]
    assert core_receipt_basis_state["expected"] is True
    assert core_receipt_basis_state["matches_checkpoint_and_stage"] is False
    assert isinstance(core_receipt_basis_state["recomputed_receipt_digest"], str)

    repeated_benchmark_stats = run_dataset_pipeline_sync(benchmark_only)
    assert "benchmark" not in repeated_benchmark_stats.skipped_stages
    assert repeated_benchmark_stats.metrics["benchmark_partial_eval"] == 1


def test_core_sources_ingest_is_not_resumed_without_bound_fetch_receipt(tmp_path) -> None:
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"core_sources_ingest"}),
        resume=True,
    )
    config.db_path.parent.mkdir(parents=True, exist_ok=True)
    config.db_path.write_bytes(b"existing catalog database")
    config.manifests_dir.mkdir(parents=True, exist_ok=True)
    (config.manifests_dir / "core_sources_ingest.json").write_text("{}", encoding="utf-8")
    _record_stage_completion(config, "core_sources_ingest")

    assert not _should_skip_stage(config, "core_sources_ingest")


def test_core_sources_run_signature_changes_with_producer_limit(tmp_path) -> None:
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        max_datasets_per_source=100_000,
    )
    full_signature = config.run_signature

    config.max_datasets_per_source = 50

    assert config.run_signature != full_signature


def test_core_sources_run_signature_changes_with_registry_content(tmp_path) -> None:
    registry_path = tmp_path / "registry.yaml"
    registry_path.write_text("version: 1\nsources: []\n", encoding="utf-8")
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        registry_path=registry_path,
    )
    original_signature = config.run_signature

    registry_path.write_text("version: 2\nsources: []\n", encoding="utf-8")

    assert config.run_signature != original_signature


def _write_benchmark_outputs(config: DatasetBatchConfig) -> None:
    catalog_pipeline.write_json(config.benchmark_report_path, {"metrics": {}})
    write_stage_manifest(
        manifest_path=config.manifests_dir / "benchmark.json",
        stage="benchmark",
        status="ok",
        artifacts=[config.benchmark_report_path],
    )


def test_benchmark_resume_requires_current_core_ingest_receipt(monkeypatch, tmp_path) -> None:
    _install_non_private_profile_registry(monkeypatch)
    monkeypatch.setattr(
        DatasetBatchConfig,
        "load_registry",
        lambda _self: SourceRegistry(version=1, sources=()),
    )
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"benchmark"}),
        resume=True,
    )
    _write_benchmark_outputs(config)
    _record_stage_completion(config, "benchmark")
    assert _should_skip_stage(config, "benchmark")

    catalog_pipeline.write_json(
        config.stage_state_path,
        {
            "core_sources_ingest": {
                "status": "running",
                "metadata": {"publishable_core_pending": 1},
            }
        },
    )
    _record_stage_completion(config, "benchmark")
    assert not _should_skip_stage(config, "benchmark")

    catalog_pipeline.write_json(
        config.stage_state_path,
        {
            "core_sources_ingest": {
                "status": "complete",
                "metadata": {"publishable_core_pending": 0},
            },
            "benchmark": json.loads(config.stage_state_path.read_text(encoding="utf-8"))[
                "benchmark"
            ],
        },
    )
    _record_stage_completion(config, "benchmark")

    assert not _should_skip_stage(config, "benchmark")


def test_benchmark_resume_rejects_bulk_equivalence_manifest_change(monkeypatch, tmp_path) -> None:
    _install_non_private_profile_registry(monkeypatch)
    monkeypatch.setattr(
        DatasetBatchConfig,
        "load_registry",
        lambda _self: SourceRegistry(version=1, sources=()),
    )
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"benchmark"}),
        resume=True,
    )
    _write_benchmark_outputs(config)
    manifest = config.manifests_dir / "observations" / "bulk_equivalence" / "fixture.json"
    catalog_pipeline.write_json(manifest, {"source": "fixture", "mismatches": 0})
    _record_stage_completion(config, "benchmark")
    assert _should_skip_stage(config, "benchmark")

    stage_manifest = config.manifests_dir / "benchmark.json"
    saved_manifest = stage_manifest.read_bytes()
    stage_manifest.unlink()
    assert not _should_skip_stage(config, "benchmark")
    assert current_content_stage_receipt(config, "benchmark") is None
    stage_manifest.write_bytes(saved_manifest)
    assert _should_skip_stage(config, "benchmark")

    catalog_pipeline.write_json(manifest, {"source": "fixture", "mismatches": 1})

    assert not _should_skip_stage(config, "benchmark")


def test_benchmark_resume_rejects_unselected_raw_source_change(monkeypatch, tmp_path) -> None:
    _install_non_private_profile_registry(monkeypatch)
    registry = SourceRegistry(
        version=1,
        sources=(
            SourceSpec(
                name="blocking_source",
                family="worldbank",
                wave="A",
                endpoint="https://example.test/source",
                execution_tier="transport_ready",
                run_lane="empirical",
                publish_blocking=True,
            ),
        ),
    )
    monkeypatch.setattr(DatasetBatchConfig, "load_registry", lambda _self: registry)
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"benchmark"}),
        resume=True,
    )
    _write_benchmark_outputs(config)
    payload = config.raw_dir / "blocking_source" / "snapshot" / "payload.jsonl"
    manifest = payload.with_name("manifest.json")
    payload.parent.mkdir(parents=True, exist_ok=True)
    payload.write_text('{"id":"a"}\n', encoding="utf-8")
    catalog_pipeline.write_json(manifest, {"source": "blocking_source", "count": 1})
    _record_stage_completion(config, "benchmark")
    assert _should_skip_stage(config, "benchmark")

    previous_stat = payload.stat()
    payload.write_text('{"id":"b"}\n', encoding="utf-8")
    _restore_stat(payload, previous_stat)

    assert not _should_skip_stage(config, "benchmark")


def test_qc_resume_rejects_selected_previous_snapshot_payload_change(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        DatasetBatchConfig,
        "load_registry",
        lambda _self: SourceRegistry(version=1, sources=()),
    )
    previous_root = tmp_path / "2026-10-01"
    current_root = tmp_path / "2026-10-06"
    config = DatasetBatchConfig(
        snapshot_root=current_root,
        stages=frozenset({"qc"}),
        resume=True,
    )
    config.qc_report_path.parent.mkdir(parents=True, exist_ok=True)
    config.qc_report_path.write_text("{}", encoding="utf-8")
    previous_payload = (
        previous_root / "datasets" / "raw" / "source" / "2026-10-01" / "payload.jsonl"
    )
    previous_manifest = previous_payload.with_name("manifest.json")
    previous_payload.parent.mkdir(parents=True, exist_ok=True)
    previous_payload.write_bytes(b"a\nb\n")
    catalog_pipeline.write_json(
        previous_manifest,
        {"source": "source", "payload": str(previous_payload), "count": 2},
    )
    _record_stage_completion(config, "qc")
    before = _stage_input_basis(config, "qc")
    assert not _should_skip_stage(config, "qc")

    previous_stat = previous_payload.stat()
    previous_payload.write_bytes(b"abcd")
    _restore_stat(previous_payload, previous_stat)

    after = _stage_input_basis(config, "qc")
    assert before["basis_digest"] != after["basis_digest"]
    assert not _should_skip_stage(config, "qc")


def test_changed_output_bytes_do_not_reuse_merge_stage(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_non_private_profile_registry(monkeypatch)
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"merge_dedup"}),
        resume=True,
    )
    normalized = config.normalized_dir / "records.jsonl"
    normalized.parent.mkdir(parents=True, exist_ok=True)
    normalized.write_text("input\n", encoding="utf-8")
    output = config.merged_records_path
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("output\n", encoding="utf-8")
    config.duplicates_report_path.write_text("dedup_key,kept_id,dropped_id\n", encoding="utf-8")
    _save_state(config, "merge_dedup", [output])

    assert _should_skip_stage(config, "merge_dedup")
    previous_stat = output.stat()
    output.write_text("mutput\n", encoding="utf-8")
    _restore_stat(output, previous_stat)

    assert not _should_skip_stage(config, "merge_dedup")


def test_legacy_directory_state_without_output_inventory_is_cache_miss(tmp_path) -> None:
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"normalize"}),
        resume=True,
    )
    manifest = config.raw_dir / "source" / "manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("{}\n", encoding="utf-8")
    config.normalized_dir.mkdir(parents=True, exist_ok=True)
    config.stage_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.stage_state_path.write_text(
        json.dumps(
            {
                "normalize": {
                    "status": "complete",
                    "input_fingerprint": _stage_input_fingerprint(config, "normalize"),
                    "outputs": [str(config.normalized_dir)],
                    "metadata": {},
                }
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )

    assert not _should_skip_stage(config, "normalize")


def test_empty_normalize_output_directory_is_not_reusable(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"normalize"}),
        resume=True,
    )
    _stub_complete_harvest_receipt(monkeypatch, config)
    manifest = config.raw_dir / "source" / "manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("{}\n", encoding="utf-8")
    _record_stage_completion(config, "normalize")

    assert not _should_skip_stage(config, "normalize")


def test_explicit_empty_required_outputs_do_not_fallback_to_recorded_outputs(tmp_path) -> None:
    state_path = tmp_path / "state.json"
    output = tmp_path / "output.txt"
    output.write_text("published\n", encoding="utf-8")
    save_stage_state(
        state_path,
        stage="fixture",
        status="complete",
        input_fingerprint="fixture-input",
        outputs=[output],
    )

    assert not stage_can_skip(
        state_path,
        stage="fixture",
        input_fingerprint="fixture-input",
        required_outputs=[],
    )


def test_content_stage_recompute_disables_inner_resume_checkpoint(monkeypatch, tmp_path) -> None:
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"normalize"}),
        resume=True,
    )
    _stub_complete_harvest_receipt(monkeypatch, config)
    observed_resume: list[bool] = []

    def fake_normalize(stage_config) -> dict[str, int]:
        observed_resume.append(stage_config.resume)
        return {}

    monkeypatch.setattr(catalog_normalizer, "normalize_raw_sources", fake_normalize)
    run_dataset_pipeline_sync(config)

    assert observed_resume == [False]


def test_publish_receipt_binds_full_registry_bytes_and_selected_source_contract(
    tmp_path: Path,
) -> None:
    registry_path = tmp_path / "registry.yaml"

    def _write_registry(endpoint: str) -> None:
        registry_path.write_text(
            "\n".join(
                [
                    "version: 1",
                    "sources:",
                    "  - name: source_a",
                    "    family: worldbank",
                    "    wave: A",
                    f"    endpoint: {endpoint}",
                    "    enabled: true",
                    "    execution_tier: transport_ready",
                    "    run_lane: empirical",
                    "    publish_blocking: true",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

    _write_registry("https://example.test/a")
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"publish"}),
        registry_path=registry_path,
        run_profile="prod_core_blocking",
    )
    for path in (
        config.db_path,
        config.merged_records_path,
        config.duplicates_report_path,
        config.benchmark_report_path,
        config.qc_report_path,
        config.publish_manifest_path,
        config.consumer_readiness_path,
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture\n", encoding="utf-8")
    write_stage_manifest(
        manifest_path=config.manifests_dir / "publish.json",
        stage="publish",
        status="ok",
        artifacts=[config.publish_manifest_path],
    )
    _record_stage_completion(config, "publish")
    receipt = current_content_stage_receipt(config, "publish")
    assert receipt is not None
    basis = receipt["input_basis"]
    assert isinstance(basis, dict)
    assert "source_registry" in basis["inputs"]
    assert basis["config"]["selected_sources"][0]["name"] == "source_a"

    prior_stat = registry_path.stat()
    _write_registry("https://example.test/changed")
    os.utime(registry_path, ns=(prior_stat.st_atime_ns, prior_stat.st_mtime_ns))
    assert current_content_stage_receipt(config, "publish") is None
    assert not _should_skip_stage(config, "publish")


def test_publish_receipt_requires_all_published_outputs(tmp_path: Path) -> None:
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"publish"}),
    )
    for path in (
        config.db_path,
        config.merged_records_path,
        config.duplicates_report_path,
        config.benchmark_report_path,
        config.qc_report_path,
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture\n", encoding="utf-8")

    _record_stage_completion(config, "publish")

    assert current_content_stage_receipt(config, "publish") is None


def test_standalone_content_receipt_requires_stable_inputs_and_real_outputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    registry_path = tmp_path / "registry.yaml"

    def write_registry(endpoint: str) -> None:
        registry_path.write_text(
            "\n".join(
                [
                    "version: 1",
                    "sources:",
                    "  - name: source_a",
                    "    family: worldbank",
                    "    wave: A",
                    f"    endpoint: {endpoint}",
                    "    enabled: true",
                    "    execution_tier: transport_ready",
                    "    run_lane: empirical",
                    "    publish_blocking: true",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

    write_registry("https://example.test/a")
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"qc"}),
        registry_path=registry_path,
        run_profile="prod_core_blocking",
    )
    raw_dir = config.raw_dir / "source_a" / "20261006T000000Z"
    raw_dir.mkdir(parents=True)
    payload = raw_dir / "payload.jsonl"
    payload.write_text('{"id":"fixture"}\n', encoding="utf-8")
    write_raw_manifest(
        manifest_path=raw_dir / "manifest.json",
        source="source_a",
        endpoint="https://example.test/a",
        payload_path=payload,
        count=1,
    )
    config.merged_records_path.parent.mkdir(parents=True, exist_ok=True)
    config.merged_records_path.write_text(
        '{"title":"Dataset","description":"Description"}\n', encoding="utf-8"
    )
    connection = duckdb.connect(str(config.db_path))
    connection.execute("CREATE TABLE ds_distributions (url VARCHAR)")
    connection.execute("CHECKPOINT")
    connection.close()

    result = run_content_stage_with_receipt(config, "qc")
    assert result.passed is True
    assert config.qc_report_path.exists()
    assert current_content_stage_receipt(config, "qc") is not None

    config.stage_state_path.unlink()

    def mutate_registry_during_real_qc(_config: DatasetBatchConfig) -> bool:
        write_registry("https://example.test/changed")
        return True

    monkeypatch.setattr(catalog_qc, "_is_smoke_like_run", mutate_registry_during_real_qc)
    with pytest.raises(RuntimeError, match="inputs changed while its producer was running"):
        run_content_stage_with_receipt(config, "qc")
    assert current_content_stage_receipt(config, "qc") is None


@pytest.mark.parametrize(
    ("artifact_name", "changed_bytes"),
    [
        (
            "merged_records_path",
            b'{"source":"source_a","title":"Changed","description":"Description"}\n',
        ),
        (
            "duplicates_report_path",
            b"source,kept_id,dropped_id\nsource_a,1,2\n",
        ),
    ],
)
def test_real_qc_receipt_binds_shared_merged_and_duplicate_inputs(
    tmp_path: Path,
    artifact_name: str,
    changed_bytes: bytes,
) -> None:
    registry_path = tmp_path / "registry.yaml"
    registry_path.write_text(
        "\n".join(
            [
                "version: 1",
                "sources:",
                "  - name: source_a",
                "    family: worldbank",
                "    wave: A",
                "    endpoint: https://example.test/a",
                "    enabled: true",
                "    execution_tier: transport_ready",
                "    run_lane: empirical",
                "    publish_blocking: true",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"qc"}),
        registry_path=registry_path,
        run_profile="prod_core_blocking",
    )
    raw_dir = config.raw_dir / "source_a" / "20261006T000000Z"
    raw_dir.mkdir(parents=True)
    payload = raw_dir / "payload.jsonl"
    payload.write_text('{"id":"fixture"}\n', encoding="utf-8")
    write_raw_manifest(
        manifest_path=raw_dir / "manifest.json",
        source="source_a",
        endpoint="https://example.test/a",
        payload_path=payload,
        count=1,
    )
    config.merged_records_path.parent.mkdir(parents=True, exist_ok=True)
    config.merged_records_path.write_bytes(
        b'{"source":"source_a","title":"Dataset","description":"Description"}\n'
    )
    config.duplicates_report_path.write_bytes(b"source,kept_id,dropped_id\n")
    with duckdb.connect(str(config.db_path)) as connection:
        connection.execute("CREATE TABLE ds_distributions (url VARCHAR)")
        connection.execute("CHECKPOINT")

    for stage in ("benchmark", "qc", "publish"):
        basis = _stage_input_basis(config, stage)
        for input_name, path in (
            ("merged_records", config.merged_records_path),
            ("duplicates_report", config.duplicates_report_path),
        ):
            input_spec = basis["inputs"][input_name]
            assert isinstance(input_spec, dict)
            records = input_spec["records"]
            assert isinstance(records, list)
            assert any(
                isinstance(record, dict) and record.get("path") == str(path.resolve())
                for record in records
            )

    result = run_content_stage_with_receipt(config, "qc")
    assert result.passed is True
    receipt = current_content_stage_receipt(config, "qc")
    assert receipt is not None

    artifact = getattr(config, artifact_name)
    previous_stat = artifact.stat()
    artifact.write_bytes(changed_bytes)
    _restore_stat(artifact, previous_stat)

    assert current_content_stage_receipt(config, "qc") is None


def test_selected_empty_generation_is_reused_without_reencoding(monkeypatch, tmp_path) -> None:
    _install_non_private_profile_registry(monkeypatch)
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"embed"}),
        resume=True,
        embedding_model="fixture-model",
        embedding_dimension=4,
    )
    _create_empty_embedding_database(config)
    assert build_embedding_generation(
        rows=[],
        index_dir=config.index_dir,
        embedding_model="fixture-model",
        embedding_device="cpu",
        embedding_dimension=4,
    ) == (0, 4)
    _record_stage_completion(config, "embed")

    def fail_if_reembedded(*_args, **_kwargs):
        raise AssertionError("selected generation was unnecessarily re-encoded")

    monkeypatch.setattr(catalog_embedder, "run_embed", fail_if_reembedded)
    stats = run_dataset_pipeline_sync(config)

    assert stats.skipped_stages == ["embed"]


def test_embed_resume_rejects_config_rule_and_selected_output_changes(
    monkeypatch, tmp_path
) -> None:
    _install_non_private_profile_registry(monkeypatch)
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"embed"}),
        resume=True,
        embedding_model="fixture-model",
        embedding_dimension=4,
    )
    _create_empty_embedding_database(config)
    assert build_embedding_generation(
        rows=[],
        index_dir=config.index_dir,
        embedding_model="fixture-model",
        embedding_device="cpu",
        embedding_dimension=4,
    ) == (0, 4)
    _record_stage_completion(config, "embed")
    assert _should_skip_stage(config, "embed")

    config.embedding_model = "changed-model"
    assert not _should_skip_stage(config, "embed")
    config.embedding_model = "fixture-model"

    from polisyos.data_forge.domains.catalog.batch import pipeline as pipeline_module

    monkeypatch.setitem(
        pipeline_module._STAGE_RULE_VERSIONS, "embed", "policyos.catalog.embed.changed"
    )
    assert not _should_skip_stage(config, "embed")

    monkeypatch.setitem(pipeline_module._STAGE_RULE_VERSIONS, "embed", "policyos.catalog.embed.v2")
    selector = json.loads(
        (config.index_dir / "embedding_generation.json").read_text(encoding="utf-8")
    )
    generation_dir = config.index_dir / "embedding_generations" / str(selector["generation_id"])
    (generation_dir / "embeddings.npz").unlink()
    assert not _should_skip_stage(config, "embed")
    _record_stage_completion(config, "embed")
    assert not _should_skip_stage(config, "embed")


def test_interrupted_embed_state_is_never_reusable(tmp_path) -> None:
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"embed"}),
        resume=True,
    )
    save_stage_state(
        config.stage_state_path,
        stage="embed",
        status="running",
        input_fingerprint=_stage_input_fingerprint(config, "embed"),
        outputs=[config.index_dir / "embedding_generation.json"],
        input_basis={},
        output_inventory={},
    )

    assert not _should_skip_stage(config, "embed")


def test_incomplete_selected_harvest_cannot_resume_and_failed_source_retries(
    monkeypatch, tmp_path
) -> None:
    _install_non_private_profile_registry(monkeypatch)
    registry = SourceRegistry(
        version=1,
        sources=(
            SourceSpec(
                name="source_a",
                family="worldbank",
                wave="A",
                endpoint="https://example.test/a",
                execution_tier="transport_ready",
                run_lane="empirical",
                publish_blocking=True,
            ),
            SourceSpec(
                name="source_b",
                family="worldbank",
                wave="A",
                endpoint="https://example.test/b",
                execution_tier="transport_ready",
                run_lane="empirical",
                publish_blocking=True,
            ),
        ),
    )
    monkeypatch.setattr(DatasetBatchConfig, "load_registry", lambda _self: registry)
    monkeypatch.setattr(catalog_harvester, "load_metrics_map", lambda _path: {})
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"harvest"}),
        run_profile="prod_core_blocking",
    )
    fail_source_b = False
    calls: dict[str, int] = {}

    async def _harvest_worldbank(endpoint: str, _limit: int, _timeout: int) -> list[dict]:
        calls[endpoint] = calls.get(endpoint, 0) + 1
        if fail_source_b and endpoint.endswith("/b"):
            raise RuntimeError("temporary source failure")
        return [{"id": endpoint.rsplit("/", maxsplit=1)[-1], "name": "fixture"}]

    monkeypatch.setattr(catalog_harvester, "_harvest_worldbank", _harvest_worldbank)

    asyncio.run(catalog_harvester.harvest_sources(config))
    _record_stage_completion(config, "harvest")
    config.resume = True
    assert _should_skip_stage(config, "harvest")

    fail_source_b = True
    config.resume = False
    with pytest.raises(RuntimeError, match=r"harvest incomplete.*source_b"):
        asyncio.run(catalog_harvester.harvest_sources(config))
    failed_manifest = json.loads(
        (config.manifests_dir / "harvest.json").read_text(encoding="utf-8")
    )
    assert failed_manifest["status"] == "partial"
    assert failed_manifest["metrics"]["selected_sources"] == ["source_a", "source_b"]
    assert failed_manifest["metrics"]["failed_sources"] == ["source_b"]
    config.resume = True
    assert not _should_skip_stage(config, "harvest")

    config.stages = frozenset({"normalize"})
    with pytest.raises(RuntimeError, match="normalize requires a complete receipt"):
        run_dataset_pipeline_sync(config)
    config.stages = frozenset({"harvest"})

    fail_source_b = False
    asyncio.run(catalog_harvester.harvest_sources(config))
    _record_stage_completion(config, "harvest")
    assert calls == {"https://example.test/a": 2, "https://example.test/b": 3}
    assert _should_skip_stage(config, "harvest")

    successful_manifest = json.loads(
        (config.manifests_dir / "harvest.json").read_text(encoding="utf-8")
    )
    payload_path = Path(
        successful_manifest["metrics"]["source_outcomes"]["source_b"]["payload_path"]
    )
    original_stat = payload_path.stat()
    payload_path.write_bytes(payload_path.read_bytes().replace(b'"id": "b"', b'"id": "c"'))
    _restore_stat(payload_path, original_stat)
    assert not _should_skip_stage(config, "harvest")


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("max_sync_cells", 2),
        ("base_url", "https://example.test/changed"),
        ("description", "same-ID profile byte change"),
        ("dataset_discovery_hints", ["changed_dataset", "second_dataset"]),
        ("preferred_core_transport", "changed_transport"),
    ],
)
def test_same_id_live_source_profile_change_invalidates_stage_receipts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    field: str,
    replacement: object,
) -> None:
    from polisyos.data_forge.domains.catalog.batch.core_sources.api import (
        _resolve_profile_config,
        _resolve_source_execution_policy,
    )
    from polisyos.fabric.connectors.profiles.models import SourceProfile
    from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry

    profiles = SourceProfileRegistry()
    profile = SourceProfile(
        profile_id="fixture_profile",
        display_name="Fixture",
        description="All non-default profile fields",
        connector_family="sdmx",
        base_url="https://example.test/source",
        timeout_seconds=17,
        max_retries=5,
        rate_limit_rps=2.5,
        max_concurrency=8,
        requests_per_hour=400,
        supports_async_large_responses=True,
        schema_preflight=True,
        preferred_transport="fixture",
        preferred_core_transport="fixture_core",
        preferred_backfill_transport="fixture_backfill",
        bulk_download_url="https://example.test/bulk",
        bulk_format="CSV",
        supports_content_constraints=True,
        supports_availability_constraints=True,
        supports_async_fetch=True,
        fallback_on_capability_failure="fixture_fallback",
        core_group_limit=2,
        backfill_group_limit=3,
        max_sync_cells=1,
        max_async_cells=900,
        capability_cache_ttl_hours=7,
        negative_cache_ttl_hours=5,
        soft_negative_cache_ttl_hours=3,
        dataset_discovery_hints=["fixture_dataset", "second_dataset"],
        tags=["fixture_tag", "second_tag"],
        source_organization="Fixture organization",
        source_url="https://example.test/about",
        estimated_datasets=12,
    )
    profiles.register(profile)
    monkeypatch.setattr(SourceProfileRegistry, "_instance", profiles)
    registry_path = tmp_path / "registry.yaml"
    registry_path.write_text("version: 1\nsources: []\n", encoding="utf-8")
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        registry_path=registry_path,
        stages=frozenset({"benchmark", "publish"}),
        resume=True,
    )
    for stage in ("benchmark", "publish"):
        for output in catalog_pipeline._stage_outputs(config, stage):
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text("{}", encoding="utf-8")
        _record_stage_completion(config, stage)
        assert _should_skip_stage(config, stage)
        assert current_content_stage_receipt(config, stage) is not None
    initial_signature = config.run_signature
    marker_bytes = config.stage_state_path.read_bytes()
    registry_bytes = registry_path.read_bytes()
    assert (
        _resolve_source_execution_policy(
            source="fixture", profile_id="fixture_profile"
        ).max_sync_cells
        == 1
    )
    assert _resolve_profile_config("fixture_profile").url == "https://example.test/source"

    # New object, identical bytes and only YAML write-time drift retain reuse.
    profiles.register(profile.model_copy(deep=True), override=True)
    previous_stat = registry_path.stat()
    os.utime(
        registry_path,
        ns=(previous_stat.st_atime_ns, previous_stat.st_mtime_ns + 1_000_000),
    )
    assert config.run_signature == initial_signature
    assert all(_should_skip_stage(config, stage) for stage in ("benchmark", "publish"))
    profiles.register(profile.model_copy(update={field: replacement}, deep=True), override=True)

    assert registry_path.read_bytes() == registry_bytes
    assert config.stage_state_path.read_bytes() == marker_bytes
    assert config.run_signature != initial_signature
    if field == "max_sync_cells":
        assert (
            _resolve_source_execution_policy(
                source="fixture", profile_id="fixture_profile"
            ).max_sync_cells
            == 2
        )
    if field == "base_url":
        assert _resolve_profile_config("fixture_profile").url == replacement
    if field == "preferred_core_transport":
        assert (
            _resolve_source_execution_policy(
                source="fixture", profile_id="fixture_profile"
            ).preferred_core_transport
            == replacement
        )
    for stage in ("benchmark", "publish"):
        assert not _should_skip_stage(config, stage)
        assert current_content_stage_receipt(config, stage) is None


def test_resume_refuses_profile_with_unversioned_auth_inputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from polisyos.fabric.connectors.profiles.models import SourceProfile
    from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry

    profiles = SourceProfileRegistry()
    profiles.register(
        SourceProfile(
            profile_id="fixture_profile",
            display_name="Credentialed fixture",
            connector_family="sdmx",
            base_url="https://example.test/source",
            auth_policy="api_key",
        )
    )
    monkeypatch.setattr(SourceProfileRegistry, "_instance", profiles)
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"merge_dedup"}),
        resume=True,
    )
    normalized = config.normalized_dir / "records.jsonl"
    normalized.parent.mkdir(parents=True, exist_ok=True)
    normalized.write_text("input\n", encoding="utf-8")
    config.merged_records_path.parent.mkdir(parents=True, exist_ok=True)
    config.merged_records_path.write_text("output\n", encoding="utf-8")
    config.duplicates_report_path.write_text("dedup_key,kept_id,dropped_id\n", encoding="utf-8")

    _record_stage_completion(config, "merge_dedup")
    saved_state = json.loads(config.stage_state_path.read_text(encoding="utf-8"))["merge_dedup"]

    assert saved_state["metadata"]["currentness_state"] == "not_established"
    assert saved_state["metadata"]["currentness_reason"] == "profile_private_inputs_unversioned"
    assert not _should_skip_stage(config, "merge_dedup")


def test_real_qc_receipt_rejects_same_id_live_source_profile_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from polisyos.fabric.connectors.profiles.models import SourceProfile
    from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry

    profiles = SourceProfileRegistry()
    profile = SourceProfile(
        profile_id="fixture_profile",
        display_name="Fixture",
        connector_family="worldbank",
        base_url="https://example.test/source",
        max_sync_cells=1,
    )
    profiles.register(profile)
    monkeypatch.setattr(SourceProfileRegistry, "_instance", profiles)
    registry_path = tmp_path / "registry.yaml"
    registry_path.write_text(
        "version: 1\nsources:\n"
        "  - name: source_a\n"
        "    family: worldbank\n"
        "    wave: A\n"
        "    endpoint: https://example.test/source\n"
        "    profile_id: fixture_profile\n"
        "    enabled: true\n"
        "    execution_tier: transport_ready\n"
        "    run_lane: empirical\n"
        "    publish_blocking: true\n",
        encoding="utf-8",
    )
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"qc"}),
        registry_path=registry_path,
        run_profile="prod_core_blocking",
    )
    raw_dir = config.raw_dir / "source_a" / "fixture-snapshot"
    raw_dir.mkdir(parents=True)
    payload = raw_dir / "payload.jsonl"
    payload.write_text('{"id":"fixture"}\n', encoding="utf-8")
    write_raw_manifest(
        manifest_path=raw_dir / "manifest.json",
        source="source_a",
        endpoint="https://example.test/source",
        payload_path=payload,
        count=1,
    )
    config.merged_records_path.write_text(
        '{"source":"source_a","title":"Dataset","description":"Description"}\n',
        encoding="utf-8",
    )
    config.duplicates_report_path.write_text("source,kept_id,dropped_id\n", encoding="utf-8")
    with duckdb.connect(str(config.db_path)) as connection:
        connection.execute("CREATE TABLE ds_distributions (url VARCHAR)")
        connection.execute("CHECKPOINT")

    result = run_content_stage_with_receipt(config, "qc")
    assert result.passed is True
    assert current_content_stage_receipt(config, "qc") is not None
    report_bytes = config.qc_report_path.read_bytes()
    marker_bytes = config.stage_state_path.read_bytes()

    profiles.register(profile.model_copy(update={"max_sync_cells": 2}, deep=True), override=True)

    assert config.qc_report_path.read_bytes() == report_bytes
    assert config.stage_state_path.read_bytes() == marker_bytes
    assert current_content_stage_receipt(config, "qc") is None


def test_all_header_policy_is_a_declared_profile_currentness_residual(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from polisyos.data_forge.domains.catalog.batch.core_sources.api import _resolve_profile_config
    from polisyos.fabric.connectors.profiles.models import SourceProfile
    from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry

    profiles = SourceProfileRegistry()
    profile = SourceProfile(
        profile_id="fixture_profile",
        display_name="Fixture",
        connector_family="sdmx",
        base_url="https://example.test/source",
        headers={"Accept": "application/json"},
    )
    profiles.register(profile)
    monkeypatch.setattr(SourceProfileRegistry, "_instance", profiles)
    config = DatasetBatchConfig(snapshot_root=tmp_path / "snapshot")
    initial_signature = config.run_signature
    assert _resolve_profile_config("fixture_profile").headers["Accept"] == "application/json"

    profiles.register(
        profile.model_copy(update={"headers": {"Accept": "text/csv"}}, deep=True),
        override=True,
    )

    assert _resolve_profile_config("fixture_profile").headers["Accept"] == "text/csv"
    # This is an exposed limitation, never evidence of complete effective-policy currentness.
    assert config.run_signature == initial_signature


@pytest.mark.parametrize("material_change", ["profile_url", "seed_evidence"])
def test_material_input_change_recomputes_real_producer_and_benchmark(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, material_change: str
) -> None:
    from datetime import UTC, datetime

    import pandas as pd

    from polisyos.data_forge.domains.catalog.batch.core_sources import api as core_api
    from polisyos.data_forge.domains.catalog.batch.core_sources.validators import (
        _current_core_output_receipt_state,
    )
    from polisyos.data_forge.domains.catalog.batch.graph_builder import build_graph
    from polisyos.data_forge.domains.catalog.knowledge.types import (
        DatasetRecord,
        DistributionRecord,
    )
    from polisyos.fabric.connectors.base import ConnectionHandle, DatasetCapabilitySnapshot
    from polisyos.fabric.connectors.profiles.models import SourceProfile
    from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry
    from polisyos.fabric.connectors.sources.world_bank import WorldBankConnector

    profiles = SourceProfileRegistry()
    profile = SourceProfile(
        profile_id="worldbank_wdi",
        display_name="Fixture World Bank",
        connector_family="worldbank",
        base_url="https://example.test/original",
    )
    profiles.register(profile)
    monkeypatch.setattr(SourceProfileRegistry, "_instance", profiles)
    seed_path = tmp_path / "seed_variable_alignments.yaml"
    seed_path.write_text(
        "alignments:\n"
        "  - canonical_var: economic.gdp\n"
        "    dataset_var: NY.GDP.MKTP.CD\n"
        "    dataset_id: WB_WDI\n"
        "    method: exact\n"
        "    confidence: 1.0\n"
        "    evidence: seed_worldbank_wdi\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(core_api, "_seed_alignments_path", lambda: seed_path)
    registry_path = tmp_path / "registry.yaml"
    registry_path.write_text(
        "version: 1\nsources:\n"
        "  - name: worldbank\n"
        "    family: worldbank\n"
        "    wave: A\n"
        "    endpoint: https://example.test/worldbank\n"
        "    connector_id: worldbank.wdi\n"
        "    profile_id: worldbank_wdi\n"
        "    enabled: true\n"
        "    execution_tier: transport_ready\n"
        "    run_lane: empirical\n"
        "    publish_blocking: true\n",
        encoding="utf-8",
    )
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        registry_path=registry_path,
        stages=frozenset({"core_sources_ingest", "benchmark"}),
        run_profile="preflight_core",
        promoted_sources=("worldbank",),
        preflight_sources=("worldbank",),
        active_countries=("UA",),
        active_year_window=(2020, 2020),
        observation_mode="core",
        max_datasets_per_source=1,
        resume=True,
        resume_mode="force",
    )
    build_graph(
        records=[
            DatasetRecord(
                id="wb-gdp",
                title="Fixture indicator",
                description="Fixture indicator",
                source="worldbank",
                source_portal="worldbank",
                dataset_id="NY.GDP.MKTP.CD",
                source_dataset_id="NY.GDP.MKTP.CD",
                execution_tier="transport_ready",
                update_frequency="annual",
                polisyos_metrics=[],
                variables=["NY.GDP.MKTP.CD"],
                preferred_distribution_id="dist-wb",
                distributions=[
                    DistributionRecord(
                        id="dist-wb",
                        connector_type="worldbank.wdi",
                        profile_id="worldbank_wdi",
                        source_locator="NY.GDP.MKTP.CD",
                        parser_supported=True,
                        machine_readable=True,
                    )
                ],
            )
        ],
        db_path=config.db_path,
    )
    fetch_urls: list[str] = []

    async def describe_dataset(
        _connector: WorldBankConnector, _handle: ConnectionHandle, dataset_id: str
    ) -> DatasetCapabilitySnapshot:
        return DatasetCapabilitySnapshot(
            source="worldbank",
            dataset_id=dataset_id,
            resolved_dataset_id=dataset_id,
            last_checked_at=datetime.now(UTC),
        )

    async def fetch_dataset(
        connector: WorldBankConnector, handle: ConnectionHandle, _request: object
    ) -> object:
        url = handle.config.url
        assert connector._base_url(handle) == url
        assert url in {"https://example.test/original", "https://example.test/changed"}
        fetch_urls.append(url)
        value = 1.1 if url == "https://example.test/original" else 2.2
        return type(
            "WorldBankFixtureResult",
            (),
            {"data": pd.DataFrame([{"country_code": "UA", "year": 2020, "value": value}])},
        )()

    monkeypatch.setattr(WorldBankConnector, "describe_dataset", describe_dataset)
    monkeypatch.setattr(WorldBankConnector, "fetch", fetch_dataset)

    initial = run_dataset_pipeline_sync(config)
    assert initial.metrics["core_observations"] == 1
    assert fetch_urls == ["https://example.test/original"]
    with duckdb.connect(str(config.db_path), read_only=True) as connection:
        initial_rows = connection.execute(
            "SELECT dataset_id, raw_variable, country_code, year, value "
            "FROM ds_observations WHERE dataset_id = 'wb-gdp'"
        ).fetchall()
    initial_report = json.loads(config.benchmark_report_path.read_text(encoding="utf-8"))
    assert initial_rows == [("wb-gdp", "NY.GDP.MKTP.CD", "UA", 2020, 1.1)]
    assert initial_report["evaluation_mode"] == "full-ready"
    assert initial_report["diagnostic_context"]["core_output_receipt_current"] is True
    assert _current_core_output_receipt_state(config).is_current
    assert _should_skip_stage(config, "benchmark")
    initial_evidence = _assert_current_alignment_review_basis(
        config,
        dataset_id="wb-gdp",
        raw_variable="NY.GDP.MKTP.CD",
        evidence_prefix="seed_worldbank_wdi;source=worldbank",
    )
    initial_signature = config.run_signature
    profiles.register(profile.model_copy(deep=True), override=True)
    registry_content = registry_path.read_bytes()
    seed_content = seed_path.read_bytes()
    registry_stat = registry_path.stat()
    os.utime(
        registry_path,
        ns=(registry_stat.st_atime_ns, registry_stat.st_mtime_ns + 1_000_000),
    )
    seed_stat = seed_path.stat()
    os.utime(
        seed_path,
        ns=(seed_stat.st_atime_ns, seed_stat.st_mtime_ns + 1_000_000),
    )
    assert registry_path.stat().st_mtime_ns > registry_stat.st_mtime_ns
    assert seed_path.stat().st_mtime_ns > seed_stat.st_mtime_ns
    assert registry_path.read_bytes() == registry_content
    assert seed_path.read_bytes() == seed_content
    assert config.run_signature == initial_signature
    no_op_receipt = _current_core_output_receipt_state(config).current_receipt
    no_op = run_dataset_pipeline_sync(config)
    # Core ingestion intentionally rechecks external profile/source inputs; it
    # has no complete content receipt that would make skipping authority-safe.
    assert {"core_sources_ingest", "benchmark"}.issubset(no_op.stage_times)
    assert "core_sources_ingest" not in no_op.skipped_stages
    assert "benchmark" not in no_op.skipped_stages
    with duckdb.connect(str(config.db_path), read_only=True) as connection:
        no_op_rows = connection.execute(
            "SELECT dataset_id, raw_variable, country_code, year, value "
            "FROM ds_observations WHERE dataset_id = 'wb-gdp'"
        ).fetchall()
    assert no_op_rows == initial_rows
    assert no_op_receipt is not None
    assert _current_core_output_receipt_state(config).current_receipt == no_op_receipt
    assert fetch_urls == ["https://example.test/original"]

    marker_bytes = config.stage_state_path.read_bytes()
    checkpoint_bytes = config.observation_ingest_checkpoint_path.read_bytes()
    report_bytes = config.benchmark_report_path.read_bytes()
    registry_bytes = registry_path.read_bytes()
    if material_change == "profile_url":
        profiles.register(
            profile.model_copy(update={"base_url": "https://example.test/changed"}, deep=True),
            override=True,
        )
        expected_url = "https://example.test/changed"
        expected_value = 2.2
        expected_evidence = "seed_worldbank_wdi;source=worldbank"
    else:
        previous_seed_stat = seed_path.stat()
        original_seed_bytes = seed_path.read_bytes()
        seed_path.write_bytes(
            original_seed_bytes.replace(b"seed_worldbank_wdi", b"seed_worldbank_alt")
        )
        assert seed_path.stat().st_size == previous_seed_stat.st_size
        _restore_stat(seed_path, previous_seed_stat)
        assert seed_path.stat().st_mtime_ns == previous_seed_stat.st_mtime_ns
        expected_url = "https://example.test/original"
        expected_value = 1.1
        expected_evidence = "seed_worldbank_alt;source=worldbank"
    assert registry_path.read_bytes() == registry_bytes
    assert config.stage_state_path.read_bytes() == marker_bytes
    assert config.observation_ingest_checkpoint_path.read_bytes() == checkpoint_bytes
    assert config.benchmark_report_path.read_bytes() == report_bytes
    assert config.run_signature != initial_signature
    with duckdb.connect(str(config.db_path), read_only=True) as connection:
        held_evidence = connection.execute(
            "SELECT canonical_var, evidence FROM ds_variable_alignments WHERE dataset_id = 'wb-gdp' "
            "AND raw_variable = 'NY.GDP.MKTP.CD'"
            " ORDER BY canonical_var"
        ).fetchall()
    assert held_evidence == initial_evidence
    assert not _current_core_output_receipt_state(config).is_current
    assert not _should_skip_stage(config, "benchmark")
    assert current_content_stage_receipt(config, "benchmark") is None

    benchmark_only = replace(config, stages=frozenset({"benchmark"}))
    stale = run_dataset_pipeline_sync(benchmark_only)
    partial = json.loads(config.benchmark_report_path.read_text(encoding="utf-8"))
    assert "benchmark" not in stale.skipped_stages
    assert fetch_urls == ["https://example.test/original"]
    assert partial["evaluation_mode"] == "partial-eval"
    assert partial["metrics"]["benchmark_partial_eval"] == 1
    assert partial["diagnostic_context"]["core_output_receipt_current"] is False
    assert not _should_skip_stage(benchmark_only, "benchmark")

    repaired = run_dataset_pipeline_sync(config)
    checkpoint = json.loads(config.observation_ingest_checkpoint_path.read_text(encoding="utf-8"))
    metadata = json.loads(config.stage_state_path.read_text(encoding="utf-8"))[
        "core_sources_ingest"
    ]["metadata"]
    current = _current_core_output_receipt_state(config)
    report = json.loads(config.benchmark_report_path.read_text(encoding="utf-8"))
    with duckdb.connect(str(config.db_path), read_only=True) as connection:
        rows = connection.execute(
            "SELECT dataset_id, raw_variable, country_code, year, value "
            "FROM ds_observations WHERE dataset_id = 'wb-gdp'"
        ).fetchall()

    assert repaired.metrics["core_failures"] == 0
    assert fetch_urls == ["https://example.test/original", expected_url]
    assert rows == [("wb-gdp", "NY.GDP.MKTP.CD", "UA", 2020, expected_value)]
    evidence = _assert_current_alignment_review_basis(
        config,
        dataset_id="wb-gdp",
        raw_variable="NY.GDP.MKTP.CD",
        evidence_prefix=expected_evidence,
    )
    assert checkpoint["planner_signature"] == config.run_signature
    assert {item["status"] for item in checkpoint["completed"].values()} == {"complete_with_rows"}
    assert current.is_current
    assert current.current_receipt is not None
    assert checkpoint["core_output_receipt"] == metadata["core_output_receipt"]
    assert metadata["core_output_receipt"] == current.current_receipt
    assert report["evaluation_mode"] == "full-ready"
    assert report["metrics"]["benchmark_partial_eval"] == 0
    assert report["diagnostic_context"]["core_output_receipt_current"] is True
    assert (
        report["diagnostic_context"]["core_output_receipt_digest"]
        == current.current_receipt["basis_digest"]
    )
    assert report["diagnostic_context"]["publishable_core_complete"] is True
    assert report["diagnostic_context"]["publishable_core_pending"] == 0
    assert current_content_stage_receipt(config, "benchmark") is not None
    fresh_benchmark = replace(config, stages=frozenset({"benchmark"}))
    fresh_stats = run_dataset_pipeline_sync(fresh_benchmark)
    assert "benchmark" in fresh_stats.skipped_stages
    assert fetch_urls == ["https://example.test/original", expected_url]
    assert _current_core_output_receipt_state(fresh_benchmark).is_current
    assert current_content_stage_receipt(fresh_benchmark, "benchmark") is not None

    # A forged sidecar digest must not preserve human review or alter public evidence.
    with duckdb.connect(str(config.db_path)) as connection:
        connection.execute(
            "UPDATE ds_alignment_audit SET reviewed = TRUE, reviewer_override = ? "
            "WHERE dataset_id = 'wb-gdp' AND raw_variable = 'NY.GDP.MKTP.CD'",
            ["dfi03-corrupt-basis-control"],
        )
        connection.execute(
            "UPDATE ds_alignment_review_basis SET basis_sha256 = ? "
            "WHERE dataset_id = 'wb-gdp' AND raw_variable = 'NY.GDP.MKTP.CD'",
            ["0" * 64],
        )
    assert not _current_core_output_receipt_state(config).is_current

    review_replay = run_dataset_pipeline_sync(
        replace(config, stages=frozenset({"core_sources_ingest"}))
    )
    assert "core_sources_ingest" in review_replay.stage_times
    assert review_replay.metrics["core_failures"] == 0
    with duckdb.connect(str(config.db_path), read_only=True) as connection:
        review_state = connection.execute(
            "SELECT reviewed, reviewer_override FROM ds_alignment_audit "
            "WHERE dataset_id = 'wb-gdp' AND raw_variable = 'NY.GDP.MKTP.CD'"
        ).fetchone()
    assert review_state == (False, None)
    assert _current_core_output_receipt_state(config).is_current
    assert (
        _assert_current_alignment_review_basis(
            config,
            dataset_id="wb-gdp",
            raw_variable="NY.GDP.MKTP.CD",
            evidence_prefix=expected_evidence,
        )
        == evidence
    )
    assert fetch_urls[-1] == expected_url


def test_warm_proxy_policy_change_updates_actual_catalog_alignment(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from polisyos.data_forge.domains.catalog.batch._core_sources_ingest_contracts import (
        CatalogTransportDataset,
    )
    from polisyos.data_forge.domains.catalog.batch.core_sources import registry as core_registry
    from polisyos.data_forge.domains.catalog.knowledge import proxy_penalties

    proxy_path = tmp_path / "proxy.yaml"
    proxy_path.write_text(
        "mappings:\n  fixture_metric:\n"
        "    - canonical_var: economic.gdp\n"
        "      confidence: 0.8\n      proxy_penalty: 0.2\n",
        encoding="utf-8",
    )
    seed_path = tmp_path / "seed.yaml"
    seed_path.write_text("alignments: []\n", encoding="utf-8")
    monkeypatch.setattr(proxy_penalties, "default_proxy_metric_alignments_path", lambda: proxy_path)
    config = DatasetBatchConfig(snapshot_root=tmp_path / "snapshot")
    dataset = CatalogTransportDataset(
        catalog_dataset_id="fixture",
        source="worldbank",
        title="Fixture indicator",
        description="",
        source_dataset_id="FIXTURE",
        update_frequency="annual",
        last_updated="",
        coverage_json="{}",
        access_json="{}",
        execution_tier="transport_ready",
        variables=("FIXTURE",),
        keywords=(),
        themes=(),
        polisyos_metrics=("fixture_metric",),
        connector_id="worldbank.wdi",
        profile_id="worldbank_wdi",
        request_dataset_id="FIXTURE",
        default_filters={},
    )

    def persisted_alignment() -> tuple:
        alignments = core_registry._build_catalog_alignments([dataset], seed_path)
        with duckdb.connect(":memory:") as connection:
            connection.execute(
                "CREATE TABLE ds_variable_alignments (dataset_id VARCHAR, raw_variable VARCHAR, "
                "canonical_var VARCHAR, method VARCHAR, confidence DOUBLE, evidence VARCHAR, "
                "is_proxy BOOLEAN, proxy_penalty DOUBLE, "
                "PRIMARY KEY (dataset_id, raw_variable, canonical_var))"
            )
            assert core_registry._upsert_catalog_alignments(connection, alignments) == 1
            return connection.execute(
                "SELECT canonical_var, confidence, proxy_penalty, evidence, is_proxy "
                "FROM ds_variable_alignments"
            ).fetchone()

    assert persisted_alignment() == (
        "economic.gdp",
        0.8,
        0.2,
        "metric_binding_proxy:fixture_metric",
        True,
    )
    signature = config.run_signature
    previous_stat = proxy_path.stat()
    os.utime(proxy_path, ns=(previous_stat.st_atime_ns, previous_stat.st_mtime_ns + 1_000_000))
    assert config.run_signature == signature
    assert proxy_penalties.metric_proxy_alignments("fixture_metric")[0].proxy_penalty == 0.2
    previous_stat = proxy_path.stat()
    proxy_path.write_bytes(
        proxy_path.read_bytes().replace(b"proxy_penalty: 0.2", b"proxy_penalty: 0.4")
    )
    _restore_stat(proxy_path, previous_stat)
    assert proxy_path.stat().st_mtime_ns == previous_stat.st_mtime_ns
    changed = persisted_alignment()
    assert changed == ("economic.gdp", 0.8, 0.4, "metric_binding_proxy:fixture_metric", True)
    assert config.run_signature != signature
    changed_signature = config.run_signature
    proxy_path.unlink()
    assert proxy_penalties.metric_proxy_alignments("fixture_metric") == ()
    absent_signature = config.run_signature
    assert absent_signature != changed_signature
    proxy_path.write_bytes(b"")
    assert proxy_penalties.metric_proxy_alignments("fixture_metric") == ()
    assert config.run_signature != absent_signature


@pytest.mark.parametrize("fail_fetch", [False, True])
def test_real_catalog_session_is_reused_and_closed_by_legacy_api(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fail_fetch: bool
) -> None:
    import aiohttp

    from polisyos.data_forge.domains.catalog.batch._core_sources_ingest_contracts import (
        ObservationPlan,
    )
    from polisyos.data_forge.domains.catalog.batch.core_sources import api as core_api
    from polisyos.data_forge.domains.catalog.batch.graph_builder import build_graph
    from polisyos.fabric.connectors.base import ConnectionConfig, ConnectionHandle
    from polisyos.fabric.connectors.profiles import SourceProfile, SourceProfileRegistry
    from polisyos.fabric.connectors.sources.world_bank import WorldBankConnector

    profiles = SourceProfileRegistry()
    profiles.register(
        SourceProfile(
            profile_id="worldbank_wdi",
            display_name="Local transport boundary",
            connector_family="worldbank",
            base_url="https://example.test/owned-profile",
            max_retries=1,
        )
    )
    monkeypatch.setattr(SourceProfileRegistry, "_instance", profiles)
    monkeypatch.setenv("POLISYOS_DATASET_LEGACY_SERIAL", "yes")
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        run_profile="preflight_core",
        active_countries=("UA",),
        active_year_window=(2020, 2020),
        observation_mode="core",
    )
    build_graph(records=[], db_path=config.db_path)
    plans = [
        ObservationPlan(
            dataset_id=f"worldbank-{indicator}",
            source="worldbank",
            raw_variable=indicator,
            canonical_var="economic.gdp",
            connector_id="worldbank.wdi",
            profile_id="worldbank_wdi",
            request_dataset_id=indicator,
            default_filters={},
            update_frequency="annual",
        )
        for indicator in ("NY.GDP.MKTP.CD", "NY.GDP.PCAP.CD")
    ]
    connected: list[ConnectionHandle] = []
    disconnected: list[ConnectionHandle] = []
    sessions: list[aiohttp.ClientSession] = []
    urls: list[str] = []
    original_connect = WorldBankConnector.connect
    original_disconnect = WorldBankConnector.disconnect

    async def observed_connect(
        connector: WorldBankConnector, connection: ConnectionConfig
    ) -> ConnectionHandle:
        handle = await original_connect(connector, connection)
        connected.append(handle)
        return handle

    async def observed_disconnect(connector: WorldBankConnector, handle: ConnectionHandle) -> None:
        await original_disconnect(connector, handle)
        disconnected.append(handle)

    async def transport_boundary(
        _connector: WorldBankConnector,
        session: aiohttp.ClientSession,
        url: str,
        **_kwargs: object,
    ) -> tuple[object, dict[str, str], bytes]:
        assert not session.closed
        sessions.append(session)
        urls.append(url)
        if fail_fetch:
            raise RuntimeError("controlled transport failure")
        body = [
            {"pages": 1},
            [{"country": {"id": "UA"}, "date": "2020", "value": 2.5}],
        ]
        return body, {}, json.dumps(body).encode("utf-8")

    monkeypatch.setattr(WorldBankConnector, "connect", observed_connect)
    monkeypatch.setattr(WorldBankConnector, "disconnect", observed_disconnect)
    monkeypatch.setattr(WorldBankConnector, "_request_json", transport_boundary)
    stats = asyncio.run(core_api._ingest_catalog_observations(config.db_path, plans, config=config))
    assert len(urls) == 2
    assert all(url.startswith("https://example.test/owned-profile/") for url in urls)
    assert len(connected) == 1
    assert disconnected == connected
    assert sessions[0] is sessions[1]
    assert all(session.closed for session in sessions)
    assert connected[0].get_state("session") is None
    with duckdb.connect(str(config.db_path), read_only=True) as con:
        persisted = con.execute("SELECT value FROM ds_observations ORDER BY dataset_id").fetchall()
    if fail_fetch:
        assert stats.completed_shards == 0
        assert stats.failures == 2
        assert persisted == []
    else:
        assert stats.completed_shards == 2
        assert stats.failures == 0
        assert persisted == [(2.5,), (2.5,)]


@pytest.mark.parametrize("year_window", [(-(2**63), 2**63), (-(2**31) - 1, 2**31)])
def test_wvs_native_integer_bounds_preserve_parameter_selection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, year_window: tuple[int, int]
) -> None:
    from polisyos.data_forge.domains.catalog.batch.core_sources import loaders

    registry_path = tmp_path / "wvs.yaml"
    registry_path.write_text(
        "indicators:\n  A173:\n    response_type: continuous\n", encoding="utf-8"
    )
    csv_path = tmp_path / "wvs.csv"
    csv_path.write_text(
        "COUNTRY_ALPHA,S020,S002VS,S017,S018,A173\n"
        "UKR,2020,7,1,1,2\nUKR,invalid,7,1,1,90\nUKR,,7,1,1,90\n"
        "UKR,2147483648,7,1,1,90\nUKR,2020,7,1,1,4\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(loaders, "_wvs_registry_path", lambda: registry_path)
    monkeypatch.setattr(loaders, "_wvs_bulk_csv_path", lambda: csv_path)
    with duckdb.connect() as con:
        original = con.execute(
            "SELECT A173 FROM read_csv(?, header=true, all_varchar=true) "
            "WHERE COUNTRY_ALPHA = ? AND try_cast(S020 AS INTEGER) BETWEEN ? AND ?",
            [str(csv_path), "UKR", *year_window],
        ).fetchall()
    assert original == [("2",), ("4",)]
    rows = loaders._load_wvs_bulk_duckdb(["A173"], year_window=year_window)["A173"]
    assert len(rows) == 1
    assert rows[0]["sample_size"] == len(original)
    assert rows[0]["value"] == pytest.approx(3.0)


def test_bulk_relations_keep_identifier_and_value_inputs_separate(tmp_path: Path) -> None:
    from polisyos.data_forge.domains.catalog.batch.core_sources import loaders

    identifier = 'quoted"column; SELECT 99;--'
    literal = "record'); DROP TABLE ds_observations;--"
    with duckdb.connect() as con:
        con.execute("CREATE TABLE ds_observations(observation_id VARCHAR)")
        con.executemany("INSERT INTO ds_observations VALUES (?)", [(literal,), ("ordinary",)])
        assert loaders._existing_observation_ids(con, [literal, "missing"]) == {literal}
        assert con.execute("SELECT count(*) FROM ds_observations").fetchone() == (2,)
    path = tmp_path / "quoted'payload.parquet"
    records = [{identifier: literal, "geo": "UA", "time_period": "2020", "value": 2.5}]
    assert (
        loaders._write_bulk_records_to_parquet(
            records=records, normalized_path=path, table_name="bulk; SELECT 99;--"
        )
        == 1
    )
    with duckdb.connect() as con:
        assert con.read_parquet(str(path)).fetchall() == [(literal, "UA", "2020", 2.5)]
    total, sampled = loaders._bulk_series_sample(source="eurostat", normalized_path=path)
    assert total == 1
    assert sampled == [{identifier: literal, "geo": "UA"}]
    assert not path.with_suffix(".duckdb").exists()
    assert not Path(f"{path.with_suffix('.duckdb')}.wal").exists()


def test_warm_wvs_policy_change_updates_selected_bulk_rows_and_harvest_catalog(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from polisyos.data_forge.domains.catalog.batch.core_sources import loaders, transformers

    registry_path = tmp_path / "wvs.yaml"
    registry_path.write_text(
        "indicators:\n  A165:\n    title: Fixture first\n"
        "    aggregation: weighted_mean\n    response_type: binary\n"
        "    canonical_candidates: [social.trust]\n",
        encoding="utf-8",
    )
    csv_path = tmp_path / "wvs.csv"
    csv_path.write_text(
        "COUNTRY_ALPHA,S020,S002VS,S017,S018,A165\nUKR,2020,7,1,1,1\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(loaders, "_wvs_registry_path", lambda: registry_path)
    monkeypatch.setattr(catalog_harvester, "_wvs_registry_path", lambda: registry_path)
    monkeypatch.setattr(loaders, "_wvs_bulk_csv_path", lambda: csv_path)
    config = DatasetBatchConfig(snapshot_root=tmp_path / "snapshot")
    initial_rows = loaders._load_wvs_bulk_rows("A165", year_window=(2020, 2020))
    assert len(initial_rows) == 1
    assert initial_rows[0]["country_code"] == "UA"
    assert initial_rows[0]["value"] == 1.0
    assert initial_rows[0]["aggregation_method"] == "weighted_mean"
    normalized = transformers._normalize_observation_row(initial_rows[0])
    assert normalized is not None
    assert json.loads(normalized[-1])["aggregation_method"] == "weighted_mean"
    assert (
        catalog_harvester._load_wvs_indicator_catalog_from_local_file()[0]["name"]
        == "Fixture first"
    )
    signature = config.run_signature
    previous_stat = registry_path.stat()
    os.utime(registry_path, ns=(previous_stat.st_atime_ns, previous_stat.st_mtime_ns + 1_000_000))
    assert config.run_signature == signature
    previous_stat = registry_path.stat()
    original = registry_path.read_bytes()
    changed = original.replace(b"Fixture first", b"Fixture later").replace(
        b"weighted_mean", b"weighted_mode"
    )
    assert len(changed) == len(original)
    registry_path.write_bytes(changed)
    _restore_stat(registry_path, previous_stat)
    assert registry_path.stat().st_mtime_ns == previous_stat.st_mtime_ns
    changed_rows = loaders._load_wvs_bulk_rows("A165", year_window=(2020, 2020))
    assert changed_rows[0]["aggregation_method"] == "weighted_mode"
    assert changed_rows[0]["value"] == initial_rows[0]["value"]
    normalized = transformers._normalize_observation_row(changed_rows[0])
    assert normalized is not None
    assert json.loads(normalized[-1])["aggregation_method"] == "weighted_mode"
    assert (
        catalog_harvester._load_wvs_indicator_catalog_from_local_file()[0]["name"]
        == "Fixture later"
    )
    assert config.run_signature != signature


def test_wvs_metadata_fallback_tracks_actual_branch_and_optional_asset(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from openpyxl import Workbook

    from polisyos.data_forge.domains.catalog.batch.core_sources import loaders
    from polisyos.data_forge.domains.catalog.batch.material_inputs import (
        WVSIndicatorRegistryError,
    )

    registry_path = tmp_path / "wvs.yaml"
    variable_path = tmp_path / "wvs.xlsx"
    monkeypatch.setattr(loaders, "_wvs_registry_path", lambda: registry_path)
    monkeypatch.setattr(catalog_harvester, "_wvs_registry_path", lambda: registry_path)
    monkeypatch.setattr(catalog_harvester, "_wvs_variable_catalog_path", lambda: variable_path)
    config = DatasetBatchConfig(snapshot_root=tmp_path / "snapshot")
    absent_signature = config.run_signature
    assert catalog_harvester._load_wvs_indicator_catalog_from_local_file() == (
        catalog_harvester._WVS_STATIC_INDICATORS
    )

    def write_codebook(title: str) -> None:
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.append(["Variable", "Title"])
        worksheet.append(["FIXTURE", title])
        workbook.save(variable_path)
        workbook.close()

    write_codebook("Fixture first")
    assert (
        catalog_harvester._load_wvs_indicator_catalog_from_local_file()[0]["name"]
        == "Fixture first"
    )
    present_signature = config.run_signature
    assert present_signature != absent_signature
    previous_stat = variable_path.stat()
    os.utime(variable_path, ns=(previous_stat.st_atime_ns, previous_stat.st_mtime_ns + 1_000_000))
    assert config.run_signature == present_signature
    previous_stat = variable_path.stat()
    write_codebook("Fixture later")
    _restore_stat(variable_path, previous_stat)
    assert variable_path.stat().st_mtime_ns == previous_stat.st_mtime_ns
    assert (
        catalog_harvester._load_wvs_indicator_catalog_from_local_file()[0]["name"]
        == "Fixture later"
    )
    assert config.run_signature != present_signature

    registry_path.write_text("indicators:\n  A165:\n    title: Primary YAML\n", encoding="utf-8")
    primary_signature = config.run_signature
    assert (
        catalog_harvester._load_wvs_indicator_catalog_from_local_file()[0]["name"] == "Primary YAML"
    )
    variable_path.unlink()
    variable_path.mkdir()
    assert config.run_signature == primary_signature
    assert (
        catalog_harvester._load_wvs_indicator_catalog_from_local_file()[0]["name"] == "Primary YAML"
    )
    registry_path.write_text("indicators: {}\n", encoding="utf-8")
    with pytest.raises(WVSIndicatorRegistryError, match="non-empty mapping"):
        _ = config.run_signature
    with pytest.raises(WVSIndicatorRegistryError, match="non-empty mapping"):
        catalog_harvester._load_wvs_indicator_catalog_from_local_file()
    variable_path.rmdir()
    registry_path.unlink()
    assert catalog_harvester._load_wvs_indicator_catalog_from_local_file() == (
        catalog_harvester._WVS_STATIC_INDICATORS
    )
    registry_path.write_text("indicators: [malformed\n", encoding="utf-8")
    with pytest.raises(WVSIndicatorRegistryError, match="invalid UTF-8 or YAML"):
        catalog_harvester._load_wvs_indicator_catalog_from_local_file()
    with pytest.raises(WVSIndicatorRegistryError, match="invalid UTF-8 or YAML"):
        _ = config.run_signature


def test_resolved_legacy_mode_binds_signature_and_actual_dispatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from polisyos.data_forge.domains.catalog.batch.core_sources import api as core_api

    config = DatasetBatchConfig(snapshot_root=tmp_path / "snapshot")
    branches: list[str] = []
    parallel = core_api._ingest_catalog_observations_parallel
    legacy = core_api._ingest_catalog_observations_legacy

    async def observed_parallel(*args, **kwargs):
        branches.append("parallel")
        return await parallel(*args, **kwargs)

    async def observed_legacy(*args, **kwargs):
        branches.append("legacy")
        return await legacy(*args, **kwargs)

    monkeypatch.setattr(core_api, "_ingest_catalog_observations_parallel", observed_parallel)
    monkeypatch.setattr(core_api, "_ingest_catalog_observations_legacy", observed_legacy)
    monkeypatch.delenv("POLISYOS_DATASET_LEGACY_SERIAL", raising=False)
    false_signature = config.run_signature
    asyncio.run(core_api._ingest_catalog_observations(config.db_path, [], config=config))
    assert branches[-1] == "parallel"
    for spelling in ("0", "false", "no", "off", ""):
        monkeypatch.setenv("POLISYOS_DATASET_LEGACY_SERIAL", spelling)
        assert config.run_signature == false_signature
        assert core_api._legacy_serial_mode_enabled() is False
    true_signature = None
    for spelling in ("1", "true", "yes", "on"):
        monkeypatch.setenv("POLISYOS_DATASET_LEGACY_SERIAL", spelling)
        signature = config.run_signature
        assert signature != false_signature
        if true_signature is None:
            true_signature = signature
        assert signature == true_signature
        assert core_api._legacy_serial_mode_enabled() is True
    asyncio.run(core_api._ingest_catalog_observations(config.db_path, [], config=config))
    assert branches[-1] == "legacy"
    monkeypatch.setenv("POLISYOS_DATASET_LEGACY_SERIAL", "off")
    assert config.run_signature == false_signature


def test_wvs_bulk_resolves_current_policy_once_per_operation(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from polisyos.data_forge.domains.catalog.batch.core_sources import loaders

    registry_path = tmp_path / "wvs.yaml"
    registry_path.write_text(
        "indicators:\n  A165:\n    response_type: binary_12\n    aggregation: weighted_mean\n",
        encoding="utf-8",
    )
    csv_path = tmp_path / "wvs.csv"
    csv_path.write_text(
        "COUNTRY_ALPHA,S020,S002VS,S017,S018,A165\n"
        "UKR,2020,7,1,1,2\nUKR,2020,7,1,1,2\nUKR,2020,7,1,1,2\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(loaders, "_wvs_registry_path", lambda: registry_path)
    monkeypatch.setattr(loaders, "_wvs_bulk_csv_path", lambda: csv_path)
    config = DatasetBatchConfig(snapshot_root=tmp_path / "snapshot")
    signature = config.run_signature
    snapshot = loaders._material_file_snapshot
    reads: list[Path] = []

    def observed_snapshot(path: Path, **kwargs):
        if path == registry_path:
            reads.append(path)
        return snapshot(path, **kwargs)

    monkeypatch.setattr(loaders, "_material_file_snapshot", observed_snapshot)
    initial = loaders._load_wvs_bulk_duckdb(["A165"], year_window=(2020, 2020))
    assert reads == [registry_path]
    assert initial["A165"][0]["sample_size"] == 3
    assert initial["A165"][0]["value"] == 0.0
    previous_stat = registry_path.stat()
    registry_path.write_bytes(registry_path.read_bytes().replace(b"binary_12", b"continuous"))
    _restore_stat(registry_path, previous_stat)
    reads.clear()
    changed = loaders._load_wvs_bulk_duckdb(["A165"], year_window=(2020, 2020))
    assert reads == [registry_path]
    assert changed["A165"][0]["sample_size"] == 3
    assert changed["A165"][0]["value"] == 2.0
    assert config.run_signature != signature


@pytest.mark.parametrize(
    "malformed_state",
    [
        pytest.param("{\n", id="invalid-json"),
        pytest.param('{"embed":[]}\n', id="wrong-shape"),
    ],
)
def test_malformed_embed_stage_state_reruns_and_recovers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, malformed_state: str
) -> None:
    _install_non_private_profile_registry(monkeypatch)
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"embed"}),
        resume=True,
        embedding_model="fixture-model",
        embedding_dimension=4,
    )
    _create_empty_embedding_database(config)
    assert build_embedding_generation(
        rows=[],
        index_dir=config.index_dir,
        embedding_model="fixture-model",
        embedding_device="cpu",
        embedding_dimension=4,
    ) == (0, 4)
    _record_stage_completion(config, "embed")
    assert _should_skip_stage(config, "embed")

    config.stage_state_path.write_text(malformed_state, encoding="utf-8")
    assert not _should_skip_stage(config, "embed")
    assert current_content_stage_receipt(config, "embed") is None

    assert run_dataset_pipeline_sync(config).skipped_stages == []
    recovered = json.loads(config.stage_state_path.read_text(encoding="utf-8"))
    assert recovered["embed"]["status"] == "complete"
    receipt = current_content_stage_receipt(config, "embed")
    assert receipt is not None and receipt.get("state") == "current"

    def fail_if_reembedded(*_args, **_kwargs):
        raise AssertionError("persisted recovery was not reused")

    monkeypatch.setattr(catalog_embedder, "run_embed", fail_if_reembedded)
    assert run_dataset_pipeline_sync(config).skipped_stages == ["embed"]


def test_checksum_free_legacy_harvest_manifest_is_not_resume_evidence_and_recovers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_non_private_profile_registry(monkeypatch)
    registry = SourceRegistry(
        version=1,
        sources=(
            SourceSpec(
                name="source_a",
                family="worldbank",
                wave="A",
                endpoint="https://example.test/a",
                execution_tier="transport_ready",
                run_lane="empirical",
                publish_blocking=True,
            ),
        ),
    )
    monkeypatch.setattr(DatasetBatchConfig, "load_registry", lambda _self: registry)
    monkeypatch.setattr(catalog_harvester, "load_metrics_map", lambda _path: {})
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"harvest"}),
        run_profile="prod_core_blocking",
        resume=True,
    )
    calls: list[str] = []

    async def harvest_fixture(endpoint: str, _limit: int, _timeout: int) -> list[dict]:
        calls.append(endpoint)
        return [{"id": "fixture", "name": "Fixture"}]

    monkeypatch.setattr(catalog_harvester, "_harvest_worldbank", harvest_fixture)
    config.resume = False
    asyncio.run(catalog_harvester.harvest_sources(config))
    _record_stage_completion(config, "harvest")
    config.resume = True
    assert _should_skip_stage(config, "harvest")

    stage = json.loads((config.manifests_dir / "harvest.json").read_text(encoding="utf-8"))
    outcome = stage["metrics"]["source_outcomes"]["source_a"]
    manifest_path = Path(str(outcome["manifest_path"]))
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert raw.get("sha256")
    raw.pop("sha256")
    manifest_path.write_text(
        json.dumps(raw, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    assert catalog_pipeline._harvest_stage_receipt(config) is None
    assert not _should_skip_stage(config, "harvest")
    assert current_content_stage_receipt(config, "harvest") is None
    assert run_dataset_pipeline_sync(config).skipped_stages == []
    assert calls == ["https://example.test/a", "https://example.test/a"]
    assert _should_skip_stage(config, "harvest")

    repaired_stage = json.loads((config.manifests_dir / "harvest.json").read_text(encoding="utf-8"))
    repaired_outcome = repaired_stage["metrics"]["source_outcomes"]["source_a"]
    repaired_raw = json.loads(
        Path(str(repaired_outcome["manifest_path"])).read_text(encoding="utf-8")
    )
    assert repaired_raw.get("sha256")
    receipt = current_content_stage_receipt(config, "harvest")
    assert receipt is not None and receipt.get("state") == "current"

    def fail_if_harvested(*_args, **_kwargs):
        raise AssertionError("current harvest receipt was not reused")

    monkeypatch.setattr(catalog_harvester, "_harvest_worldbank", fail_if_harvested)
    assert run_dataset_pipeline_sync(config).skipped_stages == ["harvest"]


def test_interrupted_embed_state_retries_and_persists_current_generation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_non_private_profile_registry(monkeypatch)
    config = DatasetBatchConfig(
        snapshot_root=tmp_path / "snapshot",
        stages=frozenset({"embed"}),
        resume=True,
        embedding_model="fixture-model",
        embedding_dimension=4,
    )
    _create_empty_embedding_database(config)
    assert build_embedding_generation(
        rows=[],
        index_dir=config.index_dir,
        embedding_model="fixture-model",
        embedding_device="cpu",
        embedding_dimension=4,
    ) == (0, 4)
    _record_stage_completion(config, "embed")
    state = json.loads(config.stage_state_path.read_text(encoding="utf-8"))
    state["embed"]["status"] = "running"
    config.stage_state_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    assert not _should_skip_stage(config, "embed")
    assert current_content_stage_receipt(config, "embed") is None
    assert run_dataset_pipeline_sync(config).skipped_stages == []
    recovered = json.loads(config.stage_state_path.read_text(encoding="utf-8"))
    assert recovered["embed"]["status"] == "complete"
    receipt = current_content_stage_receipt(config, "embed")
    assert receipt is not None and receipt.get("state") == "current"

    def fail_if_reembedded(*_args, **_kwargs):
        raise AssertionError("persisted interrupted-stage recovery was not reused")

    monkeypatch.setattr(catalog_embedder, "run_embed", fail_if_reembedded)
    assert run_dataset_pipeline_sync(config).skipped_stages == ["embed"]


def test_omitted_required_outputs_reuses_recorded_paths(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    output = tmp_path / "output.txt"
    output.write_text("published\n", encoding="utf-8")
    save_stage_state(
        state_path,
        stage="fixture",
        status="complete",
        input_fingerprint="fixture-input",
        outputs=[output],
    )

    assert stage_can_skip(
        state_path,
        stage="fixture",
        input_fingerprint="fixture-input",
    )
