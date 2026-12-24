from __future__ import annotations

import json
from typing import TYPE_CHECKING
from zipfile import ZipFile

import numpy as np
import pandas as pd
import pytest

from polisyos.data_forge.domains.ukraine.adapters import (
    RegistryEntityIdLookup,
    SourceExecutionContext,
    TabularSourceAdapter,
)
from polisyos.data_forge.domains.ukraine.manifests import (
    SkippedSourceManifest,
    SourceSnapshotManifest,
    ValidationFinding,
)
from polisyos.data_forge.domains.ukraine.models import (
    BuildRootConfig,
    SourceConfig,
    StageId,
    build_default_pipeline_config,
)

if TYPE_CHECKING:
    from pathlib import Path


def test_identity_resolver_requires_namespace_for_untyped_values() -> None:
    registry = pd.DataFrame(
        {
            "agent_id": ["agent::one", "agent::two"],
            "registration_code": ["123", "456"],
            "edrpou": ["456", "123"],
        }
    )
    resolver = RegistryEntityIdLookup(registry)
    frame = pd.DataFrame(
        {
            "source_agent_id": ["123", "agent::one", "123", "agent::one"],
            "registration_code": [None, None, "456", "456"],
        }
    )

    linked = resolver.attach(
        frame,
        candidate_columns=["source_agent_id", "registration_code"],
    )

    assert pd.isna(linked.loc[0, "agent_id"])
    assert linked.loc[1, "agent_id"] == "agent::one"
    assert linked.loc[2, "agent_id"] == "agent::two"
    assert pd.isna(linked.loc[3, "agent_id"])


def test_identity_resolver_accepts_typed_agent_and_explicit_registration_code() -> None:
    registry = pd.DataFrame(
        {
            "agent_id": ["agent::one", "agent::two"],
            "registration_code": ["123", "456"],
        }
    )
    resolver = RegistryEntityIdLookup(registry)
    frame = pd.DataFrame(
        {
            "source_agent_id": ["agent::one", None],
            "registration_code": [None, "456"],
        }
    )

    linked = resolver.attach(
        frame,
        candidate_columns=["source_agent_id", "registration_code"],
    )

    assert linked["agent_id"].tolist() == ["agent::one", "agent::two"]


def test_d1_source_normalization_and_participant_binding_report_untyped_endpoints(
    tmp_path: Path,
) -> None:
    from polisyos.data_forge.domains.ukraine.orchestrator import (
        StageBlockedError,
        UkraineDataOrchestrator,
    )

    config = build_default_pipeline_config(root=tmp_path / "build")
    ctx = SourceExecutionContext(config.build_root)
    adapter = TabularSourceAdapter()
    registry = pd.DataFrame(
        {
            "agent_id": ["agent::one", "agent::two"],
            "registration_code": ["11111111", "22222222"],
            "region_code": ["01", "02"],
        }
    )
    identity_resolver = RegistryEntityIdLookup(registry)
    source_rows = {
        "customs_trade": [
            {
                "source_agent_id": "agent::one",
                "target_agent_id": "agent::two",
                "trade_value": 5.0,
                "period_id": "2024-01",
                "registration_code": None,
            },
            {
                "source_agent_id": "11111111",
                "target_agent_id": "agent::two",
                "trade_value": 7.0,
                "period_id": "2024-02",
                "registration_code": "11111111",
            },
        ],
        "nszu_payments": [
            {
                "source_agent_id": "agent::one",
                "target_agent_id": "agent::two",
                "payment_amount": 3.0,
                "period_id": "2024-01",
                "registration_code": None,
            },
            {
                "source_agent_id": "11111111",
                "target_agent_id": "agent::two",
                "payment_amount": 11.0,
                "period_id": "2024-02",
                "registration_code": "11111111",
            },
        ],
    }

    for source_id, rows in source_rows.items():
        rows.append({**rows[0], "source_agent_id": None, "target_agent_id": None})
        input_path = tmp_path / f"{source_id}.csv"
        pd.DataFrame(rows).to_csv(input_path, index=False)
        source = config.sources[source_id].model_copy(
            update={"local_path": input_path, "raw_format": "csv"}
        )
        config.sources[source_id] = source
        snapshot = adapter.fetch(source, ctx)
        assert isinstance(snapshot, SourceSnapshotManifest)
        adapter.normalize(source, snapshot, ctx, identity_resolver=identity_resolver)
        normalized = pd.read_parquet(
            config.build_root.normalized_dir / source_id / source.normalized_artifact
        )
        assert normalized.loc[1, "source_agent_id"] == "11111111"
        assert int(normalized.loc[1, "registration_code"]) == 11111111

    runtime_dir = config.build_root.runtime_dir / StageId.D0_P0.value
    runtime_dir.mkdir(parents=True)
    registry.assign(
        revenue=[100.0, 200.0],
        assets=[100.0, 200.0],
        liabilities=[10.0, 20.0],
        employees=[1.0, 2.0],
        region_numeric=[1.0, 2.0],
    ).to_parquet(runtime_dir / "agent_registry_runtime.parquet", index=False)
    dps_source = config.sources["dps_tax_risk"]
    dps_path = (
        config.build_root.normalized_dir / dps_source.source_id / dps_source.normalized_artifact
    )
    dps_path.parent.mkdir(parents=True)
    pd.DataFrame(
        {
            "agent_id": ["agent::one"],
            "period_id": ["2024-01"],
            "tax_debt": [1.0],
            "risk_score": [0.1],
        }
    ).to_parquet(dps_path, index=False)

    orchestrator = UkraineDataOrchestrator(config)
    orchestrator.ensure_layout()
    run = orchestrator._run_stage_with_tracking(StageId.D1, inputs=[])
    result = orchestrator._load_stage_manifest(StageId.D1)
    assert result is not None
    assert run.status == result.status == "failed"
    assert not result.errors
    assert [finding.code for finding in result.findings if finding.severity == "error"] == [
        "customs_trade_participant_coverage_below_threshold",
        "nszu_payments_participant_coverage_below_threshold",
    ]
    with pytest.raises(StageBlockedError, match="requires completed stage"):
        orchestrator._ensure_previous_stage_manifests(StageId.D2)

    linkage = result.metrics["participant_linkage"]
    for source_id in ("customs_trade", "nszu_payments"):
        source_metrics = linkage[source_id]
        assert source_metrics["identity_namespace"] == "agent"
        assert source_metrics["input_rows"] == 3
        assert source_metrics["missing_endpoint_rows"] == 1
        assert source_metrics["partial_endpoint_rows"] == 0
        assert source_metrics["raw_endpoint_count"] == 4
        assert source_metrics["resolved_endpoint_count"] == 3
        assert source_metrics["unresolved_endpoint_count"] == 1
        assert source_metrics["complete_endpoint_rows"] == 2
        assert source_metrics["linked_rows"] == 1
        assert source_metrics["unlinked_rows"] == 1
        assert any(
            warning.startswith(f"d1_participant_linkage_incomplete:{source_id}:")
            and warning.endswith("missing_rows=1")
            for warning in result.warnings
        )

    for source_id, expected_weight in (("customs_trade", 5.0), ("nszu_payments", 3.0)):
        artifact_name = (
            "trade_graph_sparse.npz"
            if source_id == "customs_trade"
            else "public_service_graph_sparse.npz"
        )
        graph_path = next(
            record.path for record in result.outputs if record.path.endswith(artifact_name)
        )
        with np.load(graph_path, allow_pickle=True) as graph:
            assert graph["src_ids"].tolist() == ["agent::one"]
            assert graph["dst_ids"].tolist() == ["agent::two"]
            assert graph["weight"].tolist() == [expected_weight]

    # Keep the same graph values and bind every endpoint to a registered agent.
    for source_id in source_rows:
        path = (
            config.build_root.normalized_dir
            / source_id
            / config.sources[source_id].normalized_artifact
        )
        pd.read_parquet(path).iloc[:1].to_parquet(path, index=False)
    complete = orchestrator._run_stage_with_tracking(StageId.D1, inputs=[])
    assert complete.status == "completed"
    assert not complete.manifest.findings
    orchestrator._ensure_previous_stage_manifests(StageId.D2)


def test_tabular_adapter_normalize_generates_agent_id_and_lineage(tmp_path: Path) -> None:
    input_path = tmp_path / "edr.csv"
    pd.DataFrame(
        {
            "registration_code": ["12345678", "87654321"],
            "region_code": ["80", "46"],
            "sector_id": ["A", "B"],
        }
    ).to_csv(input_path, index=False)
    source = SourceConfig(
        source_id="edr_current",
        display_name="EDR",
        stage_id=StageId.D0_P0,
        local_path=input_path,
        raw_format="csv",
        normalized_artifact="agent_registry_full.parquet",
        required_columns=["agent_id", "registration_code", "region_code", "sector_id"],
    )
    ctx = SourceExecutionContext(BuildRootConfig(root=tmp_path / "build"))
    adapter = TabularSourceAdapter()

    snapshot = adapter.fetch(source, ctx)
    assert isinstance(snapshot, SourceSnapshotManifest)
    manifest = adapter.normalize(source, snapshot, ctx)
    frame = pd.read_parquet(manifest.normalized_artifact.path)

    assert {"agent_id", "source_snapshot_id", "schema_version", "record_hash"}.issubset(
        frame.columns
    )
    assert len(frame) == 2


def test_tabular_adapter_optional_source_returns_skipped_manifest(tmp_path: Path) -> None:
    source = SourceConfig(
        source_id="land_cadastre",
        display_name="Land Cadastre",
        stage_id=StageId.D3,
        required=False,
        optional_reason="Exploratory optional land-use proxy connector.",
        normalized_artifact="land_use_proxy_baseline.parquet",
        required_columns=["cell_id", "period_id", "land_use_proxy"],
    )
    ctx = SourceExecutionContext(BuildRootConfig(root=tmp_path / "build"))
    adapter = TabularSourceAdapter()

    snapshot = adapter.fetch(source, ctx)

    assert isinstance(snapshot, SkippedSourceManifest)
    assert "Exploratory optional" in snapshot.reason


def test_tabular_adapter_fetches_directory_and_normalizes_edr_seed(tmp_path: Path) -> None:
    source_dir = tmp_path / "incoming_edr"
    source_dir.mkdir()
    xml_payload = """<?xml version="1.0" encoding="UTF-8"?>
<DATA>
  <SUBJECT>
    <EDRPOU>12345678</EDRPOU>
    <NAME>Example LLC</NAME>
    <OPF>ТОВ</OPF>
    <REGISTRATION>13.09.2024; 13.09.2024; 1010351020000011182</REGISTRATION>
  </SUBJECT>
</DATA>
"""
    with ZipFile(source_dir / "UO.zip", "w") as archive:
        archive.writestr("UO.xml", xml_payload)
    source = SourceConfig(
        source_id="edr_current",
        display_name="EDR",
        stage_id=StageId.D0_P0,
        local_path=source_dir,
        normalized_artifact="agent_registry_full.parquet",
        required_columns=["agent_id", "registration_code", "region_code", "sector_id"],
    )
    ctx = SourceExecutionContext(BuildRootConfig(root=tmp_path / "build"))
    adapter = TabularSourceAdapter()

    snapshot = adapter.fetch(source, ctx)
    assert isinstance(snapshot, SourceSnapshotManifest)
    manifest = adapter.normalize(source, snapshot, ctx)
    frame = pd.read_parquet(manifest.normalized_artifact.path)

    assert len(frame) == 1
    assert frame.loc[0, "registration_code"] == "12345678"
    assert frame.loc[0, "sector_id"] == "ТОВ"


def test_tabular_adapter_normalizes_spending_seed_from_directory(tmp_path: Path) -> None:
    source_dir = tmp_path / "spending_seed"
    source_dir.mkdir()
    payload = [
        {
            "payer_edrpou": "11111111",
            "recipt_edrpou": "22222222",
            "amount": 10.5,
            "trans_date": "2023-12-10",
        },
        {
            "payer_edrpou": "11111111",
            "recipt_edrpou": "22222222",
            "amount": 1.5,
            "trans_date": "2023-12-11",
        },
    ]
    (source_dir / "transactions_sample_2023-12-10.json").write_text(
        json.dumps(payload, ensure_ascii=False),
        encoding="utf-8",
    )
    source = SourceConfig(
        source_id="spending_full",
        display_name="Spending",
        stage_id=StageId.D0_P0,
        local_path=source_dir,
        normalized_artifact="budget_flows_monthly_sparse.parquet",
        required_columns=[
            "source_agent_id",
            "target_agent_id",
            "amount",
            "period_id",
            "registration_code",
        ],
    )
    ctx = SourceExecutionContext(BuildRootConfig(root=tmp_path / "build"))
    adapter = TabularSourceAdapter()

    snapshot = adapter.fetch(source, ctx)
    assert isinstance(snapshot, SourceSnapshotManifest)
    manifest = adapter.normalize(source, snapshot, ctx)
    frame = pd.read_parquet(manifest.normalized_artifact.path)

    assert len(frame) == 1
    assert frame.loc[0, "source_agent_id"] == "11111111"
    assert frame.loc[0, "target_agent_id"] == "22222222"
    assert frame.loc[0, "amount"] == 12.0
    assert frame.loc[0, "period_id"] == "2023-12"


def test_tabular_adapter_normalizes_prozorro_contracts_feed_directory(tmp_path: Path) -> None:
    source_dir = tmp_path / "prozorro_seed"
    feed_dir = source_dir / "contracts_feed"
    feed_dir.mkdir(parents=True)
    (feed_dir / "page_0000001.json").write_text(
        json.dumps(
            {
                "data": [
                    {"id": "contract-a", "dateModified": "2024-01-15T10:00:00+02:00"},
                    {"id": "contract-b", "dateModified": "2024-01-20T10:00:00+02:00"},
                ],
                "next_page": {"offset": "x"},
            }
        ),
        encoding="utf-8",
    )
    source = SourceConfig(
        source_id="prozorro_full",
        display_name="Prozorro",
        stage_id=StageId.D0_P0,
        local_path=source_dir,
        normalized_artifact="procurement_contracts_monthly.parquet",
        required_columns=[
            "buyer_agent_id",
            "supplier_agent_id",
            "amount",
            "period_id",
            "registration_code",
        ],
    )
    ctx = SourceExecutionContext(BuildRootConfig(root=tmp_path / "build"))
    adapter = TabularSourceAdapter()

    snapshot = adapter.fetch(source, ctx)
    assert isinstance(snapshot, SourceSnapshotManifest)
    manifest = adapter.normalize(source, snapshot, ctx)
    frame = pd.read_parquet(manifest.normalized_artifact.path)

    assert len(frame) == 1
    assert list(frame["registration_code"]) == ["contracts_feed::2024-01"]
    assert set(frame["period_id"]) == {"2024-01"}
    assert frame.loc[0, "amount"] == 2.0


def test_tabular_adapter_prefers_prozorro_contract_details_when_present(tmp_path: Path) -> None:
    source_dir = tmp_path / "prozorro_details"
    details_dir = source_dir / "contracts_details"
    details_dir.mkdir(parents=True)
    (details_dir / "page_0000001.json").write_text(
        json.dumps(
            {
                "contracts": [
                    {
                        "id": "contract-a",
                        "dateSigned": "2024-01-15T10:00:00+02:00",
                        "value": {"amount": 1250.5},
                        "buyer": {"identifier": {"id": "11111111"}},
                        "suppliers": [{"identifier": {"id": "22222222"}}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    source = SourceConfig(
        source_id="prozorro_full",
        display_name="Prozorro",
        stage_id=StageId.D0_P0,
        local_path=source_dir,
        normalized_artifact="procurement_contracts_monthly.parquet",
        required_columns=[
            "buyer_agent_id",
            "supplier_agent_id",
            "amount",
            "period_id",
            "registration_code",
        ],
    )
    ctx = SourceExecutionContext(BuildRootConfig(root=tmp_path / "build"))
    adapter = TabularSourceAdapter()

    snapshot = adapter.fetch(source, ctx)
    manifest = adapter.normalize(source, snapshot, ctx)
    frame = pd.read_parquet(manifest.normalized_artifact.path)

    assert len(frame) == 1
    assert frame.loc[0, "buyer_agent_id"] == "11111111"
    assert frame.loc[0, "supplier_agent_id"] == "22222222"
    assert frame.loc[0, "amount"] == 1250.5
    assert frame.loc[0, "period_id"] == "2024-01"


def test_tabular_adapter_normalizes_spending_contracts_procurement_proxy(tmp_path: Path) -> None:
    source_dir = tmp_path / "spending_contracts"
    source_dir.mkdir()
    (source_dir / "contracts_endpoint_seed.json").write_text(
        json.dumps(
            {
                "documents": [
                    {
                        "id": 101,
                        "edrpou": "11111111",
                        "amount": 1200.0,
                        "signDate": "2024-01-15",
                        "idTenderProzorro": "UA-2024-01-15-000001-a",
                        "contractors": [
                            {"identifier": "22222222", "name": "Supplier A", "region_code": "01"},
                            {"identifier": "33333333", "name": "Supplier B"},
                        ],
                    },
                    {
                        "id": 102,
                        "edrpou": "11111111",
                        "amount": 500.0,
                        "documentDate": "2024-01-20",
                        "contractors": [
                            {"identifier": "HIDDEN", "name": "Hidden Supplier"},
                        ],
                    },
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    source = SourceConfig(
        source_id="spending_contracts_procurement_proxy",
        display_name="Spending contracts proxy",
        stage_id=StageId.D0_P0,
        local_path=source_dir,
        normalized_artifact="procurement_contracts_monthly.parquet",
        required_columns=[
            "buyer_agent_id",
            "supplier_agent_id",
            "amount",
            "period_id",
            "registration_code",
        ],
        identity_columns=["buyer_agent_id", "supplier_agent_id", "registration_code"],
    )
    ctx = SourceExecutionContext(BuildRootConfig(root=tmp_path / "build"))
    adapter = TabularSourceAdapter()

    snapshot = adapter.fetch(source, ctx)
    manifest = adapter.normalize(source, snapshot, ctx)
    frame = pd.read_parquet(manifest.normalized_artifact.path).sort_values(
        ["buyer_agent_id", "supplier_agent_id", "period_id"], na_position="last"
    )

    assert len(frame) == 3
    visible_amounts = (
        frame[frame["supplier_agent_id"].notna()].set_index("supplier_agent_id")["amount"].to_dict()
    )
    assert visible_amounts == {"22222222": 600.0, "33333333": 600.0}
    visible_names = (
        frame[frame["supplier_agent_id"].notna()]
        .set_index("supplier_agent_id")["supplier_name"]
        .to_dict()
    )
    assert visible_names == {"22222222": "Supplier A", "33333333": "Supplier B"}
    regions = frame.set_index("supplier_agent_id")["supplier_region_code"]
    assert regions["22222222"] == "01"
    assert pd.isna(regions["33333333"])
    hidden_row = frame[frame["supplier_agent_id"].isna()].iloc[0]
    assert hidden_row["buyer_agent_id"] == "11111111"
    assert hidden_row["amount"] == 500.0
    assert hidden_row["period_id"] == "2024-01"
    assert hidden_row["supplier_name"] == "Hidden Supplier"
    assert hidden_row["contract_count"] == 1


def test_tabular_adapter_normalizes_macro_sdmx_payload(tmp_path: Path) -> None:
    source_dir = tmp_path / "macro_seed"
    source_dir.mkdir()
    payload = {
        "meta": {},
        "data": {
            "dataSets": [
                {
                    "series": {
                        "0:0": {
                            "observations": {
                                "0": ["123.4"],
                                "1": ["150.6"],
                            }
                        }
                    }
                }
            ],
            "structures": [
                {
                    "dimensions": {
                        "series": [
                            {"id": "INDICATOR", "values": [{"id": "GDP_CUR_PRC"}]},
                            {"id": "REGION", "values": [{"id": "UA00000000000000000"}]},
                        ],
                        "observation": [
                            {"id": "TIME_PERIOD", "values": [{"value": "2022"}, {"value": "2023"}]}
                        ],
                    }
                }
            ],
        },
    }
    (source_dir / "derzhstat_annual_national_accounts_latest.json").write_text(
        json.dumps(payload),
        encoding="utf-8",
    )
    source = SourceConfig(
        source_id="macro_nbu_derzhstat",
        display_name="Macro",
        stage_id=StageId.D0_P0,
        local_path=source_dir,
        normalized_artifact="macro_panel_monthly.parquet",
        required_columns=["period_id", "metric_id", "observed_value", "region_code"],
    )
    ctx = SourceExecutionContext(BuildRootConfig(root=tmp_path / "build"))
    adapter = TabularSourceAdapter()

    snapshot = adapter.fetch(source, ctx)
    manifest = adapter.normalize(source, snapshot, ctx)
    frame = pd.read_parquet(manifest.normalized_artifact.path)

    # An annual TIME_PERIOD does not establish a particular month.
    periods = payload["data"]["structures"][0]["dimensions"]["observation"][0]["values"]
    assert list(frame["period_id"]) == [item["value"] for item in periods]
    assert all(value == "UA00000000000000000" for value in frame["region_code"])


def test_tabular_adapter_normalizes_dps_signed_xml_with_regex_extraction(tmp_path: Path) -> None:
    source_dir = tmp_path / "dps_seed"
    source_dir.mkdir()
    balance_payload = (
        'UA1_SIGN\x00garbage<?xml version="1.0" encoding="UTF-8"?>'
        "<DECLAR><DECLARBODY>"
        "<FIRM_EDRPOU>12345678</FIRM_EDRPOU>"
        "<A1300>100</A1300>"
        "<A1595>40</A1595>"
        "<FIRM_TELORG>7</FIRM_TELORG>"
        "</DECLARBODY></DECLAR>"
    )
    income_payload = (
        'UA1_SIGN\x00garbage<?xml version="1.0" encoding="UTF-8"?>'
        "<DECLAR><DECLARBODY>"
        "<FIRM_EDRPOU>12345678</FIRM_EDRPOU>"
        "<B2000>250</B2000>"
        "</DECLARBODY></DECLAR>"
    )
    with ZipFile(source_dir / "f_i_ric_2022.zip", "w") as archive:
        archive.writestr("balance.xml", balance_payload)
    with ZipFile(source_dir / "f_ii_ric_2022.zip", "w") as archive:
        archive.writestr("income.xml", income_payload)
    source = SourceConfig(
        source_id="dps_financials",
        display_name="DPS",
        stage_id=StageId.D0_P0,
        local_path=source_dir,
        normalized_artifact="firm_fundamentals_annual.parquet",
        required_columns=["agent_id", "period_id", "revenue", "assets", "liabilities", "employees"],
    )
    ctx = SourceExecutionContext(BuildRootConfig(root=tmp_path / "build"))
    adapter = TabularSourceAdapter()

    snapshot = adapter.fetch(source, ctx)
    manifest = adapter.normalize(source, snapshot, ctx)
    frame = pd.read_parquet(manifest.normalized_artifact.path)

    assert len(frame) == 1
    assert frame.loc[0, "registration_code"] == "12345678"
    assert frame.loc[0, "revenue"] == 250.0
    assert frame.loc[0, "assets"] == 100.0
    assert frame.loc[0, "liabilities"] == 40.0
    assert frame.loc[0, "employees"] == 0.0
    assert [finding.code for finding in manifest.findings] == ["dps_employment_not_available"]


def test_tabular_adapter_normalizes_household_microdata_from_manual_drop(tmp_path: Path) -> None:
    source_dir = tmp_path / "manual_microdata_drop" / "mic_doch_i_umovy"
    source_dir.mkdir(parents=True)
    pd.DataFrame(
        {
            "rik_fa_1": [2018, 2018],
            "kvart_kd": [4, 2],
            "code_fam": [100001, 100002],
            "w_q": [10.0, 20.0],
            "cod_obl": ["Вінницька", "Київ"],
            "cashinc": [1000.0, 1500.0],
            "totalinc": [1200.0, 1800.0],
            "totalexp": [900.0, 1100.0],
        }
    ).to_excel(source_dir / "Households_microdani_anonimni_2018.xlsx", index=False)

    source = SourceConfig(
        source_id="household_microdata",
        display_name="Household microdata",
        stage_id=StageId.D3,
        local_path=tmp_path / "manual_microdata_drop",
        normalized_artifact="household_synthetic_targets.parquet",
        required_columns=["household_id", "cell_id", "period_id", "income", "weight"],
    )
    ctx = SourceExecutionContext(BuildRootConfig(root=tmp_path / "build"))
    adapter = TabularSourceAdapter()

    snapshot = adapter.fetch(source, ctx)
    manifest = adapter.normalize(source, snapshot, ctx)
    frame = pd.read_parquet(manifest.normalized_artifact.path)

    assert len(frame) == 2
    assert set(frame["period_id"]) == {"2018Q4", "2018Q2"}
    assert set(frame["region_code"]) == {"05", "80"}
    assert set(frame["income"]) == {1200.0, 1800.0}


def test_household_reader_keeps_unknown_geography_separate_from_national(
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "mic_doch_i_umovy"
    source_dir.mkdir()
    pd.DataFrame(
        {
            "rik_fa_1": [2024] * 6,
            "kvart_kd": [1] * 6,
            "code_fam": [100001, 100002, 100003, 100004, 100005, 100006],
            "w_q": [0.2, 0.8, 1.0, 1.0, 1.0, None],
            "cod_obl": [
                "Україна",
                "00",
                "не Вінницька",
                "Unknown district 05",
                None,
                "05",
            ],
            "totalinc": [20.0, 32.5, 45.0, 55.0, 65.0, None],
        }
    ).to_excel(source_dir / "Households_microdani_anonimni_2024.xlsx", index=False)

    frame, findings = TabularSourceAdapter()._normalize_household_microdata(tmp_path)

    assert findings == []
    assert frame["region_code"].iloc[:2].tolist() == ["00", "00"]
    assert frame["region_code"].iloc[2:5].isna().all()
    assert frame["region_code"].iloc[5] == "05"
    assert frame["cell_id"].iloc[:2].tolist() == [
        "cell::00::household_distribution",
        "cell::00::household_distribution",
    ]
    assert frame["cell_id"].iloc[2:5].isna().all()
    assert frame["cell_id"].iloc[5] == "cell::05::household_distribution"
    assert frame["region_source_value"].iloc[0] == "Україна"
    assert frame["region_source_value"].iloc[2] == "не Вінницька"
    assert frame["region_source_value"].iloc[3] == "Unknown district 05"
    assert pd.isna(frame["region_source_value"].iloc[4])
    assert pd.isna(frame["income"].iloc[5])
    assert pd.isna(frame["weight"].iloc[5])
    assert frame["market_income"].isna().all()
    assert frame["total_expenditure"].isna().all()


def test_household_reader_does_not_invent_national_region_when_column_is_absent(
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "mic_doch_i_umovy"
    source_dir.mkdir()
    pd.DataFrame(
        {
            "rik_fa_1": [2024],
            "kvart_kd": [1],
            "code_fam": [100001],
            "w_q": [1.0],
            "totalinc": [20.0],
        }
    ).to_excel(source_dir / "Households_microdani_anonimni_2024.xlsx", index=False)

    frame, findings = TabularSourceAdapter()._normalize_household_microdata(tmp_path)

    assert findings == []
    assert pd.isna(frame.loc[0, "region_code"])
    assert pd.isna(frame.loc[0, "cell_id"])
    assert pd.isna(frame.loc[0, "region_source_value"])


def test_household_read_failure_projects_legal_long_filename_and_exception(
    tmp_path: Path, monkeypatch
) -> None:
    source_dir = tmp_path / "mic_doch_i_umovy"
    source_dir.mkdir()
    prefix = "Households_microdani_anonimni_"
    suffix = ".xlsx"
    filename = prefix + "x" * (255 - len(prefix) - len(suffix)) + suffix
    source_path = source_dir / filename
    source_path.touch()
    assert len(source_path.name.encode("utf-8")) == 255

    def fail_read_excel(*args: object, **kwargs: object) -> pd.DataFrame:
        raise OSError("reader-detail-" + "x" * 300)

    monkeypatch.setattr(pd, "read_excel", fail_read_excel)
    _, findings = TabularSourceAdapter()._normalize_household_microdata(tmp_path)

    finding = findings[0]
    message_limit = ValidationFinding.model_json_schema()["properties"]["message"]["maxLength"]
    assert isinstance(message_limit, int)
    assert finding.code == "household_microdata_read_failed"
    assert len(finding.message) <= message_limit
    assert finding.message.startswith("Failed reading household microdata file ")
    assert finding.message.endswith("x" * 16)


def test_tabular_adapter_normalizes_labor_force_microdata_from_manual_drop(tmp_path: Path) -> None:
    source_dir = tmp_path / "manual_microdata_drop" / "mic_poc_rob_syly_18"
    source_dir.mkdir(parents=True)
    pd.DataFrame(
        {
            "Kod_obs": [111, 222],
            "Rik": [2018, 2018],
            "wes_rik": [1.0, 2.0],
            "RG": ["Вінницька", "Київ"],
            "labour_force": ["Зайняте населення", "Економічно неактивне населення"],
            "stat_empl": ["Працюючі за наймом", "#NULL!"],
            "informal_empl": ["Формальна зайнятість", "#NULL!"],
        }
    ).to_excel(source_dir / "LFS_2018.xlsx", index=False)

    source = SourceConfig(
        source_id="labor_force_microdata",
        display_name="Labor-force microdata",
        stage_id=StageId.D3,
        local_path=tmp_path / "manual_microdata_drop",
        normalized_artifact="labor_force_micro_targets.parquet",
        required_columns=["household_id", "cell_id", "period_id", "participation_rate"],
    )
    ctx = SourceExecutionContext(BuildRootConfig(root=tmp_path / "build"))
    adapter = TabularSourceAdapter()

    snapshot = adapter.fetch(source, ctx)
    manifest = adapter.normalize(source, snapshot, ctx)
    frame = pd.read_parquet(manifest.normalized_artifact.path)

    assert len(frame) == 2
    assert set(frame["period_id"]) == {"2018"}
    assert set(frame["region_code"]) == {"05", "80"}
    assert set(frame["participation_rate"]) == {0.0, 1.0}


def test_labor_force_adapter_preserves_missing_values_and_zero_weights(
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "manual_microdata_drop" / "mic_poc_rob_syly_18"
    source_dir.mkdir(parents=True)
    pd.DataFrame(
        {
            "Kod_obs": [111, 222, 333, 444],
            "Rik": [2018] * 4,
            "wes_rik": [2.0, 0.0, None, 3.0],
            "RG": ["Вінницька"] * 4,
            "labour_force": [
                "Зайняте населення",
                "Економічно неактивне населення",
                None,
                "Зайняте населення",
            ],
            "stat_empl": ["Працюючі за наймом", "#NULL!", None, "Самозайняті"],
            "informal_empl": [
                "Формальна зайнятість",
                "#NULL!",
                None,
                "Неформальна зайнятість",
            ],
        }
    ).to_excel(source_dir / "LFS_2018.xlsx", index=False)
    pd.DataFrame(
        {
            "Kod_obs": [555],
            "Rik": [2017],
            "RG": ["Вінницька"],
            "labour_force": ["Зайняте населення"],
        }
    ).to_excel(source_dir / "Ukr_2017.xlsx", index=False)

    source = SourceConfig(
        source_id="labor_force_microdata",
        display_name="Labor-force microdata",
        stage_id=StageId.D3,
        local_path=tmp_path / "manual_microdata_drop",
        normalized_artifact="labor_force_micro_targets.parquet",
        required_columns=["household_id", "cell_id", "period_id", "participation_rate"],
    )
    ctx = SourceExecutionContext(BuildRootConfig(root=tmp_path / "build"))
    adapter = TabularSourceAdapter()
    snapshot = adapter.fetch(source, ctx)
    manifest = adapter.normalize(source, snapshot, ctx)
    frame = pd.read_parquet(manifest.normalized_artifact.path)

    lfs = frame.loc[frame["source_file"] == "LFS_2018.xlsx"].reset_index(drop=True)
    assert len(lfs) == 4
    assert lfs["participation_rate"].iloc[0] == 1.0
    assert lfs["participation_rate"].iloc[1] == 0.0
    assert pd.isna(lfs["participation_rate"].iloc[2])
    assert lfs["weight"].iloc[:2].tolist() == [2.0, 0.0]
    assert pd.isna(lfs["weight"].iloc[2])
    assert lfs["weight"].iloc[3] == 3.0
    assert lfs["employment_flag"].iloc[0] == 1.0
    assert pd.isna(lfs["employment_flag"].iloc[1:3]).all()
    assert lfs["informal_employment_flag"].iloc[0] == 0.0
    assert pd.isna(lfs["informal_employment_flag"].iloc[1:3]).all()
    assert lfs["informal_employment_flag"].iloc[3] == 1.0

    absent_columns = frame.loc[frame["source_file"] == "Ukr_2017.xlsx"].iloc[0]
    assert absent_columns["participation_rate"] == 1.0
    assert pd.isna(absent_columns["weight"])
    assert pd.isna(absent_columns["employment_flag"])
    assert pd.isna(absent_columns["informal_employment_flag"])


def test_tabular_adapter_normalizes_pfu_debt_directory(tmp_path: Path) -> None:
    source_dir = tmp_path / "pfu_debt"
    source_dir.mkdir()
    pd.DataFrame(
        [
            ["title", None, None, None, None, None, None, None, None],
            [None, None, None, None, None, None, None, None, None],
            [
                "Код регіону",
                "Повна назва боржника",
                "Місце знаходження",
                "код ЄДРПОУ",
                "Підпорядкованість",
                "Код форми власності",
                "Сума боргу на початок року",
                "у т. ч. недоїмка по страхових внесках",
                "Сума боргу станом на звітну дату",
            ],
            [1, 2, 3, 4, 5, 6, 7, 8, 9],
            [5, "Test Firm", "Kyiv", "12345678", "26.", 1, 100.0, 50.0, 125.0],
        ]
    ).to_excel(source_dir / "001_01.04.2019.xlsx", index=False, header=False)

    source = SourceConfig(
        source_id="pfu_debt",
        display_name="PFU debt",
        stage_id=StageId.D3,
        local_path=source_dir,
        normalized_artifact="arrears_panel_monthly.parquet",
        required_columns=["agent_id", "period_id", "arrears_amount"],
        identity_columns=["agent_id", "registration_code"],
    )
    ctx = SourceExecutionContext(BuildRootConfig(root=tmp_path / "build"))
    adapter = TabularSourceAdapter()

    snapshot = adapter.fetch(source, ctx)
    manifest = adapter.normalize(source, snapshot, ctx)
    frame = pd.read_parquet(manifest.normalized_artifact.path)

    assert len(frame) == 1
    assert frame.loc[0, "registration_code"] == "12345678"
    assert frame.loc[0, "arrears_amount"] == 125.0
    assert frame.loc[0, "period_id"] == "2019-04"


def test_tabular_adapter_normalizes_logistics_mobility_proxy(tmp_path: Path) -> None:
    source_dir = tmp_path / "logistics_mobility_displacement" / "border_crossing_points_public"
    source_dir.mkdir(parents=True)
    pd.DataFrame(
        {
            "code": [71200, 71300, 80100],
            "region_name": ["Волинська область", "Волинська область", "м. Київ"],
            "name": ["Ягодин", "Устилуг", "Бориспіль"],
        }
    ).to_excel(source_dir / "001_resource.xlsx", index=False)

    source = SourceConfig(
        source_id="logistics_mobility_displacement",
        display_name="Logistics mobility displacement",
        stage_id=StageId.D3,
        local_path=tmp_path / "logistics_mobility_displacement",
        normalized_artifact="transport_pressure_monthly.parquet",
        required_columns=["cell_id", "period_id", "mobility_pressure"],
    )
    ctx = SourceExecutionContext(BuildRootConfig(root=tmp_path / "build"))
    adapter = TabularSourceAdapter()

    snapshot = adapter.fetch(source, ctx)
    manifest = adapter.normalize(source, snapshot, ctx)
    frame = pd.read_parquet(manifest.normalized_artifact.path)

    assert len(frame) == 2
    assert set(frame["region_code"]) == {"07", "80"}
    assert frame.loc[frame["region_code"] == "07", "mobility_pressure"].item() == 2


def test_tabular_adapter_normalizes_land_cadastre_proxy(tmp_path: Path) -> None:
    source_dir = tmp_path / "land_cadastre"
    source_dir.mkdir()
    pd.DataFrame(
        [
            [
                "Інформація з ведення Державного земельного кадастру на території Дніпропетровської області станом на 27.11.2020",
                None,
                None,
            ],
            ["№ з/п", "Назва адміністративно-територіальних одиниць", "Виконано"],
            [1, "Дніпро", 11],
            [2, "Кам'янське", 7],
        ]
    ).to_excel(source_dir / "001_land_27.11.2020.xlsx", index=False, header=False)

    source = SourceConfig(
        source_id="land_cadastre",
        display_name="Land cadastre",
        stage_id=StageId.D3,
        local_path=source_dir,
        normalized_artifact="land_use_proxy_baseline.parquet",
        required_columns=["cell_id", "period_id", "land_use_proxy"],
    )
    ctx = SourceExecutionContext(BuildRootConfig(root=tmp_path / "build"))
    adapter = TabularSourceAdapter()

    snapshot = adapter.fetch(source, ctx)
    manifest = adapter.normalize(source, snapshot, ctx)
    frame = pd.read_parquet(manifest.normalized_artifact.path)

    assert len(frame) == 1
    assert frame.loc[0, "region_code"] == "12"
    assert frame.loc[0, "period_id"] == "2020-11"
    assert frame.loc[0, "land_use_proxy"] > 0.0


def test_s1_household_adapter_binds_complete_directory_snapshot(tmp_path: Path) -> None:
    """Same labels cannot conceal changed, added, or removed raw workbook bytes."""
    source_root = tmp_path / "manual_drop"
    workbook_dir = source_root / "mic_doch_i_umovy_2023"
    workbook_dir.mkdir(parents=True)
    frame = pd.DataFrame(
        {
            "rik_fa_1": [2023, 2023],
            "kvart_kd": [1, 2],
            "code_fam": [101, 102],
            "w_q": [1.0, 1.0],
            "cod_obl": ["05", "05"],
            "cashinc": [100.0, 100.0],
            "totalinc": [100.0, 100.0],
            "totalexp": [80.0, 80.0],
        }
    )
    first_file = workbook_dir / "Households_microdani_anonimni_2023.xlsx"
    second_file = workbook_dir / "Households_microdani_anonimni_2024.xlsx"
    frame.to_excel(first_file, index=False)
    frame.to_excel(second_file, index=False)
    source = SourceConfig(
        source_id="household_microdata",
        display_name="Test-owned household panel",
        stage_id=StageId.D3,
        local_path=source_root,
        normalized_artifact="household_synthetic_targets.parquet",
        required_columns=["household_id", "cell_id", "period_id", "income", "weight"],
    )
    adapter = TabularSourceAdapter()
    first = adapter.fetch(
        source, SourceExecutionContext(BuildRootConfig(root=tmp_path / "build-a"))
    )
    assert isinstance(first, SourceSnapshotManifest)
    initial = first.raw_artifacts[0].sha256
    assert len(initial) == 64
    assert {entry.relative_path for entry in first.raw_tree_entries} == {
        "mic_doch_i_umovy_2023/Households_microdani_anonimni_2023.xlsx",
        "mic_doch_i_umovy_2023/Households_microdani_anonimni_2024.xlsx",
    }
    frame.loc[0, "totalinc"] = 101.0
    frame.to_excel(first_file, index=False)
    changed = adapter.fetch(
        source, SourceExecutionContext(BuildRootConfig(root=tmp_path / "build-b"))
    )
    assert isinstance(changed, SourceSnapshotManifest)
    assert changed.raw_artifacts[0].sha256 != initial
    first_file.unlink()
    removed = adapter.fetch(
        source, SourceExecutionContext(BuildRootConfig(root=tmp_path / "build-c"))
    )
    assert isinstance(removed, SourceSnapshotManifest)
    assert removed.raw_artifacts[0].sha256 not in {initial, changed.raw_artifacts[0].sha256}


def test_period_normalization_preserves_absence_malformed_and_coarse_grain() -> None:
    """The canonical adapter never guesses a year, month or quarter."""
    adapter = TabularSourceAdapter()
    assert adapter._coerce_period_id(None) is None
    assert adapter._coerce_period_id("") == ""
    assert adapter._coerce_period_id("not-a-date") == "not-a-date"
    assert adapter._coerce_period_id("2024") == "2024"
    assert adapter._coerce_period_id(2018.0) == "2018"
    assert adapter._coerce_period_id("2018.0") == "2018"
    assert adapter._coerce_period_id("2024-02-31") == "2024-02-31"
    assert adapter._coerce_period_id("2024-02-29") == "2024-02"
    assert adapter._coerce_period_id("29.02.2024") == "2024-02"
    assert adapter._coerce_period_id("20240229") == "2024-02"
    assert adapter._extract_year_from_name("no-dated-evidence.csv") is None
    assert adapter._extract_period_id_from_name("annual_2018.csv") == "2018"
    assert adapter._extract_period_id_from_name("no-dated-evidence.csv") is None
    assert adapter._quarter_to_period_id(2018, 2) == "2018Q2"
    assert adapter._quarter_to_period_id(2018, 5) == "2018Q5"
    assert adapter._quarter_to_period_id(None, 1) is None


def test_adapter_to_d2_and_scientist_preserves_unknown_and_invalid_periods(tmp_path: Path) -> None:
    """Absent and malformed source periods survive normalization through the real mapper."""
    from polisyos.data_forge.domains.ukraine.builders import sources
    from polisyos.data_forge.domains.ukraine.models import build_default_pipeline_config
    from polisyos.ir.observation.contracts import EntityScope, ObservationFamily
    from polisyos.scientist.governance import blueprint_release

    config = build_default_pipeline_config(root=tmp_path / "build")
    adapter = TabularSourceAdapter()
    source_ids = ("fixture_absent_period", "fixture_invalid_period")
    for source_id in source_ids:
        path = tmp_path / f"{source_id}.csv"
        frame = pd.DataFrame({"agent_id": [source_id], "income": [10.0]})
        if source_id == source_ids[1]:
            frame["period_id"] = "not-a-date"
        frame.to_csv(path, index=False)
        source = SourceConfig(
            source_id=source_id,
            display_name=source_id,
            stage_id=StageId.D1,
            local_path=path,
            raw_format="csv",
            normalized_artifact="frame.parquet",
            required_columns=["agent_id", "period_id", "income"],
            metric_columns=["income"],
            observation_family=ObservationFamily.HOUSEHOLD_DISTRIBUTION,
            entity_scope=EntityScope.HOUSEHOLD,
        )
        context = SourceExecutionContext(config.build_root)
        snapshot = adapter.fetch(source, context)
        manifest = adapter.normalize(source, snapshot, context)
        normalized = pd.read_parquet(manifest.normalized_artifact.path)
        if source_id == source_ids[0]:
            assert pd.isna(normalized.loc[0, "period_id"])
        else:
            assert normalized.loc[0, "period_id"] == "not-a-date"
        config.sources[source_id] = source
    config = config.model_copy(update={"sources": {key: config.sources[key] for key in source_ids}})
    frames = [item[3] for item in sources._iter_observation_metric_frames(config)]
    panel = blueprint_release._reconcile_ukraine_period_projection(
        pd.concat(frames, ignore_index=True)
    )
    rows = panel.set_index("source_id")
    assert rows.loc[source_ids[0], "period_reason"] == "period_identifier_missing"
    assert rows.loc[source_ids[1], "period_reason"] == "period_identifier_invalid"
    assert rows["period_start"].isna().all()
    registry = blueprint_release.build_family_eligibility_registry(panel, coverage_threshold=0.95)
    assert registry.families["household_distribution"].exact_signoff_eligible is False


def test_spending_normalization_retains_null_blank_and_bad_period_through_d2(
    tmp_path: Path,
) -> None:
    """Real chunk/aggregate normalization cannot turn absent data into a date."""
    from polisyos.data_forge.domains.ukraine.builders import sources
    from polisyos.data_forge.domains.ukraine.models import build_default_pipeline_config
    from polisyos.ir.observation.contracts import EntityScope, ObservationFamily
    from polisyos.scientist.governance import blueprint_release

    directory = tmp_path / "spending_seed"
    directory.mkdir()
    periods = [None, "", "not-a-date", "2024", "2024-02-29"]
    data = [
        {
            "payer_edrpou": "11111111",
            "recipt_edrpou": "22222222",
            "amount": 1.0,
            "trans_date": value,
            # A declared null or blank must not silently acquire the document date.
            "doc_date": "2025-01-15",
        }
        for value in periods
    ]
    (directory / "transactions_sample_fixture.json").write_text(json.dumps(data), encoding="utf-8")
    source = SourceConfig(
        source_id="spending_full",
        display_name="spending",
        stage_id=StageId.D0_P0,
        local_path=directory,
        normalized_artifact="budget_flows.parquet",
        required_columns=["source_agent_id", "target_agent_id", "amount", "period_id"],
        metric_columns=["amount"],
        observation_family=ObservationFamily.BUDGET_FLOWS,
        entity_scope=EntityScope.AGENT,
    )
    config = build_default_pipeline_config(root=tmp_path / "build")
    context = SourceExecutionContext(config.build_root)
    adapter = TabularSourceAdapter()
    snapshot = adapter.fetch(source, context)
    manifest = adapter.normalize(source, snapshot, context)
    normalized = pd.read_parquet(manifest.normalized_artifact.path)
    assert len(normalized) == len(periods)
    assert int(normalized["period_id"].isna().sum()) == 1
    assert int(normalized["period_id"].eq("").fillna(False).sum()) == 1
    assert {"not-a-date", "2024", "2024-02"}.issubset(set(normalized["period_id"].dropna()))
    assert normalized["record_hash"].nunique() == len(periods)
    config = config.model_copy(update={"sources": {source.source_id: source}})
    frame = pd.concat([entry[3] for entry in sources._iter_observation_metric_frames(config)])
    panel = blueprint_release._reconcile_ukraine_period_projection(frame)
    counts = panel["period_disposition"].value_counts().to_dict()
    assert counts == {"missing": 2, "invalid": 1, "limited": 1, "valid": 1}
    assert not panel["period_start"].astype("string").str.contains("2025", na=False).any()


def test_household_and_labor_valid_year_identity_survives_missing_year(tmp_path: Path) -> None:
    """A mixed nullable Excel year column keeps the established valid-year token."""
    household_dir = tmp_path / "h" / "mic_doch_i_umovy"
    household_dir.mkdir(parents=True)
    pd.DataFrame(
        {
            "rik_fa_1": [2018, None, 2018],
            "kvart_kd": [4, 1, 2],
            "code_fam": [100001, 100002, None],
            "w_q": [1.0, 1.0, 1.0],
            "cod_obl": ["Київ"] * 3,
            "totalinc": [10.0, 11.0, 12.0],
        }
    ).to_excel(household_dir / "Households_microdani_anonimni_fixture.xlsx", index=False)
    labor_dir = tmp_path / "l" / "mic_poc_rob_syly_18"
    labor_dir.mkdir(parents=True)
    pd.DataFrame(
        {
            "Kod_obs": [11111, 22222, None],
            "Rik": [2018, None, 2018],
            "wes_rik": [1.0, 1.0, 1.0],
            "RG": ["Київ"] * 3,
            "labour_force": ["Зайняте населення"] * 3,
        }
    ).to_excel(labor_dir / "LFS_fixture.xlsx", index=False)
    for source_id, source_root, expected in (
        ("household_microdata", tmp_path / "h", "hh::2018::100001"),
        ("labor_force_microdata", tmp_path / "l", "lfs::2018::11111"),
    ):
        source = SourceConfig(
            source_id=source_id,
            display_name=source_id,
            stage_id=StageId.D3,
            local_path=source_root,
            normalized_artifact="frame.parquet",
            required_columns=["household_id", "cell_id", "period_id"],
        )
        context = SourceExecutionContext(BuildRootConfig(root=tmp_path / f"build-{source_id}"))
        adapter = TabularSourceAdapter()
        snapshot = adapter.fetch(source, context)
        manifest = adapter.normalize(source, snapshot, context)
        result = pd.read_parquet(manifest.normalized_artifact.path)
        assert expected in set(result["household_id"])
        assert len(result) == 3
        assert int(result["household_id"].isna().sum()) == 2
        assert result.loc[result["period_id"].notna(), "household_id"].isna().sum() == 1
        assert (
            not result["household_id"]
            .astype("string")
            .str.contains("2018.0", regex=False, na=False)
            .any()
        )
        assert (
            not result["period_id"]
            .astype("string")
            .str.contains("2021", regex=False, na=False)
            .any()
        )
