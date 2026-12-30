from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
import socket
from importlib.util import find_spec
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest
from pydantic import ValidationError

if find_spec("fastapi") is None:  # pragma: no cover - optional dependency guard
    pytest.skip("fastapi is not installed", allow_module_level=True)

from _helpers.runtime_http import iter_framework_routes
from fastapi.routing import APIWebSocketRoute

from polisyos.core.security.identity import PolicyOSRole
from polisyos.runtime.http.authorization import (
    ResourceBindingSource,
    get_route_action_permission_dependency,
)
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.routes.governed_projections import (
    _get_cycle_board_projection_service,
    _get_projection_service,
)
from polisyos.runtime.http.services.governed_projections import (
    ChannelRegistryEntry,
    GuardedProjectionId,
    OwnerValidationTimeoutError,
    ProjectionId,
)
from tests.unit.runtime.http.test_runtime_api_authz import (
    _AllowOPA,
    _build_secure_client,
    _claims,
    _fixture_bearer,
)

_CYCLE_BOARD_PATH = "/api/v1/exports/governed-projections/depth-n-cycle-board"
_DYNAMIC_PROJECTION_PATH = "/api/v1/exports/governed-projections/{projection_id}"


def _build_selected_worldbank_catalog_fixture(
    root: Path,
    *,
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    """Publish a real one-source local Catalog through the stock World Bank path."""
    import threading
    from types import SimpleNamespace

    import duckdb
    import yaml
    from _helpers.published_catalog_fixture import (
        _FixtureHandler,
        _FixtureServer,
        _patch_connector_edges,
        _record,
    )

    from polisyos.data_forge.domains.catalog.batch.config import DatasetBatchConfig
    from polisyos.data_forge.domains.catalog.batch.core_sources_ingest import (
        run_core_sources_ingest,
    )
    from polisyos.data_forge.domains.catalog.batch.graph_builder import build_graph
    from polisyos.data_forge.domains.catalog.batch.pipeline import (
        current_catalog_publish_receipt,
        current_catalog_report_basis,
        run_content_stage_with_receipt,
        run_dataset_pipeline_sync,
    )
    from polisyos.fabric.connectors.profiles.builtin_profiles import BUILTIN_PROFILES
    from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry
    from polisyos.fabric.connectors.profiles.resolver import resolve_connection_config

    root.mkdir(parents=True, exist_ok=True)
    server = _FixtureServer(("127.0.0.1", 0), _FixtureHandler)
    server_thread = threading.Thread(
        target=server.serve_forever,
        name="fg23-worldbank-catalog-fixture-http",
        daemon=True,
    )
    server_thread.start()
    address = server.server_address
    if not isinstance(address, tuple) or len(address) < 2:
        server.shutdown()
        server.server_close()
        raise AssertionError(f"fixture server returned an invalid address: {address!r}")
    host, port = address[0], address[1]
    if not isinstance(host, str) or not isinstance(port, int):
        server.shutdown()
        server.server_close()
        raise AssertionError(f"fixture server returned an invalid host/port: {address!r}")
    base_url = f"http://{host}:{port}"

    profile_registry = SourceProfileRegistry()
    for profile in BUILTIN_PROFILES:
        profile_registry.register(profile)
    monkeypatch.setattr(SourceProfileRegistry, "_instance", profile_registry)
    selected_profile = profile_registry.get("worldbank_wdi")
    assert selected_profile is not None
    selected_connection = resolve_connection_config(selected_profile)
    assert not selected_connection.auth_method and not selected_connection.auth_credentials

    registry_path = root / "registry.yaml"
    registry_path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "sources": [
                    {
                        "name": "worldbank",
                        "family": "worldbank",
                        "wave": "A",
                        "endpoint": f"{base_url}/harvest/worldbank",
                        "enabled": True,
                        "connector_id": "worldbank.wdi",
                        "profile_id": "worldbank_wdi",
                        "execution_tier": "transport_ready",
                        "run_lane": "empirical",
                        "publish_blocking": True,
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    snapshot_root = root / "snapshot"
    config = DatasetBatchConfig(
        snapshot_root=snapshot_root,
        registry_path=registry_path,
        stages=frozenset({"harvest", "normalize", "merge_dedup"}),
        run_profile="prod_full",
        observation_mode="core",
        preflight_sources=("worldbank",),
        promoted_sources=("worldbank",),
        profile_input_scope="selected_catalog_v1",
        fail_fast_qc=False,
        harvest_timeout=5,
    )
    try:
        _patch_connector_edges(monkeypatch)
        pipeline_stats = run_dataset_pipeline_sync(config)
        pipeline_telemetry = json.loads(config.telemetry_path.read_text(encoding="utf-8"))
        if pipeline_telemetry.get("pipeline_status") != "success":
            raise AssertionError(f"selected World Bank pipeline failed: {pipeline_telemetry}")
        if int(pipeline_stats.metrics.get("harvest_records", 0)) <= 0:
            raise AssertionError("selected World Bank harvest returned no records")

        metric_records = (
            ("gdp_per_capita", "NY.GDP.PCAP.PP.CD", "GDP per capita"),
            ("unemployment_rate", "SL.UEM.TOTL.ZS", "Unemployment rate"),
            ("inflation", "FP.CPI.TOTL.ZG", "Inflation and consumer prices"),
            ("migration", "SM.POP.NETM", "Migration and population flows"),
            ("health_outcomes", "SP.DYN.LE00.IN", "Health outcomes and life expectancy"),
            ("education_outcomes", "SE.PRM.NENR", "Education outcomes and enrollment"),
            ("social_trust", "fixture-social-trust", "Social trust fixture indicator"),
            ("poverty_rate", "SI.POV.DDAY", "Poverty rate and income deprivation"),
            (
                "labor_force_participation",
                "SL.TLF.CACT.ZS",
                "Labor force participation",
            ),
            (
                "institutional_quality",
                "RL.EST",
                "Institutional quality and rule of law",
            ),
        )
        records = [
            _record(
                base_url=base_url,
                record_id=f"fg23-stock-{metric}",
                source="worldbank",
                dataset_id=dataset_id,
                title=f"{title} local fixture",
                metric=metric,
                connector_id="worldbank.wdi",
                profile_id="worldbank_wdi",
                execution_tier="transport_ready",
                keywords=[metric.replace("_", " "), title.lower(), "fixture"],
            )
            for metric, dataset_id, title in metric_records
        ]
        records.extend(
            _record(
                base_url=base_url,
                record_id=f"fg23-{variable_id.replace('.', '-')}",
                source="worldbank",
                dataset_id=f"fg23-{variable_id}",
                title=f"FG23 bounded fixture for {variable_id}",
                metric=variable_id,
                connector_id="worldbank.wdi",
                profile_id="worldbank_wdi",
                execution_tier="catalog",
                keywords=[variable_id],
            )
            for variable_id in (
                "avg_hh_income_uah",
                "avg_household_income",
                "global.tax_rate",
            )
        )
        graph_stats = build_graph(records=iter(records), db_path=config.db_path)
        if graph_stats.datasets != len(records):
            raise AssertionError(f"selected World Bank graph is incomplete: {graph_stats}")

        core_stats = run_core_sources_ingest(config)
        if core_stats.failures or core_stats.failed_shards or core_stats.deferred_shards:
            raise AssertionError(f"selected World Bank core ingest failed: {core_stats}")
        with duckdb.connect(str(config.db_path), read_only=True) as con:
            catalog_sources = {
                str(row[0]).strip().lower()
                for row in con.execute("SELECT DISTINCT source FROM ds_datasets").fetchall()
            }
            registry_sources = {
                str(row[0]).strip().lower()
                for row in con.execute(
                    "SELECT DISTINCT provider FROM ds_registry_datasets"
                ).fetchall()
            }
        if catalog_sources != {"worldbank"} or registry_sources != {"worldbank"}:
            raise AssertionError(
                "selected Catalog fixture contains an unselected retained source: "
                f"datasets={sorted(catalog_sources)}/registry={sorted(registry_sources)}"
            )
        run_content_stage_with_receipt(config, "benchmark")
        qc_result = run_content_stage_with_receipt(config, "qc")
        if not qc_result.passed:
            raise AssertionError("selected World Bank QC did not pass")
        report_basis = current_catalog_report_basis(config)
        if report_basis.get("state") != "current":
            raise AssertionError(f"selected World Bank report basis is not current: {report_basis}")
        run_content_stage_with_receipt(config, "publish")
        publish_receipt = current_catalog_publish_receipt(
            config.db_path,
            run_profile="prod_full",
        )
        if publish_receipt.get("state") != "current":
            raise AssertionError(f"selected World Bank publish is not current: {publish_receipt}")
        if publish_receipt.get("profile_input_coverage") != {
            "schema_version": "policyos.catalog.profile_input_coverage.v1",
            "profiles": {"worldbank_wdi": "none"},
        }:
            raise AssertionError(
                "selected World Bank publish used an unexpected profile denominator"
            )
        return SimpleNamespace(
            snapshot_root=snapshot_root,
            database_path=config.db_path,
            publish_receipt_state="current",
            close=lambda: (server.shutdown(), server.server_close(), server_thread.join(timeout=2)),
        )
    except Exception:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)
        raise


class _FrozenCycleBoardService:
    """Return one frozen raw observation through the HTTP composition seam."""

    def __init__(self, raw_packet) -> None:
        self.raw_packet = raw_packet
        self.calls: list[dict[str, object]] = []

    def get(self, **pins):
        self.calls.append(dict(pins))
        assert pins.pop("replay_target", None) == "raw_v1"
        assert set(pins) == {
            "artifact_content_hash",
            "projection_hash",
            "source_dependency_hash",
            "source_as_of",
        }
        assert pins["artifact_content_hash"] == self.raw_packet.source.artifact_content_hash
        assert pins["projection_hash"] == self.raw_packet.projection_hash
        assert pins["source_dependency_hash"] == self.raw_packet.source_dependency_hash
        assert pins["source_as_of"] == self.raw_packet.as_of
        return self.raw_packet


def _cycle_board_secure_client(runtime_api_env, *, role: PolicyOSRole, suffix: str):
    bearer = _fixture_bearer(suffix)
    client, cell, provider = _build_secure_client(
        runtime_api_env,
        opa_client=_AllowOPA(),
        claims_by_token={},
        raise_server_exceptions=False,
    )
    provider.put_claim(
        bearer,
        _claims(
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
            jti=f"jwt-{suffix}",
            roles=frozenset({role}),
        ),
    )
    return client, {
        "Authorization": f"Bearer {bearer}",
        "X-Tenant-ID": runtime_api_env["tenant_a"],
    }


def test_governed_projection_catalog_is_typed_and_complete(runtime_api_env) -> None:
    response = runtime_api_env["client"].get("/api/v1/exports/governed-projections")

    assert response.status_code == 200
    payload = response.json()
    assert {member.name for member in ProjectionId} == {
        "DEPTH_N_CYCLE_BOARD",
        "VALUE_GATE",
        "GENERATION_CYCLE_DISPOSITION",
        "ENGINE_CENSUS",
        "FORK_B_RELATION_CENSUS",
        "ACQUISITION_ROUTING_CONTRACT",
        "N13A_ACQUISITION_CENSUS",
        "N13A_LIVE_PROBE_JOURNAL",
        "ACQUISITION_GROWTH",
        "CAPABILITY_REALITY",
        "CLUSTER_OWNERSHIP",
        "LAYER3_HEALTH_METRICS",
        "LEGACY_PROVING_GROUND",
        "SURFACE_READINESS",
    }
    assert {entry["projection_id"] for entry in payload["projections"]} == {
        projection_id.value for projection_id in ProjectionId
    } | {projection_id.value for projection_id in GuardedProjectionId}
    assert all(entry["intended_audience"] for entry in payload["projections"])
    assert all(entry["stable_address"] for entry in payload["projections"])
    assert all(entry["owner_validator_id"] for entry in payload["projections"])
    assert all(entry["owner_validator_version"] for entry in payload["projections"])


def test_governed_projection_endpoint_uses_runtime_api_env(runtime_api_env) -> None:
    response = runtime_api_env["client"].get("/api/v1/exports/governed-projections/engine-census")

    assert response.status_code == 200
    payload = response.json()
    assert payload["projection_id"] == "engine-census"
    assert payload["availability"] == "available"
    assert payload["source"]["artifact_content_hash"].startswith("sha256:")
    assert payload["source"]["validation"]["status"] == "passed"
    assert payload["source_dependency_hash"].startswith("sha256:")
    assert payload["source"]["validation"]["bound_dependency_count"] > 0
    assert payload["projection_hash"].startswith("sha256:")
    assert payload["as_of"]
    assert payload["freshness"]["observed_at"]


def test_acquisition_growth_endpoint_exposes_owner_negative_truth(runtime_api_env) -> None:
    path = "/api/v1/exports/governed-projections/acquisition-growth"
    response = runtime_api_env["client"].get(path)
    explicit_v1 = runtime_api_env["client"].get(path, params={"payload_schema_version": "v1"})

    assert response.status_code == 200, response.text
    assert explicit_v1.status_code == 200, explicit_v1.text
    packet = response.json()
    assert explicit_v1.json()["payload"] == packet["payload"]
    assert packet["projection_id"] == "acquisition-growth"
    assert packet["availability"] == "available"
    assert (
        packet["payload"]["schema_version"] == "policyos.runtime.acquisition_growth_projection.v1"
    )
    assert "score_status" not in packet["payload"]["backlog"][0]
    assert "binding_count" not in packet["payload"]["backlog"][0]
    assert packet["intended_audience"] in {"REVIEWER", "EXPERT", "MACHINE"}
    assert packet["payload"]["summary"] == {
        "family_scorecard_count": 12,
        "actual_network_call_count": 18,
        "selected_record_count": 144,
        "metric_resolution_count": 124,
        "backlog_count": 15,
        "structural_route_count": 3,
    }
    # The registered second edition adds a terminal request and one raw response.
    # The unchanged historical 5 / 2 edition is covered by the projection test.
    assert packet["payload"]["n13b_history"]["attempt_count"] == 6
    assert packet["payload"]["n13b_history"]["raw_response_count"] == 3
    assert packet["payload"]["n13b_history"]["response_admitted_count"] == 0
    assert packet["payload"]["n13b_history"]["overlay_epoch_count"] == 0


def test_acquisition_growth_published_local_catalog_reports_bound_scores_and_v2_absence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise a selected stock WDI publisher, N13a owner, and fresh API readback."""
    from _helpers.runtime_http import build_runtime_api_env, close_runtime_api_env

    from polisyos.runtime.http.services import governed_projection_validation_worker as worker
    from tools.quality.validation import check_layer3_gy_n13a_acquisition_census as census_check

    product_root = Path(__file__).resolve().parents[4]
    runtime_env = None
    fixture = None
    external_host_attempts: list[str] = []
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def local_only(address: object) -> bool:
        if not isinstance(address, tuple) or not address:
            external_host_attempts.append(repr(address))
            return False
        host = str(address[0])
        if host not in {"127.0.0.1", "::1", "localhost"}:
            external_host_attempts.append(host)
            return False
        return True

    def guarded_connect(sock: socket.socket, address: object) -> None:
        if not local_only(address):
            raise OSError("fg23_fixture_external_network_forbidden")
        original_connect(sock, address)

    def guarded_connect_ex(sock: socket.socket, address: object) -> int:
        if not local_only(address):
            raise OSError("fg23_fixture_external_network_forbidden")
        return original_connect_ex(sock, address)

    try:
        with monkeypatch.context() as selected_catalog_run:
            selected_catalog_run.setattr(socket.socket, "connect", guarded_connect)
            selected_catalog_run.setattr(socket.socket, "connect_ex", guarded_connect_ex)
            fixture = _build_selected_worldbank_catalog_fixture(
                tmp_path / "selected-worldbank-catalog",
                monkeypatch=selected_catalog_run,
            )
        assert not external_host_attempts
        assert fixture.publish_receipt_state == "current"

        fixture_root = tmp_path / "governed-root"
        fixture_root.mkdir()
        census_directory = fixture_root / "architecture/policy_design_case"
        census_directory.mkdir(parents=True)
        lifecycle_relative = (
            "architecture/policy_design_case/layer3_gy_n13b_lifecycle_manifest.attempt-002.json"
        )
        lifecycle_source = product_root / lifecycle_relative
        lifecycle = json.loads(lifecycle_source.read_text(encoding="utf-8"))
        copied_paths = {
            "architecture/generated_artifacts.toml",
            "architecture/policy_design_case/layer3_gy_depth_n_universality_contract.json",
            "architecture/policy_design_case/layer3_gy_intervention_substrate_contract.json",
            "architecture/policy_design_case/layer3_gy_value_gate_contract.json",
            "architecture/policy_design_case/layer3_gy_n13a_worldbank_government_balance_carrier_liveness.json",
            lifecycle_relative,
            "architecture/policy_design_case/layer3_gy_n13b_acquisition_executor_contract.attempt-002.json",
            "architecture/policy_design_case/layer3_gy_n13b_reentry_trace.attempt-002.json",
            *(str(row["path"]) for row in lifecycle["registrations"]),
        }
        for relative_path in sorted(copied_paths):
            source = product_root / relative_path
            target = fixture_root / relative_path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)

        catalog_path = fixture_root / worker._N13A_CATALOG_PATH
        catalog_path.parent.mkdir(parents=True, exist_ok=True)
        catalog_path.symlink_to(fixture.database_path)
        census_path = fixture_root / worker._N13A_CENSUS_PATH
        journal_path = fixture_root / worker._N13A_JOURNAL_PATH
        event_log_path = tmp_path / "fg23-n13a-events.jsonl"
        source_locator = worker._N13A_CATALOG_PATH
        monkeypatch.setattr(census_check, "POLICY_ENGINE_ROOT", fixture_root)

        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
            monkeypatch.context() as network_guard,
        ):
            network_guard.setattr(socket.socket, "connect", guarded_connect)
            network_guard.setattr(socket.socket, "connect_ex", guarded_connect_ex)
            capture_status = census_check.main(
                [
                    "--catalog-path",
                    str(catalog_path),
                    "--source-locator",
                    source_locator,
                    "--capstone-path",
                    str(
                        fixture_root
                        / "architecture/policy_design_case/layer3_gy_depth_n_universality_contract.json"
                    ),
                    "--intervention-substrate-path",
                    str(
                        fixture_root
                        / "architecture/policy_design_case/layer3_gy_intervention_substrate_contract.json"
                    ),
                    "--value-gate-path",
                    str(
                        fixture_root
                        / "architecture/policy_design_case/layer3_gy_value_gate_contract.json"
                    ),
                    "--output",
                    str(census_path),
                    "--capture-live-journal",
                    str(journal_path),
                    "--event-log-path",
                    str(event_log_path),
                ]
            )
        assert capture_status == 0
        assert not external_host_attempts
        assert event_log_path.is_file()

        census = json.loads(census_path.read_text(encoding="utf-8"))
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
        actual_catalog_hash = (
            "sha256:" + hashlib.sha256(fixture.database_path.read_bytes()).hexdigest()
        )
        assert census["catalog_identity"]["source_locator"] == source_locator
        assert census["catalog_identity"]["catalog_content_sha256"] == actual_catalog_hash
        assert (
            census["catalog_identity"]["catalog_byte_size"] == fixture.database_path.stat().st_size
        )
        assert journal["event_log_content_sha256"] == (
            "sha256:" + hashlib.sha256(event_log_path.read_bytes()).hexdigest()
        )
        assert all(
            urlparse(str(record["candidate"]["endpoint_url"])).hostname
            in {"127.0.0.1", "::1", "localhost"}
            for record in journal["records"]
            if isinstance(record.get("request"), dict)
        )

        monkeypatch.setenv("POLISYOS_GOVERNED_ARTIFACT_ROOT", str(fixture_root))
        runtime_env = build_runtime_api_env(
            tmp_path / "runtime-api",
            app_kwargs={
                "repo_root": product_root,
                "catalog_run_profile": "prod_full",
            },
        )
        client = runtime_env["client"]
        path = "/api/v1/exports/governed-projections/acquisition-growth"
        v2_response = client.get(path, params={"payload_schema_version": "v2"})
        assert v2_response.status_code == 200, v2_response.text
        v1_response = client.get(path, params={"payload_schema_version": "v1"})
        assert v1_response.status_code == 200, v1_response.text
        v2_packet = v2_response.json()
        v1_packet = v1_response.json()
        assert v2_packet["availability"] == "available", v2_packet["source"]["validation"][
            "issue_codes"
        ]
        assert v2_packet["authoritative_for"]
        assert v2_packet["source"]["validation"]["status"] == "passed"
        assert v2_packet["source"]["validation"]["bound_dependency_count"] > 0
        assert v2_packet["payload"]["schema_version"] == (
            "policyos.runtime.acquisition_growth_projection.v2"
        )
        assert v1_packet["payload"]["schema_version"] == (
            "policyos.runtime.acquisition_growth_projection.v1"
        )

        # The fresh API consumer must drop recomputed authority when the exact
        # catalog bytes behind the N13a receipt are withdrawn.
        catalog_path.unlink()
        missing_catalog_response = client.get(path, params={"payload_schema_version": "v2"})
        assert missing_catalog_response.status_code == 200, missing_catalog_response.text
        missing_catalog_packet = missing_catalog_response.json()
        assert missing_catalog_packet["availability"] == "invalid_source"
        assert missing_catalog_packet["payload"] is None
        assert missing_catalog_packet["authoritative_for"] == []
        assert missing_catalog_packet["source"]["validation"]["issue_codes"] == [
            "owner_validator_dependency_missing_catalog"
        ]
        catalog_path.symlink_to(fixture.database_path)

        v2_rows = {row["variable_id"]: row for row in v2_packet["payload"]["backlog"]}
        v1_rows = {row["variable_id"]: row for row in v1_packet["payload"]["backlog"]}
        high = v2_rows["avg_hh_income_uah"]
        tie_a = v2_rows["avg_household_income"]
        tie_b = v2_rows["global.tax_rate"]
        missing_v2 = v2_rows["combined_demand_emissions_burden"]
        missing_v1 = v1_rows["combined_demand_emissions_burden"]
        assert high["score_status"] == "established"
        assert high["binding_count"] == 1 and high["route_demand"] == 2
        assert high["ranking_score"] == round(high["binding_confidence"] * 2, 12)
        assert high["ranking_score"] > tie_a["ranking_score"]
        assert tie_a["score_status"] == tie_b["score_status"] == "established"
        assert tie_a["binding_count"] == tie_b["binding_count"] == 1
        assert tie_a["route_demand"] == tie_b["route_demand"] == 1
        assert tie_a["ranking_score"] == tie_b["ranking_score"]
        assert tie_a["rank"] != tie_b["rank"]
        assert high["authority_boundary"] == tie_a["authority_boundary"] == ("ranking_only_not_voi")
        assert missing_v2["binding_count"] == 0
        assert missing_v2["score_status"] == "not_established"
        assert missing_v2["score_unavailable_reason"] == "no_binding"
        assert missing_v2["binding_confidence"] is None
        assert missing_v2["ranking_score"] is None
        assert missing_v1["ranking_score"] == 0.0
        assert [row["variable_id"] for row in v2_packet["payload"]["backlog"]] == [
            row["variable_id"] for row in census["growth_backlog"]
        ]

        # Change a decisive metric after a successful, publisher-bound read.
        # Reusing the previously served payload must not hide this corruption.
        census["metric_resolutions"][0]["binding_count"] += 1
        census_path.write_text(json.dumps(census, sort_keys=True), encoding="utf-8")
        refused = client.get(path, params={"payload_schema_version": "v2"})
        assert refused.status_code == 200, refused.text
        invalid = refused.json()
        assert invalid["availability"] == "invalid_source"
        assert invalid["authoritative_for"] == []
        assert invalid["source"]["validation"]["status"] == "failed"
        assert invalid["source"]["validation"]["issue_codes"] == ["census_artifact_invalid"]
        assert invalid.get("payload") is None
    finally:
        if runtime_env is not None:
            close_runtime_api_env(runtime_env)
        if fixture is not None:
            fixture.close()


def test_governed_projection_endpoint_enforces_replay_time_pin(
    runtime_api_env,
) -> None:
    client = runtime_api_env["client"]
    path = "/api/v1/exports/governed-projections/engine-census"
    current = client.get(path).json()

    replay = client.get(current["replay_address"])
    stale = client.get(
        path,
        params={
            "artifact_content_hash": current["source"]["artifact_content_hash"],
            "projection_hash": current["projection_hash"],
            "source_dependency_hash": current["source_dependency_hash"],
            "source_as_of": "2000-01-01T00:00:00Z",
        },
    )

    assert replay.status_code == 200
    assert stale.status_code == 409
    assert stale.json()["code"] == "governed_projection_replay_pin_mismatch"
    assert stale.json()["extensions"]["field"] == "source_as_of"


def test_governed_projection_endpoint_enforces_dependency_replay_pin(
    runtime_api_env,
) -> None:
    response = runtime_api_env["client"].get(
        "/api/v1/exports/governed-projections/engine-census",
        params={"source_dependency_hash": f"sha256:{'0' * 64}"},
    )

    assert response.status_code == 409
    assert response.json()["extensions"]["field"] == "source_dependency_hash"


def test_governed_projection_endpoint_preserves_existing_auth_defaults(
    runtime_api_env,
) -> None:
    client = runtime_api_env["client"]
    response = client.get("/api/v1/exports/governed-projections/engine-census")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["intended_audience"] == "EXPERT"


def test_cycle_board_owner_timeout_is_an_operational_failure_without_a_source_verdict(
    runtime_api_env, monkeypatch
) -> None:
    from tests.unit.runtime.http.test_cycle_board_projection_service import _service

    service, raw, _ = _service()
    read = raw.get
    timed_out = ProjectionId.N13A_LIVE_PROBE_JOURNAL

    def read_with_timeout(projection_id, **pins):
        if projection_id is timed_out:
            raise OwnerValidationTimeoutError(projection_id, timeout_seconds=184.0)
        return read(projection_id, **pins)

    monkeypatch.setattr(raw, "get", read_with_timeout)
    analyst, headers = _cycle_board_secure_client(
        runtime_api_env,
        role=PolicyOSRole.ANALYST,
        suffix="cycle-board-owner-timeout",
    )
    analyst.app.dependency_overrides[_get_cycle_board_projection_service] = lambda: service

    response = analyst.get(_CYCLE_BOARD_PATH, headers=headers)

    assert response.status_code == 503, response.text
    error = response.json()
    assert error["code"] == "cycle_board_owner_validation_timeout"
    assert error["extensions"] == {
        "projection_id": timed_out.value,
        "timeout_seconds": 184.0,
    }
    assert {"availability", "payload", "composition_manifest"}.isdisjoint(error)
    assert [projection for projection, _ in raw.calls] == [
        ProjectionId.DEPTH_N_CYCLE_BOARD,
        ProjectionId.N13A_ACQUISITION_CENSUS,
    ]


def test_cycle_board_static_export_is_review_guarded_and_shadows_raw_dynamic(
    runtime_api_env,
) -> None:
    analyst, analyst_headers = _cycle_board_secure_client(
        runtime_api_env,
        role=PolicyOSRole.ANALYST,
        suffix="cycle-board-analyst",
    )
    viewer, viewer_headers = _cycle_board_secure_client(
        runtime_api_env,
        role=PolicyOSRole.VIEWER,
        suffix="cycle-board-viewer",
    )
    routes = tuple(iter_framework_routes(analyst.app))
    static_routes = [
        (index, route)
        for index, route in enumerate(routes)
        if route.path == _CYCLE_BOARD_PATH and "GET" in route.methods
    ]
    dynamic_routes = [
        (index, route)
        for index, route in enumerate(routes)
        if route.path == _DYNAMIC_PROJECTION_PATH and "GET" in route.methods
    ]

    assert len(static_routes) == 1
    assert len(dynamic_routes) == 1
    static_index, static_route = static_routes[0]
    dynamic_index, _ = dynamic_routes[0]
    dependency = get_route_action_permission_dependency(static_route)

    assert static_index < dynamic_index
    assert static_route.operation_id == "get_depth_n_cycle_board_projection"
    assert dependency.requirement.permission is RuntimePermission.RUNS_REVIEW
    binding = dependency.requirement.resource_binding
    assert binding.source is ResourceBindingSource.TENANT_COLLECTION
    assert binding.resource_kind == "runtime.governed_projection.depth_n_cycle_board"

    admitted = analyst.get(_CYCLE_BOARD_PATH, headers=analyst_headers)
    assert admitted.status_code == 200, admitted.text
    assert admitted.json()["projection_rule_version"] == ("policyos.runtime.depth_n_cycle_board.v2")

    raw_packet = _get_projection_service().get(ProjectionId.DEPTH_N_CYCLE_BOARD)
    assert raw_packet.availability.value == "available"
    complete_v2 = {
        "replay_target": "composed_v2",
        "projection_rule_version": admitted.json()["projection_rule_version"],
        "composition_manifest_hash": admitted.json()["composition_manifest_hash"],
        "projection_hash": admitted.json()["projection_hash"],
        "source_dependency_hash": admitted.json()["source_dependency_hash"],
    }
    conflict_queries = (
        (
            "wrong-complete-raw",
            {
                "replay_target": "raw_v1",
                "artifact_content_hash": raw_packet.source.artifact_content_hash,
                "projection_hash": f"sha256:{'0' * 64}",
                "source_dependency_hash": raw_packet.source_dependency_hash,
                "source_as_of": raw_packet.as_of.isoformat(),
            },
        ),
        ("untargeted-pin", {"projection_hash": admitted.json()["projection_hash"]}),
        (
            "partial-raw",
            {
                "replay_target": "raw_v1",
                "artifact_content_hash": raw_packet.source.artifact_content_hash,
            },
        ),
        (
            "partial-v2",
            {key: value for key, value in complete_v2.items() if key != "source_dependency_hash"},
        ),
        (
            "mixed-generations",
            {**complete_v2, "artifact_content_hash": raw_packet.source.artifact_content_hash},
        ),
    )
    for case_id, query in conflict_queries:
        response = analyst.get(_CYCLE_BOARD_PATH, headers=analyst_headers, params=query)
        assert response.status_code == 409, f"{case_id}: {response.text}"
        assert response.json()["code"] == "cycle_board_replay_conflict"

    frozen_service = _FrozenCycleBoardService(raw_packet)
    for client in (analyst, viewer):
        client.app.dependency_overrides[_get_cycle_board_projection_service] = lambda: (
            frozen_service
        )

    raw_replay = analyst.get(
        _CYCLE_BOARD_PATH,
        headers=analyst_headers,
        params={
            "replay_target": "raw_v1",
            "artifact_content_hash": raw_packet.source.artifact_content_hash,
            "projection_hash": raw_packet.projection_hash,
            "source_dependency_hash": raw_packet.source_dependency_hash,
            "source_as_of": raw_packet.as_of.isoformat(),
        },
    )
    assert raw_replay.status_code == 200, raw_replay.text
    assert raw_replay.content == raw_packet.model_dump_json().encode()
    expected_call = {
        "replay_target": "raw_v1",
        "artifact_content_hash": raw_packet.source.artifact_content_hash,
        "projection_hash": raw_packet.projection_hash,
        "source_dependency_hash": raw_packet.source_dependency_hash,
        "source_as_of": raw_packet.as_of,
    }
    assert frozen_service.calls == [expected_call]
    calls_after_authorized_raw = tuple(frozen_service.calls)

    denied = viewer.get(_CYCLE_BOARD_PATH, headers=viewer_headers)
    assert denied.status_code == 403
    assert denied.json()["code"] == "action_permission_denied"

    denied_raw_replay = viewer.get(
        _CYCLE_BOARD_PATH,
        headers=viewer_headers,
        params={
            "replay_target": "raw_v1",
            "artifact_content_hash": f"sha256:{'0' * 64}",
            "projection_hash": f"sha256:{'0' * 64}",
            "source_dependency_hash": f"sha256:{'0' * 64}",
            "source_as_of": "2000-01-01T00:00:00Z",
        },
    )
    assert denied_raw_replay.status_code == 403
    assert denied_raw_replay.json()["code"] == "action_permission_denied"
    assert tuple(frozen_service.calls) == calls_after_authorized_raw


def test_governed_projection_openapi_encodes_typed_states_and_payloads(
    runtime_api_env,
) -> None:
    schema = runtime_api_env["app"].openapi()
    response_schema = schema["paths"]["/api/v1/exports/governed-projections/{projection_id}"][
        "get"
    ]["responses"]["200"]["content"]["application/json"]["schema"]

    assert response_schema["discriminator"]["propertyName"] == "availability"
    components = schema["components"]["schemas"]
    state_refs = {choice["$ref"].rsplit("/", maxsplit=1)[-1] for choice in response_schema["oneOf"]}
    assert state_refs == {
        "AvailableGovernedProjectionPacket",
        "ArtifactMissingGovernedProjectionPacket",
        "InvalidGovernedProjectionPacket",
    }
    available = components["AvailableGovernedProjectionPacket"]
    payload_choices = available["properties"]["payload"]["anyOf"]
    payload_refs = {choice["$ref"].rsplit("/", maxsplit=1)[-1] for choice in payload_choices}
    assert len(payload_choices) == len(ProjectionId) + 1
    assert len(payload_refs) == len(payload_choices)
    assert "AcquisitionGrowthPayloadV2" in payload_refs
    for choice in payload_choices:
        payload_ref = choice["$ref"]
        payload_component = components[payload_ref.rsplit("/", maxsplit=1)[-1]]
        assert payload_component["additionalProperties"] is False
        assert payload_component["required"]


def test_channel_registry_covers_every_active_hidden_runtime_channel(
    runtime_api_env,
) -> None:
    app = runtime_api_env["app"]
    hidden_http_paths = {
        route.path
        for route in iter_framework_routes(app)
        if not route.include_in_schema and route.path.startswith("/api/v1/")
    }
    websocket_paths = {
        route.path
        for route in iter_framework_routes(app, route_type=APIWebSocketRoute)
        if route.path.startswith("/api/v1/")
    }
    response = runtime_api_env["client"].get("/api/v1/exports/channel-registry")

    assert response.status_code == 200
    entries = response.json()["channels"]
    registered_paths = {entry["path_template"] for entry in entries}
    assert hidden_http_paths | websocket_paths == registered_paths
    assert all(entry["auth_class"] for entry in entries)
    assert all(entry["consumers"] for entry in entries)
    assert all(entry["producer_contract_ref"] for entry in entries)
    assert {entry["capability_state"] for entry in entries} == {"verification_missing"}
    sse_entries = [entry for entry in entries if entry["transport"] == "sse"]
    assert {entry["message_contract"] for entry in sse_entries} == {
        "policyos.runtime.runs_channel_data_event.v2"
    }
    assert {entry["producer_contract_ref"] for entry in sse_entries} == {
        "polisyos.runtime.http.services.channel_contracts:RunsChannelDataEvent"
    }


def test_channel_registry_rejects_unknown_channel_fields() -> None:
    with pytest.raises(ValidationError):
        ChannelRegistryEntry.model_validate(
            {
                "registry_id": "unexpected",
                "path_template": "/api/v1/unexpected/live",
                "transport": "sse",
                "message_contract": "unexpected.v1",
                "producer_contract_ref": "test:UnexpectedContract",
                "auth_class": "runtime_tenant",
                "consumers": ["test"],
                "owner": "runtime-http",
                "include_in_schema": False,
                "status": "active",
                "unexpected": "must be forbidden",
            }
        )
