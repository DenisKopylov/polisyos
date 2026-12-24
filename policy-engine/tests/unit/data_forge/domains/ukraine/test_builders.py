from __future__ import annotations

import ast
import json
from itertools import permutations
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from polisyos.data_forge.domains.ukraine.builders import (
    MemoryAwareScheduler,
    ScheduledTask,
    _aggregate_employment_admin_panel,
    _augment_lookup_with_identity_bridge,
    _build_edr_identity_bridge,
    _build_household_distribution_observation_panel,
    _build_labor_validation_artifacts,
    _build_synthetic_multiscale_payload,
    _build_unique_name_lookup,
    _collect_graph_node_ids,
    _compact_locator_value,
    _directory_file_size_gib,
    _entity_scope_identity,
    _extract_unresolved_identity_rows,
    _filter_identity_bridge_inputs,
    _graph_arrays_from_edges,
    _identity_resolution_cohort_rows,
    _kernel_safe_id,
    _link_participants,
    _participant_resolution_coverage,
    _period_to_dates,
    _reindex_edge_arrays_to_node_subset,
    _resolve_agent_id,
    _resolve_agent_lookup,
    _select_contract_graph_node_ids,
    _select_procurement_frame,
    _stream_parquet_numeric_column_stats,
    _validation_subset,
    build_d3_stage,
    build_d4_stage,
    build_d5_stage,
)
from polisyos.data_forge.domains.ukraine.builders import sources as source_builders
from polisyos.data_forge.domains.ukraine.builders.release import (
    _build_graph_compression_bundle,
)
from polisyos.data_forge.domains.ukraine.manifests import (
    ArtifactRecord,
    BuildRunManifest,
    D5ReleaseHandoffRequest,
    load_manifest,
    write_manifest,
)
from polisyos.data_forge.domains.ukraine.models import (
    PipelineConfig,
    SourceConfig,
    StageId,
    build_default_pipeline_config,
)
from polisyos.data_forge.domains.ukraine.orchestrator import UkraineDataOrchestrator
from polisyos.ir.analytics.calibration import (
    CalibrationRunManifest,
    HoldoutScoresManifest,
    SpecificationCurveSummaryManifest,
    StrategicResponseMetricsManifest,
    TransportabilitySummaryManifest,
)
from polisyos.ir.model_layer.types import TimeFrequency
from polisyos.ir.observation.contracts import EntityScope, ObservationFamily
from polisyos.scientist.governance import (
    StrategicResponseRunner,
    build_family_eligibility_registry,
)
from polisyos.scientist.governance.blueprint_release import (
    run_verified_ukraine_d5_release,
)


def test_ukraine_builder_reads_canonical_l5_registry_without_regime_literals() -> None:
    registry = source_builders._load_l5_schema_regime_registry()
    calendar = source_builders._regime_calendar_from_l5_schema_registry(registry)
    source = source_builders.Path(source_builders.__file__).read_text(encoding="utf-8")

    assert tuple(row.regime_id for row in calendar.entries) == tuple(
        row.regime_id or row.schema_regime_id
        for row in sorted(registry.regimes.values(), key=lambda item: item.effective_start)
    )
    assert all(
        token not in source
        for token in (
            "regime_a",
            "regime_b",
            "ukraine_schema_v1",
            "ukraine_schema_v2",
        )
    )
    assert "2022-02-24" not in source


def test_memory_aware_scheduler_runs_tasks_in_order() -> None:
    scheduler = MemoryAwareScheduler(max_workers=4, memory_budget_gib=8.0)
    observed: list[str] = []

    results = scheduler.run(
        [
            ScheduledTask("a", 2.0, lambda: observed.append("a") or {"ok": True}),
            ScheduledTask("b", 3.0, lambda: observed.append("b") or {"ok": True}),
        ]
    )

    assert observed == ["a", "b"]
    assert list(results) == ["a", "b"]


def test_scientist_reexports_ir_owned_d4_release_read_contracts() -> None:
    """Keep Scientist's published names as consumers of the lower D4 schema."""
    from polisyos.scientist import governance

    assert governance.CalibrationRunManifest is CalibrationRunManifest
    assert governance.HoldoutScoresManifest is HoldoutScoresManifest
    assert governance.SpecificationCurveSummaryManifest is SpecificationCurveSummaryManifest
    assert governance.StrategicResponseMetricsManifest is StrategicResponseMetricsManifest
    assert governance.TransportabilitySummaryManifest is TransportabilitySummaryManifest


def test_memory_aware_scheduler_rejects_oversized_task() -> None:
    scheduler = MemoryAwareScheduler(max_workers=4, memory_budget_gib=4.0)

    with pytest.raises(ValueError, match="requests 8.00 GiB"):
        scheduler.run([ScheduledTask("too_big", 8.0, lambda: {"ok": False})])


def test_agent_lookup_normalizes_numeric_identity_keys() -> None:
    registry = pd.DataFrame(
        {
            "agent_id": ["agent::one", "agent::two"],
            "registration_code": ["08252623", "34971128"],
        }
    )

    lookup = _resolve_agent_lookup(registry)

    assert (
        _resolve_agent_id("08252623", lookup, identity_namespace="registration_code")
        == "agent::one"
    )
    assert (
        _resolve_agent_id("8252623", lookup, identity_namespace="registration_code") == "agent::one"
    )
    assert (
        _resolve_agent_id("34971128", lookup, identity_namespace="registration_code")
        == "agent::two"
    )


def test_agent_lookup_accepts_unambiguous_numeric_aliases_across_widths() -> None:
    registry = pd.DataFrame({"agent_id": ["agent::three"], "registration_code": ["0000000003"]})
    lookup = _resolve_agent_lookup(registry)

    for width in range(1, 11):
        assert (
            _resolve_agent_id(
                str(3).zfill(width),
                lookup,
                identity_namespace="registration_code",
            )
            == "agent::three"
        )
    assert _resolve_agent_id(3, lookup, identity_namespace="registration_code") == "agent::three"
    assert _resolve_agent_id(3.0, lookup, identity_namespace="registration_code") == "agent::three"
    assert _resolve_agent_id("registration_code::3", lookup) == "agent::three"
    assert _resolve_agent_id("agent::three", lookup) == "agent::three"


def test_agent_lookup_canonicalizes_integral_registry_scalars() -> None:
    registry = pd.DataFrame(
        {
            "agent_id": ["agent::three"],
            "registration_code": pd.Series([3.0], dtype="float64"),
        }
    )
    lookup = _resolve_agent_lookup(registry)

    assert _resolve_agent_id(3, lookup, identity_namespace="registration_code") == "agent::three"
    assert _resolve_agent_id(3.0, lookup, identity_namespace="registration_code") == "agent::three"
    for invalid in ([3], (3,), {"code": 3}, b"3"):
        assert _resolve_agent_id(invalid, lookup, identity_namespace="registration_code") is None
    malformed = registry.assign(registration_code=[[3]])
    assert _resolve_agent_id("registration_code::3", _resolve_agent_lookup(malformed)) is None
    assert _resolve_agent_id("registration_code::3.0", lookup) is None
    assert _resolve_agent_id("registration_code::-3", lookup) is None
    assert _resolve_agent_id(-3, lookup, identity_namespace="registration_code") is None


def test_agent_lookup_rejects_collisions_and_unregistered_agent_ids() -> None:
    registry = pd.DataFrame(
        {
            "agent_id": ["agent::one", "agent::two", "agent::three", "agent::four"],
            "registration_code": ["11111111", "22222222", "123", "shared"],
            "tax_id": [None, None, "shared", None],
            "edrpou": [None, None, None, "00000123"],
        }
    )

    lookup = _resolve_agent_lookup(registry)

    assert _resolve_agent_id("123", lookup) is None
    assert _resolve_agent_id("00000123", lookup) is None
    assert (
        _resolve_agent_id("123", lookup, identity_namespace="registration_code") == "agent::three"
    )
    assert _resolve_agent_id("123", lookup, identity_namespace="edrpou") == "agent::four"
    assert _resolve_agent_id("registration_code::123", lookup) == "agent::three"
    assert _resolve_agent_id("edrpou::00000123", lookup) == "agent::four"
    assert _resolve_agent_id("tax_id::shared", lookup) == "agent::three"
    assert _resolve_agent_id("shared", lookup) is None
    assert _resolve_agent_id("shared", lookup, identity_namespace="tax_id") == "agent::three"
    assert (
        _resolve_agent_id("shared", lookup, identity_namespace="registration_code") == "agent::four"
    )
    assert (
        _resolve_agent_id("tax_id::shared", lookup, identity_namespace="registration_code") is None
    )
    assert _resolve_agent_id("agent::three", lookup) == "agent::three"
    assert _resolve_agent_id("agent::foreign", lookup) is None
    assert _resolve_agent_id("agent:three", lookup) is None
    assert _resolve_agent_id("agent-three", lookup) is None
    assert _resolve_agent_id("registration_code:123", lookup) is None
    assert _resolve_agent_id("agent_id::three", lookup) is None
    assert _resolve_agent_id(None, lookup) is None
    assert (
        _resolve_agent_id(
            "11111111",
            lookup,
            identity_namespace="registration_code",
        )
        == "agent::one"
    )


def test_agent_lookup_rejects_registration_alias_collisions_across_widths() -> None:
    registry = pd.DataFrame(
        {
            "agent_id": ["agent::short", "agent::padded"],
            "registration_code": ["3", "00000003"],
        }
    )
    lookup = _resolve_agent_lookup(registry)

    for width in range(1, 11):
        value = str(3).zfill(width)
        assert _resolve_agent_id(value, lookup, identity_namespace="registration_code") is None
    assert _resolve_agent_id(3, lookup, identity_namespace="registration_code") is None
    assert _resolve_agent_id(3.0, lookup, identity_namespace="registration_code") is None


def test_agent_id_namespace_is_separate_from_registration_code() -> None:
    registry = pd.DataFrame(
        {
            "agent_id": ["agent::one", "agent::two"],
            "registration_code": ["other", "one"],
        }
    )
    lookup = _resolve_agent_lookup(registry)

    assert _resolve_agent_id("agent::one", lookup) == "agent::one"
    assert _resolve_agent_id("registration_code::one", lookup) == "agent::two"
    assert _resolve_agent_id("agent::one", lookup, identity_namespace="registration_code") is None
    assert _resolve_agent_id("one", lookup) is None
    assert (
        _resolve_agent_id(
            "one",
            lookup,
            identity_namespace="registration_code",
        )
        == "agent::two"
    )
    assert _resolve_agent_id("agent:one", lookup) is None


def test_participant_linking_rejects_unique_nonmatching_namespace() -> None:
    registry = pd.DataFrame(
        {
            "agent_id": ["agent::one", "agent::two"],
            "registration_code": ["11111111", "22222222"],
            "tax_id": [None, "99999999"],
        }
    )
    linked = _link_participants(
        pd.DataFrame(
            {
                "source_agent_id": ["99999999", "11111111", "agent::one"],
                "target_agent_id": ["11111111", "99999999", "agent::two"],
            }
        ),
        lookup=_resolve_agent_lookup(registry),
        identity_namespace="registration_code",
        source_col="source_agent_id",
        target_col="target_agent_id",
        source_out="source_agent_id",
        target_out="target_agent_id",
    )

    assert pd.isna(linked.loc[0, "source_agent_id"])
    assert linked.loc[0, "target_agent_id"] == "agent::one"
    assert linked.loc[1, "source_agent_id"] == "agent::one"
    assert pd.isna(linked.loc[1, "target_agent_id"])
    assert pd.isna(linked.loc[2, "source_agent_id"])
    assert pd.isna(linked.loc[2, "target_agent_id"])


def test_participant_resolution_coverage_counts_raw_vs_resolved_identities() -> None:
    frame = pd.DataFrame(
        {
            "_source_agent_raw_id": ["08252623", "08252623", "34971128", ""],
            "_target_agent_raw_id": ["14361575", "14361575", None, ""],
            "source_agent_id": ["agent::a", "agent::a", None, None],
            "target_agent_id": ["agent::b", "agent::b", None, None],
        }
    )

    coverage, resolved, total = _participant_resolution_coverage(
        frame,
        raw_columns=["_source_agent_raw_id", "_target_agent_raw_id"],
        resolved_columns=["source_agent_id", "target_agent_id"],
    )

    assert coverage == pytest.approx(2 / 3)
    assert resolved == 2
    assert total == 3


def test_identity_resolution_cohort_rows_preserve_the_unique_coverage_denominator() -> None:
    frame = pd.DataFrame(
        {
            "_source_agent_raw_id": ["08252623", "08252623", "34971128"],
            "_target_agent_raw_id": ["14361575", "14361575", None],
            "source_agent_id": ["agent::a", "agent::a", None],
            "target_agent_id": ["agent::b", "agent::b", None],
        }
    )

    rows = _identity_resolution_cohort_rows(
        frame,
        cohort="spending",
        raw_identity_columns=(
            "_source_agent_raw_id",
            "_target_agent_raw_id",
        ),
    )

    assert rows == [
        {"cohort": "spending", "raw_identity": "08252623"},
        {"cohort": "spending", "raw_identity": "14361575"},
        {"cohort": "spending", "raw_identity": "34971128"},
    ]


def test_validation_subset_downsamples_large_runtime_frames(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POLISYOS_UKRAINE_DATA_BINDINGS_AGENT_LIMIT", "2")
    monkeypatch.setenv("POLISYOS_UKRAINE_DATA_BINDINGS_CELL_LIMIT", "1")
    runtime_agents = pd.DataFrame(
        {
            "agent_id": ["agent::1", "agent::2", "agent::3"],
            "cell_id": ["cell::a", "cell::a", "cell::b"],
        }
    )
    cell_registry = pd.DataFrame(
        {
            "cell_id": ["cell::a", "cell::b"],
            "region_code": ["01", "02"],
            "sector_id": ["A", "B"],
            "agent_count": [2, 1],
        }
    )
    cell_state = pd.DataFrame(
        {
            "cell_id": ["cell::a", "cell::b"],
            "region_numeric": [0, 1],
            "sector_numeric": [0, 1],
            "population": [10.0, 5.0],
            "employment": [4.0, 2.0],
            "output": [100.0, 50.0],
            "distress_score": [0.1, 0.2],
            "public_service_index": [0.3, 0.4],
        }
    )

    originals = [frame.copy(deep=True) for frame in (runtime_agents, cell_registry, cell_state)]
    agents_subset, cells_subset, cell_state_subset, warnings = _validation_subset(
        runtime_agents,
        cell_registry,
        cell_state,
    )

    assert len(agents_subset) == 2
    assert len(cells_subset) == 1
    assert len(cell_state_subset) == 1
    assert warnings == [
        "bindings_validation_agent_sampled:2/3",
        "bindings_validation_cell_sampled:1/2",
    ]
    assert agents_subset["agent_id"].tolist() == ["agent::1", "agent::2"]
    assert cells_subset["cell_id"].tolist() == cell_state_subset["cell_id"].tolist() == ["cell::a"]
    agents_subset.loc[0, "agent_id"] = "mutated returned diagnostic subset"
    cells_subset.loc[0, "cell_id"] = "mutated returned diagnostic subset"
    cell_state_subset.loc[0, "population"] = 999.0
    for actual, original in zip(
        (runtime_agents, cell_registry, cell_state), originals, strict=True
    ):
        pd.testing.assert_frame_equal(actual, original)


def test_stream_parquet_numeric_column_stats_streams_mean_and_head(tmp_path) -> None:
    path = tmp_path / "observations.parquet"
    pd.DataFrame(
        {
            "observed_value": [-2.0, None, 3.0, -5.0],
            "other": ["a", "b", "c", "d"],
        }
    ).to_parquet(path, index=False)

    mean_abs, head = _stream_parquet_numeric_column_stats(path, "observed_value", head_limit=2)

    assert mean_abs == pytest.approx((2.0 + 3.0 + 5.0) / 3.0)
    assert head.tolist() == [-2.0, 3.0]


def test_directory_file_size_gib_sums_only_files(tmp_path) -> None:
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    (bundle_dir / "a.bin").write_bytes(b"a" * 1024)
    (bundle_dir / "b.bin").write_bytes(b"b" * 2048)
    (bundle_dir / "nested").mkdir()
    (bundle_dir / "nested" / "c.bin").write_bytes(b"c" * 4096)

    size_gib = _directory_file_size_gib(bundle_dir)

    assert size_gib == pytest.approx((1024 + 2048) / (1024**3))


def test_select_procurement_frame_prefers_spending_contracts_proxy(tmp_path) -> None:
    config = build_default_pipeline_config(root=tmp_path / "ukraine")
    proxy_path = (
        config.build_root.normalized_dir
        / "spending_contracts_procurement_proxy"
        / "procurement_contracts_monthly.parquet"
    )
    proxy_path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "buyer_agent_id": ["11111111"],
            "supplier_agent_id": ["22222222"],
            "amount": [100.0],
            "period_id": ["2024-01"],
            "registration_code": ["11111111"],
        }
    ).to_parquet(proxy_path, index=False)

    frame, source_id, warnings = _select_procurement_frame(config)

    assert source_id == "spending_contracts_procurement_proxy"
    assert frame.loc[0, "buyer_agent_id"] == "11111111"
    assert warnings == ["procurement_source_selected:spending_contracts_procurement_proxy"]


def test_collect_graph_node_ids_includes_non_runtime_edge_nodes() -> None:
    trade = pd.DataFrame(
        {
            "source_agent_id": ["agent::runtime", "agent::customs"],
            "target_agent_id": ["agent::partner", "agent::runtime"],
        }
    )

    node_ids = _collect_graph_node_ids(
        base_node_ids=["agent::runtime"],
        edge_frames=[(trade, "source_agent_id", "target_agent_id")],
    )

    assert node_ids == ["agent::customs", "agent::partner", "agent::runtime"]


@pytest.mark.parametrize(
    ("row", "node_ids", "reason"),
    [
        ({"period_id": "not-a-period"}, None, "unknown_period"),
        ({"target_agent_id": None}, None, "missing_endpoint"),
        ({"target_agent_id": "agent::outside"}, ["agent::a", "agent::b"], "unknown_endpoint"),
    ],
)
def test_graph_edges_refuse_invalid_periods_and_endpoints_with_stable_row_reasons(
    row: dict[str, object],
    node_ids: list[str] | None,
    reason: str,
) -> None:
    record: dict[str, object] = {
        "source_agent_id": "agent::a",
        "target_agent_id": "agent::b",
        "trade_value": 1.0,
        "period_id": "2025-01",
    }
    record.update(row)

    arrays = _graph_arrays_from_edges(
        pd.DataFrame([record]),
        src_col="source_agent_id",
        dst_col="target_agent_id",
        weight_col="trade_value",
        node_ids=node_ids,
    )
    assert int(arrays["input_edge_count"]) == 1
    assert int(arrays["accepted_edge_count"]) == 0
    assert int(arrays["rejected_edge_count"]) == 1
    assert arrays["rejected_edge_reason_counts"] == f'{{"{reason}":1}}'
    assert f'"reason":"{reason}"' in arrays["rejected_edge_rows"][0]


@pytest.mark.parametrize(
    ("node_ids", "reason"),
    [
        (["agent::a", "agent::a"], "graph_node_ids_must_be_unique"),
        (["agent::a", 2], "graph_node_id_type_invalid"),
    ],
)
def test_graph_axis_rejects_duplicate_or_mixed_type_identifiers(
    node_ids: list[object],
    reason: str,
) -> None:
    source = pd.DataFrame(
        {
            "source_agent_id": ["agent::a"],
            "target_agent_id": ["agent::b"],
            "trade_value": [1.0],
            "period_id": ["2025-01"],
        }
    )

    with pytest.raises(ValueError, match=reason):
        _graph_arrays_from_edges(
            source,
            src_col="source_agent_id",
            dst_col="target_agent_id",
            weight_col="trade_value",
            node_ids=node_ids,
        )


def test_graph_edges_reject_numeric_identifier_before_string_conversion() -> None:
    source = pd.DataFrame(
        {
            "source_agent_id": [17],
            "target_agent_id": ["agent::b"],
            "trade_value": [1.0],
            "period_id": ["2025-01"],
        }
    )

    with pytest.raises(ValueError, match="graph_node_id_type_invalid:source_agent_id"):
        _graph_arrays_from_edges(
            source,
            src_col="source_agent_id",
            dst_col="target_agent_id",
            weight_col="trade_value",
        )


def test_eight_node_axes_round_trip_all_24_small_permutations_and_two_edge_orders() -> None:
    node_ids = [f"agent::{index}" for index in range(8)]
    edges = pd.DataFrame(
        {
            "source_agent_id": [node_ids[0], node_ids[2], node_ids[4], node_ids[6]],
            "target_agent_id": [node_ids[1], node_ids[3], node_ids[5], node_ids[7]],
            "trade_value": [10.0, 20.0, 30.0, 40.0],
            "period_id": ["2025-01", "2025-02", "2025-03", "2025-04"],
        }
    )

    for permuted_first_four in permutations(node_ids[:4]):
        permuted_axis = [*permuted_first_four, *node_ids[4:]]
        for edge_rows in (edges, edges.iloc[::-1].reset_index(drop=True)):
            arrays = _graph_arrays_from_edges(
                edge_rows,
                src_col="source_agent_id",
                dst_col="target_agent_id",
                weight_col="trade_value",
                node_ids=permuted_axis,
            )
            resolved_sources = np.asarray(arrays["node_ids"])[arrays["src_index"]]
            resolved_targets = np.asarray(arrays["node_ids"])[arrays["dst_index"]]
            np.testing.assert_array_equal(resolved_sources, arrays["src_ids"])
            np.testing.assert_array_equal(resolved_targets, arrays["dst_ids"])
            assert arrays["node_ids"].tolist() == permuted_axis


def test_select_contract_graph_node_ids_caps_dense_contract_size() -> None:
    frame = pd.DataFrame(
        {
            "source_agent_id": ["agent::a", "agent::a", "agent::b", "agent::c"],
            "target_agent_id": ["agent::b", "agent::c", "agent::c", "agent::d"],
            "trade_value": [10.0, 3.0, 5.0, 1.0],
            "period_id": ["2025-01"] * 4,
        }
    )
    arrays = _graph_arrays_from_edges(
        frame,
        src_col="source_agent_id",
        dst_col="target_agent_id",
        weight_col="trade_value",
    )

    node_ids = _select_contract_graph_node_ids([arrays], max_nodes=2)

    assert node_ids == ["agent::b", "agent::a"]


def test_d1_d5_compression_preserves_units_keys_hashes_and_duplicate_events() -> None:
    source_hash = "a" * 64
    other_hash = "c" * 64
    source_rows = pd.DataFrame(
        {
            "source_agent_id": ["agent::a"] * 4,
            "target_agent_id": ["agent::b"] * 4,
            "trade_value": [30.0] * 4,
            "period_id": ["2025-01", "2025-01", "2025-01", "2025-02"],
            "source_snapshot_id": ["snapshot-1"] * 4,
            "schema_version": ["1.0"] * 4,
            "record_hash": [source_hash, source_hash, other_hash, "d" * 64],
            "key": ["event-dup", "event-dup", "event-usd", "event-next-period"],
            "unit": ["UAH", "UAH", "USD", "UAH"],
            "relationship": ["trade_purchase", "trade_purchase", None, "trade_purchase"],
            "status": ["observed", "observed", "candidate", "observed"],
        }
    )
    arrays = _graph_arrays_from_edges(
        source_rows,
        src_col="source_agent_id",
        dst_col="target_agent_id",
        weight_col="trade_value",
    )
    reordered = _graph_arrays_from_edges(
        source_rows.iloc[::-1].reset_index(drop=True),
        src_col="source_agent_id",
        dst_col="target_agent_id",
        weight_col="trade_value",
    )
    assert set(arrays) == set(reordered)
    for name in arrays:
        np.testing.assert_array_equal(arrays[name], reordered[name])
    reindexed = _reindex_edge_arrays_to_node_subset(arrays, node_ids=["agent::a", "agent::b"])
    assert set(reindexed) == set(arrays)
    for name in arrays:
        np.testing.assert_array_equal(arrays[name], reindexed[name])

    runtime_agents = pd.DataFrame(
        {
            "agent_id": ["agent::a", "agent::b"],
            "cell_id": ["cell::src", "cell::dst"],
        }
    )
    bundle = _build_graph_compression_bundle(runtime_agents, graph_layers={"trade": arrays})
    assert bundle == _build_graph_compression_bundle(
        runtime_agents, graph_layers={"trade": reordered}
    )
    layer = bundle["layers"][0]
    assert layer["n_original_edges"] == 4
    assert layer["n_original_events"] == 4
    assert layer["n_compressed_edges"] == 3
    assert layer["n_compressed_events"] == 4
    compressed_by_unit_period = {
        (row["unit"], row["period_id"]): row for row in layer["compressed_edges"]
    }
    duplicate_events = compressed_by_unit_period[("UAH", "2025-01")]
    assert duplicate_events["weight"] == 60.0
    assert duplicate_events["event_count"] == 2
    assert duplicate_events["relationship"] == "trade_purchase"
    assert duplicate_events["status"] == "observed"
    assert duplicate_events["source_snapshot_id"] == "snapshot-1"
    assert duplicate_events["edge_keys"] == ["event-dup", "event-dup"]
    assert duplicate_events["source_record_hashes"] == [source_hash, source_hash]
    assert duplicate_events["source_record_hash_count"] == 2
    assert compressed_by_unit_period[("USD", "2025-01")]["weight"] == 30.0
    assert compressed_by_unit_period[("USD", "2025-01")]["status"] == "candidate"
    assert compressed_by_unit_period[("USD", "2025-01")]["relationship"] is None
    assert duplicate_events["period_id"] == "2025-01"
    assert compressed_by_unit_period[("UAH", "2025-02")]["weight"] == 30.0
    assert bundle["schema_version"] == "1.1"


@pytest.mark.parametrize("missing_weight", [None, np.nan, "unparseable", np.inf])
def test_d1_graph_records_invalid_weight_rejection_and_preserves_zero(
    missing_weight: object,
) -> None:
    source = pd.DataFrame(
        {
            "source_agent_id": ["agent::a"],
            "target_agent_id": ["agent::b"],
            "trade_value": [missing_weight],
            "period_id": ["2025-01"],
        }
    )
    rejected = _graph_arrays_from_edges(
        source,
        src_col="source_agent_id",
        dst_col="target_agent_id",
        weight_col="trade_value",
    )
    assert int(rejected["input_edge_count"]) == 1
    assert int(rejected["accepted_edge_count"]) == 0
    assert int(rejected["rejected_edge_count"]) == 1
    assert rejected["rejected_edge_reason_counts"] == '{"invalid_weight":1}'
    assert '"reason":"invalid_weight"' in rejected["rejected_edge_rows"][0]
    assert rejected["weight"].size == 0

    observed_zero = source.assign(trade_value=[0.0])
    arrays = _graph_arrays_from_edges(
        observed_zero,
        src_col="source_agent_id",
        dst_col="target_agent_id",
        weight_col="trade_value",
    )
    np.testing.assert_array_equal(arrays["weight"], np.asarray([0.0]))
    zero_bundle = _build_graph_compression_bundle(
        pd.DataFrame({"agent_id": ["agent::a", "agent::b"], "cell_id": [pd.NA, None]}),
        graph_layers={"trade": arrays},
    )
    zero_layer = json.loads(json.dumps(zero_bundle, sort_keys=True, allow_nan=False))["layers"][0]
    assert zero_layer["n_original_events"] == zero_layer["n_compressed_events"] == 1
    assert zero_layer["compressed_edges"][0]["weight"] == 0.0
    assert zero_layer["compressed_edges"][0]["event_count"] == 1


def test_d1_public_service_graph_refuses_an_absent_weight_column() -> None:
    with pytest.raises(ValueError, match="requires the observed 'payment_amount' weight"):
        source_builders._build_d1_graph_layers(
            runtime_agents=pd.DataFrame({"agent_id": ["agent::1"]}),
            tax_risk=pd.DataFrame(
                {
                    "agent_id": pd.Series(dtype="string"),
                    "tax_debt": pd.Series(dtype=float),
                    "risk_score": pd.Series(dtype=float),
                }
            ),
            trade=pd.DataFrame(
                {
                    "source_agent_id": pd.Series(dtype="string"),
                    "target_agent_id": pd.Series(dtype="string"),
                    "trade_value": pd.Series(dtype=float),
                    "period_id": pd.Series(dtype="string"),
                }
            ),
            nszu=pd.DataFrame(
                {
                    "source_agent_id": ["agent::1"],
                    "target_agent_id": ["agent::1"],
                    "period_id": ["2025-01"],
                }
            ),
        )


@pytest.mark.parametrize(
    ("tax_debt", "risk_score"),
    [(None, 0.1), (1.0, np.nan)],
)
def test_d1_distress_graph_refuses_missing_components_but_keeps_observed_zero(
    tax_debt: object,
    risk_score: object,
) -> None:
    runtime_agents = pd.DataFrame({"agent_id": ["agent::1"]})
    empty_trade = pd.DataFrame(
        {
            "source_agent_id": pd.Series(dtype="string"),
            "target_agent_id": pd.Series(dtype="string"),
            "trade_value": pd.Series(dtype=float),
            "period_id": pd.Series(dtype="string"),
        }
    )
    empty_payments = pd.DataFrame(
        {
            "source_agent_id": pd.Series(dtype="string"),
            "target_agent_id": pd.Series(dtype="string"),
            "payment_amount": pd.Series(dtype=float),
            "period_id": pd.Series(dtype="string"),
        }
    )

    with pytest.raises(ValueError, match="D1 distress graph requires finite observed"):
        source_builders._build_d1_graph_layers(
            runtime_agents=runtime_agents,
            tax_risk=pd.DataFrame(
                {
                    "agent_id": ["agent::1"],
                    "period_id": ["2025-01"],
                    "tax_debt": [tax_debt],
                    "risk_score": [risk_score],
                }
            ),
            trade=empty_trade,
            nszu=empty_payments,
        )

    layers, _, _ = source_builders._build_d1_graph_layers(
        runtime_agents=runtime_agents,
        tax_risk=pd.DataFrame(
            {
                "agent_id": ["agent::1"],
                "period_id": ["2025-01"],
                "tax_debt": [0.0],
                "risk_score": [0.0],
            }
        ),
        trade=empty_trade,
        nszu=empty_payments,
    )
    np.testing.assert_array_equal(layers["distress"]["weight"], np.asarray([0.0]))


def test_d5_compression_keeps_unlocated_agents_separate_through_json_roundtrip(
    tmp_path: Path,
) -> None:
    source_rows = pd.DataFrame(
        {
            "source_agent_id": [
                "agent::u1",
                "agent::u3",
                "agent::u1",
                "agent::k1",
                "agent::k1",
            ],
            "target_agent_id": [
                "agent::u2",
                "agent::u4",
                "agent::k1",
                "agent::u2",
                "agent::k2",
            ],
            "trade_value": [30.0, 40.0, 5.0, 7.0, 9.0],
            "period_id": ["2025-01"] * 5,
            "unit": ["UAH"] * 5,
            "status": ["observed"] * 5,
            "event_count": [1] * 5,
        }
    )
    arrays = _graph_arrays_from_edges(
        source_rows,
        src_col="source_agent_id",
        dst_col="target_agent_id",
        weight_col="trade_value",
    )
    runtime_agents = pd.DataFrame(
        {
            "agent_id": [
                "agent::u1",
                "agent::u2",
                "agent::u3",
                "agent::u4",
                "agent::k1",
                "agent::k2",
            ],
            "cell_id": [pd.NA, None, np.nan, " unknown ", "cell::one", "two"],
        }
    )

    bundle = _build_graph_compression_bundle(runtime_agents, graph_layers={"trade": arrays})
    artifact = tmp_path / "graph_compression_bundle.json"
    artifact.write_text(json.dumps(bundle, sort_keys=True, allow_nan=False), encoding="utf-8")
    reopened = json.loads(artifact.read_text(encoding="utf-8"))
    rows = reopened["layers"][0]["compressed_edges"]
    observed = {(row["src_group"], row["dst_group"]): row["weight"] for row in rows}
    assert observed == {
        ("unlocated-agent::agent::u1", "unlocated-agent::agent::u2"): 30.0,
        ("unlocated-agent::agent::u3", "unlocated-agent::agent::u4"): 40.0,
        ("unlocated-agent::agent::u1", "cell::one"): 5.0,
        ("cell::one", "unlocated-agent::agent::u2"): 7.0,
        ("cell::one", "cell::two"): 9.0,
    }
    assert reopened["layers"][0]["n_compressed_edges"] == 5
    assert reopened["layers"][0]["n_original_events"] == 5
    assert reopened["layers"][0]["n_compressed_events"] == 5
    assert sum(row["weight"] for row in rows) == 91.0
    assert not any(
        row["src_group"].startswith("bucket::") or row["dst_group"].startswith("bucket::")
        for row in rows
    )
    conflicting_registry = pd.DataFrame(
        {"agent_id": ["agent::u1", "agent::u1"], "cell_id": [pd.NA, "cell::one"]}
    )
    with pytest.raises(ValueError, match="conflicting cell assignments"):
        _build_graph_compression_bundle(conflicting_registry, graph_layers={"trade": arrays})


def test_reindex_edge_arrays_to_node_subset_filters_non_selected_nodes() -> None:
    frame = pd.DataFrame(
        {
            "source_agent_id": ["agent::a", "agent::a", "agent::c"],
            "target_agent_id": ["agent::b", "agent::c", "agent::b"],
            "trade_value": [10.0, 3.0, 1.0],
            "period_id": ["2025-01"] * 3,
        }
    )
    arrays = _graph_arrays_from_edges(
        frame,
        src_col="source_agent_id",
        dst_col="target_agent_id",
        weight_col="trade_value",
    )

    compact = _reindex_edge_arrays_to_node_subset(arrays, node_ids=["agent::a", "agent::b"])

    assert compact["node_ids"].tolist() == ["agent::a", "agent::b"]
    assert compact["src_ids"].tolist() == ["agent::a"]
    assert compact["dst_ids"].tolist() == ["agent::b"]
    assert compact["weight"].tolist() == [10.0]


def test_kernel_safe_id_rewrites_invalid_observation_delimiters() -> None:
    value = _kernel_safe_id("obs", "budget_managers", "is_budget_manager", "00000000", prefix="obs")

    assert value == "obs.budget_managers.is_budget_manager.00000000"


def test_period_to_dates_supports_yyyymm_m_and_quarter_formats() -> None:
    month_start, month_end = _period_to_dates("2024M03", TimeFrequency.MONTH)
    quarter_start, quarter_end = _period_to_dates("2024Q2", TimeFrequency.QUARTER)

    assert month_start.isoformat() == "2024-03-01"
    assert month_end.isoformat() == "2024-03-31"
    assert quarter_start.isoformat() == "2024-04-01"
    assert quarter_end.isoformat() == "2024-06-30"


def test_compact_locator_value_hashes_overlong_labels() -> None:
    value = _compact_locator_value("X" * 200, max_length=32, prefix="sector")

    assert value is not None
    assert value.startswith("sector.")
    assert len(value) <= 32


def test_entity_scope_identity_uses_identity_columns_when_agent_id_missing() -> None:
    source = SourceConfig(
        source_id="customs_trade",
        display_name="Customs trade",
        stage_id=StageId.D1,
        normalized_artifact="trade_exposure_monthly.parquet",
        required_columns=[
            "source_agent_id",
            "target_agent_id",
            "trade_value",
            "period_id",
        ],
        observation_family=ObservationFamily.TRADE_EXPOSURE,
        entity_scope=EntityScope.AGENT,
        identity_columns=["source_agent_id", "target_agent_id"],
    )
    row = pd.Series({"source_agent_id": "agent::source", "target_agent_id": "agent::target"})

    entity_id, cell_id, region_code, sector_id = _entity_scope_identity(source, row)

    assert entity_id == "agent::source"
    assert cell_id is None
    assert region_code is None
    assert sector_id is None


def test_build_synthetic_multiscale_payload_sanitizes_huge_cell_metrics() -> None:
    runtime_agents = pd.DataFrame(
        {
            "agent_id": ["agent::1", "agent::2"],
            "revenue": [100.0, 200.0],
            "employees": [1.0, 0.0],
            "region_numeric": [0.0, 1.0],
            "assets": [10.0, 20.0],
            "liabilities": [1.0, 2.0],
        }
    )
    cell_registry = pd.DataFrame({"cell_id": ["cell::1"]})
    cell_state = pd.DataFrame(
        {
            "cell_id": ["cell::1"],
            "region_numeric": [0],
            "sector_numeric": [0],
            "population": [4.2948885745430835e29],
            "employment": [4.2948885745430835e29],
            "output": [1000.0],
            "distress_score": [5.0],
            "public_service_index": [3.0],
        }
    )

    payload = _build_synthetic_multiscale_payload(runtime_agents, cell_registry, cell_state)

    assert payload["cells"]["population"] == [1_000_000_000.0]
    assert payload["cells"]["employment"] == [1_000_000_000.0]
    assert payload["cells"]["distress_score"] == [1.0]
    assert payload["cells"]["public_service_index"] == [1.0]


def test_build_d4_stage_emits_only_a_purpose_limited_governance_handoff(
    tmp_path,
) -> None:
    config = build_default_pipeline_config(root=tmp_path / "ukraine")
    result = build_d4_stage(config)

    assert not result.findings
    assert set(result.outputs) == {"d4_governance_request.json"}
    request = json.loads(
        (config.build_root.calibration_dir / "d4" / "d4_governance_request.json").read_text(
            encoding="utf-8"
        )
    )
    assert request["authority_purpose"] == "producer_governance_handoff"
    assert "governance_admissibility" in request["may_not_use_for"]
    assert "coverage_threshold" not in request
    assert "waived_signoff_families" not in request
    assert "governance_verdict" not in request


def test_family_eligibility_registry_respects_signoff_waivers() -> None:
    observation_panel = pd.DataFrame(
        {
            "family": ["budget_flows", "procurement_flows"],
            "coverage_estimate": [0.97, 0.60],
            "measurement_bias_flag": [False, False],
            "source_id": [
                "budget_transactions",
                "spending_contracts_procurement_proxy",
            ],
            "identification_mode": ["point_identified", "proxy_identified"],
            "source_confidence_tier": ["validated", "validated"],
            "proxy_source_id": [None, "spending_contracts_procurement_proxy"],
        }
    )

    observation_panel["period_id"] = "2024-01"
    observation_panel["time_grain"] = "M"
    registry = build_family_eligibility_registry(
        observation_panel,
        coverage_threshold=0.95,
        spending_coverage=0.97,
        procurement_coverage=0.60,
        waived_families=[ObservationFamily.PROCUREMENT_FLOWS],
    )

    procurement_entry = registry.families[ObservationFamily.PROCUREMENT_FLOWS.value]
    assert procurement_entry.signoff_waived is True
    assert procurement_entry.tier.value == "B"
    assert "signoff_waived_by_policy" in procurement_entry.reasons
    registry.require_final_signoff_ready(
        [ObservationFamily.BUDGET_FLOWS, ObservationFamily.PROCUREMENT_FLOWS]
    )


def test_strategic_required_channel_count_excludes_waived_families() -> None:
    assert StrategicResponseRunner.required_channel_count() == 3
    assert (
        StrategicResponseRunner.required_channel_count(
            waived_families=[ObservationFamily.PROCUREMENT_FLOWS]
        )
        == 2
    )


def test_edr_identity_bridge_emits_name_match_as_unaccepted_candidate(tmp_path) -> None:
    agent_registry = pd.DataFrame(
        {
            "agent_id": ["agent::one", "agent::two"],
            "registration_code": ["11111111", "22222222"],
            "region_code": ["01", "02"],
            "name": ["ACME TRADE LLC", "BETA SERVICES"],
        }
    )
    unresolved_rows = pd.DataFrame(
        {
            "raw_registration_code": ["99999999"],
            "normalized_raw_registration_code": ["99999999"],
            "source_family": ["procurement_flows"],
            "source_id": ["spending_contracts_procurement_proxy"],
            "counterparty_name": ["ACME TRADE LLC"],
            "counterparty_name_key": ["ACME TRADE LLC"],
            "region_code": [None],
            "period_id": ["2025-01"],
            "amount_weight": [1500.0],
            "observation_count": [1],
        }
    )

    unresolved, candidates, resolved, manifest = _build_edr_identity_bridge(
        build_root=build_default_pipeline_config(root=tmp_path / "ukraine").build_root,
        agent_registry=agent_registry,
        unresolved_rows=unresolved_rows,
    )

    assert len(unresolved) == 1
    assert len(candidates) == 1
    assert resolved.empty
    candidate = candidates.iloc[0]
    assert candidate["candidate_agent_id"] == "agent::one"
    assert candidate["candidate_status"] == "candidate_only"
    assert candidate["evidence_status"] == "name_heuristic_only"
    assert pd.isna(candidate["match_confidence"])
    assert candidate["review_reason"] == "territory_unknown"
    assert candidate["raw_registration_code"] == "99999999"
    assert candidate["source_family"] == "procurement_flows"
    assert candidate["source_id"] == "spending_contracts_procurement_proxy"
    assert pd.isna(candidate["region_code"])
    assert candidate["territory_status"] == "unknown"
    assert pd.isna(candidate["region_match"])
    assert candidate["period_id"] == "2025-01"
    assert pd.isna(candidate["candidate_period_id"])
    assert candidate["candidate_period_status"] == "not_established"
    assert manifest["resolved_matches"] == 0

    registry_lookup = _resolve_agent_lookup(agent_registry)
    claimed_resolution = pd.DataFrame(
        {"normalized_raw_registration_code": ["99999999"], "agent_id": ["agent::one"]}
    )
    augmented = _augment_lookup_with_identity_bridge(registry_lookup, claimed_resolution)
    assert _resolve_agent_id("99999999", augmented) is None
    assert (
        _resolve_agent_id(
            "11111111",
            augmented,
            identity_namespace="registration_code",
        )
        == "agent::one"
    )


def test_edr_identity_bridge_preserves_each_source_region_and_period(tmp_path) -> None:
    agent_registry = pd.DataFrame(
        {
            "agent_id": ["agent::one", "agent::two"],
            "registration_code": ["11111111", "22222222"],
            "tax_id": [None, "99999999"],
            "region_code": ["01", "02"],
            "name": ["ACME TRADE LLC", "BETA SERVICES"],
        }
    )
    unresolved_rows = pd.DataFrame(
        {
            "raw_registration_code": ["99999999", "99999999", "99999999"],
            "normalized_raw_registration_code": ["99999999", "99999999", "99999999"],
            "source_family": ["budget_flows", "procurement_flows", "procurement_flows"],
            "source_id": ["spending_full", "prozorro_a", "prozorro_b"],
            "counterparty_name": ["ACME TRADE LLC"] * 3,
            "counterparty_name_key": ["ACME TRADE LLC"] * 3,
            "region_code": ["01", "02", None],
            "period_id": ["2024-01", "2025-01", "2026-02"],
            "amount_weight": [10.0, 20.0, 30.0],
            "observation_count": [1, 1, 1],
        }
    )

    _, candidates, resolved, _ = _build_edr_identity_bridge(
        build_root=build_default_pipeline_config(root=tmp_path / "ukraine").build_root,
        agent_registry=agent_registry,
        unresolved_rows=unresolved_rows,
    )

    assert resolved.empty
    assert candidates["source_id"].tolist() == ["spending_full", "prozorro_a", "prozorro_b"]
    assert candidates["region_code"].tolist()[:2] == ["01", "02"]
    assert pd.isna(candidates.iloc[2]["region_code"])
    assert candidates["period_id"].tolist() == ["2024-01", "2025-01", "2026-02"]
    assert candidates["territory_status"].tolist() == ["same", "different", "unknown"]
    assert candidates["region_match"].tolist()[:2] == [True, False]
    assert pd.isna(candidates.iloc[2]["region_match"])
    assert candidates["candidate_period_id"].isna().all()
    assert candidates["candidate_period_status"].tolist() == ["not_established"] * 3


def test_unresolved_identity_candidates_keep_unknown_geography_and_exact_contributors(
    tmp_path: Path,
) -> None:
    source_hash = "a" * 64
    unresolved_rows = _extract_unresolved_identity_rows(
        pd.DataFrame(
            {
                "raw_registration_code": ["99999999", "99999999"],
                "agent_id": [None, None],
                "counterparty_name": ["ACME TRADE LLC", "ACME TRADE LLC"],
                "region_code": [None, None],
                "period_id": ["2025-01", "2025-01"],
                "amount": [30.0, 30.0],
                "source_snapshot_id": ["snapshot-1", "snapshot-1"],
                "record_hash": [source_hash, source_hash],
            }
        ),
        raw_column="raw_registration_code",
        resolved_column="agent_id",
        family=ObservationFamily.PROCUREMENT_FLOWS,
        source_id="spending_contracts_procurement_proxy",
        weight_column="amount",
        name_column="counterparty_name",
        region_column="region_code",
    )
    registry = pd.DataFrame(
        {
            "agent_id": ["agent::one"],
            "registration_code": ["11111111"],
            "region_code": ["01"],
            "name": ["ACME TRADE LLC"],
        }
    )

    unresolved, candidates, resolved, _manifest = _build_edr_identity_bridge(
        build_root=build_default_pipeline_config(root=tmp_path / "ukraine").build_root,
        agent_registry=registry,
        unresolved_rows=unresolved_rows,
    )

    assert len(unresolved) == 1
    assert unresolved.loc[0, "amount_weight"] == 60.0
    assert unresolved.loc[0, "observation_count"] == 2
    assert unresolved.loc[0, "source_snapshot_id"] == "snapshot-1"
    assert unresolved.loc[0, "source_record_hashes"] == [source_hash, source_hash]
    assert resolved.empty
    candidate = candidates.iloc[0]
    assert candidate["candidate_agent_id"] == "agent::one"
    assert candidate["candidate_status"] == "candidate_only"
    assert candidate["territory_status"] == "unknown"
    assert pd.isna(candidate["region_match"])
    assert candidate["source_record_hashes"] == [source_hash, source_hash]
    assert candidate["observation_count"] == 2


def test_filter_identity_bridge_inputs_requires_name_without_seed() -> None:
    unresolved_rows = pd.DataFrame(
        {
            "normalized_raw_registration_code": ["11111111", "22222222"],
            "counterparty_name_key": ["named supplier", ""],
            "amount_weight": [10.0, 20.0],
        }
    )

    filtered = _filter_identity_bridge_inputs(
        unresolved_rows,
        pd.DataFrame(columns=["normalized_raw_registration_code", "agent_id"]),
    )

    assert filtered["normalized_raw_registration_code"].tolist() == ["11111111"]


def test_filter_identity_bridge_inputs_keeps_seeded_codes_without_name() -> None:
    unresolved_rows = pd.DataFrame(
        {
            "normalized_raw_registration_code": ["11111111", "22222222"],
            "counterparty_name_key": ["", ""],
            "amount_weight": [10.0, 20.0],
        }
    )
    seed_frame = pd.DataFrame(
        {
            "normalized_raw_registration_code": ["22222222"],
            "agent_id": ["agent::seeded"],
            "match_method": ["manual_seed"],
            "match_confidence": [1.0],
        }
    )

    filtered = _filter_identity_bridge_inputs(unresolved_rows, seed_frame)

    assert filtered["normalized_raw_registration_code"].tolist() == ["22222222"]


def test_edr_identity_bridge_keeps_seed_unverified_and_linkage_direct_only(tmp_path) -> None:
    build_root = build_default_pipeline_config(root=tmp_path / "ukraine").build_root
    seed_path = build_root.manifests_dir / "edr_identity_bridge_seed.parquet"
    seed_path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "raw_registration_code": ["99999999"],
            "agent_id": ["agent::one"],
            "match_method": ["operator_asserted"],
            "match_confidence": [1.0],
        }
    ).to_parquet(seed_path, index=False)
    agent_registry = pd.DataFrame(
        {
            "agent_id": ["agent::one"],
            "registration_code": ["11111111"],
            "region_code": ["01"],
            "name": ["ACME TRADE LLC"],
        }
    )
    unresolved_rows = pd.DataFrame(
        {
            "raw_registration_code": ["99999999"],
            "normalized_raw_registration_code": ["99999999"],
            "source_family": ["procurement_flows"],
            "source_id": ["prozorro_full"],
            "counterparty_name": [None],
            "counterparty_name_key": [None],
            "region_code": ["02"],
            "period_id": ["2025-04"],
            "amount_weight": [75.0],
            "observation_count": [1],
        }
    )

    unresolved, candidates, resolved, manifest = _build_edr_identity_bridge(
        build_root=build_root,
        agent_registry=agent_registry,
        unresolved_rows=unresolved_rows,
    )

    assert len(unresolved) == 1
    assert len(candidates) == 1
    assert resolved.empty
    candidate = candidates.iloc[0]
    assert candidate["candidate_agent_id"] == "agent::one"
    assert candidate["candidate_status"] == "candidate_only"
    assert candidate["evidence_status"] == "unverified_seed_claim"
    assert candidate["candidate_basis"] == "unverified_seed"
    assert candidate["seed_claimed_match_method"] == "operator_asserted"
    assert candidate["seed_claimed_match_confidence"] == "1.0"
    assert pd.isna(candidate["match_confidence"])
    assert candidate["source_id"] == "prozorro_full"
    assert candidate["region_code"] == "02"
    assert candidate["territory_status"] == "unknown"
    assert candidate["period_id"] == "2025-04"
    assert candidate["candidate_period_status"] == "not_established"
    assert manifest["manual_seed_present"] is True
    assert manifest["manual_seed_applied"] is False
    assert manifest["manual_seed_candidate_rows"] == 1
    assert manifest["resolved_matches"] == 0

    lookup = _resolve_agent_lookup(agent_registry)
    spending_linked = _link_participants(
        pd.DataFrame({"source_agent_id": ["99999999"], "target_agent_id": ["11111111"]}),
        lookup=lookup,
        identity_namespace="registration_code",
        source_col="source_agent_id",
        target_col="target_agent_id",
        source_out="source_agent_id",
        target_out="target_agent_id",
    )
    procurement_linked = _link_participants(
        pd.DataFrame({"buyer_agent_id": ["11111111"], "supplier_agent_id": ["99999999"]}),
        lookup=lookup,
        identity_namespace="registration_code",
        source_col="buyer_agent_id",
        target_col="supplier_agent_id",
        source_out="buyer_agent_id",
        target_out="supplier_agent_id",
    )
    assert pd.isna(spending_linked.loc[0, "source_agent_id"])
    assert spending_linked.loc[0, "target_agent_id"] == "agent::one"
    assert procurement_linked.loc[0, "buyer_agent_id"] == "agent::one"
    assert pd.isna(procurement_linked.loc[0, "supplier_agent_id"])


def test_named_supplier_needs_direct_key_and_consistent_region(tmp_path: Path) -> None:
    """Keep all competing subjects and regions without promoting a name match."""
    registry = pd.DataFrame(
        {
            "agent_id": ["agent::one", "agent::one", "agent::two"],
            "registration_code": ["11111111", "11111111", "22222222"],
            "region_code": ["01", "02", "01"],
            "name": ["ACME"] * 3,
        }
    )
    observations = pd.DataFrame(
        {
            "supplier_code": ["11111111"] * 4 + ["99999999"],
            "supplier_name": ["ACME"] * 5,
            "supplier_region_code": ["01", "02", None, "unknown", "01"],
        }
    )

    def link(active: pd.DataFrame) -> pd.DataFrame:
        return _link_participants(
            observations,
            lookup=_resolve_agent_lookup(active),
            identity_namespace="registration_code",
            source_col="buyer_code",
            target_col="supplier_code",
            source_out="buyer_id",
            target_out="supplier_id",
            target_registry=active,
            target_region_column="supplier_region_code",
        )

    scoped = link(registry.iloc[[0, 2]])
    assert scoped["supplier_id"].iloc[0] == "agent::one"
    assert scoped["supplier_id"].iloc[1:].isna().all()
    aliases = registry.iloc[[0]].assign(registration_code="00000071")
    observations.loc[0, "supplier_code"] = "71"
    assert link(aliases)["supplier_id"].iloc[0] == "agent::one"
    observations.loc[0, "supplier_code"] = "11111111"
    results = []
    for active in (registry, registry.iloc[::-1], registry.iloc[[1, 2, 0]]):
        linked = link(active)
        assert linked["supplier_id"].isna().all()
        unresolved = _extract_unresolved_identity_rows(
            linked.iloc[[0]],
            raw_column="supplier_code",
            resolved_column="supplier_id",
            family=ObservationFamily.PROCUREMENT_FLOWS,
            source_id="procurement",
            name_column="supplier_name",
            region_column="supplier_region_code",
        )
        _, alternatives, resolved, manifest = _build_edr_identity_bridge(
            build_root=build_default_pipeline_config(root=tmp_path / "ukraine").build_root,
            agent_registry=active,
            unresolved_rows=unresolved,
        )
        assert not len(resolved) and manifest["resolved_matches"] == 0
        assert alternatives["candidate_agent_id"].tolist() == [
            "agent::one",
            "agent::one",
            "agent::two",
        ]
        assert alternatives["candidate_region_code"].tolist() == ["01", "02", "01"]
        assert alternatives["territory_status"].tolist() == ["same", "different", "same"]
        assert alternatives["review_reason"].eq("multiple_registry_alternatives").all()
        assert alternatives["match_confidence"].isna().all()
        results.append(alternatives)
    for other in results[1:]:
        pd.testing.assert_frame_equal(results[0], other)


def test_build_unique_name_lookup_filters_to_requested_name_keys() -> None:
    agent_registry = pd.DataFrame(
        {
            "agent_id": ["agent::one", "agent::two"],
            "registration_code": ["11111111", "22222222"],
            "region_code": ["01", "02"],
            "name": ["ACME TRADE LLC", "BETA SERVICES"],
        }
    )

    lookup = _build_unique_name_lookup(
        agent_registry,
        allowed_name_keys={"ACME TRADE LLC"},
    )

    assert set(lookup) == {"ACME TRADE LLC"}
    assert lookup["ACME TRADE LLC"]["agent_id"] == "agent::one"


def test_build_unique_name_lookup_rejects_conflicting_registry_scope() -> None:
    agent_registry = pd.DataFrame(
        {
            "agent_id": ["agent::one", "agent::one"],
            "registration_code": ["11111111", "99999999"],
            "region_code": ["01", "02"],
            "name": ["ACME TRADE LLC", "ACME TRADE LLC"],
        }
    )

    assert _build_unique_name_lookup(agent_registry) == {}


def test_aggregate_employment_admin_panel_normalizes_region_names() -> None:
    employment_service = pd.DataFrame(
        {
            "region_code": ["Вінницька", "Україна"],
            "period_id": ["2023-01", "2023-01"],
            "employment_count": [10.0, 100.0],
            "vacancies": [1.0, 0.0],
        }
    )

    aggregated = _aggregate_employment_admin_panel(employment_service)

    assert set(aggregated["region_code"]) == {"05", "00"}


def test_build_household_distribution_observation_panel_emits_exact_family_rows() -> None:
    calibrated_household_cells = pd.DataFrame(
        {
            "cell_id": ["cell::05::household_distribution"],
            "region_code": ["05"],
            "period_id": ["2018-12"],
            "household_income_mean": [123.0],
            "measurement_bias_flag": [False],
            "trust_weight": [0.95],
        }
    )

    observation_panel = _build_household_distribution_observation_panel(calibrated_household_cells)

    assert len(observation_panel) == 1
    assert observation_panel.iloc[0]["family"] == ObservationFamily.HOUSEHOLD_DISTRIBUTION.value
    assert observation_panel.iloc[0]["identification_mode"] == "point_identified"
    assert observation_panel.iloc[0]["source_confidence_tier"] == "core"


def test_build_labor_validation_artifacts_reports_temporal_gap() -> None:
    labor = pd.DataFrame(
        {
            "region_code": ["05", "05"],
            "period_id": ["2020-12", "2021-12"],
            "weight": [1.0, 1.0],
            "participation_rate": [1.0, 1.0],
            "employment_flag": [1.0, 1.0],
            "informal_employment_flag": [0.0, 0.0],
        }
    )
    household = pd.DataFrame(columns=["region_code", "period_id", "income", "weight"])
    employment_service = pd.DataFrame(
        {
            "region_code": ["Вінницька"],
            "period_id": ["2023-01"],
            "employment_count": [10.0],
            "vacancies": [1.0],
        }
    )
    macro = pd.DataFrame(columns=["metric_id", "observed_value", "region_code", "period_id"])

    _, _, report = _build_labor_validation_artifacts(
        labor=labor,
        household=household,
        employment_service=employment_service,
        macro=macro,
    )

    assert report["bias_validated"] is False
    assert "no_temporal_overlap_between_micro_and_admin_labor_panels" in report["rationale"]


def test_family_eligibility_registry_promotes_bias_validated_labor_proxy() -> None:
    observation_panel = pd.DataFrame(
        {
            "family": ["labor_market"],
            "coverage_estimate": [0.95],
            "measurement_bias_flag": [False],
            "source_id": ["employment_service"],
            "identification_mode": ["proxy_identified"],
            "source_confidence_tier": ["validated"],
            "proxy_source_id": ["employment_service_proxy"],
        }
    )

    observation_panel["period_id"] = "2024-01"
    observation_panel["time_grain"] = "M"
    registry = build_family_eligibility_registry(
        observation_panel,
        coverage_threshold=0.95,
        proxy_promoted_families=[ObservationFamily.LABOR_MARKET],
    )

    labor_entry = registry.families[ObservationFamily.LABOR_MARKET.value]
    assert labor_entry.tier.value == "A"
    assert labor_entry.eligible_for_scoring is True
    assert "proxy_promoted_via_bias_validation" in labor_entry.reasons


def test_build_d3_stage_emits_labor_validation_artifacts(tmp_path) -> None:
    config = build_default_pipeline_config(root=tmp_path / "ukraine")
    normalized = config.build_root.normalized_dir
    for source_id, artifact_name, frame in (
        (
            "household_microdata",
            "household_synthetic_targets.parquet",
            pd.DataFrame(
                {
                    "household_id": ["hh::1", "hh::2", "hh::3", "hh::4", "hh::5"],
                    "cell_id": [
                        "cell::01::household_distribution",
                        "cell::02::household_distribution",
                        "cell::03::household_distribution",
                        "cell::03::household_distribution",
                        "cell::04::household_distribution",
                    ],
                    "period_id": ["2025-12", "2024-02", None, "", "NaN"],
                    "income": [1000.0, 800.0, 700.0, 650.0, 600.0],
                    "weight": [1.0, 1.0, 1.0, 1.0, 1.0],
                    "market_income": [900.0, 700.0, 600.0, 550.0, 500.0],
                    "region_code": ["01", "02", "03", "03", "04"],
                }
            ),
        ),
        (
            "labor_force_microdata",
            "labor_force_micro_targets.parquet",
            pd.DataFrame(
                {
                    "household_id": ["lfs::1", "lfs::2", "lfs::3", "lfs::4"],
                    "cell_id": [
                        "cell::01::labor_market",
                        "cell::01::labor_market",
                        "cell::02::labor_market",
                        "cell::02::labor_market",
                    ],
                    "period_id": ["2025-12"] * 4,
                    "participation_rate": [0.9, 0.8, 0.6, 0.5],
                    "weight": [1.0, 1.0, 1.0, 1.0],
                    "employment_flag": [0.8, 0.7, 0.4, 0.5],
                    "informal_employment_flag": [0.1, 0.2, 0.1, 0.1],
                    "region_code": ["01", "01", "02", "02"],
                }
            ),
        ),
        (
            "pfu_debt",
            "arrears_panel_monthly.parquet",
            pd.DataFrame(
                {
                    "agent_id": ["agent::1"],
                    "period_id": ["2025-12"],
                    "debt_amount": [10.0],
                }
            ),
        ),
        (
            "wage_arrears",
            "wage_arrears_panel_monthly.parquet",
            pd.DataFrame(
                {
                    "agent_id": ["agent::1"],
                    "period_id": ["2025-12"],
                    "arrears_amount": [5.0],
                }
            ),
        ),
        (
            "distress_events",
            "distress_events_panel_monthly.parquet",
            pd.DataFrame(
                {
                    "agent_id": ["agent::1"],
                    "period_id": ["2025-12"],
                    "months_to_event": [12],
                    "event_flag": [1],
                }
            ),
        ),
        (
            "employment_service",
            "labor_market_panel_monthly.parquet",
            pd.DataFrame(
                {
                    "agent_id": ["agent::a", "agent::b"],
                    "region_code": ["01", "02"],
                    "period_id": ["2025-12", "2025-12"],
                    "employment_count": [80.0, 45.0],
                    "vacancies": [10.0, 6.0],
                }
            ),
        ),
        (
            "macro_nbu_derzhstat",
            "macro_panel_monthly.parquet",
            pd.DataFrame(
                {
                    "metric_id": ["employment_index", "employment_index"],
                    "observed_value": [0.82, 0.48],
                    "region_code": ["01", "02"],
                    "period_id": ["2025-12", "2025-12"],
                }
            ),
        ),
    ):
        source_dir = normalized / source_id
        source_dir.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(source_dir / artifact_name, index=False)

    result = build_d3_stage(config)

    from io import BytesIO

    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.data_forge.domains.ukraine.manifests import (
        BuildRunManifest,
        write_manifest,
    )
    from polisyos.data_forge.read_api.ukraine import (
        load_verified_stage_artifacts,
        load_verified_stage_output_bytes,
    )
    from polisyos.scientist.governance.blueprint_release import (
        _household_distribution_observation_panel,
    )

    manifest_path = config.build_root.manifests_dir / "build_run_d3.json"
    write_manifest(
        manifest_path,
        BuildRunManifest(
            run_id="d3-period-witness",
            stage_id=StageId.D3,
            status="completed",
            started_at="2026-01-01T00:00:00Z",
            finished_at="2026-01-01T00:00:01Z",
            outputs=list(result.outputs.values()),
        ),
    )
    store = FileSystemCAS(config.build_root.resolved_cas_root)
    receipt = load_verified_stage_artifacts(
        manifest_path,
        store=store,
        allowed_root=config.build_root.root,
        expected_stage=StageId.D3.value,
        required_outputs=("calibrated_household_cells.parquet",),
    )
    persisted = pd.read_parquet(
        BytesIO(
            load_verified_stage_output_bytes(store, receipt, "calibrated_household_cells.parquet")
        )
    )
    panel = _household_distribution_observation_panel(persisted).set_index("entity_id")
    assert panel.loc["cell::02::household_distribution", "period_end"] == "2024-02-29"
    missing = panel.loc["cell::03::household_distribution"]
    assert len(missing) == 2
    assert set(missing["period_reason"]) == {"period_identifier_missing"}
    assert int(missing["period_id"].isna().sum()) == 1
    assert int(missing["period_id"].eq("").fillna(False).sum()) == 1
    assert sorted(missing["observed_value"].tolist()) == [650.0, 700.0]
    assert missing["regime_id"].isna().all()
    assert (
        panel.loc["cell::04::household_distribution", "period_reason"]
        == "period_identifier_invalid"
    )
    assert pd.isna(panel.loc["cell::04::household_distribution", "regime_id"])
    from polisyos.scientist.governance import blueprint_release

    bundle = blueprint_release.build_required_backtest_bundles(
        panel.reset_index(),
        stage_dir=tmp_path / "backtests",
        splits={
            "train_pre_2024": {"start": "2020-01-01", "end": "2020-12-31"},
            "validation_2024": {"start": "2024-01-01", "end": "2024-12-31"},
            "test_2025": {"start": "2025-01-01", "end": "2025-12-31"},
        },
    )[blueprint_release.BacktestKind.HOUSEHOLD]
    assert not bundle.plans
    assert "period_identifier_missing" in bundle.gap_reason
    assert "period_identifier_invalid" in bundle.gap_reason
    assert "labor_validation_panel.parquet" in result.outputs
    assert "labor_market_corrected_panel.parquet" in result.outputs
    assert "labor_bias_validation.json" in result.outputs
    report = json.loads(
        (config.build_root.calibration_dir / "d3" / "labor_bias_validation.json").read_text(
            encoding="utf-8"
        )
    )
    assert report["family"] == "labor_market"
    assert report["overlap_rows"] >= 1


def _seed_d5_builder_inputs(
    tmp_path: Path,
    *,
    unlinked_trade: bool = False,
    zero_weight: bool = False,
    offsetting_trade: bool = False,
    invalid_trade_period: bool = False,
) -> tuple[PipelineConfig, UkraineDataOrchestrator, str]:
    config = build_default_pipeline_config(root=tmp_path / "ukraine")
    config.server.require_server_for_build = False
    runtime_dir = config.build_root.runtime_dir / StageId.D0_P0.value
    d2_dir = config.build_root.calibration_dir / StageId.D2.value
    d3_dir = config.build_root.calibration_dir / StageId.D3.value
    for directory in (runtime_dir, d2_dir, d3_dir):
        directory.mkdir(parents=True, exist_ok=True)

    runtime_agents = pd.DataFrame(
        {
            "agent_id": ["agent::1", "agent::2", "agent::3"],
            "cell_id": ["cell::01", "cell::01", "cell::02"],
            "region_code": ["01", "01", "02"],
            "revenue": [100.0, 120.0, 80.0],
            "assets": [50.0, 55.0, 40.0],
            "liabilities": [10.0, 12.0, 8.0],
            "employees": [5.0, 6.0, 4.0],
        }
    )
    registry_path = runtime_dir / "agent_registry_runtime.parquet"
    runtime_agents.to_parquet(registry_path, index=False)
    cell_registry = pd.DataFrame(
        {
            "cell_id": ["cell::01", "cell::02"],
            "region_code": ["01", "02"],
            "sector_id": ["A", "B"],
            "agent_count": [2, 1],
        }
    )
    cell_registry.to_parquet(runtime_dir / "cell_registry_region_sector.parquet", index=False)
    pd.DataFrame({"cell_id": ["cell::01", "cell::02"], "lat": [1.0, 2.0]}).to_parquet(
        runtime_dir / "geo_index_runtime.parquet",
        index=False,
    )
    (runtime_dir / "runtime_bundle_manifest.json").write_text("{}", encoding="utf-8")
    (runtime_dir / "slot_family_manifest.json").write_text("{}", encoding="utf-8")

    pd.DataFrame(
        {
            "cell_id": ["cell::01", "cell::02"],
            "household_income": [1000.0, 800.0],
            "employment_rate": [0.8, 0.75],
        }
    ).to_parquet(d3_dir / "calibrated_household_cells.parquet", index=False)

    for directory, name in (
        (runtime_dir, "budget_graph_sparse.npz"),
        (runtime_dir, "procurement_graph_sparse.npz"),
    ):
        np.savez_compressed(
            directory / name,
            node_ids=np.asarray(["agent::1", "agent::2", "agent::3"], dtype=object),
            src_ids=np.asarray(["agent::1", "agent::2"], dtype=object),
            dst_ids=np.asarray(["agent::2", "agent::3"], dtype=object),
            src_index=np.asarray([0, 1], dtype=int),
            dst_index=np.asarray([1, 2], dtype=int),
            weight=np.asarray([1.0, 2.0], dtype=float),
            period_id=np.asarray(["2025-01", "2025-01"], dtype=object),
        )

    normalized_paths: dict[str, Path] = {}
    trade_sources = ["agent::1", "agent::2"]
    trade_targets = ["agent::2", "agent::3"]
    trade_values = [0.0, 0.0] if zero_weight else [5.0, 7.0]
    if offsetting_trade:
        trade_targets = ["agent::3", "agent::3"]
        trade_values = [1e-12, -1e-12]
    if unlinked_trade:
        trade_sources.append("agent::unregistered")
        trade_targets.append("agent::3")
        trade_values.append(11.0)
    trade_period = "not-a-date" if invalid_trade_period else "2025-01"
    d1_frames = {
        "dps_tax_risk": pd.DataFrame(
            {
                "agent_id": ["agent::1", "agent::2", "agent::3"],
                "period_id": ["2025-01"] * 3,
                "tax_debt": [1.0, 2.0, 3.0],
                "risk_score": [0.1, 0.2, 0.3],
            }
        ),
        "customs_trade": pd.DataFrame(
            {
                "source_agent_id": trade_sources,
                "target_agent_id": trade_targets,
                "trade_value": trade_values,
                "period_id": [trade_period] * len(trade_sources),
            }
        ),
        "nszu_payments": pd.DataFrame(
            {
                "source_agent_id": ["agent::1", "agent::2"],
                "target_agent_id": ["agent::2", "agent::3"],
                "payment_amount": [0.0, 0.0] if zero_weight else [2.0, 3.0],
                "period_id": ["2025-01", "2025-01"],
            }
        ),
    }
    for source_id, frame in d1_frames.items():
        source = config.sources[source_id]
        path = config.build_root.normalized_dir / source_id / source.normalized_artifact
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(path, index=False)
        normalized_paths[source_id] = path

    (d2_dir / "calibration_bundle_manifest.json").write_text("{}", encoding="utf-8")
    pd.DataFrame({"family": ["budget_flows"], "observed_value": [1.0]}).to_parquet(
        d2_dir / "observation_panel_monthly.parquet",
        index=False,
    )
    pd.DataFrame({"family": ["macro_state"], "observed_value": [1.0]}).to_parquet(
        d2_dir / "observation_panel_annual.parquet",
        index=False,
    )
    (d2_dir / "observation_to_contract_manifest.json").write_text("{}", encoding="utf-8")
    (d2_dir / "network_contract_bundle_v1.json").write_text("{}", encoding="utf-8")
    (d2_dir / "network_causal_contract_bundle_v1.json").write_text("{}", encoding="utf-8")
    (d2_dir / "bounds_estimation_bundle_v1.json").write_text("{}", encoding="utf-8")
    (d2_dir / "backtest_plan_bundle.json").write_text("{}", encoding="utf-8")

    orchestrator = UkraineDataOrchestrator(config)
    orchestrator.ensure_layout()
    d0_outputs = [
        registry_path,
        runtime_dir / "cell_registry_region_sector.parquet",
        runtime_dir / "geo_index_runtime.parquet",
        runtime_dir / "runtime_bundle_manifest.json",
        runtime_dir / "slot_family_manifest.json",
        runtime_dir / "budget_graph_sparse.npz",
        runtime_dir / "procurement_graph_sparse.npz",
    ]
    write_manifest(
        orchestrator.stage_manifest_path(StageId.D0_P0),
        BuildRunManifest(
            run_id="d0_builder_fixture",
            stage_id=StageId.D0_P0,
            status="completed",
            started_at="2026-04-05T00:00:00Z",
            finished_at="2026-04-05T00:00:00Z",
            outputs=[ArtifactRecord.from_path(path) for path in d0_outputs],
        ),
    )
    d1_inputs = [
        ArtifactRecord.from_path(registry_path),
        *(
            ArtifactRecord.from_path(normalized_paths[source_id])
            for source_id in ("dps_tax_risk", "customs_trade", "nszu_payments")
        ),
    ]
    d1_run = orchestrator._run_stage_with_tracking(StageId.D1, inputs=d1_inputs)
    build_d4_stage(config)
    return config, orchestrator, d1_run.status


def test_build_d5_stage_emits_only_a_purpose_limited_release_handoff_request(
    tmp_path: Path,
) -> None:
    config, orchestrator, d1_status = _seed_d5_builder_inputs(tmp_path)
    assert d1_status == "completed"
    d1_manifest = load_manifest(orchestrator.stage_manifest_path(StageId.D1), BuildRunManifest)
    assert d1_manifest.status == "completed"
    assert not d1_manifest.errors
    assert not any(finding.severity == "error" for finding in d1_manifest.findings)
    assert d1_manifest.metrics["participant_row_coverage_threshold"] == (
        config.stages[StageId.D1.value].coverage_threshold
    )
    for source_id in ("customs_trade", "nszu_payments"):
        linkage = d1_manifest.metrics["participant_linkage"][source_id]
        assert linkage["input_rows"] > 0
        assert linkage["linked_rows"] > 0
        assert linkage["linked_rows"] / linkage["input_rows"] >= (
            config.stages[StageId.D1.value].coverage_threshold
        )
    assert {Path(record.path).name for record in d1_manifest.inputs} == {
        "agent_registry_runtime.parquet",
        "compliance_distress_signals_monthly.parquet",
        "trade_exposure_monthly.parquet",
        "public_service_observation_panel_monthly.parquet",
    }
    d0_manifest = load_manifest(
        orchestrator.stage_manifest_path(StageId.D0_P0),
        BuildRunManifest,
    )
    assert d0_manifest.stage_id == StageId.D0_P0
    assert d0_manifest.status == "completed"
    assert not d0_manifest.errors
    assert not any(finding.severity == "error" for finding in d0_manifest.findings)
    assert {Path(record.path).name for record in d0_manifest.outputs} == {
        "agent_registry_runtime.parquet",
        "cell_registry_region_sector.parquet",
        "geo_index_runtime.parquet",
        "runtime_bundle_manifest.json",
        "slot_family_manifest.json",
        "budget_graph_sparse.npz",
        "procurement_graph_sparse.npz",
    }

    result = build_d5_stage(config)

    assert not any(finding.severity == "error" for finding in result.findings)
    assert any(
        finding.code == "downstream_release_authority_not_established"
        for finding in result.findings
    )
    assert set(result.outputs) == set(config.stages[StageId.D5.value].output_artifacts)
    assert "d5_release_handoff_request.json" in result.outputs
    assert not {
        "lex_intervention_map.json",
        "intervention_knob_dictionary.json",
        "temporal_intervention_sequences.json",
        "policy_scenario_templates.json",
        "provision_to_program_crosswalk.parquet",
        "advanced_policy_trials.json",
        "release_acceptance_report.json",
    }.intersection(result.outputs)
    handoff = D5ReleaseHandoffRequest.model_validate_json(
        (config.build_root.bundles_dir / "d5" / "d5_release_handoff_request.json").read_bytes()
    )
    assert handoff.authority_purpose == "producer_release_handoff_request"
    assert handoff.capability_state == "bridge_missing"
    assert handoff.consumer_state == "consumer_missing"
    assert set(handoff.may_not_use_for) == {
        "legal_intervention_compilation",
        "governance_admissibility",
        "release_acceptance",
        "publication",
    }
    assert handoff.producer_facts.model_dump(mode="json") == {
        "graph_compression_degree_preservation_score": 1.0,
        "graph_compression_edge_weight_reconstruction_error": 0.0,
        "primary_region_id": "01",
        "primary_sector_id": "A",
    }
    assert set(handoff.content_refs) == {
        "cell_registry",
        "d4_governance_request",
        "graph_compression_bundle",
    }
    assert all(record.sha256 for record in handoff.content_refs.values())
    with pytest.raises(ValidationError, match="unexpected_authority"):
        D5ReleaseHandoffRequest.model_validate(
            {**handoff.model_dump(mode="json"), "unexpected_authority": True}
        )
    with pytest.raises(ValidationError, match="frozen"):
        handoff.authority_purpose = "release_acceptance"
    manifest = json.loads(
        (config.build_root.bundles_dir / "d5" / "release_manifest_v1.json").read_text(
            encoding="utf-8"
        )
    )
    assert set(manifest["evidence_refs"]) == {
        "cell_registry",
        "d4_governance_request",
        "d5_release_handoff_request",
        "graph_compression_bundle",
    }
    assert manifest["lineage"]["authority_purpose"] == "producer_bundle_inventory"
    assert manifest["lineage"]["capability_state"] == "bridge_missing"
    assert "publication" in manifest["lineage"]["may_not_use_for"]
    assert "intervention_bundle_v1" not in manifest["bundles"]
    assert "governance_report_v1" not in manifest["bundles"]
    assert (
        "acceptance_contract_bundle.json"
        not in manifest["bundle_contents"]["method_contract_bundle_v1"]
    )
    compression = json.loads(
        (config.build_root.bundles_dir / "d5" / "graph_compression_bundle.json").read_text(
            encoding="utf-8"
        )
    )
    assert compression["fidelity_metrics"]["downstream_policy_response_stability"] == {
        "status": "not_established",
        "reason": "requires the absent D5 downstream bridge and consumer",
    }
    release_report = run_verified_ukraine_d5_release(
        build_root=config.build_root.root,
        release_manifest_path=config.build_root.bundles_dir / "d5" / "release_manifest_v1.json",
        runtime_bundle_dir=config.build_root.bundles_dir / "d5" / "runtime_bundle_v1",
        method_contract_bundle_dir=(
            config.build_root.bundles_dir / "d5" / "method_contract_bundle_v1"
        ),
        cas_root=tmp_path / "release-cas",
    )
    assert release_report.passed is False
    assert release_report.governance_verdict == "reject"
    assert release_report.release_admissibility_status == "blocked"
    assert "d4_governance_not_established" in release_report.notes
    assert release_report.admission_receipt_ref
    assert release_report.foundry_receipt_ref
    assert release_report.postflight_receipt_ref
    assert release_report.packet_ref


def test_d5_rejects_linked_trade_rows_without_usable_periods(tmp_path: Path) -> None:
    config, orchestrator, d1_status = _seed_d5_builder_inputs(
        tmp_path,
        invalid_trade_period=True,
    )
    assert d1_status == "failed"
    d1_manifest = load_manifest(orchestrator.stage_manifest_path(StageId.D1), BuildRunManifest)
    linkage = d1_manifest.metrics["participant_linkage"]["customs_trade"]
    assert linkage["input_rows"] == 2
    assert linkage["linked_rows"] == 2
    assert linkage["projected_rows"] == 0
    assert linkage["projection_rejected_rows"] == 2
    assert linkage["projection_rejection_reasons"] == '{"unknown_period":2}'

    with pytest.raises(ValueError, match="D5 D1 evidence:"):
        build_d5_stage(config)
    assert not (
        config.build_root.bundles_dir / StageId.D5.value / "d5_release_handoff_request.json"
    ).exists()


def test_d5_accepts_zero_weight_graphs_with_unchanged_link_coverage(tmp_path: Path) -> None:
    _, baseline_orchestrator, baseline_status = _seed_d5_builder_inputs(tmp_path / "baseline")
    zero_weight, zero_orchestrator, zero_status = _seed_d5_builder_inputs(
        tmp_path / "zero_weight",
        zero_weight=True,
    )
    assert baseline_status == zero_status == "completed"
    baseline_manifest = load_manifest(
        baseline_orchestrator.stage_manifest_path(StageId.D1),
        BuildRunManifest,
    )
    zero_manifest = load_manifest(
        zero_orchestrator.stage_manifest_path(StageId.D1),
        BuildRunManifest,
    )
    for source_id in ("customs_trade", "nszu_payments"):
        baseline_linkage = baseline_manifest.metrics["participant_linkage"][source_id]
        zero_linkage = zero_manifest.metrics["participant_linkage"][source_id]
        assert zero_linkage["input_rows"] == baseline_linkage["input_rows"] > 0
        assert zero_linkage["linked_rows"] == baseline_linkage["linked_rows"] > 0
    trade_graph = zero_weight.build_root.runtime_dir / StageId.D1.value / "trade_graph_sparse.npz"
    trade_record = next(
        record
        for record in zero_manifest.outputs
        if Path(record.path).resolve() == trade_graph.resolve()
    )
    assert trade_record.nnz == 0
    with np.load(trade_graph, allow_pickle=True) as graph:
        assert (
            len(graph["src_ids"])
            == zero_manifest.metrics["participant_linkage"]["customs_trade"]["linked_rows"]
        )
        assert np.count_nonzero(graph["weight"]) == 0

    result = build_d5_stage(zero_weight)
    assert not any(finding.severity == "error" for finding in result.findings)
    compression = json.loads(
        (zero_weight.build_root.bundles_dir / "d5" / "graph_compression_bundle.json").read_text()
    )
    observed = {row["layer_id"]: row for row in compression["layers"]}
    for layer in ("trade", "public_service"):
        assert observed[layer]["n_original_edges"] == 2
        assert observed[layer]["edge_weight_reconstruction_error"] == 0.0
    handoff = D5ReleaseHandoffRequest.model_validate_json(
        (zero_weight.build_root.bundles_dir / "d5" / "d5_release_handoff_request.json").read_bytes()
    )
    assert handoff.authority_purpose == "producer_release_handoff_request"
    assert handoff.capability_state == "bridge_missing"
    assert handoff.consumer_state == "consumer_missing"


def test_d5_rejects_weight_cancellation_even_with_complete_linkage(tmp_path: Path) -> None:
    config, _, status = _seed_d5_builder_inputs(tmp_path, offsetting_trade=True)
    assert status == "completed"
    result = build_d5_stage(config)
    compression = json.loads(
        (config.build_root.bundles_dir / "d5" / "graph_compression_bundle.json").read_text()
    )
    (trade,) = (row for row in compression["layers"] if row["layer_id"] == "trade")
    assert trade["edge_weight_reconstruction_error"] == 1.0
    assert any(
        finding.code == "compression_edge_weight_error_above_threshold"
        and finding.severity == "error"
        for finding in result.findings
    )


@pytest.mark.parametrize(
    "tampering",
    [
        "missing_graph",
        "changed_graph",
        "coordinated_graph_manifest",
        "failed_d1",
        "stale_input",
        "forged_coverage",
        "threshold_drift",
    ],
)
def test_build_d5_stage_rejects_stale_or_unproven_d1_evidence(
    tmp_path: Path,
    tampering: str,
) -> None:
    config, orchestrator, initial_d1_status = _seed_d5_builder_inputs(
        tmp_path,
        unlinked_trade=tampering == "forged_coverage",
    )
    d1_path = orchestrator.stage_manifest_path(StageId.D1)
    d1_manifest = load_manifest(d1_path, BuildRunManifest)
    graph_path = config.build_root.runtime_dir / StageId.D1.value / "trade_graph_sparse.npz"

    if tampering == "missing_graph":
        graph_path.unlink()
    elif tampering == "changed_graph":
        with np.load(graph_path, allow_pickle=True) as artifact:
            arrays = {name: artifact[name] for name in artifact.files}
        arrays["weight"] = arrays["weight"].copy()
        arrays["weight"][0] += 0.5
        np.savez_compressed(graph_path, **arrays)
    elif tampering == "coordinated_graph_manifest":
        trade_record = next(
            record
            for record in d1_manifest.outputs
            if Path(record.path).resolve() == graph_path.resolve()
        )
        with np.load(graph_path, allow_pickle=True) as artifact:
            arrays = {name: artifact[name] for name in artifact.files}
        arrays["weight"] = arrays["weight"].copy()
        arrays["weight"][0] += 0.5
        np.savez_compressed(graph_path, **arrays)
        rewritten_record = ArtifactRecord.from_path(graph_path, nnz=trade_record.nnz)
        assert rewritten_record.sha256 != trade_record.sha256
        outputs = [
            rewritten_record if Path(record.path).resolve() == graph_path.resolve() else record
            for record in d1_manifest.outputs
        ]
        write_manifest(d1_path, d1_manifest.model_copy(update={"outputs": outputs}))
    elif tampering == "failed_d1":
        d1_manifest = d1_manifest.model_copy(update={"status": "failed"})
        write_manifest(d1_path, d1_manifest)
    elif tampering == "stale_input":
        trade_path = (
            config.build_root.normalized_dir
            / "customs_trade"
            / config.sources["customs_trade"].normalized_artifact
        )
        changed = pd.read_parquet(trade_path)
        changed.loc[0, "trade_value"] += 0.5
        changed.to_parquet(trade_path, index=False)
    elif tampering == "forged_coverage":
        assert initial_d1_status == "failed"
        metrics = json.loads(json.dumps(d1_manifest.metrics))
        metrics["participant_linkage"]["customs_trade"]["linked_rows"] = metrics[
            "participant_linkage"
        ]["customs_trade"]["input_rows"]
        metrics["participant_linkage"]["customs_trade"]["unlinked_rows"] = 0
        metrics["participant_linkage"]["customs_trade"]["unresolved_endpoint_count"] = 0
        d1_manifest = d1_manifest.model_copy(
            update={"status": "completed", "errors": [], "findings": [], "metrics": metrics}
        )
        write_manifest(d1_path, d1_manifest)
    elif tampering == "threshold_drift":
        config.stages[StageId.D1.value] = config.stages[StageId.D1.value].model_copy(
            update={"coverage_threshold": 1.0}
        )

    with pytest.raises(ValueError, match="D5 D1 evidence:"):
        build_d5_stage(config)
    assert not (
        config.build_root.bundles_dir / StageId.D5.value / "d5_release_handoff_request.json"
    ).exists()


@pytest.mark.parametrize(
    "tampering",
    [
        "missing_budget",
        "missing_procurement",
        "changed_budget",
        "changed_procurement",
        "changed_cells",
        "failed_d0",
    ],
)
def test_build_d5_stage_rejects_unverified_d0_runtime_evidence(
    tmp_path: Path,
    tampering: str,
) -> None:
    config, orchestrator, _ = _seed_d5_builder_inputs(tmp_path)
    d0_path = orchestrator.stage_manifest_path(StageId.D0_P0)
    d0_manifest = load_manifest(d0_path, BuildRunManifest)
    runtime_dir = config.build_root.runtime_dir / StageId.D0_P0.value

    if tampering in {"missing_budget", "missing_procurement"}:
        filename = (
            "budget_graph_sparse.npz"
            if tampering == "missing_budget"
            else "procurement_graph_sparse.npz"
        )
        (runtime_dir / filename).unlink()
    elif tampering in {"changed_budget", "changed_procurement"}:
        filename = (
            "budget_graph_sparse.npz"
            if tampering == "changed_budget"
            else "procurement_graph_sparse.npz"
        )
        graph_path = runtime_dir / filename
        with np.load(graph_path, allow_pickle=True) as artifact:
            arrays = {name: artifact[name] for name in artifact.files}
        arrays["weight"] = arrays["weight"].copy()
        arrays["weight"][0] += 0.5
        np.savez_compressed(graph_path, **arrays)
    elif tampering == "changed_cells":
        cells_path = runtime_dir / "cell_registry_region_sector.parquet"
        cells = pd.read_parquet(cells_path)
        cells.loc[0, "agent_count"] += 1
        cells.to_parquet(cells_path, index=False)
    elif tampering == "failed_d0":
        write_manifest(d0_path, d0_manifest.model_copy(update={"status": "failed"}))

    with pytest.raises(ValueError, match="D5 D0 evidence:"):
        build_d5_stage(config)
    assert not (
        config.build_root.bundles_dir / StageId.D5.value / "d5_release_handoff_request.json"
    ).exists()


def test_d5_release_builder_has_no_lex_or_foundry_imports() -> None:
    """Keep D5 producer-only until a downstream bridge is explicitly wired."""

    release_path = (
        Path(__file__).parents[5] / "src/polisyos/data_forge/domains/ukraine/builders/release.py"
    )
    tree = ast.parse(release_path.read_text(encoding="utf-8"))
    imported_modules = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    }

    assert not any(
        module.startswith(("polisyos.lex", "polisyos.foundry")) for module in imported_modules
    )


def test_s1_d3_panel_binds_quarter_unit_and_contributors() -> None:
    """The candidate panel keeps quarter identity, row lineage and unknown coverage."""
    from polisyos.data_forge.read_api.ukraine import build_household_diagnostic_panel

    source_id = "a" * 64
    source = pd.DataFrame(
        {
            "region_code": ["05", "05"],
            "quarter_id": ["2023Q1", "2023Q1"],
            "income": [90.0, 110.0],
            "weight": [1.0, 1.0],
            "source_snapshot_id": [source_id, source_id],
            "record_hash": ["b" * 64, "c" * 64],
        }
    )
    panel = build_household_diagnostic_panel(source)
    row = panel.iloc[0]
    assert row["observed_value"] == pytest.approx(100.0)
    assert row["time_grain"] == TimeFrequency.QUARTER.value
    assert row["period_start"] == "2023-01-01" and row["period_end"] == "2023-03-31"
    assert row["unit"] is None and row["population_coverage"] is None
    assert row["custody"] == row["currentness"] == "not_established"
    assert row["source_snapshot_id"] == source_id
    assert row["source_record_hashes"] == ["b" * 64, "c" * 64]
    changed = source.copy()
    changed.loc[0, "record_hash"] = "d" * 64
    assert (
        build_household_diagnostic_panel(changed).iloc[0]["source_record_hashes"]
        != row["source_record_hashes"]
    )
