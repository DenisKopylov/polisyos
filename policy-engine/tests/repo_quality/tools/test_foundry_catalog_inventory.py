"""Exercise real catalog discovery and counterexamples against its saved observations."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from tools.devx.foundry import _catalog_inventory as catalog
from tools.devx.foundry.sync_dependency_profile import main

if TYPE_CHECKING:
    from polisyos.foundry.extensions.registry import FoundryExtensionRegistryReport
    from polisyos.foundry.methods.selection.registry import MethodRegistry


_ROOT = Path(__file__).resolve().parents[3]
_PURPOSE = "n8_method_catalog_reconstruction"
_FREEZE = "0" * 40


def test_real_discovery_rechecks_versions_and_declarations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    status, result = catalog.inventory(_ROOT, _PURPOSE, _FREEZE)
    assert status == 0, result["issues"]
    assert result["authority_admission"] == "forbidden"
    body = result["inventory"]
    assert result["unbound_discovery_inputs"] == list(body["discovery"]["unbound_inputs"])
    assert result["discovery_bound"] is (not result["unbound_discovery_inputs"])
    assert body["denominator"]
    assert [row["fqn"] for row in body["methods"]] == body["denominator"]
    assert len(set(body["denominator"])) == len(body["methods"])
    assert all(
        row["implementation"] and row["source_sha256"] and row["profile_id"] == body["profile_id"]
        for row in body["methods"]
    )
    assert all(
        set(row["required"] + row["optional"]) <= body["dependencies"].keys()
        for row in body["methods"]
    )
    assert any(
        not row["declared_required"] and "numpy" in row["module_required"]
        for row in body["methods"]
    )
    loaded = {entry["path"] for entry in result["measurement"]["inputs"]}
    assert {"pyproject.toml", "uv.lock"} <= loaded
    assert any(path.endswith("_registry_boot.py") for path in loaded)
    saved = tmp_path / "inventory.json"
    saved.write_text(json.dumps(result), encoding="utf-8")
    # Preserve the source bytes and change only iteration order in the parsed owners.
    decode = catalog.tomllib.loads
    reordered: set[str] = set()

    def reverse_groups(data: str, **kwargs: Any) -> dict[str, Any]:
        parsed = decode(data, **kwargs)
        for key, entries in (
            ("project", [parsed.get("project", {})]),
            ("lock", parsed.get("package", [])),
        ):
            for entry in entries:
                groups = entry.get("optional-dependencies")
                if groups and len(groups) > 1:
                    entry["optional-dependencies"] = dict(reversed(groups.items()))
                    reordered.add(key)
        return parsed

    with monkeypatch.context() as changes:
        changes.setattr(catalog.tomllib, "loads", reverse_groups)
        code, neutral = catalog.inventory(_ROOT, _PURPOSE, _FREEZE, compare=saved)
    assert reordered == {"project", "lock"}
    assert code == 0, neutral["issues"]
    assert neutral["inventory"]["dependencies"] == body["dependencies"]
    original = catalog.safe_version
    assert original("numpy")
    monkeypatch.setattr(
        catalog, "safe_version", lambda name: None if name == "numpy" else original(name)
    )
    status, changed = catalog.inventory(_ROOT, _PURPOSE, _FREEZE, compare=saved)
    assert status == 1
    assert changed["status"] == "rejected"
    assert changed["inventory"]["denominator"] == body["denominator"]
    affected = [row for row in changed["inventory"]["methods"] if "numpy" in row["required"]]
    assert affected and all("numpy" in row["missing_required"] for row in affected)
    assert "saved inventory differs from live discovery or profile" in changed["issues"]


def test_stale_report_does_not_hide_unregistered_method(monkeypatch: pytest.MonkeyPatch) -> None:
    discover = catalog.ensure_all_methods_registered

    def remove(registry: MethodRegistry) -> FoundryExtensionRegistryReport:
        report = discover(registry)
        assert registry.unregister(report.registry_fqns[0])
        return report

    monkeypatch.setattr(catalog, "ensure_all_methods_registered", remove)
    status, result = catalog.inventory(_ROOT, _PURPOSE, _FREEZE)
    assert status == 1
    assert "registry membership changed after discovery" in result["issues"]
    assert "registered content changed after discovery" in result["issues"]
    assert len(result["inventory"]["denominator"]) == len(result["inventory"]["methods"]) + 1


def test_inventory_retains_unowned_and_conditional_imports() -> None:
    immediate, nested = catalog._imports(
        b"import numpy, new_package\nfrom . import local\n"
        b"def calculate():\n    from optional_backend.api import dispatch\n"
    )
    assert immediate == {"numpy", "new_package"}
    assert nested == {"optional_backend"}


def test_inventory_cli_rejects_stale_freeze(capsys: pytest.CaptureFixture[str]) -> None:
    assert (
        main(
            [
                "inventory",
                "--tracked-source-root",
                str(_ROOT),
                "--authority-purpose",
                _PURPOSE,
                "--source-freeze",
                _FREEZE,
            ]
        )
        == 1
    )
    assert json.loads(capsys.readouterr().out)["code"] == "source_freeze_mismatch"
