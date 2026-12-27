from __future__ import annotations

from pathlib import Path

from polisyos.data_forge.domains.catalog.batch.source_registry import load_source_registry
from polisyos.data_forge.domains.catalog.registry import load_catalog_source_registry


def test_source_registry_filters_and_waves() -> None:
    registry_path = (
        Path(__file__).resolve().parents[6]
        / "src/polisyos/data_forge/domains/catalog/batch/source_registry.yaml"
    )
    registry = load_source_registry(registry_path)
    all_specs = {spec.name: spec for spec in registry.sources}

    wave_a = {spec.name: spec for spec in registry.enabled_sources(wave="A")}
    assert "oecd" in wave_a
    assert wave_a["oecd"].agency_prefix == "OECD"
    assert wave_a["oecd"].connector_id == "sdmx.source"
    assert wave_a["oecd"].execution_tier == "transport_ready"
    assert wave_a["oecd"].publish_blocking is True
    assert "ecb" in wave_a
    assert wave_a["ecb"].agency_prefix == "ECB"

    undata = wave_a["undata"]
    assert set(undata.agency_allowlist) == {"UNSD", "IAEG", "IAEG-SDGs", "UIS"}
    assert {"ESTAT", "WB"}.issubset(set(undata.exclude_agencies))

    wave_c = {spec.name: spec for spec in registry.enabled_sources(wave="C")}
    assert {
        "data_gov_ua_broad",
        "data_gov_ua_exec",
        "data_gov_ro_broad",
        "data_gov_ro_exec",
        "data_gov_md_broad",
        "data_gov_md_exec",
        "data_gov_pl_broad",
        "data_gov_pl_exec",
    }.issubset(set(wave_c))
    assert wave_c["data_gov_ua_exec"].seed_from == "data_gov_ua_broad"
    assert "ZIP" in wave_c["data_gov_ua_exec"].format_allowlist
    assert all_specs["data_gov_ro_broad"].enabled is True
    assert all_specs["data_gov_ro_exec"].seed_from == "data_gov_ro_broad"
    assert all_specs["data_gov_ro_exec"].publish_blocking is True
    assert all_specs["data_gov_md_broad"].enabled is True
    assert all_specs["data_gov_md_exec"].seed_from == "data_gov_md_broad"
    assert all_specs["data_gov_pl_broad"].enabled is True
    assert all_specs["data_gov_pl_exec"].seed_from == "data_gov_pl_broad"
    assert all_specs["data_gov_uk"].enabled is False
    assert all_specs["data_gov_us"].enabled is False

    wave_b = {spec.name for spec in registry.enabled_sources(wave="B")}
    assert "worldbank" in wave_b
    assert "wvs" in wave_b

    blocking = {spec.name for spec in registry.enabled_sources(run_profile="prod_core_blocking")}
    assert "worldbank" in blocking
    assert "oecd" in blocking
    assert "data_gov_ua_exec" in blocking
    assert "data_gov_ua_broad" in blocking
    assert "data_gov_ro_broad" in blocking
    assert "data_gov_md_broad" in blocking
    assert "data_gov_pl_broad" in blocking
    assert "openaq_v2" not in blocking

    rest_backfill = {spec.name for spec in registry.enabled_sources(run_profile="rest_backfill")}
    assert rest_backfill == {"openaq_v2", "open_meteo", "eia_api"}

    catalog_refresh = {
        spec.name for spec in registry.enabled_sources(run_profile="catalog_refresh")
    }
    assert "data_gov_ua_broad" in catalog_refresh
    assert "wikidata_sparql" in catalog_refresh
    assert "data_gov_ua_exec" not in catalog_refresh


def test_unicef_entry_stays_disabled_catalog_only_in_both_registry_copies() -> None:
    product_root = Path(__file__).resolve().parents[6]
    canonical_path = product_root / "src/polisyos/data_forge/domains/catalog/source_registry.yaml"
    batch_path = product_root / "src/polisyos/data_forge/domains/catalog/batch/source_registry.yaml"

    canonical_registry = load_catalog_source_registry(canonical_path)
    batch_registry = load_source_registry(batch_path)
    canonical_unicef = canonical_registry.source_by_id("unicef")
    batch_unicef = next(source for source in batch_registry.sources if source.name == "unicef")

    assert canonical_unicef is not None
    expected_endpoint = (
        "https://sdmx.data.unicef.org/ws/public/sdmxapi/rest/dataflow/all/all/latest/"
        "?format=sdmx-2.1&detail=full&references=none"
    )
    assert canonical_unicef.endpoint == batch_unicef.endpoint == expected_endpoint
    assert canonical_unicef.enabled is False
    assert batch_unicef.enabled is False
    assert canonical_unicef.execution_tier == batch_unicef.execution_tier == "catalog"
    assert canonical_unicef.run_lane == batch_unicef.run_lane == "catalog"
    assert canonical_unicef.publish_blocking is False
    assert batch_unicef.publish_blocking is False
    assert canonical_unicef.allow_manual_backfill is False
    assert batch_unicef.allow_manual_backfill is False
    assert canonical_unicef.connector_id == batch_unicef.connector_id == "sdmx.source"
    assert canonical_unicef.profile_id == batch_unicef.profile_id == ""
    assert canonical_unicef.agency_prefix == batch_unicef.agency_prefix == "UNICEF"

    assert "unicef" not in {source.source_id for source in canonical_registry.enabled_sources()}
    assert "unicef" not in {source.name for source in batch_registry.enabled_sources()}
    assert "unicef" not in {
        source.source_id
        for source in canonical_registry.enabled_sources(run_profile="catalog_refresh")
    }
    assert "unicef" not in {
        source.name for source in batch_registry.enabled_sources(run_profile="catalog_refresh")
    }
