from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

PRODUCT = next(
    parent for parent in Path(__file__).resolve().parents if parent.name == "policy-engine"
)
CANDIDATE_ROOT = Path(__file__).resolve().parents[3]
TOOL_PATH = CANDIDATE_ROOT / "tools/quality/validation/packaged_resource_contract.py"
if not TOOL_PATH.is_file():
    TOOL_PATH = PRODUCT / "tools/quality/validation/packaged_resource_contract.py"


def _tool_module():
    spec = importlib.util.spec_from_file_location(
        "packaged_resource_contract_under_test", TOOL_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _source_inventory() -> dict[str, object]:
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(TOOL_PATH),
            "source",
            "--product-root",
            str(PRODUCT),
        ],
        cwd=PRODUCT,
        capture_output=True,
        check=False,
        text=True,
        shell=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


@pytest.fixture(scope="module")
def package_contract():
    inventory = _source_inventory()
    config = tomllib.loads((PRODUCT / "hatch.toml").read_text(encoding="utf-8"))
    targets = config["build"]["targets"]
    return (
        _tool_module(),
        inventory,
        targets["wheel"]["force-include"],
    )


def test_source_inventory_discovers_openapi_resource_from_actual_reader(package_contract):
    _validator, inventory, _force_include = package_contract
    owners = inventory["owners"]
    rows = owners["openapi_example_resources"]
    assert rows
    assets = {(asset["source"], asset["wheel"]): asset for asset in inventory["assets"]}
    for owner in rows:
        asset = assets[(owner["source"], owner["wheel"])]
        source = PRODUCT / asset["source"]
        payload = source.read_bytes()
        assert len(payload) == asset["bytes"]
        assert hashlib.sha256(payload).hexdigest() == asset["sha256"]


def test_ruptures_reader_requires_its_own_complete_installed_directory(
    package_contract, tmp_path, monkeypatch
):
    validator, inventory, _force_include = package_contract
    rows = inventory["owners"]["ruptures_profile_assets"]
    profile = "_ruptures_profile"
    directory = (tmp_path / rows[0]["wheel"]).parent
    directory.mkdir(parents=True)
    for row in rows:
        (tmp_path / row["wheel"]).write_bytes((PRODUCT / row["source"]).read_bytes())
    module_path = directory.parent / "_ruptures_worker.py"
    module_path.write_bytes((PRODUCT / "src" / module_path.relative_to(tmp_path)).read_bytes())
    spec = importlib.util.spec_from_file_location("installed_ruptures_owner", module_path)
    assert spec is not None and spec.loader is not None
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)

    def observe():
        return validator._worker_resources(
            worker, worker._PROFILE_REQUIRED_ASSETS, profile, tmp_path, installed=True
        )

    assert {row["wheel"] for row in observe()} == {row["wheel"] for row in rows}
    with monkeypatch.context() as patch:
        patch.setattr(worker, "_worker_directory", lambda: PRODUCT / "workers/ruptures-1110")
        with pytest.raises(validator.ResourceContractError, match="non-packaged directory"):
            observe()
    (directory / "uv.lock").unlink()
    with pytest.raises(validator.ResourceContractError, match="resources are unavailable"):
        observe()


def test_current_hatch_projection_matches_runtime_owned_inventory(package_contract):
    validator, inventory, force_include = package_contract
    validator.validate_manifest_resources(inventory, inventory["assets"], force_include)


def test_g6_choice_policy_has_one_canonical_wheel_projection(package_contract):
    _validator, inventory, force_include = package_contract
    owner = inventory["owners"]["orchestration_choice_policies"]
    assert owner["source"] == "architecture/production_quality/orchestration_choice_policies.toml"
    assert (
        owner["wheel"] == "polisyos/runtime/quality/_resources/orchestration_choice_policies.toml"
    )
    assert force_include[owner["source"]] == owner["wheel"]


def test_diagnostic_event_registry_has_one_canonical_wheel_projection(package_contract):
    _validator, inventory, force_include = package_contract
    owner = inventory["owners"]["diagnostic_event_type_registry"]
    assert owner["source"] == "architecture/production_quality/diagnostic_event_types.toml"
    assert owner["wheel"] == "polisyos/runtime/quality/_resources/diagnostic_event_types.toml"
    assert force_include[owner["source"]] == owner["wheel"]


def test_trust_boundary_registry_has_one_canonical_wheel_projection(package_contract):
    _validator, inventory, force_include = package_contract
    owner = inventory["owners"]["trust_boundary_registry"]
    assert owner["source"] == "architecture/production_quality/trust_boundaries.toml"
    assert owner["wheel"] == "polisyos/runtime/quality/_resources/trust_boundaries.toml"
    assert force_include[owner["source"]] == owner["wheel"]


def test_source_truth_lattice_has_one_canonical_wheel_projection(package_contract):
    _validator, inventory, force_include = package_contract
    owner = inventory["owners"]["source_truth_lattice"]
    assert owner["source"] == "architecture/production_quality/source_truth_lattice.toml"
    assert owner["wheel"] == "polisyos/runtime/quality/_resources/source_truth_lattice.toml"
    assert force_include[owner["source"]] == owner["wheel"]
    data = (PRODUCT / owner["source"]).read_bytes()
    record = next(row for row in inventory["assets"] if row["wheel"] == owner["wheel"])
    assert record["sha256"] == hashlib.sha256(data).hexdigest()


def test_owner_inventory_oracle_rejects_each_removed_or_corrupt_asset(package_contract):
    validator, inventory, force_include = package_contract
    assets = inventory["assets"]
    validator.validate_manifest_resources(inventory, assets, force_include)

    for index, asset in enumerate(assets):
        without_manifest_row = assets[:index] + assets[index + 1 :]
        with pytest.raises(validator.ResourceContractError):
            validator.validate_manifest_resources(inventory, without_manifest_row, force_include)

        corrupt_manifest = [dict(row) for row in assets]
        corrupt_manifest[index]["sha256"] = "0" * 64
        with pytest.raises(validator.ResourceContractError):
            validator.validate_manifest_resources(inventory, corrupt_manifest, force_include)

        without_wheel_target = dict(force_include)
        without_wheel_target.pop(asset["source"])
        with pytest.raises(validator.ResourceContractError):
            validator.validate_manifest_resources(inventory, assets, without_wheel_target)
