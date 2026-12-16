from __future__ import annotations

import importlib.util
import sys
import tomllib
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
VALIDATION_SCRIPT = (
    REPO_ROOT / "tools" / "quality" / "validation" / "repository_structure_phase0.py"
)


def _load_validation_module() -> ModuleType:
    module_name = "repository_structure_phase0"
    spec = importlib.util.spec_from_file_location(module_name, VALIDATION_SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    was_registered = module_name in sys.modules
    previous_module = sys.modules.get(module_name)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        if was_registered:
            sys.modules[module_name] = previous_module
        else:
            sys.modules.pop(module_name, None)
    return module


def _load_toml(path: Path) -> dict:
    with path.open("rb") as stream:
        return tomllib.load(stream)


def test_name_collision_gate_declares_fail_closed_mode() -> None:
    gates = _load_toml(REPO_ROOT / "architecture" / "gates" / "structure_remediation.toml")
    name_gate = next(gate for gate in gates["gate"] if gate["id"] == "name_collision_gate")

    assert name_gate["mode"] == "fail_closed"
    assert "tools/quality/validation/name_collision_gate.py" in name_gate["command"]


def test_phase1c_name_registry_covers_current_collisions() -> None:
    validation = _load_validation_module()

    findings = validation.collect_gate_findings(REPO_ROOT, "name_collision")

    assert findings == []


def test_phase1c_name_registry_fails_for_new_unregistered_collision() -> None:
    validation = _load_validation_module()
    inventory = {
        "repeated_directory_names": [
            {
                "name": "phase1c_unregistered_probe",
                "packages": [
                    {
                        "package": "core",
                        "locations": ["src/polisyos/core/phase1c_unregistered_probe"],
                    },
                    {
                        "package": "fabric",
                        "locations": ["src/polisyos/fabric/phase1c_unregistered_probe"],
                    },
                ],
            }
        ]
    }

    findings = validation.gate_name_collision(REPO_ROOT, inventory)

    assert findings
    assert findings[0]["unresolved_packages"] == ["core", "fabric"]


def test_phase1c_plan_names_have_registry_or_backlog_decisions() -> None:
    registry = _load_toml(REPO_ROOT / "architecture" / "name_registry.toml")
    shared = {entry["name"] for entry in registry.get("shared_name", [])}
    backlog = {entry["name"] for entry in registry.get("rename_backlog", [])}
    required_names = {
        "analytics",
        "causal",
        "contracts",
        "data_plane",
        "discovery",
        "governance",
        "kernel",
        "methods",
        "provenance",
        "runtime",
        "validation",
    }

    assert required_names <= shared | backlog


def test_runtime_collision_inventory_includes_top_level_runtime_package() -> None:
    validation = _load_validation_module()
    inventory = validation.collect_inventory(REPO_ROOT)
    runtime_entry = next(
        entry for entry in inventory["repeated_directory_names"] if entry["name"] == "runtime"
    )

    packages = {entry["package"] for entry in runtime_entry["packages"]}

    assert {"foundry", "runtime"}.issubset(packages)


def test_inventory_uses_current_facade_walk_helper(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    validation = _load_validation_module()
    product_root = tmp_path / "policy-engine"
    core_package = product_root / "src" / "polisyos" / "core"
    core_package.mkdir(parents=True)
    (core_package / "__init__.py").write_text("", encoding="utf-8")
    product_root.mkdir(exist_ok=True)
    (product_root / "pyproject.toml").write_text(
        "[project]\nname = 'inventory-fixture'\n", encoding="utf-8"
    )

    monkeypatch.setattr(validation, "_walk_dirs", lambda _root, _tracked_paths=None: [])

    inventory = validation.collect_inventory(product_root)

    assert inventory["empty_init_only_packages"] == []
