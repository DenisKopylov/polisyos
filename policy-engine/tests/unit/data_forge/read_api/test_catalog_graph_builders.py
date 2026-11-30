from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from polisyos.data_forge.read_api import catalog as catalog_read_api
from polisyos.data_forge.read_api.catalog import (
    build_production_data_contract_catalog_graph,
    build_slice0_fixture_catalog_graph,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
PRODUCTION_DATA_ROOT = (
    REPO_ROOT / "production_data" / "canonical" / "local_data_20260501" / "policy_engine_data"
)


def test_slice0_fixture_catalog_graph_preserves_selected_fetch_target(tmp_path: Path) -> None:
    graph = build_slice0_fixture_catalog_graph(graph_root=tmp_path)
    from polisyos.data_forge.domains.catalog.knowledge.search import DatasetCatalogGraph

    assert type(graph) is DatasetCatalogGraph
    assert catalog_read_api.DatasetCatalogGraph is DatasetCatalogGraph
    dataset_id = "catalog://worldbank/enterprise-surveys/ukraine/msme-credit-access"

    hits = graph.search_datasets("MSME firm borrowing access Ukraine", top_k=5, explain=True)
    assert dataset_id in {hit.id for hit in hits}
    selected = graph.resolve_fetch_target(dataset_id)
    assert selected is not None
    assert selected.connector_id == "worldbank.wdi"
    assert selected.request_dataset_id == "IC.FRM.ACCS.ZS"


def test_production_data_contract_catalog_graph_searches_real_curated_contracts(
    tmp_path: Path,
) -> None:
    graph = build_production_data_contract_catalog_graph(
        production_root=PRODUCTION_DATA_ROOT,
        graph_root=tmp_path,
    )
    from polisyos.data_forge.domains.catalog.knowledge.search import DatasetCatalogGraph

    assert type(graph) is DatasetCatalogGraph
    assert catalog_read_api.DatasetCatalogGraph is DatasetCatalogGraph

    hits = graph.search_datasets("nominal gdp worldbank", top_k=5, explain=True)
    hit_ids = [hit.id for hit in hits]

    assert "catalog://production-data/worldbank-wdi/ny-gdp-mktp-cd" in hit_ids
    selected = graph.resolve_fetch_target("catalog://production-data/worldbank-wdi/ny-gdp-mktp-cd")
    assert selected is not None
    assert selected.connector_id == "worldbank.wdi"
    assert selected.request_dataset_id == "NY.GDP.MKTP.CD"


def test_catalog_graph_export_stays_lazy_and_resolves_canonical_identity_in_fresh_process() -> None:
    script = """
import importlib
import sys

provider_name = "polisyos.data_forge.domains.catalog.knowledge.search"
catalog = importlib.import_module("polisyos.data_forge.read_api.catalog")
assert provider_name not in sys.modules
assert "DatasetCatalogGraph" not in vars(catalog)
provider = importlib.import_module(provider_name)
assert catalog.DatasetCatalogGraph is provider.DatasetCatalogGraph
assert vars(catalog)["DatasetCatalogGraph"] is provider.DatasetCatalogGraph
"""
    environment = os.environ.copy()
    prior_pythonpath = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = os.pathsep.join(
        value for value in (str(REPO_ROOT / "src"), prior_pythonpath) if value
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_country_normalizer_is_exported_by_catalog_read_api() -> None:
    from polisyos.data_forge.domains.catalog.knowledge.country_codes import (
        normalize_country_code as owner_normalizer,
    )

    assert "normalize_country_code" in catalog_read_api.__all__
    assert "normalize_country_code" in dir(catalog_read_api)
    assert catalog_read_api.normalize_country_code is owner_normalizer
    assert catalog_read_api.normalize_country_code("DEU") == "DE"
