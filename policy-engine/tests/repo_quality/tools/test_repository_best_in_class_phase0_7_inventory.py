from __future__ import annotations

import json
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path
from unittest.mock import patch

from tools.quality.validation import repository_best_in_class_phase0_7_inventory as phase0_7

REPO_ROOT = Path(__file__).resolve().parents[3]


@lru_cache(maxsize=1)
def _inventory() -> dict[str, object]:
    return phase0_7.collect_inventory(REPO_ROOT)


def test_inventory_covers_phase_scope_surfaces() -> None:
    inventory = _inventory()

    assert phase0_7.validate_inventory(inventory) == []
    assert inventory["schema_version"] == phase0_7.SCHEMA_VERSION
    assert inventory["phase"] == "0.7"

    documentation = inventory["documentation"]
    lifecycle_counts = documentation["lifecycle_counts"]
    for lifecycle in (
        "active-plan",
        "accepted-plan",
        "archived",
        "adr",
        "runbook",
        "migration",
        "design",
        "architecture-prose",
    ):
        assert lifecycle in lifecycle_counts
        assert lifecycle_counts[lifecycle] > 0

    assert documentation["tag_counts"]["release-note"] >= 1

    high_volume_paths = {row["path"] for row in inventory["high_volume_subtrees"]["rows"]}
    assert high_volume_paths == set(phase0_7.HIGH_VOLUME_SUBTREES)

    workspace_roots = {
        row["path"]: row for row in inventory["top_level_directories"]["workspace_root"]
    }
    for local_root in (".claude", ".cursor", ".git", "_cache", "tmp"):
        if local_root in workspace_roots:
            assert workspace_roots[local_root]["local_only"] is True
    if "_cache" in workspace_roots:
        assert workspace_roots["_cache"]["ignored_file_count"] > 0
    assert workspace_roots[".github"]["local_only"] is False

    asset_counts = inventory["assets"]["counts"]
    for category in (
        "product_seed_assets",
        "test_fixtures",
        "golden_records_snapshots",
        "example_assets",
        "frontend_test_fixtures",
        "empty_directories",
        "ds_store",
        "pycache_dirs",
        "egg_info_residue",
        "local_audit_reports",
        "benchmark_reports",
    ):
        assert category in asset_counts


def test_adr_metadata_reports_required_machine_field_gaps() -> None:
    adr = _inventory()["adr_metadata"]

    assert adr["total"] > 100
    for field in phase0_7.ADR_REQUIRED_MACHINE_FIELDS:
        assert adr["missing_field_counts"][field] > 0

    rows = {row["path"]: row for row in adr["rows"]}
    lifecycle_adr = rows["docs/adr/0126-docs-lifecycle-diataxis-plans-archive.md"]
    assert lifecycle_adr["body_status"].lower() == "proposed"
    assert lifecycle_adr["body_related_present"] is True
    assert set(lifecycle_adr["missing_machine_fields"]) == set(phase0_7.ADR_REQUIRED_MACHINE_FIELDS)

    versioning_adr = rows["docs/adr/repository-structure-0135-versioning-out-of-package-names.md"]
    assert versioning_adr["body_status"].lower() == "accepted"


def test_extension_points_and_examples_are_decision_mapped() -> None:
    inventory = _inventory()
    surfaces = {row["surface"]: row for row in inventory["extension_points"]["surfaces"]}

    assert set(surfaces) == {
        "Fabric connectors",
        "Scientist governance passes",
        "Foundry methods",
        "Scientist nodes",
        "Data Forge domains",
        "Lex norm packs",
        "Runtime middlewares",
    }
    assert len(surfaces["Fabric connectors"]["entry_points"]) >= 1
    assert len(surfaces["Scientist governance passes"]["entry_points"]) >= 1
    assert len(surfaces["Foundry methods"]["candidates"]) >= 1
    assert len(surfaces["Runtime middlewares"]["candidates"]) >= 1
    for surface in surfaces.values():
        assert surface["future_phase"]
        assert surface["decision"]

    examples = {row["path"]: row for row in inventory["examples"]["rows"]}
    assert "examples/ir_base_demo.py" in examples
    assert examples["examples/ir_base_demo.py"]["future_phase"] == "1.5, 4.10, 6.4"


def test_markdown_brief_contains_acceptance_and_refresh_commands() -> None:
    page = phase0_7.render_markdown(_inventory())

    assert "# Repository Best-In-Class Phase 0.7 Decision Brief" in page
    assert "No docs lifecycle moves" in page
    assert "## ADR Metadata Inventory" in page
    assert "## Extension-Point Inventory" in page
    assert "## Asset And Residue Inventory" in page
    assert "repository_best_in_class_phase0_7_inventory.py --check" in page


def test_dump_json_is_stable_and_machine_readable() -> None:
    payload = json.loads(phase0_7.dump_json(_inventory()))

    assert payload["schema_version"] == phase0_7.SCHEMA_VERSION
    assert payload["phase"] == "0.7"
    assert payload["decision_queue"]


def test_asset_inventory_streams_pruned_tree_and_preserves_categories(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"

    def write(relative: str, content: str) -> None:
        path = repo_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    for relative, content in {
        "src/polisyos/assets/seeds/seed_fixture.json": "{}\n",
        "src/polisyos/__pycache__/module.pyc": "cache\n",
        "tests/_data/input.json": "{}\n",
        "tests/_golden/golden.json": "{}\n",
        "tests/sample/fixtures/vector.yaml": "value: 1\n",
        "apps/runtime-dashboard/src/test/fixtures/client.json": "{}\n",
        "examples/example.py": "print('fixture')\n",
        "raw/golden/snapshot.json": "{}\n",
        "raw/_reports/report.json": "{}\n",
        "_cache/_reports/cache.json": "{}\n",
        "docs/archive/reports/_logs/old.log": "log\n",
        ".polisyos/reports/report.md": "report\n",
        ".polisyos/audits/audit.md": "audit\n",
        "benchmark-results/run.json": "{}\n",
        "_build/benchmark-results/build.json": "{}\n",
        "benchmarks/_reports/run.json": "{}\n",
        ".benchmarks/run.json": "{}\n",
        "pkg.egg-info/PKG-INFO": "metadata\n",
        "product.egg-info": "metadata\n",
        ".DS_Store": "residue\n",
        ".venv/golden-excluded.json": "{}\n",
        "node_modules/golden-excluded.json": "{}\n",
        "parent-with-vendor/.venv/hidden.txt": "hidden\n",
        "nested/with-child.txt": "nonempty\n",
    }.items():
        write(relative, content)

    for index in range(1_000):
        write(f"raw/path-budget/file-{index:04d}.dat", "payload\n")

    (repo_root / "empty-directory").mkdir(parents=True)
    (repo_root / "nested-empty" / "empty-leaf").mkdir(parents=True)
    write("real-golden-assets/ancestor-snapshot.json", "{}\n")
    outside_target = tmp_path / "outside-golden-target.json"
    outside_target.write_text("{}\n", encoding="utf-8")
    (repo_root / "tests/_golden/external-golden-snapshot.json").symlink_to(outside_target)
    (repo_root / "tests/_golden/internal-link.json").symlink_to(
        repo_root / "tests/_data/input.json"
    )
    missing_internal_target = repo_root / "tests/_golden/missing-internal-target.json"
    (repo_root / "tests/_golden/dangling-internal-link.json").symlink_to(missing_internal_target)
    missing_external_target = tmp_path / "missing-outside-golden-target.json"
    (repo_root / "tests/_golden/dangling-external-link.json").symlink_to(missing_external_target)
    linked_target_dir = repo_root / "tests/_golden/linked-target-dir"
    linked_target_dir.symlink_to(repo_root / "real-golden-assets", target_is_directory=True)
    (repo_root / "tests/_golden/through-ancestor-link.json").symlink_to(
        linked_target_dir / "ancestor-snapshot.json"
    )
    (repo_root / "examples/linked-raw").symlink_to(
        repo_root / "raw/golden", target_is_directory=True
    )

    def legacy_asset_rel(
        path: Path,
        root: Path,
        _resolved_root: Path,
        *,
        file_entry: bool,
    ) -> str:
        del file_entry
        try:
            return path.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            return path.as_posix()

    with patch.object(phase0_7, "_asset_rel", legacy_asset_rel):
        legacy_assets = phase0_7._collect_assets(repo_root)

    original_walk = phase0_7.os.walk
    original_resolve = Path.resolve
    walk_calls = 0
    resolve_calls = 0

    def count_walks(top: Path) -> Iterator[tuple[str, list[str], list[str]]]:
        nonlocal walk_calls
        walk_calls += 1
        yield from original_walk(top)

    def count_resolves(path: Path) -> Path:
        nonlocal resolve_calls
        resolve_calls += 1
        return original_resolve(path)

    with (
        patch.object(phase0_7.os, "walk", count_walks),
        patch.object(Path, "resolve", count_resolves),
    ):
        assets = phase0_7._collect_assets(repo_root)

    categories = assets["categories"]
    assert walk_calls == 1
    assert resolve_calls == 6  # Root once plus the five file symlinks.
    assert assets == legacy_assets
    assert categories["product_seed_assets"] == ["src/polisyos/assets/seeds/seed_fixture.json"]
    assert categories["test_fixtures"] == [
        "tests/_data/input.json",
        "tests/sample/fixtures/vector.yaml",
    ]
    golden = categories["golden_records_snapshots"]
    assert "raw/golden/snapshot.json" in golden
    assert "tests/_golden/golden.json" in golden
    assert f"{repo_root}/tests/_golden/external-golden-snapshot.json" in golden
    assert "tests/_golden/internal-link.json" not in golden
    assert "tests/_golden/missing-internal-target.json" in golden
    assert f"{repo_root}/tests/_golden/dangling-external-link.json" in golden
    assert "real-golden-assets/ancestor-snapshot.json" in golden
    assert categories["empty_directories"] == [
        "empty-directory",
        "nested-empty/empty-leaf",
    ]
    assert categories["pycache_dirs"] == ["src/polisyos/__pycache__"]
    assert categories["egg_info_residue"] == ["pkg.egg-info", "product.egg-info"]
    assert categories["ds_store"] == [".DS_Store"]
    assert "_cache/_reports/cache.json" in categories["local_audit_reports"]
    assert "raw/_reports/report.json" in categories["local_audit_reports"]
    assert not any(
        "golden-excluded" in path or "hidden.txt" in path
        for paths in categories.values()
        for path in paths
    )
    assert not any(
        path.startswith("examples/linked-raw/") for paths in categories.values() for path in paths
    )

    repo_alias = tmp_path / "repo-alias"
    repo_alias.symlink_to(repo_root, target_is_directory=True)
    with patch.object(phase0_7, "_asset_rel", legacy_asset_rel):
        legacy_alias_assets = phase0_7._collect_assets(repo_alias)
    alias_assets = phase0_7._collect_assets(repo_alias)
    assert alias_assets == legacy_alias_assets
    alias_golden = alias_assets["categories"]["golden_records_snapshots"]
    assert f"{repo_alias}/tests/_golden/external-golden-snapshot.json" in alias_golden
    assert f"{repo_alias}/tests/_golden/dangling-external-link.json" in alias_golden
