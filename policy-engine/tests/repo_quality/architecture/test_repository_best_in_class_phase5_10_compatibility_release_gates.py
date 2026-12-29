from __future__ import annotations

import json
import os
import subprocess
import tomllib
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal, get_type_hints

import pytest
from packaging.markers import Marker, default_environment
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet

from tools.devx.architecture.conditional_exports import SourceExportProfile
from tools.devx.workspace._common import UV_SYNC_PROFILES
from tools.ops_runners.release import check_compatibility_release_gates as gates
from tools.ops_runners.release.build_release_notes import load_fragments, render_release_notes

REPO_ROOT = Path(os.environ.get("POLISYOS_PRODUCT_ROOT", Path(__file__).resolve().parents[3]))


def test_release_markdown_parser_is_in_the_runtime_profile() -> None:
    candidate_root = Path(os.environ.get("RELEASE_COMPANION_CANDIDATE_ROOT", REPO_ROOT))
    project = tomllib.loads((candidate_root / "pyproject.toml").read_text(encoding="utf-8"))
    lint_requirements = project["project"]["optional-dependencies"]["lint"]

    assert "lint" in UV_SYNC_PROFILES["runtime"]
    assert any(
        Requirement(requirement).name.lower().replace("_", "-") == "markdown"
        for requirement in lint_requirements
    )

    lock = tomllib.loads((candidate_root / "uv.lock").read_text(encoding="utf-8"))
    locked_project = next(item for item in lock["package"] if item["name"] == "policy-engine")
    assert "markdown" in {item["name"] for item in locked_project["optional-dependencies"]["lint"]}
    assert any(
        item["name"] == "markdown"
        and item.get("marker") == "extra == 'lint'"
        and item.get("specifier") == ">=3.10.2"
        for item in locked_project["metadata"]["requires-dist"]
    )


def test_zepid_and_spacy_optional_constraints_match_python_314_lock() -> None:
    candidate_root = Path(os.environ.get("RELEASE_COMPANION_CANDIDATE_ROOT", REPO_ROOT))
    pyproject = tomllib.loads((candidate_root / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    python_version = "3.14"
    assert SpecifierSet(project["requires-python"]).contains(python_version)

    lock = tomllib.loads((candidate_root / "uv.lock").read_text(encoding="utf-8"))
    locked_project = next(item for item in lock["package"] if item["name"] == "policy-engine")
    locked_packages = {item["name"]: item for item in lock["package"]}
    marker_environment = default_environment()
    marker_environment.update(
        python_version=python_version,
        python_full_version=f"{python_version}.0",
    )

    def assert_extra_requirement_is_locked(
        extra: str,
        package_name: str,
        lock_edges: list[dict[str, Any]] | None = None,
    ) -> Requirement:
        requirements = [
            dep
            for dep in map(Requirement, project["optional-dependencies"][extra])
            if dep.name.lower().replace("_", "-") == package_name
        ]
        assert len(requirements) == 1, f"{extra} must declare one {package_name} requirement"
        requirement = requirements[0]
        environment = {**marker_environment, "extra": extra}
        assert requirement.marker is None or requirement.marker.evaluate(environment)

        edges = locked_project["optional-dependencies"][extra] if lock_edges is None else lock_edges
        assert package_name in {edge["name"] for edge in edges}, (
            f"{extra} requires a direct lock edge for {package_name}"
        )
        locked_requirements = [
            row
            for row in locked_project["metadata"]["requires-dist"]
            if row["name"] == package_name
            and row.get("marker") is not None
            and Marker(row["marker"]).evaluate(environment)
        ]
        assert len(locked_requirements) == 1
        locked_specifier = SpecifierSet(locked_requirements[0]["specifier"])
        assert locked_specifier == requirement.specifier

        selected_version = locked_packages[package_name]["version"]
        assert locked_specifier.contains(selected_version)
        return requirement

    for extra in ("causal-full", "causal-nuisance"):
        assert_extra_requirement_is_locked(extra, "zepid")
        setuptools = assert_extra_requirement_is_locked(extra, "setuptools")
        assert not setuptools.specifier.contains("81.0.0")

    nuisance_edges = locked_project["optional-dependencies"]["causal-nuisance"]
    without_setuptools = [edge for edge in nuisance_edges if edge["name"] != "setuptools"]
    with pytest.raises(
        AssertionError, match="causal-nuisance requires a direct lock edge for setuptools"
    ):
        assert_extra_requirement_is_locked("causal-nuisance", "setuptools", without_setuptools)

    spacy = assert_extra_requirement_is_locked("security", "spacy")
    assert not spacy.specifier.contains("3.8.11")


def _release_companion_fixture(tmp_path: Path) -> Path:
    repo_root = tmp_path / "release-companion-fixture"
    repo_root.mkdir()
    subprocess.run(["git", "-C", str(repo_root), "init", "-q"], check=True)
    policy_path = repo_root / "ops/release/release-fragment-policy.toml"
    policy_path.parent.mkdir(parents=True)
    policy_path.write_text(
        """[release_fragments]
root = "release-fragments"
unreleased_root = "release-fragments/unreleased"
accepted_extensions = [".toml"]
""",
        encoding="utf-8",
    )
    return repo_root


def _stage_release_companion_fixture(repo_root: Path) -> None:
    subprocess.run(["git", "-C", str(repo_root), "add", "--all"], check=True)


def _release_companion_report(repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    policy_path = repo_root / "architecture/gates/compatibility_release.toml"
    policy_path.parent.mkdir(parents=True, exist_ok=True)
    policy_path.write_text(
        """[compatibility_release_gates]
release_fragment_policy = "ops/release/release-fragment-policy.toml"
release_fragment_unreleased_root = "release-fragments/unreleased"
""",
        encoding="utf-8",
    )
    for name in (
        "_validate_extension_points",
        "_validate_generated_artifacts",
        "_validate_runtime_state",
        "_validate_migrations",
        "_validate_schema_manifests",
        "_validate_release_template",
    ):
        monkeypatch.setattr(gates, name, lambda *args, **kwargs: [])
    monkeypatch.setattr(gates, "_validate_policy", lambda *args, **kwargs: [])
    monkeypatch.setattr(gates, "_validate_public_surface", lambda *args, **kwargs: ([], {}))
    monkeypatch.setattr(gates, "_validate_fragments", lambda *args, **kwargs: ([], []))
    return gates.build_report(repo_root=repo_root, policy_path=policy_path)


def test_release_companion_placement_uses_policy_root_for_malformed_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = _release_companion_fixture(tmp_path)
    canonical_root = repo_root / "release-fragments/unreleased"
    wrong_root = repo_root / "docs/release-fragments/unreleased"
    canonical_root.mkdir(parents=True)
    wrong_root.mkdir(parents=True)
    malformed_with_marker = "public_surface_inventory_reviewed = true\nbroken = [\n"
    candidate = wrong_root / "not-in-an-allowlist.toml"
    candidate.write_text(malformed_with_marker, encoding="utf-8")
    (canonical_root / "canonical.toml").write_text(
        'id = "canonical"\npublic_surface_inventory_reviewed = true\n',
        encoding="utf-8",
    )
    (canonical_root / "nested/canonical-child.toml").parent.mkdir(parents=True)
    (canonical_root / "nested/canonical-child.toml").write_text(
        'id = "canonical-child"\npublic_surface_inventory_reviewed = true\n',
        encoding="utf-8",
    )
    (repo_root / "docs/release-fragments/template.toml").write_text(
        "documentation template\n", encoding="utf-8"
    )
    (repo_root / "docs/release-fragments/history/old.toml").parent.mkdir(parents=True)
    (repo_root / "docs/release-fragments/history/old.toml").write_text(
        "historical note\n", encoding="utf-8"
    )
    _stage_release_companion_fixture(repo_root)

    report = _release_companion_report(repo_root, monkeypatch)
    errors = report["contract_errors"]

    placement_errors = [item for item in errors if item["check"] == "release-fragment-placement"]
    assert "public_surface_inventory_reviewed = true" in candidate.read_text(encoding="utf-8")
    assert [(item["subject"], item["message"]) for item in placement_errors] == [
        (
            "docs/release-fragments/unreleased/not-in-an-allowlist.toml",
            "release candidate is outside the policy-configured unreleased root",
        )
    ]
    assert not any(
        item["subject"]
        in {
            "release-fragments/unreleased/canonical.toml",
            "release-fragments/unreleased/nested/canonical-child.toml",
        }
        for item in placement_errors
    )
    assert not any("template.toml" in item["subject"] for item in errors)
    assert not any("/history/" in item["subject"] for item in errors)


def test_release_companion_placement_detects_live_source_links_and_ignores_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = _release_companion_fixture(tmp_path)
    (repo_root / "release-fragments/unreleased").mkdir(parents=True)
    readme = repo_root / "src/polisyos/foundry/README.md"
    readme.parent.mkdir(parents=True)
    bad_links = (
        "[release note](../../../docs/release-fragments/unreleased/nested/note.toml)\n",
        "[release note][bad-note]\n\n"
        "[bad-note]: ../../../docs/release-fragments/unreleased/nested/note.toml\n",
        '<a href="../../../docs/release-fragments/unreleased/nested/note.toml">release note</a>\n',
    )
    for source in bad_links:
        readme.write_text(source, encoding="utf-8")
        _stage_release_companion_fixture(repo_root)
        report = _release_companion_report(repo_root, monkeypatch)
        assert any(
            item["subject"] == "src/polisyos/foundry/README.md"
            and item["message"]
            == "maintained source link resolves outside the policy-configured unreleased root"
            for item in report["contract_errors"]
        ), source

    fence = chr(96) * 3
    readme.write_text(
        fence + "markdown\n"
        "[release note](../../../docs/release-fragments/unreleased/nested/code-example.toml)\n"
        '<a href="../../../docs/release-fragments/unreleased/nested/code-example.toml">'
        "example</a>\n" + fence + "\n",
        encoding="utf-8",
    )
    (repo_root / "docs/research/audits/historical.md").parent.mkdir(parents=True)
    (repo_root / "docs/research/audits/historical.md").write_text(
        "[historical](docs/release-fragments/unreleased/note.toml)\n",
        encoding="utf-8",
    )
    _stage_release_companion_fixture(repo_root)
    code_report = _release_companion_report(repo_root, monkeypatch)
    assert not any(
        item["subject"] == "src/polisyos/foundry/README.md"
        for item in code_report["contract_errors"]
    )
    assert not any("historical.md" in item["subject"] for item in code_report["contract_errors"])

    good_links = (
        "[release note](../../../release-fragments/unreleased/nested/note.toml)\n",
        '<a href="../../../release-fragments/unreleased/nested/note.toml">release note</a>\n',
    )
    for source in good_links:
        readme.write_text(source, encoding="utf-8")
        _stage_release_companion_fixture(repo_root)
        report = _release_companion_report(repo_root, monkeypatch)
        assert not any(
            item["subject"] == "src/polisyos/foundry/README.md"
            for item in report["contract_errors"]
        ), source


def test_hte_outcome_wire_component_reaches_rendered_release_notes() -> None:
    candidate_root = Path(os.environ.get("RELEASE_COMPANION_CANDIDATE_ROOT", REPO_ROOT))
    hte_fragment_path = (
        candidate_root / "release-fragments/unreleased/2026-10-21-e02-hte-outcome-wire.toml"
    )
    hte_fragments = [
        fragment
        for fragment in load_fragments(hte_fragment_path.parent)
        if fragment.get("id") == "2026-10-21-e02-hte-outcome-wire"
    ]

    assert len(hte_fragments) == 1
    assert hte_fragments[0]["component"] == "causal-hte"
    rendered = render_release_notes("0.0.0", hte_fragments, "2026-10-22")
    expected = "- " + chr(96) + "causal-hte" + chr(96) + ": "
    expected += (
        "Add source-bound HTE successor artifacts and a Runtime-owned producer bridge "
        "while preserving the legacy HTEResult 1.0 contract."
    )
    assert expected in rendered


def test_phase5_10_compatibility_release_gate_contract_is_report_only() -> None:
    contract = _read_toml("architecture/gates/compatibility_release.toml")
    header = contract["compatibility_release_gates"]
    checks = {item["id"]: item for item in contract["promotion_check"]}

    assert header["status"] == "report_only"
    assert header["mode"] == "report_only"
    assert header["gate_command"] == (
        "uv run polisyos-tools release check-compatibility-release-gates --fail-on-contract-errors"
    )
    assert {
        "breaking-compatibility-fragment",
        "migration-runbook-docs",
        "public-surface-inventory-review",
        "generated-client-compatibility",
    } == set(checks)
    for check in checks.values():
        assert check["mode"] == "report_only", check["id"]
        assert check["owner"].startswith("team-"), check["id"]
        for source in check["source_contracts"]:
            assert _path_or_glob_exists(source), (check["id"], source)


def test_phase5_10_compatibility_promises_have_owner_and_window() -> None:
    report = gates.build_report(repo_root=REPO_ROOT)

    non_review_errors = [
        item for item in report["contract_errors"] if item["check"] != "public-surface-review"
    ]
    assert not non_review_errors, non_review_errors
    assert report["structured_compatibility_change_count"] >= 1


def test_phase5_10_release_tool_is_registered() -> None:
    from tools.registry import TOOL_SPECS_BY_KEY

    spec = TOOL_SPECS_BY_KEY[("release", "check-compatibility-release-gates")]

    assert spec.module == "tools.ops_runners.release.check_compatibility_release_gates"
    assert spec.callable_name == "main"
    assert spec.status.value == "active"


def test_phase5_10_checker_reports_breaking_class_without_fragment(tmp_path: Path) -> None:
    fragments = tmp_path / "fragments"
    fragments.mkdir()

    report = gates.build_report(
        repo_root=REPO_ROOT,
        fragments_dir=fragments,
        breaking_classes=("schema-openapi-abi",),
    )

    messages = {
        item["message"]
        for item in report["contract_errors"]
        if item["check"] == "breaking-fragment"
    }
    assert "breaking compatibility class has no structured release fragment" in messages


def test_phase5_10_checker_rejects_parseable_but_unrenderable_fragment(tmp_path: Path) -> None:
    fragments = tmp_path / "fragments"
    fragments.mkdir()
    fragment_path = fragments / "nested-metadata.toml"
    fragment_path.write_text(
        """
[change]
area = "runtime"
summary = "A runtime change."

[public_surface]
id = "nested-metadata"
title = "Nested metadata"
type = "changed"
owner = "team-runtime"
summary = "This fragment parses but has no top-level release fields."
evidence = ["tests/example.py"]
""",
        encoding="utf-8",
    )

    report = gates.build_report(repo_root=REPO_ROOT, fragments_dir=fragments)
    schema_errors = [
        item for item in report["contract_errors"] if item["check"] == "fragment-schema"
    ]
    assert {item["message"] for item in schema_errors} >= {
        "missing `id`",
        "missing `title`",
        "missing `type`",
        "missing `owner`",
        "missing `summary`",
        "missing `evidence`",
    }

    loaded = load_fragments(fragments)
    with pytest.raises(KeyError, match=r"^'type'$") as error:
        render_release_notes("0.0.0", loaded, "2026-10-11")
    assert error.value.args == ("type",)


def test_phase5_10_checker_rejects_unsupported_nonempty_fragment_type(
    tmp_path: Path,
) -> None:
    fragments = tmp_path / "fragments"
    fragments.mkdir()
    fragment_path = fragments / "unsupported-type.toml"
    fragment_path.write_text(
        """
id = "unsupported-type"
title = "Unsupported type"
type = "internal"
owner = "team-runtime"
summary = "This fragment has a nonempty unsupported renderer category."
evidence = ["tests/example.py"]
""",
        encoding="utf-8",
    )

    report = gates.build_report(repo_root=REPO_ROOT, fragments_dir=fragments)
    schema_errors = [
        item
        for item in report["contract_errors"]
        if item["check"] == "fragment-schema" and item["subject"].endswith("unsupported-type.toml")
    ]
    assert any(
        item["message"] == "unsupported fragment type" and item["detail"] == "internal"
        for item in schema_errors
    )

    loaded = load_fragments(fragments)
    with pytest.raises(ValueError, match=r"unsupported fragment type `internal`") as error:
        render_release_notes("0.0.0", loaded, "2026-10-11")
    assert error.value.args == (f"{fragment_path}: unsupported fragment type `internal`",)


def test_phase5_10_checker_rejects_whitespace_root_fields_and_malformed_evidence(
    tmp_path: Path,
) -> None:
    fragments = tmp_path / "fragments"
    fragments.mkdir()
    fragment_path = fragments / "whitespace-root-fields.toml"
    fragment_path.write_text(
        """
id = "  "
title = "\\t"
type = " "
owner = "  "
summary = "\\t"
evidence = "tests/example.py"
""",
        encoding="utf-8",
    )

    report = gates.build_report(repo_root=REPO_ROOT, fragments_dir=fragments)
    schema_errors = [
        item
        for item in report["contract_errors"]
        if item["check"] == "fragment-schema" and item["subject"].endswith(fragment_path.name)
    ]
    assert {item["message"] for item in schema_errors} >= {
        "missing `id`",
        "missing `title`",
        "missing `type`",
        "missing `owner`",
        "missing `summary`",
        "invalid `evidence`; expected a non-empty list of non-empty strings",
    }

    loaded = load_fragments(fragments)
    with pytest.raises(ValueError, match=r"unsupported fragment type ``"):
        render_release_notes("0.0.0", loaded, "2026-10-11")


def test_phase5_10_checker_rejects_unknown_generated_client_values(
    tmp_path: Path,
) -> None:
    fragments = tmp_path / "fragments"
    fragments.mkdir()
    (fragments / "unknown-generated-client.toml").write_text(
        """
id = "unknown-generated-client"
title = "Unknown generated client status"
type = "changed"
owner = "team-runtime"
summary = "Both root and structured statuses must use the declared enum."
evidence = ["tests/example.py"]
generated_client_compatibility = "unchanged"

[[compatibility_change]]
id = "typed-change"
change_class = "schema-openapi-abi"
impact = "additive"
surface = "api: /example"
owner = "team-runtime"
version_owner = "team-runtime"
deprecation_window = "not_applicable"
release_note = "An additive API change."
generated_client_compatibility = "additive-optional-field"
""",
        encoding="utf-8",
    )

    report = gates.build_report(repo_root=REPO_ROOT, fragments_dir=fragments)
    enum_errors = [
        item for item in report["contract_errors"] if item["check"] == "generated-client-enum"
    ]
    assert len(enum_errors) == 2, enum_errors
    assert {item["detail"] for item in enum_errors} == {
        "'unchanged'",
        "'additive-optional-field'",
    }


def test_phase5_10_checker_matches_policy_types_to_real_renderer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fragments = tmp_path / "fragments"
    fragments.mkdir()
    monkeypatch.setitem(gates.SECTION_TITLES, "internal", "Internal")

    report = gates.build_report(repo_root=REPO_ROOT, fragments_dir=fragments)

    contract_errors = [
        item for item in report["contract_errors"] if item["check"] == "fragment-schema-policy"
    ]
    assert len(contract_errors) == 1, contract_errors
    assert contract_errors[0]["message"] == (
        "allowed fragment types do not match release-note renderer categories"
    )


def test_phase5_10_checker_accepts_breaking_fragment_with_docs(tmp_path: Path) -> None:
    fragments = tmp_path / "fragments"
    fragments.mkdir()
    (fragments / "breaking.toml").write_text(
        """
id = "test-breaking-runtime-state"
title = "Runtime state migration"
type = "changed"
component = "runtime"
owner = "team-ops"
summary = "Runtime-state reader compatibility changed."
evidence = ["tests/example.py"]
compatibility = "Runtime-state readers need the migration guide."
change_class = "runtime-state-format"
surface_classification = "public_stable: polisyos.runtime"
migration = "Follow the migration guide."
api = "No runtime HTTP API change."
limitations = "Operators must retain exported state until rollout finishes."
generated_client_compatibility = "not_applicable"
public_surface_inventory_reviewed = false
migration_docs = ["docs/runbooks/migration-release-promotion.md"]
runbook_docs = ["docs/runbooks/migration-release-promotion.md"]

[[compatibility_change]]
id = "runtime-state-reader-v2"
change_class = "runtime-state-format"
impact = "breaking"
surface = "public_stable: polisyos.runtime"
owner = "team-ops"
version_owner = "team-ops"
deprecation_window = "1 major release"
release_note = "Runtime-state readers require the documented migration path."
generated_client_compatibility = "not_applicable"
migration_docs = ["docs/runbooks/migration-release-promotion.md"]
runbook_docs = ["docs/runbooks/migration-release-promotion.md"]
""",
        encoding="utf-8",
    )

    report = gates.build_report(
        repo_root=REPO_ROOT,
        fragments_dir=fragments,
        breaking_classes=("runtime-state-format",),
    )

    assert report["contract_error_count"] == 0, report["contract_errors"]
    rendered = render_release_notes("1.0.0", load_fragments(fragments), "2026-10-11")
    assert "Runtime state migration" in rendered
    assert "Runtime-state readers require the documented migration path." in rendered


def test_root_change_class_is_legacy_prose_and_structured_class_is_enum_gated(
    tmp_path: Path,
) -> None:
    fragments = tmp_path / "fragments"
    fragments.mkdir()
    fragment_path = fragments / "legacy-root-class.toml"
    fragment_path.write_text(
        """
id = "legacy-root-class"
title = "Legacy class rendering"
type = "changed"
owner = "team-runtime"
summary = "Root classification remains descriptive prose."
evidence = ["tests/example.py"]
change_class = "composite: API plus runtime behavior"

[[compatibility_change]]
id = "structured-change"
change_class = "not-a-policy-enum"
impact = "additive"
surface = "api: /example"
owner = "team-runtime"
version_owner = "team-runtime"
deprecation_window = "not_applicable"
release_note = "A structured compatibility row with an invalid class."
""",
        encoding="utf-8",
    )

    report = gates.build_report(repo_root=REPO_ROOT, fragments_dir=fragments)
    invalid_structured_class = [
        item
        for item in report["contract_errors"]
        if item["check"] == "fragment-compatibility"
        and item["message"] == "unsupported change_class"
    ]
    assert len(invalid_structured_class) == 1
    assert invalid_structured_class[0]["detail"] == "not-a-policy-enum"
    assert report["contract_errors"] == invalid_structured_class

    rendered = render_release_notes("0.0.0", load_fragments(fragments), "2026-10-11")
    assert "## Change Classes\n- composite: API plus runtime behavior" in rendered
    assert "## Structured Compatibility Changes" in rendered


def test_phase5_10_cli_contract_check_passes_or_reports_inventory_hold(tmp_path: Path) -> None:
    env = os.environ.copy()
    env["POLISYOS_NATIVE_RELEASE_OVERLAY"] = "1"
    uv_cache = tmp_path / "uv-cache"
    uv_cache.mkdir()
    env["UV_CACHE_DIR"] = str(uv_cache)
    env["POLISYOS_TOOLS_TIMING_LOG"] = str(tmp_path / "tool-timing.jsonl")
    result = subprocess.run(
        [
            "uv",
            "run",
            "--no-sync",
            "polisyos-tools",
            "release",
            "check-compatibility-release-gates",
            "--fail-on-contract-errors",
        ],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    report = json.loads(result.stdout)
    assert report["phase"] == "repository-best-in-class-phase-5.10"
    assert result.returncode in (0, 1)
    assert report["contract_error_count"] == len(report["contract_errors"])
    if result.returncode == 0:
        assert not report["contract_errors"]
    else:
        assert report["contract_errors"]


def _read_toml(path: str) -> dict[str, Any]:
    return tomllib.loads((REPO_ROOT / path).read_text(encoding="utf-8"))


def _path_or_glob_exists(path: str) -> bool:
    if any(char in path for char in "*?["):
        return bool(list(REPO_ROOT.glob(path)))
    return (REPO_ROOT / path).exists()


def _write_public_surface_inventory_fixture(root: Path) -> None:
    from tools.devx.architecture import guardrails as public_surface_guardrails

    architecture = root / "architecture" / "public_surface"
    architecture.mkdir(parents=True)
    (architecture / "contract.toml").write_text(
        """
[public_surface]
version_owner = "team-architecture"
deprecation_window = "2 minor releases"
release_fragment_change_class = "python-public-api"
inventory = "architecture/public_surface/inventory.json"
inventory_regenerate_command = "uv run python tools/devx/architecture/guardrails.py sync"
inventory_review_owner = "team-architecture"
inventory_review_policy = "Review the exact generated route set."

[[package]]
module = "polisyos.fixture"
classification = "public_stable"
facade_mode = "lazy_facade"
owner = "team-fixture"
readme = "src/polisyos/fixture/README.md"
reference_doc = "docs/reference/public-surface.md"
supported_entrypoints = ["polisyos.fixture", "polisyos.fixture.api"]
major_subsystem = false

[[generated_artifact_family]]
id = "fixture-family"
owner = "team-fixture"
regenerate = "python tools/fixture.py"
stale_output_behavior = "fail"
outputs = ["architecture/fixture.json"]
""",
        encoding="utf-8",
    )
    entrypoint = public_surface_guardrails.SupportedEntrypointInventory(
        module="polisyos.fixture",
        facade_mode_observed="lazy_facade",
        export_count=0,
        known_export_count=0,
        exports=(),
        has___getattr__=False,
        has___dir__=False,
        source_file="src/polisyos/fixture/__init__.py",
        summary="Fixture facade.",
        export_resolution={"complete": True},
    )
    package = public_surface_guardrails.PackageInventory(
        module="polisyos.fixture",
        classification="public_stable",
        facade_mode_expected="lazy_facade",
        facade_mode_observed="lazy_facade",
        owner="team-fixture",
        readme="src/polisyos/fixture/README.md",
        reference_doc="docs/reference/public-surface.md",
        supported_entrypoints=("polisyos.fixture", "polisyos.fixture.api"),
        major_subsystem=False,
        export_count=0,
        known_export_count=0,
        exports=(),
        has___getattr__=False,
        has___dir__=False,
        source_file="src/polisyos/fixture/__init__.py",
        summary="Fixture facade.",
        notes="",
        entrypoints=(
            entrypoint,
            public_surface_guardrails.SupportedEntrypointInventory(
                module="polisyos.fixture.api",
                facade_mode_observed="eager_exports",
                export_count=0,
                known_export_count=0,
                exports=(),
                has___getattr__=False,
                has___dir__=False,
                source_file="src/polisyos/fixture/api.py",
                summary="Fixture API.",
                export_resolution={"complete": True},
            ),
        ),
    )
    family = public_surface_guardrails.PublicGeneratedArtifactFamily(
        family_id="fixture-family",
        owner="team-fixture",
        regenerate="python tools/fixture.py",
        stale_output_behavior="fail",
        outputs=("architecture/fixture.json",),
    )
    inventory = json.loads(
        public_surface_guardrails.render_public_surface_json(
            [package], generated_artifact_families=[family]
        )
    )
    (architecture / "inventory.json").write_text(
        json.dumps(inventory, indent=2) + "\n",
        encoding="utf-8",
    )


def _run_public_surface_report(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    policy_path = root / "release-policy.toml"
    policy_path.write_text(
        """
[compatibility_release_gates]
status = "report_only"
mode = "report_only"
release_fragment_unreleased_root = "fragments"
public_surface_contract = "architecture/public_surface/contract.toml"
public_surface_inventory = "architecture/public_surface/inventory.json"
""",
        encoding="utf-8",
    )
    fragments = root / "fragments"
    fragments.mkdir(exist_ok=True)
    for name in (
        "_validate_policy",
        "_validate_extension_points",
        "_validate_generated_artifacts",
        "_validate_runtime_state",
        "_validate_migrations",
        "_validate_schema_manifests",
        "_validate_release_template",
    ):
        monkeypatch.setattr(gates, name, lambda *args, **kwargs: [])
    monkeypatch.setattr(gates, "_validate_fragments", lambda *args, **kwargs: ([], []))
    return gates.build_report(
        repo_root=root,
        policy_path=policy_path,
        fragments_dir=fragments,
    )


def test_phase5_10_public_surface_report_reconciles_complete_declaration_sets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_public_surface_inventory_fixture(tmp_path)
    report = _run_public_surface_report(tmp_path, monkeypatch)

    evidence = report["public_surface_inventory_evidence"]
    assert report["contract_errors"] == []
    assert evidence["complete_verdict"] is True
    assert evidence["predicate_status"] == "consistent"
    denominator = evidence["denominator"]
    assert denominator["contract_package_rows"] == 1
    assert denominator["inventory_package_rows"] == 1
    assert denominator["canonical_package_model_fields_per_row"] > 0
    assert denominator["contract_package_model_field_slots_present"] == (
        denominator["contract_package_model_field_slots_expected"] - 1
    )  # The canonical parser supplies the omitted optional `notes` default.
    assert (
        denominator["inventory_package_schema_field_slots_present"]
        == (denominator["inventory_package_schema_field_slots_expected"])
    )
    assert denominator["contract_supported_entrypoints"] == 2
    assert denominator["inventory_supported_entrypoints"] == 2
    assert denominator["inventory_entrypoint_rows"] == 2
    assert denominator["contract_generated_artifact_families"] == 1
    assert denominator["inventory_generated_artifact_families"] == 1
    inputs = {item["path"]: item for item in evidence["inputs"]}
    assert {
        "architecture/public_surface/contract.toml",
        "architecture/public_surface/inventory.json",
    } <= set(inputs)
    assert any(path.endswith("tools/devx/architecture/guardrails.py") for path in inputs)
    assert all(item["status"] == "read" and len(item["sha256"]) == 64 for item in inputs.values())


def test_phase5_10_public_surface_unavailable_canonical_renderer_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_public_surface_inventory_fixture(tmp_path)

    def unavailable_canonical_renderer() -> tuple[object, dict[str, str], dict[str, Any]]:
        raise ModuleNotFoundError("No module named 'polisyos.common.markdown'")

    monkeypatch.setattr(gates, "_canonical_public_surface_context", unavailable_canonical_renderer)
    report = _run_public_surface_report(tmp_path, monkeypatch)

    unavailable_errors = [
        error
        for error in report["contract_errors"]
        if error["subject"] == "tools/devx/architecture/guardrails.py"
        and error["message"] == "canonical public-surface model or renderer is unavailable"
    ]
    evidence = report["public_surface_inventory_evidence"]
    assert len(unavailable_errors) == 1
    assert evidence["complete_verdict"] is False
    assert evidence["predicate_status"] == "not_established"


def test_phase5_10_public_surface_canonical_literal_profiles_render_and_validate_strictly() -> None:
    _, _, rendered = gates._canonical_public_surface_context()
    profiles = rendered["packages"][0]["entrypoints"][0]["source_export_profiles"]
    assert len(profiles) == 1
    assert profiles[0]["schema_version"] == "policyos.source-export-profile.v1"
    assert profiles[0]["runtime_condition_evaluation"] == "UNRUN"

    valid_profile = SourceExportProfile(conditions=(), exports=("known_export",))
    valid_payload = json.loads(json.dumps(asdict(valid_profile)))
    assert gates._matches_declared_value(valid_payload, SourceExportProfile)
    valid_payload["schema_version"] = "policyos.source-export-profile.v2"
    assert not gates._matches_declared_value(valid_payload, SourceExportProfile)
    valid_payload = json.loads(json.dumps(asdict(valid_profile)))
    valid_payload["runtime_condition_evaluation"] = "PASS"
    assert not gates._matches_declared_value(valid_payload, SourceExportProfile)
    valid_payload = json.loads(json.dumps(asdict(valid_profile)))
    valid_payload.pop("runtime_condition_evaluation")
    assert not gates._matches_declared_value(valid_payload, SourceExportProfile)

    schema_version_type = get_type_hints(SourceExportProfile)["schema_version"]
    runtime_state_type = get_type_hints(SourceExportProfile)["runtime_condition_evaluation"]
    assert gates._placeholder_for_schema(schema_version_type) == (
        "policyos.source-export-profile.v1"
    )
    assert gates._placeholder_for_schema(runtime_state_type) == "UNRUN"
    assert gates._matches_declared_value("UNRUN", runtime_state_type)
    assert not gates._matches_declared_value("PASS", runtime_state_type)
    assert not gates._matches_declared_value(True, Literal[1])
    assert not gates._matches_declared_value(1, Literal[True])


def test_phase5_10_public_surface_unsupported_literal_annotation_remains_unestablished() -> None:
    with pytest.raises(TypeError, match="unsupported canonical schema annotation"):
        gates._placeholder_for_schema(set[str])
    assert not gates._matches_declared_value([], set[str])


def test_phase5_10_public_surface_route_removal_fails_with_inventory_markers_retained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_public_surface_inventory_fixture(tmp_path)
    inventory_path = tmp_path / "architecture/public_surface/inventory.json"
    inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    package = inventory["packages"][0]
    package["supported_entrypoints"].remove("polisyos.fixture.api")
    package["entrypoints"].pop()
    inventory_path.write_text(json.dumps(inventory, indent=2) + "\n", encoding="utf-8")

    report = _run_public_surface_report(tmp_path, monkeypatch)
    route_errors = [
        error
        for error in report["contract_errors"]
        if error["message"] == "supported entrypoint inventory differs from contract"
    ]

    assert len(route_errors) == 1
    assert "polisyos.fixture.api" in route_errors[0]["detail"]
    assert package["module"] == "polisyos.fixture"
    assert report["public_surface_inventory_evidence"]["complete_verdict"] is True
    assert report["public_surface_inventory_evidence"]["predicate_status"] == "mismatch"


def test_phase5_10_public_surface_route_rows_must_match_declared_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_public_surface_inventory_fixture(tmp_path)
    inventory_path = tmp_path / "architecture/public_surface/inventory.json"
    inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    package = inventory["packages"][0]
    package["entrypoints"][1]["module"] = "polisyos.fixture.hidden"
    inventory_path.write_text(json.dumps(inventory, indent=2) + "\n", encoding="utf-8")

    report = _run_public_surface_report(tmp_path, monkeypatch)
    route_errors = [
        error
        for error in report["contract_errors"]
        if error["message"] == "supported entrypoint inventory differs from contract"
    ]

    assert len(route_errors) == 1
    assert "polisyos.fixture.hidden" in route_errors[0]["detail"]
    assert report["public_surface_inventory_evidence"]["predicate_status"] == "mismatch"


def test_phase5_10_public_surface_rejects_extra_package_and_family_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_public_surface_inventory_fixture(tmp_path)
    inventory_path = tmp_path / "architecture/public_surface/inventory.json"
    inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    extra_package = dict(inventory["packages"][0])
    extra_package["module"] = "polisyos.fixture.extra"
    inventory["packages"].append(extra_package)
    inventory["generated_artifact_families"][0]["outputs"] = ["architecture/changed.json"]
    inventory_path.write_text(json.dumps(inventory, indent=2) + "\n", encoding="utf-8")

    report = _run_public_surface_report(tmp_path, monkeypatch)
    messages = {error["message"] for error in report["contract_errors"]}

    assert "inventory has package rows outside the contract" in messages
    assert "generated-artifact family inventory differs from contract" in messages
    assert report["public_surface_inventory_evidence"]["predicate_status"] == "mismatch"

    inventory["generated_artifact_families"] = []
    inventory_path.write_text(json.dumps(inventory, indent=2) + "\n", encoding="utf-8")
    missing_family_report = _run_public_surface_report(tmp_path, monkeypatch)
    family_error = next(
        error
        for error in missing_family_report["contract_errors"]
        if error["message"] == "generated-artifact family inventory differs from contract"
    )
    assert "fixture-family" in family_error["detail"]


def test_phase5_10_public_surface_malformed_route_rows_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_public_surface_inventory_fixture(tmp_path)
    inventory_path = tmp_path / "architecture/public_surface/inventory.json"
    inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    inventory["packages"][0]["entrypoints"] = [None]
    inventory_path.write_text(json.dumps(inventory, indent=2) + "\n", encoding="utf-8")

    report = _run_public_surface_report(tmp_path, monkeypatch)
    evidence = report["public_surface_inventory_evidence"]

    assert report["contract_errors"]
    assert evidence["complete_verdict"] is False
    assert evidence["predicate_status"] == "not_established"


@pytest.mark.parametrize(
    ("contract_field", "inventory_field"),
    list(gates._canonical_public_surface_context()[1].items()),
)
def test_phase5_10_public_surface_schema_field_removal_fails_closed_with_markers(
    contract_field: str,
    inventory_field: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_public_surface_inventory_fixture(tmp_path)
    contract_path = tmp_path / "architecture/public_surface/contract.toml"
    inventory_path = tmp_path / "architecture/public_surface/inventory.json"
    contract_text = contract_path.read_text(encoding="utf-8")
    if contract_field == "notes":
        contract_text = contract_text.replace(
            "major_subsystem = false\n",
            'major_subsystem = false\nnotes = "Fixture note."\n',
        )
    contract_line_prefix = f"{contract_field} = "
    contract_text = (
        "\n".join(
            line for line in contract_text.splitlines() if not line.startswith(contract_line_prefix)
        )
        + "\n"
    )
    contract_path.write_text(contract_text, encoding="utf-8")
    inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    inventory_package = inventory["packages"][0]
    inventory_package.pop(inventory_field, None)
    inventory_path.write_text(json.dumps(inventory, indent=2) + "\n", encoding="utf-8")

    report = _run_public_surface_report(tmp_path, monkeypatch)
    evidence = report["public_surface_inventory_evidence"]

    assert (
        inventory_package.get("module") == "polisyos.fixture"
        or inventory_package.get("classification") == "public_stable"
    )
    assert evidence["complete_verdict"] is False
    assert evidence["predicate_status"] == "not_established"
    assert report["contract_errors"]


def _canonical_inventory_schema_fields() -> list[tuple[str, str]]:
    _, _, schema = gates._canonical_public_surface_context()
    package = schema["packages"][0]
    entrypoint = package["entrypoints"][0]
    family = schema["generated_artifact_families"][0]
    return [
        *(("root", name) for name in schema),
        *(("package", name) for name in package),
        *(("entrypoint", name) for name in entrypoint),
        *(("family", name) for name in family),
    ]


@pytest.mark.parametrize(
    ("row_kind", "field_name"),
    _canonical_inventory_schema_fields(),
)
def test_phase5_10_public_surface_all_canonical_inventory_fields_are_required(
    row_kind: str,
    field_name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_public_surface_inventory_fixture(tmp_path)
    inventory_path = tmp_path / "architecture/public_surface/inventory.json"
    inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    if row_kind == "root":
        inventory.pop(field_name)
    elif row_kind == "package":
        inventory["packages"][0].pop(field_name)
    elif row_kind == "entrypoint":
        inventory["packages"][0]["entrypoints"][0].pop(field_name)
    else:
        inventory["generated_artifact_families"][0].pop(field_name)
    inventory_path.write_text(json.dumps(inventory, indent=2) + "\n", encoding="utf-8")

    report = _run_public_surface_report(tmp_path, monkeypatch)
    evidence = report["public_surface_inventory_evidence"]

    assert report["contract_errors"]
    assert evidence["complete_verdict"] is False
    assert evidence["predicate_status"] == "not_established"
    packages = inventory.get("packages", [])
    if packages:
        assert (
            packages[0].get("module") == "polisyos.fixture"
            or packages[0].get("classification") == "public_stable"
        )


def test_phase5_10_public_surface_notes_drift_fails_with_package_markers_retained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_public_surface_inventory_fixture(tmp_path)
    inventory_path = tmp_path / "architecture/public_surface/inventory.json"
    inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    inventory["packages"][0]["notes"] = "changed while package identity is retained"
    inventory_path.write_text(json.dumps(inventory, indent=2) + "\n", encoding="utf-8")

    report = _run_public_surface_report(tmp_path, monkeypatch)
    notes_errors = [
        error
        for error in report["contract_errors"]
        if error["subject"] == "polisyos.fixture" and error["message"] == "notes drift"
    ]

    assert inventory["packages"][0]["module"] == "polisyos.fixture"
    assert inventory["packages"][0]["classification"] == "public_stable"
    assert len(notes_errors) == 1
    assert report["public_surface_inventory_evidence"]["complete_verdict"] is True
    assert report["public_surface_inventory_evidence"]["predicate_status"] == "mismatch"


PUBLIC_SURFACE_REVIEW_FIELD = "public_surface_inventory_reviewed"


def _release_fragment_policy_path() -> Path:
    configured = os.environ.get("RELEASE_FRAGMENT_POLICY_PATH", "").strip()
    path = (
        Path(configured) if configured else REPO_ROOT / "ops/release/release-fragment-policy.toml"
    )
    if not path.is_absolute():
        path = REPO_ROOT / path
    return path.resolve()


def test_release_fragment_policy_path_uses_canonical_default_and_candidate_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RELEASE_FRAGMENT_POLICY_PATH", raising=False)
    assert (
        _release_fragment_policy_path()
        == (REPO_ROOT / "ops/release/release-fragment-policy.toml").resolve()
    )

    candidate_policy = tmp_path / "candidate" / "release-fragment-policy.toml"
    candidate_policy.parent.mkdir()
    candidate_policy.write_text("[release_fragments]\n", encoding="utf-8")
    monkeypatch.setenv("RELEASE_FRAGMENT_POLICY_PATH", str(candidate_policy))
    assert _release_fragment_policy_path() == candidate_policy.resolve()


def _candidate_compatibility_policy(tmp_path: Path) -> Path:
    policy = REPO_ROOT / "architecture/gates/compatibility_release.toml"
    rendered = policy.read_text(encoding="utf-8")
    old = 'release_fragment_policy = "ops/release/release-fragment-policy.toml"'
    replacement = "release_fragment_policy = " + json.dumps(
        _release_fragment_policy_path().as_posix()
    )
    assert rendered.count(old) == 1
    candidate_policy = tmp_path / "compatibility_release.toml"
    candidate_policy.write_text(rendered.replace(old, replacement, 1), encoding="utf-8")
    return candidate_policy


def _build_review_report(tmp_path: Path, fragments: Path | None = None) -> dict[str, Any]:
    return gates.build_report(
        repo_root=REPO_ROOT,
        policy_path=_candidate_compatibility_policy(tmp_path),
        fragments_dir=fragments,
    )


def _review_marker_contract() -> tuple[tuple[str, ...], tuple[str, ...]]:
    policy_path = _release_fragment_policy_path()
    policy = tomllib.loads(policy_path.read_text(encoding="utf-8"))["release_fragments"]
    return (
        tuple(policy["optional_root_boolean_fields"]),
        tuple(policy["optional_structured_compatibility_boolean_fields"]),
    )


def _write_review_marker_fragment(
    fragments: Path,
    *,
    root_literal: str | None = None,
    structured_literal: str | None = None,
    change_class: str = "python-public-api",
) -> None:
    fragments.mkdir(exist_ok=True)
    root_marker = (
        f"{PUBLIC_SURFACE_REVIEW_FIELD} = {root_literal}\n" if root_literal is not None else ""
    )
    structured_marker = (
        f"{PUBLIC_SURFACE_REVIEW_FIELD} = {structured_literal}\n"
        if structured_literal is not None
        else ""
    )
    (fragments / "review-marker.toml").write_text(
        f'''id = "review-marker-probe"
title = "Review marker probe"
type = "changed"
owner = "team-architecture"
summary = "Probe typed review marker handling."
evidence = ["tests/example.py"]
{root_marker}
[[compatibility_change]]
id = "public-api-change"
change_class = "{change_class}"
impact = "breaking"
surface = "public API fixture"
owner = "team-runtime"
version_owner = "team-runtime"
deprecation_window = "one major release"
release_note = "Fixture public API change."
{structured_marker}''',
        encoding="utf-8",
    )


def _review_findings(report: dict[str, Any], check: str) -> list[dict[str, Any]]:
    return [item for item in report["contract_errors"] if item["check"] == check]


def test_optional_review_marker_contract_declares_root_and_structured_scopes() -> None:
    root_fields, structured_fields = _review_marker_contract()

    assert PUBLIC_SURFACE_REVIEW_FIELD in root_fields
    assert PUBLIC_SURFACE_REVIEW_FIELD in structured_fields


@pytest.mark.parametrize(
    ("scope", "field"),
    [
        *(("root", field) for field in _review_marker_contract()[0]),
        *(("structured", field) for field in _review_marker_contract()[1]),
    ],
)
@pytest.mark.parametrize(
    "literal",
    [
        '"false"',
        '"true"',
        '"reviewed"',
        "0",
        "1",
        "-1",
        "1.5",
        "[]",
        "[true]",
        "{}",
    ],
)
def test_optional_boolean_fields_reject_malformed_toml_values(
    tmp_path: Path, scope: str, field: str, literal: str
) -> None:
    root_literal = literal if scope == "root" else None
    structured_literal = literal if scope == "structured" else None
    fragments = tmp_path / "fragments"
    _write_review_marker_fragment(
        fragments, root_literal=root_literal, structured_literal=structured_literal
    )

    report = _build_review_report(tmp_path, fragments)

    malformed = [
        item
        for item in _review_findings(report, "fragment-schema")
        if f"invalid `{field}`; expected a TOML boolean" == item["message"]
    ]
    assert len(malformed) == 1, report["contract_errors"]


@pytest.mark.parametrize(
    ("root_literal", "structured_literal", "expected_review_errors", "expected_schema_errors"),
    [
        (None, None, 1, 0),
        ("false", None, 1, 0),
        (None, "false", 1, 0),
        ("true", None, 0, 0),
        (None, "true", 0, 0),
        ("false", "true", 0, 0),
        ("true", "false", 0, 0),
        ("true", '"false"', 0, 1),
        ('"false"', "true", 0, 1),
        ('"false"', "false", 1, 1),
    ],
)
def test_public_surface_review_requires_valid_affirmative_marker_without_hiding_bad_scope(
    tmp_path: Path,
    root_literal: str | None,
    structured_literal: str | None,
    expected_review_errors: int,
    expected_schema_errors: int,
) -> None:
    root_fields, structured_fields = _review_marker_contract()
    assert PUBLIC_SURFACE_REVIEW_FIELD in root_fields
    assert PUBLIC_SURFACE_REVIEW_FIELD in structured_fields
    fragments = tmp_path / "fragments"
    _write_review_marker_fragment(
        fragments, root_literal=root_literal, structured_literal=structured_literal
    )

    report = _build_review_report(tmp_path, fragments)

    assert len(_review_findings(report, "public-surface-review")) == expected_review_errors
    schema_errors = [
        item
        for item in _review_findings(report, "fragment-schema")
        if "public_surface_inventory_reviewed" in item["message"]
    ]
    assert len(schema_errors) == expected_schema_errors, report["contract_errors"]


def test_malformed_optional_review_marker_is_rejected_on_non_public_change(
    tmp_path: Path,
) -> None:
    root_fields, _ = _review_marker_contract()
    assert PUBLIC_SURFACE_REVIEW_FIELD in root_fields
    fragments = tmp_path / "fragments"
    _write_review_marker_fragment(fragments, root_literal='"false"', change_class="internal")

    report = _build_review_report(tmp_path, fragments)

    assert not _review_findings(report, "public-surface-review")
    assert any(
        item["check"] == "fragment-schema"
        and item["message"]
        == "invalid `public_surface_inventory_reviewed`; expected a TOML boolean"
        for item in report["contract_errors"]
    )


def test_current_unreleased_public_api_review_findings_are_preserved(tmp_path: Path) -> None:
    report = _build_review_report(tmp_path)
    findings = _review_findings(report, "public-surface-review")

    expected = {
        (
            "2026-10-09-e02-c12-catalog-search-status.toml",
            "catalog-result-search-status-python-dtos",
        ),
        (
            "2026-10-14-lex-runtime-material-binding-candidate.toml",
            "scientist-legal-tool-status-envelope",
        ),
        (
            "2026-10-14-lex-runtime-material-binding-candidate.toml",
            "legal-runtime-material-owner-api",
        ),
        (
            "2026-10-17-scholar-contract-owner-consolidation.toml",
            "scholar-contract-owner-consolidation",
        ),
    }
    observed = set()
    for item in findings:
        fragment_path, _, change_id = item["subject"].rpartition(":")
        observed.add((Path(fragment_path).name, change_id))

    # Pin the historical findings while allowing the current candidate set to add review rows.
    assert expected <= observed, report["contract_errors"]
    assert report["contract_error_count"] == len(report["contract_errors"])
    assert (
        report["public_surface_inventory_evidence"]["predicate_basis"][
            "public_surface_inventory_reviewed_flag"
        ]
        == "consumer_asserted"
    )
    assert (
        report["public_surface_inventory_evidence"]["predicate_basis"][
            "inventory_review_owner_identity"
        ]
        == "not_established"
    )


def test_unreleased_source_and_test_evidence_resolves() -> None:
    """A package move must not leave the release evidence pointing to the old file."""
    root = REPO_ROOT.resolve()
    fragments = load_fragments(root / "release-fragments/unreleased")
    assert fragments
    missing: list[tuple[str, str]] = []
    for fragment in fragments:
        evidence = fragment["evidence"]
        assert isinstance(evidence, list)
        assert len(set(evidence)) == len(evidence), fragment["__path__"]
        for item in evidence:
            # A pytest node may point into a file. Some references name whole suites.
            if not item.startswith(("tests/", "src/")):
                continue
            path, selector, _ = item.partition("::")
            target = root / path
            if (
                target.resolve() != target
                or not target.is_relative_to(root)
                or not (target.is_file() or (not selector and target.is_dir()))
            ):
                missing.append((Path(str(fragment["__path__"])).name, item))
    assert not missing, missing


def test_current_unreleased_fragments_have_typed_metadata_and_resolved_docs(
    tmp_path: Path,
) -> None:
    report = _build_review_report(tmp_path)
    invalid_metadata_checks = {
        "fragment-schema",
        "fragment-schema-policy",
        "fragment-compatibility",
        "fragment-docs",
        "generated-client",
        "generated-client-enum",
    }
    invalid = [
        item for item in report["contract_errors"] if item["check"] in invalid_metadata_checks
    ]
    assert not invalid, invalid


@pytest.mark.parametrize("impact", ["breaking", "additive"])
def test_strict_release_checks_only_the_selected_migration_candidate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], impact: str
) -> None:
    """A real breaking fragment needs verified generation evidence even with valid docs."""
    root = tmp_path / "candidate"
    root.mkdir()
    name = "migration-candidate.toml"
    source = """
id = "migration-candidate"
title = "Migrate state"
type = "changed"
component = "migrations"
owner = "team-platform"
summary = "Migrate the candidate generation."
change_class = "runtime-state-format"
migration_docs = ["ops/migrations/runtime_state/README.md"]
runbook_docs = ["docs/runbooks/migration-release-promotion.md"]
evidence = ["ops/migrations/migration-contracts.toml"]

[[compatibility_change]]
id = "state-update"
change_class = "runtime-state-format"
impact = "breaking"
surface = "Local state"
owner = "team-platform"
version_owner = "team-platform"
deprecation_window = "offline forward migration only"
release_note = "Reconcile state before activation."
generated_client_compatibility = "not_applicable"
"""
    (root / name).write_text(source.replace('impact = "breaking"', f'impact = "{impact}"'))
    # An unselected breaking change elsewhere cannot block an additive candidate.
    (tmp_path / name).write_text(source)
    result = gates.main(["--fragments-dir", str(root), "--fail-on-contract-errors"])
    report = json.loads(capsys.readouterr().out)
    assert report["fragment_count"] == 1
    holds = [x for x in report["contract_errors"] if x["check"] == "migration-promotion"]
    if impact == "breaking":
        assert result == 1
        assert len(holds) == 1
        assert "source_provenance" in holds[0]["detail"]
        assert "content_bound_receipt" in holds[0]["detail"]
        assert "restore" in holds[0]["detail"]
        assert name in holds[0]["subject"]
    else:
        assert not holds
        assert result == 0, report["contract_errors"]


@pytest.mark.parametrize("profile", ["missing", "empty", "malformed"])
def test_strict_release_cannot_treat_unreadable_snapshot_as_additive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], profile: str
) -> None:
    """Without a readable selected snapshot, the strict gate cannot classify a change."""
    root = tmp_path / "candidate"
    if profile != "missing":
        root.mkdir()
    if profile == "malformed":
        (root / "broken.toml").write_text("[[compatibility_change")
    assert gates.main(["--fragments-dir", str(root), "--fail-on-contract-errors"]) == 1
    report = json.loads(capsys.readouterr().out)
    errors = [e for e in report["contract_errors"] if e["check"] == "fragment-snapshot"]
    assert len(errors) == 1
    assert errors[0]["subject"] == str(root)
    assert ("unreadable" in errors[0]["message"]) == (profile == "malformed")
