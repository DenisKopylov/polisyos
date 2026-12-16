from __future__ import annotations

import ast
import copy
import datetime as dt
import json
import re
import shutil
import tomllib
from pathlib import Path
from typing import Any

import pytest

from tools.quality.validation import architecture_report_only_contracts as phase1_3

REPO_ROOT = phase1_3.REPO_ROOT


def test_report_dispatch_registry_covers_consumers_and_keeps_live_patch_bindings(
    monkeypatch: Any,
) -> None:
    operation_names: set[str] = set()
    validation_root = REPO_ROOT / "tools" / "quality" / "validation"
    for path in validation_root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "dispatch"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "_services"
            ):
                continue
            assert node.args and isinstance(node.args[0], ast.Constant)
            assert isinstance(node.args[0].value, str)
            operation_names.add(node.args[0].value)

    bindings = phase1_3._report_dispatch_bindings()
    assert operation_names
    assert set(bindings) == operation_names
    assert {name: resolve().__name__ for name, resolve in bindings.items()} == {
        name: name for name in operation_names
    }

    services = phase1_3._report_services()
    result = object()
    monkeypatch.setattr(phase1_3, "_validate_list_contract", lambda *_args, **_kwargs: result)
    assert services.dispatch("_validate_list_contract") is result

    with monkeypatch.context() as remove_binding:
        remove_binding.delattr(phase1_3, "_validate_list_contract")
        with pytest.raises(NameError, match="_validate_list_contract"):
            services.dispatch("_validate_list_contract")

    with pytest.raises(KeyError, match=r"Unregistered Phase 1\.3 report operation"):
        services.dispatch("_unregistered_operation")


def test_phase1_3_package_contracts_are_primary_and_mirrored() -> None:
    family_registry = _read_toml(REPO_ROOT / "architecture" / "generated_artifacts.toml")
    family = next(
        item
        for item in family_registry["family"]
        if item["id"] == "architecture-package-contract-aggregates"
    )
    registered_outputs = set(family["outputs"])
    package_paths = sorted(
        path
        for path in (REPO_ROOT / "architecture" / "packages").glob("*.toml")
        if path.relative_to(REPO_ROOT).as_posix() not in registered_outputs
    )
    contracts = {path.stem: _read_toml(path) for path in package_paths}
    contract_modules = {contract["package"]["module"] for contract in contracts.values()}
    boundary_modules = {
        item["module"]
        for item in _read_toml(REPO_ROOT / "architecture" / "packages" / "boundaries.toml")[
            "package"
        ]
    }
    public_modules = {
        item["module"]
        for item in _read_toml(REPO_ROOT / "architecture" / "public_surface" / "contract.toml")[
            "package"
        ]
    }
    declared_entrypoints = {
        entry
        for contract in contracts.values()
        for entry in contract["public_surface"]["supported_entrypoints"]
    }

    assert boundary_modules == contract_modules
    assert contract_modules <= public_modules
    assert public_modules - contract_modules <= declared_entrypoints

    for package_id, contract in contracts.items():
        package = contract["package"]
        assert package["primary_contract"] is True
        assert package["gate_mode"] == "report_only"
        assert package["owner"]
        assert package["legacy_aggregate_mirrors"]
        for sunset in contract.get("sunset", []):
            assert isinstance(_date(sunset["date"]), dt.date)

        for table in (
            "layout",
            "boundaries",
            "public_surface",
            "tests",
            "slo_runbook",
            "observability",
            "name_collisions",
            "exceptions",
            "sunsets",
            "extension_host",
        ):
            assert table in contract, (package_id, table)

        assert contract["boundaries"]["public_facade"].startswith("polisyos.")
        assert "allowed_dependencies" in contract["boundaries"]
        assert contract["boundaries"]["forbidden_dependencies"]
        assert contract["tests"]["unit_roots"]
        assert "integration_required" in contract["tests"]
        assert "property_required" in contract["tests"]
        assert contract["public_surface"]["supported_entrypoints"]
        assert contract["extension_host"]["status"]
        assert "extension_points" in contract["extension_host"]
        assert contract["name_collisions"]["status"] in {"none", "declared"}
        assert contract["exceptions"]["status"] in {"none", "declared"}

    families = {
        family["id"]: family
        for family in _read_toml(REPO_ROOT / "architecture" / "generated_artifacts.toml")["family"]
    }
    aggregate = families["architecture-package-contract-aggregates"]
    assert aggregate["source_of_truth"] == (
        "primary package contracts in architecture/packages/*.toml; "
        "registered family outputs are excluded"
    )
    assert "--fail-on-package-mirror-errors" in aggregate["check_command"]
    assert aggregate["drift_gate"] == "automated_report_only"


def test_phase1_3_report_only_gates_have_owners_evidence_and_no_fail_closed_mode() -> None:
    payload = _read_toml(REPO_ROOT / "architecture" / "gates" / "report_only.toml")
    gates = {gate["id"]: gate for gate in payload["gate"]}

    assert payload["report_only_gates"]["status"] == "report_only"
    assert {
        "package-contract-schema",
        "package-aggregate-mirror",
        "module-size-budget",
        "extension-points",
        "runbook-coverage",
        "component-observability",
        "runtime-state-layout",
        "test-ratchets",
        "directory-contracts",
        "static-analysis-overrides",
    } <= set(gates)

    for gate in gates.values():
        assert gate["mode"] == "report_only", gate["id"]
        assert gate["owner"], gate["id"]
        assert gate["command"], gate["id"]
        assert _path_pattern_exists(gate["evidence"]), gate["id"]
        assert isinstance(_date(gate["target_fail_closed_not_before"]), dt.date)
        for source in gate["source_contracts"]:
            assert _path_pattern_exists(source), (gate["id"], source)

    invalid_date_findings = [
        item
        for item in phase1_3._validate_report_only_gates(REPO_ROOT)
        if item.message == "target_fail_closed_not_before must be a valid ISO date string"
    ]
    assert invalid_date_findings == []


@pytest.mark.parametrize(
    ("date_line", "expected_detail"),
    [
        ('target_fail_closed_not_before = "not-a-date"', "not-a-date"),
        (None, "<missing>"),
        ("target_fail_closed_not_before = 2026-10-18", "2026-10-18"),
    ],
    ids=("malformed", "missing", "toml-date-object"),
)
def test_report_only_gate_rejects_invalid_not_before_date_types(
    tmp_path: Path,
    date_line: str | None,
    expected_detail: str,
) -> None:
    repo = tmp_path / "repo"
    gate_path = repo / "architecture" / "gates" / "report_only.toml"
    gate_path.parent.mkdir(parents=True)
    (repo / "evidence.md").write_text("evidence\n", encoding="utf-8")
    (repo / "source.toml").write_text("[source]\n", encoding="utf-8")
    date_field = f"{date_line}\n" if date_line else ""
    gate_path.write_text(
        '[report_only_gates]\nstatus = "report_only"\n\n'
        '[[gate]]\nid = "fixture"\nowner = "team-test"\n'
        'mode = "report_only"\ncommand = "fixture check"\n'
        'evidence = "evidence.md"\nsource_contracts = ["source.toml"]\n'
        f"{date_field}",
        encoding="utf-8",
    )

    findings = phase1_3._validate_report_only_gates(repo)

    assert [(item.message, item.detail) for item in findings] == [
        ("target_fail_closed_not_before must be a valid ISO date string", expected_detail)
    ]
    assert _read_toml(gate_path)["gate"][0]["mode"] == "report_only"


def test_report_only_gate_accepts_elapsed_eligibility_date_without_mode_promotion(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    gate_path = repo / "architecture" / "gates" / "report_only.toml"
    gate_path.parent.mkdir(parents=True)
    (repo / "evidence.md").write_text("evidence\n", encoding="utf-8")
    (repo / "source.toml").write_text("[source]\n", encoding="utf-8")
    gate_path.write_text(
        '[report_only_gates]\nstatus = "report_only"\n\n'
        '[[gate]]\nid = "fixture"\nowner = "team-test"\n'
        'mode = "report_only"\ncommand = "fixture check"\n'
        'evidence = "evidence.md"\nsource_contracts = ["source.toml"]\n'
        'target_fail_closed_not_before = "2000-01-01"\n',
        encoding="utf-8",
    )

    assert phase1_3._validate_report_only_gates(repo) == []
    gate = _read_toml(gate_path)["gate"][0]
    assert gate["target_fail_closed_not_before"] == "2000-01-01"
    assert gate["mode"] == "report_only"


def test_validation_tooling_expired_target_remains_a_finding() -> None:
    data = _read_toml(REPO_ROOT / "architecture" / "module_size_budget.toml")
    header = data["validation_tooling_size_budget"]
    budget = next(
        row
        for row in data["budget"]
        if row["path"] == "tools/quality/validation/fabric_best_in_class_inventory.py"
    )
    budget = {**budget, "target_date": (dt.date.today() - dt.timedelta(days=1)).isoformat()}

    findings = phase1_3._validate_validation_tooling_budget_entry(
        REPO_ROOT,
        budget,
        validation_header=header,
        validation_scope=header["scope"],
    )

    expired = [
        item
        for item in findings
        if item.message == "validation tooling extraction target date must be today or future"
    ]
    assert [(item.subject, item.detail) for item in expired] == [
        (budget["path"], budget["target_date"])
    ]


def test_phase1_3_requested_contract_surfaces_are_drafted_or_expanded() -> None:
    groups = _read_toml(REPO_ROOT / "architecture" / "conceptual_groups.toml")
    assert groups["conceptual_groups"]["status"] == "report_only"
    assert {group["id"] for group in groups["group"]} == {
        "packages",
        "imports",
        "public_surface",
        "exceptions",
        "policies",
        "gates",
        "baselines",
    }

    expected_statuses = {
        "architecture/tests/ratchets.toml": "active",
        "architecture/tooling/static_analysis_overrides.toml": "report_only",
        "architecture/imports/reports.toml": "report_only",
    }
    for relative_path, table in {
        "architecture/tests/ratchets.toml": "test_ratchets",
        "architecture/tooling/static_analysis_overrides.toml": "static_analysis_overrides",
        "architecture/imports/reports.toml": "import_reports",
    }.items():
        payload = _read_toml(REPO_ROOT / relative_path)
        assert payload[table]["status"] == expected_statuses[relative_path], relative_path

    for relative_path, table in {
        "architecture/runbook_coverage.toml": "runbook_coverage",
        "architecture/component_observability.toml": "component_observability",
    }.items():
        payload = _read_toml(REPO_ROOT / relative_path)
        assert payload[table]["default_gate_mode"] == "report_only", relative_path

    runtime_state = _read_toml(REPO_ROOT / "architecture" / "runtime_state_layout.toml")
    assert runtime_state["runtime_state_layout"]["default_gate_mode"] in {
        "report_only",
        "fail_closed",
    }
    assert runtime_state["state_surface"]

    extension_points = _read_toml(REPO_ROOT / "architecture" / "extension_points.toml")
    assert extension_points["phase_1_3_report_only_overlay"]["status"] == "report_only"
    assert extension_points["phase_1_3_extension_point"]

    directory_contracts = _read_toml(
        REPO_ROOT / "architecture" / "policies" / "directory_contracts.toml"
    )
    assert directory_contracts["phase_1_3_report_only_overlay"]["status"] == "report_only"
    assert {item["path"] for item in directory_contracts["phase_1_3_directory"]} >= {
        "architecture/packages",
        "architecture/gates",
        "architecture/imports",
    }

    static = _read_toml(REPO_ROOT / "architecture" / "tooling" / "static_analysis_overrides.toml")
    assert {item["id"] for item in static["dead_override_check"]} == {
        "inline-type-ignore-dead-check",
        "ruff-noqa-dead-check",
    }


def test_phase1_3_module_size_budget_sets_defaults_and_shrinking_god_module_budgets() -> None:
    payload = _read_toml(REPO_ROOT / "architecture" / "module_size_budget.toml")
    header = payload["module_size_budget"]

    assert header["status"] == "report_only"
    assert header["default_warning_lines"] == 1000
    assert header["default_fail_closed_target_lines"] == 2500
    assert _date(header["fail_closed_not_before"]).isoformat() == header["fail_closed_not_before"]

    budgets = payload["budget"]
    assert len(budgets) >= 10
    assert {
        "src/polisyos/foundry/methods/catalog/causal/causal_engine/artifacts.py",
        "src/polisyos/scientist/nodes/builtins/decide/build_decision_packet.py",
        "src/polisyos/runtime/http/services/control/__init__.py",
    } <= {budget["path"] for budget in budgets}

    for budget in budgets:
        assert (REPO_ROOT / budget["path"]).exists(), budget["path"]
        assert budget["warning_lines"] == 1000
        assert budget["target_lines"] <= 2500
        assert budget["next_ratchet_lines"] < budget["baseline_lines"] or (
            budget["next_ratchet_lines"]
            == budget["target_lines"]
            == budget["baseline_lines"]
            == 2500
        )
        assert budget["report_only_limit_lines"] >= budget["target_lines"]
        assert _date(budget["sunset"]) >= dt.date.today()


def test_phase1_3_report_only_validator_scopes_package_mirror_property(tmp_path: Path) -> None:
    packages_report = phase1_3.build_report(REPO_ROOT, report="packages")
    assert packages_report["mode"] == "report_only"
    source_contracts = _package_contracts_by_module(REPO_ROOT)
    package_contract_errors = [
        item for item in packages_report["contract_errors"] if item["check"] == "package-contract"
    ]
    expired = [
        item for item in package_contract_errors if "invalid or expired date" in item["message"]
    ]
    assert [(item["subject"], item["detail"]) for item in expired] == [
        ("architecture/packages/berl.toml", "2026-08-01"),
        ("architecture/packages/calibration.toml", "2026-08-01"),
        ("architecture/packages/common.toml", "2026-08-01"),
        ("architecture/packages/ddm.toml", "2026-08-01"),
    ]
    assert package_contract_errors == expired
    assert "polisyos.runtime.quality" in source_contracts
    assert packages_report["summary"]["package_contract_count"] == len(source_contracts)
    invalid_gate_dates = [
        item
        for item in packages_report["contract_errors"]
        if item["check"] == "report-only-gates"
        and item["message"] == "target_fail_closed_not_before must be a valid ISO date string"
    ]
    assert invalid_gate_dates == []
    assert packages_report["summary"]["report_only_gate_count"] == 14

    mirror_report = phase1_3.build_report(REPO_ROOT, report="package-mirrors")
    family = mirror_report["summary"]["generated_family_checks"][
        "architecture-package-contract-aggregates"
    ]
    assert family["status"] == "passed"
    assert family["error_count"] == 0
    assert family["errors"] == []
    assert not any(item["check"] == "package-mirror" for item in mirror_report["contract_errors"])
    assert [
        (item["subject"], item["detail"])
        for item in mirror_report["contract_errors"]
        if item["check"] == "package-contract" and "invalid or expired date" in item["message"]
    ] == [
        ("architecture/packages/berl.toml", "2026-08-01"),
        ("architecture/packages/calibration.toml", "2026-08-01"),
        ("architecture/packages/common.toml", "2026-08-01"),
        ("architecture/packages/ddm.toml", "2026-08-01"),
    ]

    output = tmp_path / "phase1_3_report.json"
    assert (
        phase1_3.run_cli(
            [
                "--repo-root",
                str(REPO_ROOT),
                "--report",
                "package-mirrors",
                "--fail-on-package-mirror-errors",
                "--json-output",
                str(output),
            ]
        )
        == 0
    )
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert (
        payload["summary"]["generated_family_checks"]["architecture-package-contract-aggregates"][
            "status"
        ]
        == "passed"
    )
    assert (
        payload["summary"]["generated_family_checks"]["architecture-package-contract-aggregates"][
            "errors"
        ]
        == []
    )
    assert (
        phase1_3.run_cli(
            [
                "--repo-root",
                str(REPO_ROOT),
                "--report",
                "package-mirrors",
                "--fail-on-contract-errors",
            ]
        )
        == 1
    )


def _read_toml(path: Path) -> dict[str, Any]:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _assert_unmapped_public_surface_fails_closed(
    family_check: dict[str, Any],
    module: str,
    *,
    parent_entrypoint_declared: bool,
) -> None:
    row = family_check["unmapped_public_surface_rows"][module]
    public_rows = _read_toml(REPO_ROOT / "architecture" / "public_surface" / "contract.toml")[
        "package"
    ]
    matching_rows = [item for item in public_rows if item["module"] == module]
    assert len(matching_rows) == 1
    source_row = matching_rows[0]
    assert family_check["status"] == "failed"
    assert row["status"] == "not_established"
    assert row["parent_entrypoint_declared"] is parent_entrypoint_declared
    assert row["unverified_fields"] == sorted(set(source_row) - {"module"})
    assert any(
        finding["subject"] == "architecture/public_surface/contract.toml"
        and finding["message"] == "public surface row has no complete source contract"
        and f"module={module!r} status=not_established" in finding["detail"]
        for finding in family_check["errors"]
    )


def _path_pattern_exists(pattern: str) -> bool:
    if any(char in pattern for char in "*?["):
        return bool(list(REPO_ROOT.glob(pattern)))
    return (REPO_ROOT / pattern).exists()


def _date(value: str) -> dt.date:
    return dt.date.fromisoformat(value)


def test_primary_owner_cannot_be_inferred_from_an_unchanged_consumer(tmp_path: Path) -> None:
    repository = _copy_package_mirror_fixture(tmp_path / "registry")
    packages = repository / "architecture" / "packages"
    original = (packages / "scholar.toml").read_text(encoding="utf-8")
    unowned = (
        original.replace('"scholar"', '"pending"')
        .replace('"polisyos.scholar"', '"polisyos.pending"')
        .replace('owner = "team-scholar"\n', "", 1)
    )
    pending = packages / "pending.toml"
    pending.write_text(unowned, encoding="utf-8")
    findings = phase1_3._validate_package_contracts(repository)
    assert any(
        item.subject == "architecture/packages/pending.toml"
        and item.message == "[package] missing `owner`"
        for item in findings
    )
    # Relocating a primary file leaves its module, owner and consumer rows intact.
    pending.unlink()
    (packages / "scholar.toml").rename(packages / "relocated.toml")
    assert phase1_3._validate_package_mirrors(repository) == []


def _copy_package_mirror_fixture(destination: Path) -> Path:
    architecture = destination / "architecture"
    shutil.copytree(REPO_ROOT / "architecture" / "packages", architecture / "packages")
    for relative in (
        "generated_artifacts.toml",
        "extension_points.toml",
        "public_surface/contract.toml",
        "tests/topology.toml",
    ):
        source = REPO_ROOT / "architecture" / relative
        target = architecture / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    return destination


PRODUCT_ROOT_FOR_TESTS = next(
    parent
    for parent in Path(__file__).resolve().parents
    if (parent / "pyproject.toml").is_file() and (parent / "tools").is_dir()
)


def _replace_complete_toml_field_value(
    path: Path,
    *,
    text: str,
    field: str,
    replacement: str,
    expected_payload: dict[str, Any],
) -> None:
    replacement_payload = tomllib.loads(replacement)
    if set(replacement_payload) != {field}:
        raise AssertionError(f"replacement must contain exactly the field {field}")

    key = re.escape(field)
    assignment_pattern = re.compile(rf"(?m)^([ \t]*)(?:{key}|\"{key}\"|'{key}')[ \t]*=")
    assignment_starts = list(assignment_pattern.finditer(text))
    if not assignment_starts:
        raise AssertionError(f"field assignment not found in TOML document: {field}")

    line_ends: list[int] = []
    offset = 0
    for line in text.splitlines(keepends=True):
        offset += len(line)
        line_ends.append(offset)
    if not line_ends or line_ends[-1] != len(text):
        line_ends.append(len(text))
    newline_match = re.search(r"\r\n|\r|\n", text)
    newline = newline_match.group(0) if newline_match is not None else "\n"

    for assignment in assignment_starts:
        start = assignment.start()
        value_end = None
        for line_end in line_ends:
            if line_end <= start:
                continue
            try:
                tomllib.loads(text[:line_end])
            except tomllib.TOMLDecodeError:
                continue
            value_end = line_end
            break
        if value_end is None:
            continue

        original_segment = text[start:value_end]
        suffix = text[value_end:]
        indentation = assignment.group(1)
        updated_assignment = indentation + replacement.rstrip("\r\n")
        if original_segment.endswith(("\n", "\r")) or suffix:
            updated_assignment += newline
        candidate_text = text[:start] + updated_assignment + suffix
        try:
            candidate_payload = tomllib.loads(candidate_text)
        except tomllib.TOMLDecodeError:
            continue
        if candidate_payload == expected_payload:
            path.write_text(candidate_text, encoding="utf-8")
            return

    raise AssertionError(
        f"no complete assignment replacement matched the expected TOML document: {field}"
    )


def _replace_array_table_value(
    path: Path,
    *,
    table: str,
    identity: str,
    value: str,
    field: str,
    replacement: str,
) -> None:
    text = path.read_text(encoding="utf-8")
    payload = tomllib.loads(text)
    rows = payload.get(table)
    if not isinstance(rows, list):
        raise AssertionError(f"array table not found in TOML document: {table}")
    matching_rows = [
        (index, row)
        for index, row in enumerate(rows)
        if isinstance(row, dict) and row.get(identity) == value
    ]
    if len(matching_rows) != 1:
        raise AssertionError(
            f"expected one array row for {table}.{identity}={value}; found {len(matching_rows)}"
        )
    row_index, row = matching_rows[0]
    if field not in row:
        raise AssertionError(f"field not found in {table} row: {field}")

    replacement_payload = tomllib.loads(replacement)
    if set(replacement_payload) != {field}:
        raise AssertionError(f"replacement must contain exactly {table}.{field}")
    expected_payload = copy.deepcopy(payload)
    expected_payload[table][row_index][field] = replacement_payload[field]
    _replace_complete_toml_field_value(
        path,
        text=text,
        field=field,
        replacement=replacement,
        expected_payload=expected_payload,
    )


def _drop_array_row(path: Path, table: str, identity: str, value: str) -> None:
    text = path.read_text(encoding="utf-8")
    matches = list(re.finditer(rf"(?m)^\[\[{re.escape(table)}\]\]\s*$", text))
    for index in reversed(range(len(matches))):
        match = matches[index]
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        block = text[match.start() : end]
        row = tomllib.loads(block)[table][0]
        if row.get(identity) == value:
            path.write_text(text[: match.start()] + text[end:], encoding="utf-8")
            return
    raise AssertionError(f"array row not found: {table}.{identity}={value}")


def _package_contracts_by_module(
    repo: Path,
) -> dict[str, tuple[Path, dict[str, Any]]]:
    family = next(
        item
        for item in _read_toml(repo / "architecture/generated_artifacts.toml")["family"]
        if item["id"] == "architecture-package-contract-aggregates"
    )
    registered_outputs = set(family["outputs"])
    contracts: dict[str, tuple[Path, dict[str, Any]]] = {}
    for path in sorted((repo / "architecture/packages").glob("*.toml")):
        if path.relative_to(repo).as_posix() in registered_outputs:
            continue
        data = _read_toml(path)
        module = data["package"]["module"]
        if module in contracts:
            raise AssertionError(f"duplicate source package module in fixture: {module}")
        contracts[module] = (path, data)
    return contracts


def _public_surface_rows_by_module(repo: Path) -> dict[str, dict[str, Any]]:
    rows = _read_toml(repo / "architecture/public_surface/contract.toml")["package"]
    indexed: dict[str, dict[str, Any]] = {}
    for row in rows:
        module = row["module"]
        if module in indexed:
            raise AssertionError(f"duplicate public surface module in fixture: {module}")
        indexed[module] = row
    return indexed


def _public_surface_projection_fields(repo: Path) -> set[str]:
    contracts = _package_contracts_by_module(repo)
    rows = _public_surface_rows_by_module(repo)
    matched = [rows[module] for module in contracts.keys() & rows.keys()]
    if not matched:
        matched = list(rows.values())
    if not matched:
        raise AssertionError("fixture has no public surface row from which to derive fields")
    return set().union(*(set(row) - {"module"} for row in matched))


def _source_public_surface_value(data: dict[str, Any], projected_field: str) -> Any:
    if projected_field == "owner":
        return data["public_surface"]["registry_owner"]
    if projected_field == "readme":
        return data["layout"]["readme"]
    for table in ("public_surface", "layout"):
        if projected_field in data.get(table, {}):
            return data[table][projected_field]
    raise AssertionError(f"projection field has no source owner: {projected_field}")


def _different_public_surface_value(module: str, field: str, source_value: Any) -> Any:
    if type(source_value) is bool:
        return not source_value
    if type(source_value) is str:
        return f"{source_value} [fixture drift]"
    if type(source_value) is list and all(type(item) is str for item in source_value):
        replacement = list(source_value)
        marker = f"{module}.fixture-extra-entrypoint"
        while marker in replacement:
            marker += ".x"
        replacement.append(marker)
        return replacement
    raise AssertionError(
        f"cannot make a type-preserving drift for {field}: {type(source_value).__name__}"
    )


def _append_array_table_row(path: Path, table: str, values: dict[str, Any]) -> None:
    lines = [f"[[{table}]]"]
    lines.extend(
        f"{field} = {json.dumps(value, ensure_ascii=False)}" for field, value in values.items()
    )
    existing = path.read_text(encoding="utf-8")
    separator = "\n" if existing.endswith("\n") else "\n\n"
    path.write_text(existing + separator + "\n".join(lines) + "\n", encoding="utf-8")


def _write_public_surface_field(repo: Path, module: str, field: str, value: Any) -> None:
    path = repo / "architecture/public_surface/contract.toml"
    _replace_array_table_value(
        path,
        table="package",
        identity="module",
        value=module,
        field=field,
        replacement=f"{field} = {json.dumps(value, ensure_ascii=False)}",
    )


def _align_public_surface_projection_with_sources(
    repo: Path, *, preserve_unmapped_rows: bool
) -> None:
    contracts = _package_contracts_by_module(repo)
    path = repo / "architecture/public_surface/contract.toml"
    rows = _public_surface_rows_by_module(repo)
    fields = _public_surface_projection_fields(repo)
    if not preserve_unmapped_rows:
        for module in sorted(set(rows) - set(contracts)):
            _drop_array_row(path, "package", "module", module)
        rows = _public_surface_rows_by_module(repo)

    for module, (_source_path, data) in sorted(contracts.items()):
        if module not in rows:
            values = {"module": module}
            values.update({field: _source_public_surface_value(data, field) for field in fields})
            _append_array_table_row(path, "package", values)
            rows[module] = values
            continue
        for field in fields:
            _write_public_surface_field(
                repo, module, field, _source_public_surface_value(data, field)
            )


def _expected_public_surface_findings(
    repo: Path,
) -> tuple[list[tuple[str, str]], dict[str, dict[str, Any]]]:
    contracts = _package_contracts_by_module(repo)
    rows = _public_surface_rows_by_module(repo)
    fields = _public_surface_projection_fields(repo)
    expected: list[tuple[str, str]] = []
    public_path = "architecture/public_surface/contract.toml"
    source_modules = set(contracts)
    row_modules = set(rows)
    for _ in sorted(source_modules - row_modules):
        expected.append((public_path, "public surface is missing a source-derived row"))

    declared_entrypoints = {
        entry
        for _path, data in contracts.values()
        for entry in data["public_surface"].get("supported_entrypoints", [])
        if type(entry) is str and entry
    }
    unmapped: dict[str, dict[str, Any]] = {}
    for module in sorted(row_modules - source_modules):
        row = rows[module]
        expected.append((public_path, "public surface row has no complete source contract"))
        unmapped[module] = {
            "status": "not_established",
            "parent_entrypoint_declared": module in declared_entrypoints,
            "unverified_fields": sorted(field for field in row if field != "module"),
        }

    missing = object()
    for module in sorted(source_modules & row_modules):
        source_path, data = contracts[module]
        row = rows[module]
        for field in fields:
            source_value = _source_public_surface_value(data, field)
            projected_value = row.get(field, missing)
            if source_value != projected_value:
                expected.append(
                    (source_path.relative_to(repo).as_posix(), f"public_surface.{field}")
                )
    return expected, unmapped


def _assert_package_mirror_summary(
    repo: Path, summary: dict[str, Any], expected_unmapped: dict[str, dict[str, Any]]
) -> None:
    family = next(
        item
        for item in _read_toml(repo / "architecture/generated_artifacts.toml")["family"]
        if item["id"] == "architecture-package-contract-aggregates"
    )
    contracts = _package_contracts_by_module(repo)
    primary = {
        module: (path, data)
        for module, (path, data) in contracts.items()
        if data["package"].get("primary_contract") is True
    }
    expected_counts = {
        "boundaries": len(_read_toml(repo / "architecture/packages/boundaries.toml")["package"]),
        "public_surface": len(
            _read_toml(repo / "architecture/public_surface/contract.toml")["package"]
        ),
        "layout": len(_read_toml(repo / "architecture/packages/layout.toml")["package"]),
        "topology": len(_read_toml(repo / "architecture/tests/topology.toml")["package"]),
    }
    topology = _read_toml(repo / "architecture/tests/topology.toml")
    topology_names = {row["name"] for row in topology["package"]}
    exception_names = {row["name"] for row in topology["source_package_exception"]}
    source_names = {data["package"]["name"] for _, data in primary.values()}
    direct_names = source_names & topology_names
    expected_dispositions = {
        "direct": len(direct_names),
        "explicit_source_exception": len((source_names - topology_names) & exception_names),
        "nested_coverage": len(source_names - topology_names - exception_names),
    }
    assert summary["source_contract_file_count"] == len(contracts)
    assert summary["primary_source_contract_count"] == len(primary)
    assert summary["projection_row_counts"] == expected_counts
    assert summary["registered_output_count"] == len(set(family["outputs"]))
    assert summary["topology_source_dispositions"] == expected_dispositions
    assert summary["primary_source_contract_count"] == sum(expected_dispositions.values())
    assert summary["unmapped_public_surface_rows"] == expected_unmapped


def test_package_mirror_reconciles_every_source_and_preserves_declared_nested_entrypoint(
    tmp_path: Path,
) -> None:
    repo = _copy_package_mirror_fixture(tmp_path / "field-drift")
    source_contracts = _package_contracts_by_module(repo)
    initial_rows = _public_surface_rows_by_module(repo)
    initial_unmapped = set(initial_rows) - set(source_contracts)
    declared_entrypoints = {
        entry
        for _path, data in source_contracts.values()
        for entry in data["public_surface"].get("supported_entrypoints", [])
        if type(entry) is str and entry
    }
    assert "polisyos.runtime.quality" in source_contracts
    assert set(initial_rows) == set(source_contracts)
    assert initial_unmapped == set()
    assert "polisyos.runtime.quality" in declared_entrypoints

    # Establish a clean control from source-owned values rather than freezing
    # the current repository's mismatch count.
    valid_repo = _copy_package_mirror_fixture(tmp_path / "valid")
    _align_public_surface_projection_with_sources(valid_repo, preserve_unmapped_rows=False)
    valid_findings, valid_summary = phase1_3._validate_package_mirror_projection(valid_repo)
    valid_expected, valid_unmapped = _expected_public_surface_findings(valid_repo)
    assert valid_expected == []
    assert valid_findings == []
    _assert_package_mirror_summary(valid_repo, valid_summary, valid_unmapped)

    # Corrupt every field present on matched projection rows, for every source
    # module. Mutations preserve the field's type so the validator must compare
    # values, not merely reject malformed fixture syntax. The runtime child
    # entrypoint stays present beside the added sibling entrypoint.
    fields = _public_surface_projection_fields(repo)
    for module, (_source_path, data) in sorted(source_contracts.items()):
        for field in fields:
            source_value = _source_public_surface_value(data, field)
            replacement = _different_public_surface_value(module, field, source_value)
            _write_public_surface_field(repo, module, field, replacement)

    # Add an arbitrary sibling orphan with the real row shape. This verifies
    # that refusal and not_established details follow the set join rather than
    # one module-name exception.
    rows = _public_surface_rows_by_module(repo)
    used_modules = set(source_contracts) | set(rows) | declared_entrypoints
    arbitrary_orphan = "polisyos.fixture.unowned"
    while arbitrary_orphan in used_modules:
        arbitrary_orphan += ".extra"
    orphan_row = dict(rows[sorted(source_contracts)[0]])
    orphan_row["module"] = arbitrary_orphan
    _append_array_table_row(
        repo / "architecture/public_surface/contract.toml", "package", orphan_row
    )

    findings, summary = phase1_3._validate_package_mirror_projection(repo)
    expected, expected_unmapped = _expected_public_surface_findings(repo)
    observed = [(item.subject, item.message.removesuffix(" drift")) for item in findings]
    assert sorted(observed) == sorted(expected)
    assert len(findings) == len(expected)
    _assert_package_mirror_summary(repo, summary, expected_unmapped)
    for module in initial_unmapped:
        assert summary["unmapped_public_surface_rows"][module]["status"] == "not_established"
        assert summary["unmapped_public_surface_rows"][module]["parent_entrypoint_declared"] is (
            module in declared_entrypoints
        )
    assert summary["unmapped_public_surface_rows"][arbitrary_orphan]["status"] == "not_established"
    assert (
        summary["unmapped_public_surface_rows"][arbitrary_orphan]["parent_entrypoint_declared"]
        is False
    )

    expected_every_field = {
        (source_path.relative_to(repo).as_posix(), f"public_surface.{field}")
        for source_path, _data in source_contracts.values()
        for field in fields
    }
    assert expected_every_field <= set(observed)
    assert len(expected_every_field) == len(source_contracts) * len(fields)

    # The sibling test below this one separately probes missing rows; verify it
    # remains a genuine independent control with this source-derived oracle.
    missing_repo = _copy_package_mirror_fixture(tmp_path / "missing-source-row")
    _align_public_surface_projection_with_sources(missing_repo, preserve_unmapped_rows=False)
    removed_module = sorted(source_contracts)[0]
    _drop_array_row(
        missing_repo / "architecture/public_surface/contract.toml",
        "package",
        "module",
        removed_module,
    )
    missing_findings, missing_summary = phase1_3._validate_package_mirror_projection(missing_repo)
    missing_expected, missing_unmapped = _expected_public_surface_findings(missing_repo)
    assert missing_expected == [
        (
            "architecture/public_surface/contract.toml",
            "public surface is missing a source-derived row",
        )
    ]
    assert sorted(
        (item.subject, item.message.removesuffix(" drift")) for item in missing_findings
    ) == sorted(missing_expected)
    _assert_package_mirror_summary(missing_repo, missing_summary, missing_unmapped)

    expected_layout = {
        data["package"]["name"]: data["layout"]["legacy_layout_status"]
        for _path, data in source_contracts.values()
        if data["layout"].get("legacy_layout_mirror") == "architecture/packages/layout.toml"
    }
    actual_layout = {
        row["name"]: row["current_status"]
        for row in _read_toml(missing_repo / "architecture/packages/layout.toml")["package"]
    }
    assert actual_layout == expected_layout


def test_package_mirror_requires_complete_runtime_quality_source_contract(
    tmp_path: Path,
) -> None:
    repo = _copy_package_mirror_fixture(tmp_path / "missing-runtime-quality-source")
    child_path = repo / "architecture/packages/runtime-quality.toml"
    assert child_path.is_file()
    child_path.unlink()

    # A parent-level entrypoint declaration must not stand in for the nested
    # package's complete typed source contract.
    runtime_path = repo / "architecture/packages/runtime.toml"
    runtime_text = runtime_path.read_text(encoding="utf-8")
    old = 'supported_entrypoints = ["polisyos.runtime"]'
    replacement = 'supported_entrypoints = ["polisyos.runtime", "polisyos.runtime.quality"]'
    assert runtime_text.count(old) == 1
    runtime_path.write_text(runtime_text.replace(old, replacement, 1), encoding="utf-8")

    contract_findings = phase1_3._validate_package_contracts(repo)
    assert any(
        item.subject == "polisyos.runtime.quality"
        and item.message == "aggregate package has no primary package contract file"
        for item in contract_findings
    )
    findings, summary = phase1_3._validate_package_mirror_projection(repo)
    family = {
        "status": "failed",
        "errors": [item.as_dict() for item in findings],
        "unmapped_public_surface_rows": summary["unmapped_public_surface_rows"],
    }
    _assert_unmapped_public_surface_fails_closed(
        family,
        "polisyos.runtime.quality",
        parent_entrypoint_declared=True,
    )
    assert any(
        item.subject == "architecture/public_surface/contract.toml"
        and item.message == "public surface row has no complete source contract"
        for item in findings
    )


def test_runtime_quality_primary_declares_existing_ruff_ratchet() -> None:
    child = _read_toml(REPO_ROOT / "architecture/packages/runtime-quality.toml")
    static = _read_toml(REPO_ROOT / "architecture/tooling/static_analysis_overrides.toml")
    scopes = [
        item
        for item in static["override_scope"]
        if item.get("id") == "runtime-quality-ruff-ratchet"
    ]
    assert len(scopes) == 1
    scope = scopes[0]

    # Keep the existing Runtime package-tree label; matching uses the exact child path pattern.
    assert scope["package"] == "runtime"
    assert scope["owner"] == "team-runtime-quality"
    assert scope["tool"] == "ruff"
    assert scope["config"] == "ruff.generated.toml"
    assert scope["pattern"] == "src/polisyos/runtime/quality/**"
    assert scope["mode"] == "report_only"
    assert scope["sunset"] == "2026-12-31"
    assert scope["issue"] == "docs/plans/active/POLICYOS_POLICY_EVIDENCE_CAPABILITY_GRAPH_PLAN.md"

    exception = {
        "id": scope["id"],
        "owner": scope["owner"],
        "kind": "lint_ratchet",
        "reason": scope["expectation"],
        "sunset": scope["sunset"],
        "issue": scope["issue"],
        "registry": "architecture/tooling/static_analysis_overrides.toml",
    }
    assert child["exceptions"] == {
        "status": "declared",
        "owner": "team-runtime-quality",
        "registries": ["architecture/tooling/static_analysis_overrides.toml"],
    }
    assert child["exception"] == [exception]


def _replace_table_field_value(path: Path, *, table: str, field: str, value: Any) -> None:
    text = path.read_text(encoding="utf-8")
    payload = tomllib.loads(text)
    table_value = payload.get(table)
    if not isinstance(table_value, dict) or field not in table_value:
        raise AssertionError(f"field not found in TOML table: {table}.{field}")

    replacement = f"{field} = {json.dumps(value, ensure_ascii=False)}"
    replacement_payload = tomllib.loads(replacement)
    expected_payload = copy.deepcopy(payload)
    expected_payload[table][field] = replacement_payload[field]
    _replace_complete_toml_field_value(
        path,
        text=text,
        field=field,
        replacement=replacement,
        expected_payload=expected_payload,
    )


def test_replace_array_table_value_uses_complete_assignment_inside_decoy_content(
    tmp_path: Path,
) -> None:
    path = tmp_path / "contract.toml"
    path.write_text(
        "[[package]]\n"
        'module = "polisyos.target"\n'
        'notes = """\n'
        'supported_entrypoints = ["decoy"]\n'
        "[[package]]\n"
        "[not.a.table]\n"
        '"""\n'
        "supported_entrypoints = [\n"
        '  "polisyos.target.api",\n'
        '  "polisyos.target.cli",\n'
        "]\n"
        'other = "preserve-target"\n'
        "\n"
        "[[package]]\n"
        'module = "polisyos.sibling"\n'
        'supported_entrypoints = ["polisyos.sibling.api"]\n'
        'other = "preserve-sibling"\n',
        encoding="utf-8",
    )
    original = tomllib.loads(path.read_text(encoding="utf-8"))
    original_notes = original["package"][0]["notes"]

    _replace_array_table_value(
        path,
        table="package",
        identity="module",
        value="polisyos.target",
        field="supported_entrypoints",
        replacement='supported_entrypoints = ["polisyos.target.revised"]',
    )

    updated = tomllib.loads(path.read_text(encoding="utf-8"))
    assert updated["package"][0]["supported_entrypoints"] == ["polisyos.target.revised"]
    assert updated["package"][0]["notes"] == original_notes
    assert updated["package"][0]["other"] == "preserve-target"
    assert updated["package"][1] == original["package"][1]


def test_replace_table_field_value_ignores_multiline_toml_decoys(tmp_path: Path) -> None:
    path = tmp_path / "contract.toml"
    path.write_text(
        "[public_surface]\n"
        'notes = """\n'
        'facade_mode = "decoy"\n'
        "[not.a.table]\n"
        "[[package]]\n"
        '"""\n'
        'facade_mode = "source"\n'
        'other = "preserve"\n'
        "\n"
        "[other]\n"
        'facade_mode = "sibling"\n',
        encoding="utf-8",
    )
    original = tomllib.loads(path.read_text(encoding="utf-8"))

    _replace_table_field_value(
        path,
        table="public_surface",
        field="facade_mode",
        value="revised",
    )

    updated = tomllib.loads(path.read_text(encoding="utf-8"))
    assert updated["public_surface"]["facade_mode"] == "revised"
    assert updated["public_surface"]["notes"] == original["public_surface"]["notes"]
    assert updated["public_surface"]["other"] == "preserve"
    assert updated["other"] == original["other"]


def _malformed_toml_value(value: Any, mutation: str) -> Any:
    if mutation == "non-list":
        if not isinstance(value, list):
            raise AssertionError(
                f"expected a list before non-list mutation; got {type(value).__name__}"
            )
        return "not-an-array"
    if mutation == "non-string-list-member":
        if not isinstance(value, list):
            raise AssertionError(
                f"expected a list before member mutation; got {type(value).__name__}"
            )
        mutated = list(value)
        string_index = next(
            (index for index, member in enumerate(mutated) if isinstance(member, str)),
            None,
        )
        if string_index is None:
            mutated.append(7)
        else:
            mutated[string_index] = 7
        return mutated
    if mutation == "string-for-bool":
        if not isinstance(value, bool):
            raise AssertionError(
                f"expected a bool before string mutation; got {type(value).__name__}"
            )
        return str(value)
    raise AssertionError(f"unknown malformed TOML mutation: {mutation}")


def test_package_mirror_rejects_malformed_raw_typed_fields(tmp_path: Path) -> None:
    cases = (
        {
            "name": "nonlist-source-and-projection",
            "field": "supported_entrypoints",
            "mutations": {"source": "non-list", "projection": "non-list"},
        },
        {
            "name": "nonstr-list-member",
            "field": "supported_entrypoints",
            "mutations": {"source": "non-string-list-member"},
        },
        {
            "name": "nonstr-projection-list-member",
            "field": "supported_entrypoints",
            "mutations": {"projection": "non-string-list-member"},
        },
        {
            "name": "source-bool-vs-projection-string",
            "field": "major_subsystem",
            "mutations": {"source": "string-for-bool", "projection": "string-for-bool"},
        },
        {
            "name": "source-bool-vs-projection-string-opposite-side",
            "field": "major_subsystem",
            "mutations": {"projection": "string-for-bool"},
        },
    )
    for case in cases:
        repo = _copy_package_mirror_fixture(tmp_path / case["name"])
        source = repo / "architecture/packages/common.toml"
        source_payload = _read_toml(source)
        source_module = source_payload["package"]["module"]
        projection = repo / "architecture/public_surface/contract.toml"
        projection_rows = _read_toml(projection)["package"]
        matching_rows = [row for row in projection_rows if row.get("module") == source_module]
        assert len(matching_rows) == 1
        mutations = case["mutations"]
        for side, mutation in mutations.items():
            if side == "source":
                value = source_payload["public_surface"][case["field"]]
                _replace_table_field_value(
                    source,
                    table="public_surface",
                    field=case["field"],
                    value=_malformed_toml_value(value, mutation),
                )
            else:
                projection_value = matching_rows[0][case["field"]]
                mutated_value = _malformed_toml_value(projection_value, mutation)
                _replace_array_table_value(
                    projection,
                    table="package",
                    identity="module",
                    value=source_module,
                    field=case["field"],
                    replacement=(
                        f"{case['field']} = {json.dumps(mutated_value, ensure_ascii=False)}"
                    ),
                )

        findings, _ = phase1_3._validate_package_mirror_projection(repo)
        source_subject = source.relative_to(repo).as_posix()
        expected_findings = {
            (
                source_subject,
                f"public_surface.{case['field']} has malformed {side} value",
            )
            for side in mutations
        }
        observed_findings = {
            (finding.subject, finding.message)
            for finding in findings
            if finding.message.startswith("public_surface.")
        }
        assert expected_findings <= observed_findings
        assert not any(
            finding.subject == "architecture/packages/common.toml"
            and finding.message == f"public_surface.{case['field']} drift"
            for finding in findings
        )


def test_package_mirror_rejects_malformed_source_table(tmp_path: Path) -> None:
    repo = _copy_package_mirror_fixture(tmp_path / "malformed-source-table")
    source = repo / "architecture/packages/common.toml"
    source_text = source.read_text(encoding="utf-8")
    assert "[public_surface]" in source_text
    source.write_text(
        source_text.replace("[public_surface]", 'public_surface = "not-a-table"', 1),
        encoding="utf-8",
    )

    findings, _ = phase1_3._validate_package_mirror_projection(repo)
    assert any(
        finding.subject == "architecture/packages/common.toml"
        and finding.message == "public_surface has malformed source value"
        for finding in findings
    )


def test_package_mirror_cli_fails_on_real_projection_drift(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    repo = _copy_package_mirror_fixture(tmp_path / "cli-drift")
    shutil.copytree(
        PRODUCT_ROOT_FOR_TESTS / "architecture", repo / "architecture", dirs_exist_ok=True
    )
    _replace_array_table_value(
        repo / "architecture/public_surface/contract.toml",
        table="package",
        identity="module",
        value="polisyos.common",
        field="facade_mode",
        replacement='facade_mode = "wrong-mode"',
    )
    output = tmp_path / "cli-drift-report.json"
    # The package mirror CLI is the behavior under test. Its summary contains a
    # separate repository-wide Ruff liveness report, which is not meaningful for
    # this deliberately small fixture, so supply only that unrelated summary.
    monkeypatch.setattr(
        phase1_3, "_summary", lambda _repo, **_kwargs: {"generated_family_checks": {}}
    )
    exit_code = phase1_3.run_cli(
        [
            "--repo-root",
            str(repo),
            "--report",
            "package-mirrors",
            "--fail-on-package-mirror-errors",
            "--json-output",
            str(output),
        ]
    )
    assert exit_code == 1
    payload = json.loads(output.read_text(encoding="utf-8"))
    family = payload["summary"]["generated_family_checks"][
        "architecture-package-contract-aggregates"
    ]
    assert family["status"] == "failed"
    assert any(
        finding["subject"] == "architecture/packages/common.toml"
        and finding["message"] == "public_surface.facade_mode drift"
        for finding in family["errors"]
    )


def test_package_mirror_rejects_noop_command_that_keeps_failure_flag(tmp_path: Path) -> None:
    repo = _copy_package_mirror_fixture(tmp_path / "noop-command")
    registry = repo / "architecture/generated_artifacts.toml"
    text = registry.read_text(encoding="utf-8")
    family_start = text.index('id = "architecture-package-contract-aggregates"')
    command_start = text.index("check_command = [", family_start)
    command_end = text.index("\n]", command_start) + 2
    registry.write_text(
        text[:command_start]
        + 'check_command = ["echo", "--fail-on-package-mirror-errors"]'
        + text[command_end:],
        encoding="utf-8",
    )
    findings = phase1_3._validate_package_mirror_projection(repo)[0]
    assert any(
        finding.subject == "architecture/generated_artifacts.toml"
        and finding.message == "family check_command must match the canonical verifier route"
        for finding in findings
    )


def test_package_mirror_rejects_missing_extra_drift_and_uncovered_rows(tmp_path: Path) -> None:
    missing = _copy_package_mirror_fixture(tmp_path / "missing")
    _drop_array_row(
        missing / "architecture/packages/boundaries.toml", "package", "module", "polisyos.common"
    )
    findings = phase1_3._validate_package_mirrors(missing)
    assert any("missing a source-derived row" in item.message for item in findings)

    extra = _copy_package_mirror_fixture(tmp_path / "extra")
    with (extra / "architecture/packages/boundaries.toml").open("a", encoding="utf-8") as handle:
        handle.write('\n[[package]]\nmodule = "polisyos.unregistered"\n')
    findings = phase1_3._validate_package_mirrors(extra)
    assert any("no matching source declaration" in item.message for item in findings)

    drift = _copy_package_mirror_fixture(tmp_path / "drift")
    path = drift / "architecture/packages/boundaries.toml"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            'public_facade = "polisyos.common"', 'public_facade = "polisyos.wrong"', 1
        ),
        encoding="utf-8",
    )
    findings = phase1_3._validate_package_mirrors(drift)
    assert any("public_facade drift" in item.message for item in findings)

    missing_source = _copy_package_mirror_fixture(tmp_path / "missing-source")
    (missing_source / "architecture/packages/common.toml").unlink()
    findings = phase1_3._validate_package_mirrors(missing_source)
    assert any("no matching source declaration" in item.message for item in findings)

    layout = _copy_package_mirror_fixture(tmp_path / "layout")
    _drop_array_row(layout / "architecture/packages/layout.toml", "package", "name", "berl")
    findings = phase1_3._validate_package_mirrors(layout)
    assert any("package layout is missing" in item.message for item in findings)

    topology = _copy_package_mirror_fixture(tmp_path / "topology")
    path = topology / "architecture/tests/topology.toml"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            'unit_path = "tests/unit/foundry"', 'unit_path = "tests/unit/sibling"', 1
        ),
        encoding="utf-8",
    )
    findings = phase1_3._validate_package_mirrors(topology)
    assert any(
        item.subject.endswith("foundry-agent-sim-world.toml")
        and "nested unit roots are not strictly covered" in item.message
        for item in findings
    )

    source_path = _copy_package_mirror_fixture(tmp_path / "source-path")
    path = source_path / "architecture/tests/topology.toml"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            'source_path = "src/polisyos/common"',
            'source_path = "src/polisyos/sibling"',
            1,
        ),
        encoding="utf-8",
    )
    findings = phase1_3._validate_package_mirrors(source_path)
    assert any(
        item.subject.endswith("common.toml") and item.message == "test_topology.source_path drift"
        for item in findings
    )

    registry = _copy_package_mirror_fixture(tmp_path / "registry")
    path = registry / "architecture/generated_artifacts.toml"
    registry_text = path.read_text(encoding="utf-8")
    check_start = registry_text.index(
        "check_command = [", registry_text.index('id = "architecture-package-contract-aggregates"')
    )
    check_end = registry_text.index("\n]", check_start)
    check_block = registry_text[check_start:check_end]
    check_block = check_block.replace(
        "--fail-on-package-mirror-errors", "--fail-on-contract-errors", 1
    )
    path.write_text(
        registry_text[:check_start] + check_block + registry_text[check_end:], encoding="utf-8"
    )
    findings = phase1_3._validate_package_mirrors(registry)
    assert any(
        item.message == "family check_command must match the canonical verifier route"
        for item in findings
    )

    missing_output = _copy_package_mirror_fixture(tmp_path / "missing-output")
    path = missing_output / "architecture/generated_artifacts.toml"
    path.write_text(
        path.read_text(encoding="utf-8").replace('  "architecture/packages/layout.toml",\n', "", 1),
        encoding="utf-8",
    )
    findings = phase1_3._validate_package_mirrors(missing_output)
    assert any("registered outputs differ" in item.message for item in findings)


def test_package_mirror_cli_reports_malformed_family_inputs_before_source_discovery(
    tmp_path: Path, monkeypatch: Any
) -> None:
    def append_non_table(family_document: dict[str, Any]) -> None:
        family_document["family"].append(True)

    def change_family_id_type(family_document: dict[str, Any]) -> None:
        family = next(
            row
            for row in family_document["family"]
            if type(row) is dict and row.get("id") == "architecture-package-contract-aggregates"
        )
        family["id"] = True

    def change_family_container_type(family_document: dict[str, Any]) -> None:
        family_document["family"] = True

    cases = (
        (
            "non-table-row",
            append_non_table,
            "family registry row does not satisfy generated-artifact schema",
        ),
        (
            "malformed-id",
            change_family_id_type,
            "family registry row does not satisfy generated-artifact schema",
        ),
        (
            "non-array-container",
            change_family_container_type,
            "family registry rows must be an array",
        ),
    )
    original_read_toml = phase1_3._read_toml
    monkeypatch.setattr(
        phase1_3, "_summary", lambda _repo, **_kwargs: {"generated_family_checks": {}}
    )

    for case_name, mutate_family_document, expected_message in cases:
        repo = _copy_package_mirror_fixture(tmp_path / case_name)
        shutil.copytree(
            PRODUCT_ROOT_FOR_TESTS / "architecture", repo / "architecture", dirs_exist_ok=True
        )
        output = tmp_path / f"{case_name}-report.json"
        family_path = repo / "architecture" / "generated_artifacts.toml"
        family_reads = 0

        def read_with_malformed_family_input(
            path: Path,
            *,
            expected_family_path: Path = family_path,
            mutation: Any = mutate_family_document,
        ) -> dict[str, Any]:
            nonlocal family_reads
            data = original_read_toml(path)
            if path == expected_family_path:
                family_reads += 1
                mutation(data)
            return data

        monkeypatch.setattr(phase1_3, "_read_toml", read_with_malformed_family_input)
        exit_code = phase1_3.run_cli(
            [
                "--repo-root",
                str(repo),
                "--report",
                "package-mirrors",
                "--fail-on-package-mirror-errors",
                "--json-output",
                str(output),
            ]
        )

        assert exit_code == 1
        assert family_reads == 1
        payload = json.loads(output.read_text(encoding="utf-8"))
        family = payload["summary"]["generated_family_checks"][
            "architecture-package-contract-aggregates"
        ]
        assert family["status"] == "failed"
        assert any(
            finding["subject"] == "architecture/generated_artifacts.toml"
            and finding["message"] == expected_message
            for finding in family["errors"]
        )
        assert not any(
            finding["check"] == "package-contract"
            and finding["subject"]
            in {"architecture/packages/boundaries.toml", "architecture/packages/layout.toml"}
            for finding in payload["contract_errors"]
        )

        generated_output = tmp_path / f"{case_name}-generated-report.json"
        generated_exit_code = phase1_3.run_cli(
            [
                "--repo-root",
                str(repo),
                "--report",
                "generated-artifacts",
                "--fail-on-contract-errors",
                "--json-output",
                str(generated_output),
            ]
        )
        assert generated_exit_code == 1
        assert family_reads == 2
        generated_payload = json.loads(generated_output.read_text(encoding="utf-8"))
        assert any(
            finding["check"] == "generated-artifacts"
            and finding["subject"] == "architecture/generated_artifacts.toml"
            and finding["message"] == expected_message
            for finding in generated_payload["contract_errors"]
        )


def test_legacy_operability_route_join_catches_removed_route_and_preserves_phase63(
    monkeypatch: Any, capsys: Any
) -> None:
    from tools.ops_runners.release import check_operability_release_gates as phase6_3

    baseline = phase1_3.build_report(REPO_ROOT, report="runbook-coverage")
    route_join = baseline["summary"]["legacy_operability_routes"]
    by_source = route_join["by_source"]
    runbook_coverage = by_source["architecture/runbook_coverage.toml"]
    component_observability = by_source["architecture/component_observability.toml"]
    assert runbook_coverage["runbooks"] == {
        "occurrence_count": 16,
        "routed_occurrence_count": 16,
        "unrouted_occurrence_count": 0,
    }
    assert runbook_coverage["slo_files"] == {
        "occurrence_count": 13,
        "routed_occurrence_count": 13,
        "unrouted_occurrence_count": 0,
    }
    assert component_observability["slo_files"] == {
        "occurrence_count": 4,
        "routed_occurrence_count": 4,
        "unrouted_occurrence_count": 0,
    }
    runbook_occurrences = [
        item
        for item in route_join["occurrences"]
        if item["source_file"] == "architecture/runbook_coverage.toml"
        and item["field"] == "runbooks"
    ]
    legacy_slo_occurrences = [
        item
        for item in route_join["occurrences"]
        if item["source_file"] == "architecture/runbook_coverage.toml"
        and item["field"] == "slo_files"
    ]
    component_slo_occurrences = [
        item
        for item in route_join["occurrences"]
        if item["source_file"] == "architecture/component_observability.toml"
        and item["field"] == "slo_files"
    ]
    assert len(runbook_occurrences) == 16
    assert all(item["routed"] and item["active_routes"] for item in runbook_occurrences)
    assert len(legacy_slo_occurrences) == 13
    assert sum(item["routed"] for item in legacy_slo_occurrences) == 13
    assert len(component_slo_occurrences) == 4
    assert all(item["routed"] and item["active_routes"] for item in component_slo_occurrences)
    assert route_join["missing_occurrences"] == []
    schema_drift_route = next(
        item
        for item in route_join["occurrences"]
        if item["path"] == "ops/observability/slo/schema_drift.yaml"
    )
    assert schema_drift_route["active_routes"] == [
        {"component": "ddm", "owner": "team-architecture"}
    ]
    retained_route = next(
        item
        for item in route_join["occurrences"]
        if item["path"] == "docs/runbooks/retained-artifact-recovery.md"
    )
    assert retained_route["active_routes"] == [
        {"component": "data_forge", "owner": "team-data-forge"}
    ]

    phase63_before = phase6_3.build_report(repo_root=REPO_ROOT)
    index_path = REPO_ROOT / "ops/components/index.toml"
    phase1_3_read_toml = phase1_3._read_toml
    phase6_3_read_toml = phase6_3._read_toml
    remaining_data_forge_runbook_counts: list[int] = []

    def remove_tested_operability_routes(data: dict[str, Any]) -> dict[str, Any]:
        data_forge = next(item for item in data["component"] if item["id"] == "data_forge")
        data_forge["runbooks"].remove("docs/runbooks/retained-artifact-recovery.md")
        ddm = next(item for item in data["component"] if item["id"] == "ddm")
        ddm["legacy_slo_files"].remove("ops/observability/slo/schema_drift.yaml")
        remaining_data_forge_runbook_counts.append(len(data_forge["runbooks"]))
        return data

    def read_phase1_3_with_removed_route(path: Path) -> dict[str, Any]:
        data = phase1_3_read_toml(path)
        return remove_tested_operability_routes(data) if path == index_path else data

    def read_phase6_3_with_removed_route(path: Path) -> dict[str, Any]:
        data = phase6_3_read_toml(path)
        return remove_tested_operability_routes(data) if path == index_path else data

    monkeypatch.setattr(phase1_3, "_read_toml", read_phase1_3_with_removed_route)
    monkeypatch.setattr(phase6_3, "_read_toml", read_phase6_3_with_removed_route)
    phase63_after = phase6_3.build_report(repo_root=REPO_ROOT)
    assert phase63_after == phase63_before
    assert phase63_after["finding_count"] == phase63_before["finding_count"]

    exit_code = phase1_3.run_cli(
        [
            "--repo-root",
            str(REPO_ROOT),
            "--report",
            "runbook-coverage",
            "--fail-on-contract-errors",
        ]
    )
    cli_report = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert all(count == 2 for count in remaining_data_forge_runbook_counts)
    route_join_after = cli_report["summary"]["legacy_operability_routes"]
    assert [item["path"] for item in route_join_after["missing_occurrences"]] == [
        "docs/runbooks/retained-artifact-recovery.md",
        "ops/observability/slo/schema_drift.yaml",
    ]
    retained_route_after = next(
        item
        for item in route_join_after["occurrences"]
        if item["path"] == "docs/runbooks/retained-artifact-recovery.md"
    )
    assert retained_route_after["active_routes"] == []
    remaining_data_forge_routes = {
        item["path"]
        for item in route_join_after["occurrences"]
        if any(route["component"] == "data_forge" for route in item["active_routes"])
    }
    assert remaining_data_forge_routes == {
        "docs/runbooks/broken-contract-generation.md",
        "docs/runbooks/replay-or-restore.md",
    }
    route_errors = [
        item for item in cli_report["contract_errors"] if item["check"] == "operability-route"
    ]
    assert {item["subject"] for item in route_errors} == {
        "docs/runbooks/retained-artifact-recovery.md",
        "ops/observability/slo/schema_drift.yaml",
    }
    invalid_gate_dates = [
        item
        for item in cli_report["contract_errors"]
        if item["check"] == "report-only-gates"
        and item["message"] == "target_fail_closed_not_before must be a valid ISO date string"
    ]
    assert invalid_gate_dates == []


def test_legacy_operability_route_join_reads_index_named_by_contract(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    repo = _copy_package_mirror_fixture(tmp_path / "repo")
    for relative in (
        "architecture/runbook_coverage.toml",
        "architecture/component_observability.toml",
        "ops/components/index.toml",
    ):
        source = REPO_ROOT / relative
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    runbook_contract_path = repo / "architecture/runbook_coverage.toml"
    active_index_path = repo / "ops/components/index.toml"
    declared_index_path = repo / "ops/components/alternate-component-index.toml"
    shutil.copy2(active_index_path, declared_index_path)
    original_read_toml = phase1_3._read_toml
    requested_indexes: list[str] = []

    def read_with_alternate_active_index(path: Path) -> dict[str, Any]:
        if path == runbook_contract_path:
            contract = original_read_toml(path)
            contract["runbook_coverage"]["component_index"] = (
                "ops/components/alternate-component-index.toml"
            )
            return contract
        if path == declared_index_path:
            requested_indexes.append(path.relative_to(repo).as_posix())
            index = original_read_toml(active_index_path)
            data_forge = next(item for item in index["component"] if item["id"] == "data_forge")
            data_forge["runbooks"].remove("docs/runbooks/retained-artifact-recovery.md")
            return index
        return original_read_toml(path)

    monkeypatch.setattr(phase1_3, "_read_toml", read_with_alternate_active_index)
    monkeypatch.setattr(phase1_3, "_validate_report_only_gates", lambda _repo: [])
    monkeypatch.setattr(phase1_3, "_summary", lambda _repo, **_kwargs: {})
    report = phase1_3.build_report(repo, report="runbook-coverage")
    route_join = report["summary"]["legacy_operability_routes"]
    assert requested_indexes == ["ops/components/alternate-component-index.toml"]
    assert [item["path"] for item in route_join["missing_occurrences"]] == [
        "docs/runbooks/retained-artifact-recovery.md"
    ]
    retained_route = next(
        item
        for item in route_join["occurrences"]
        if item["path"] == "docs/runbooks/retained-artifact-recovery.md"
    )
    assert retained_route["active_routes"] == []


def test_legacy_operability_route_rejects_nul_in_declared_index_path(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    repo = tmp_path / "repo"
    for relative in (
        "architecture/generated_artifacts.toml",
        "architecture/runbook_coverage.toml",
        "architecture/component_observability.toml",
        "ops/components/index.toml",
    ):
        source = PRODUCT_ROOT_FOR_TESTS / relative
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)

    runbook_path = repo / "architecture/runbook_coverage.toml"
    runbook_text = runbook_path.read_text(encoding="utf-8")
    old_index = 'component_index = "ops/components/index.toml"'
    assert old_index in runbook_text
    runbook_path.write_text(
        runbook_text.replace(old_index, 'component_index = "\\u0000"', 1),
        encoding="utf-8",
    )
    monkeypatch.setattr(phase1_3, "_validate_list_contract", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(phase1_3, "_validate_report_only_gates", lambda _repo: [])
    monkeypatch.setattr(phase1_3, "_summary", lambda _repo, **_kwargs: {})
    output = tmp_path / "nul-index-report.json"
    exit_code = phase1_3.run_cli(
        [
            "--repo-root",
            str(repo),
            "--report",
            "runbook-coverage",
            "--fail-on-contract-errors",
            "--json-output",
            str(output),
        ]
    )
    assert exit_code == 1
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert any(
        item["check"] == "operability-route"
        and item["subject"] == "architecture/runbook_coverage.toml"
        and item["message"] == "runbook coverage component_index must not contain NUL"
        for item in payload["contract_errors"]
    )
    route_summary = payload["summary"]["legacy_operability_routes"]
    assert route_summary["route_index_available"] is False
    assert route_summary["missing_occurrences"] == []
    assert len(route_summary["unresolved_occurrences"]) == route_summary["occurrence_count"]


def _copy_legacy_operability_inputs(repo: Path) -> None:
    for relative in (
        "architecture/generated_artifacts.toml",
        "architecture/runbook_coverage.toml",
        "architecture/component_observability.toml",
        "ops/components/index.toml",
    ):
        source = PRODUCT_ROOT_FOR_TESTS / relative
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


def _run_legacy_operability_report(
    repo: Path,
    output: Path,
    monkeypatch: Any,
) -> tuple[int, dict[str, Any]]:
    monkeypatch.setattr(phase1_3, "_validate_list_contract", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(phase1_3, "_validate_report_only_gates", lambda _repo: [])
    monkeypatch.setattr(phase1_3, "_summary", lambda _repo, **_kwargs: {})
    exit_code = phase1_3.run_cli(
        [
            "--repo-root",
            str(repo),
            "--report",
            "runbook-coverage",
            "--fail-on-contract-errors",
            "--json-output",
            str(output),
        ]
    )
    return exit_code, json.loads(output.read_text(encoding="utf-8"))


def _set_declared_component_index(repo: Path, relative_path: str) -> None:
    runbook_path = repo / "architecture/runbook_coverage.toml"
    runbook_text = runbook_path.read_text(encoding="utf-8")
    old_index = 'component_index = "ops/components/index.toml"'
    assert old_index in runbook_text
    runbook_path.write_text(
        runbook_text.replace(old_index, f'component_index = "{relative_path}"', 1),
        encoding="utf-8",
    )


def _route_for_path(summary: dict[str, Any], path: str) -> dict[str, Any]:
    return next(item for item in summary["occurrences"] if item["path"] == path)


def test_legacy_operability_route_accepts_in_root_symlink_and_consumes_its_route(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    repo = tmp_path / "repo"
    _copy_legacy_operability_inputs(repo)
    declared_index = repo / "ops/components/declared.toml"
    in_root_index = repo / "ops/components/in-root-index.toml"
    in_root_index.parent.mkdir(parents=True, exist_ok=True)
    in_root_index.write_text(
        'component = [{ id = "probe-component", owner = "probe-owner", '
        'runbooks = ["docs/runbooks/replay-or-restore.md"], '
        'slo_file = "ops/components/probe/slo.yaml", legacy_slo_files = [] }]\n',
        encoding="utf-8",
    )
    declared_index.symlink_to(in_root_index)
    _set_declared_component_index(repo, "ops/components/declared.toml")

    _exit_code, payload = _run_legacy_operability_report(
        repo, tmp_path / "in-root-symlink-report.json", monkeypatch
    )
    summary = payload["summary"]["legacy_operability_routes"]
    occurrence = _route_for_path(summary, "docs/runbooks/replay-or-restore.md")

    assert summary.get("route_index_available", True) is True
    assert occurrence["routed"] is True
    assert occurrence["active_routes"] == [{"component": "probe-component", "owner": "probe-owner"}]


def test_legacy_operability_route_external_symlink_keeps_basis_unresolved(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    repo = tmp_path / "repo"
    outside = tmp_path / "outside-index.toml"
    _copy_legacy_operability_inputs(repo)
    declared_index = repo / "ops/components/declared.toml"
    in_root_index = repo / "ops/components/in-root-index.toml"
    in_root_index.parent.mkdir(parents=True, exist_ok=True)
    in_root_index.write_text(
        'component = [{ id = "inside-component", owner = "inside-owner", '
        'runbooks = ["docs/runbooks/broken-contract-generation.md"], '
        'slo_file = "ops/components/inside/slo.yaml", legacy_slo_files = [] }]\n',
        encoding="utf-8",
    )
    outside.write_text(
        'component = [{ id = "outside-component", owner = "outside-owner", '
        'runbooks = ["docs/runbooks/replay-or-restore.md"], '
        'slo_file = "ops/components/outside/slo.yaml", legacy_slo_files = [] }]\n',
        encoding="utf-8",
    )
    declared_index.symlink_to(in_root_index)
    _set_declared_component_index(repo, "ops/components/declared.toml")

    _inside_exit, inside_payload = _run_legacy_operability_report(
        repo, tmp_path / "inside-symlink-report.json", monkeypatch
    )
    inside_summary = inside_payload["summary"]["legacy_operability_routes"]
    inside_occurrence = _route_for_path(inside_summary, "docs/runbooks/replay-or-restore.md")
    assert inside_occurrence["routed"] is False

    declared_index.unlink()
    declared_index.symlink_to(outside)
    _outside_exit, outside_payload = _run_legacy_operability_report(
        repo, tmp_path / "outside-symlink-report.json", monkeypatch
    )
    summary = outside_payload["summary"]["legacy_operability_routes"]
    occurrence = _route_for_path(summary, "docs/runbooks/replay-or-restore.md")

    assert outside.resolve().is_relative_to(repo.resolve()) is False
    assert occurrence["routed"] is None
    assert occurrence["active_routes"] is None
    assert any(
        item["message"] == "declared active component index resolves outside repository root"
        for item in outside_payload["contract_errors"]
    )
    assert summary["route_index_available"] is False
    assert summary["missing_occurrences"] == []
    assert len(summary["unresolved_occurrences"]) == summary["occurrence_count"]


def test_legacy_operability_route_reads_resolved_target_after_link_retarget(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    repo = tmp_path / "repo"
    outside = tmp_path / "outside-index.toml"
    _copy_legacy_operability_inputs(repo)
    declared_index = repo / "ops/components/declared.toml"
    in_root_index = repo / "ops/components/in-root-index.toml"
    in_root_index.parent.mkdir(parents=True, exist_ok=True)
    in_root_index.write_text(
        'component = [{ id = "admitted-component", owner = "admitted-owner", '
        'runbooks = ["docs/runbooks/replay-or-restore.md"], '
        'slo_file = "ops/components/admitted/slo.yaml", legacy_slo_files = [] }]\n',
        encoding="utf-8",
    )
    outside.write_text(
        'component = [{ id = "retargeted-component", owner = "retargeted-owner", '
        'runbooks = ["docs/runbooks/replay-or-restore.md"], '
        'slo_file = "ops/components/retargeted/slo.yaml", legacy_slo_files = [] }]\n',
        encoding="utf-8",
    )
    declared_index.symlink_to(in_root_index)
    _set_declared_component_index(repo, "ops/components/declared.toml")

    original_resolver = phase1_3.resolve_admitted_path

    def retarget_after_resolution(path: Path, root: Path) -> Path:
        resolved = original_resolver(path, root)
        if path == declared_index:
            declared_index.unlink()
            declared_index.symlink_to(outside)
        return resolved

    monkeypatch.setattr(phase1_3, "resolve_admitted_path", retarget_after_resolution)
    _exit_code, payload = _run_legacy_operability_report(
        repo, tmp_path / "retargeted-symlink-report.json", monkeypatch
    )
    summary = payload["summary"]["legacy_operability_routes"]
    occurrence = _route_for_path(summary, "docs/runbooks/replay-or-restore.md")

    assert summary.get("route_index_available", True) is True
    assert occurrence["routed"] is True
    assert occurrence["active_routes"] == [
        {"component": "admitted-component", "owner": "admitted-owner"}
    ]


@pytest.mark.parametrize(
    ("source_kind", "expected_message"),
    [
        ("directory", "declared active component index is not a regular file"),
        ("toml", "declared active component index is not valid TOML"),
        ("utf8", "declared active component index is not valid UTF-8"),
        ("missing", "declared active component index file is missing"),
        ("permission", "declared active component index is not readable"),
        ("symlink-loop", "declared active component index could not be inspected"),
        ("missing-component", "active component registry must contain a component array"),
        ("wrong-component", "active component registry must contain a component array"),
        ("malformed-sibling", "active component registry row must be a table"),
        ("missing-id", "active route row must declare a string component id"),
        ("wrong-id", "active route row must declare a string component id"),
        ("empty-id", "active route row must declare a string component id"),
        ("missing-owner", "active route row must declare a string owner"),
        ("wrong-owner", "active route row must declare a string owner"),
        ("empty-owner", "active route row must declare a string owner"),
        ("missing-runbooks", "active route row must declare `runbooks` an array"),
        ("missing-slo-file", "active route row must declare `slo_file` a string"),
        ("empty-runbooks", "active route field `runbooks` must be a nonempty array"),
        ("wrong-runbooks", "active route field `runbooks` must be an array"),
        ("wrong-runbook-member", "active route field `runbooks` must contain nonempty strings"),
        ("wrong-slo-file", "active route field `slo_file` must be a nonempty string"),
        ("empty-slo-file", "active route field `slo_file` must be a nonempty string"),
        ("wrong-legacy-slo-files", "active route field `legacy_slo_files` must be an array"),
        (
            "wrong-legacy-slo-member",
            "active route field `legacy_slo_files` must contain nonempty strings",
        ),
    ],
)
def test_legacy_operability_route_declared_index_admission_failures_are_typed(
    tmp_path: Path,
    monkeypatch: Any,
    source_kind: str,
    expected_message: str,
) -> None:
    repo = tmp_path / source_kind
    for relative in (
        "architecture/generated_artifacts.toml",
        "architecture/runbook_coverage.toml",
        "architecture/component_observability.toml",
        "ops/components/index.toml",
    ):
        source = PRODUCT_ROOT_FOR_TESTS / relative
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)

    runbook_path = repo / "architecture/runbook_coverage.toml"
    runbook_text = runbook_path.read_text(encoding="utf-8")
    old_index = 'component_index = "ops/components/index.toml"'
    assert old_index in runbook_text
    declared_path = "ops/components/declared-component-index.toml"
    runbook_path.write_text(
        runbook_text.replace(old_index, f'component_index = "{declared_path}"', 1),
        encoding="utf-8",
    )
    declared_index = repo / declared_path
    declared_index.parent.mkdir(parents=True, exist_ok=True)
    if source_kind == "directory":
        declared_index.mkdir()
    elif source_kind == "toml":
        declared_index.write_text("component = [\n", encoding="utf-8")
    elif source_kind == "utf8":
        declared_index.write_bytes(b"\xffnot-utf8")
    elif source_kind == "permission":
        shutil.copy2(PRODUCT_ROOT_FOR_TESTS / "ops/components/index.toml", declared_index)
        declared_index.chmod(0)
        try:
            declared_index.read_text(encoding="utf-8")
        except PermissionError:
            pass
        else:
            declared_index.chmod(0o600)
            pytest.skip("filesystem permissions do not deny reads for this test process")
    elif source_kind == "symlink-loop":
        loop_target = declared_index.with_name("declared-component-index-loop.toml")
        declared_index.symlink_to(loop_target)
        loop_target.symlink_to(declared_index)
    elif source_kind == "missing-component":
        declared_index.write_text("other = []\n", encoding="utf-8")
    elif source_kind == "wrong-component":
        declared_index.write_text("component = 7\n", encoding="utf-8")
    elif source_kind == "malformed-sibling":
        declared_index.write_text(
            'component = [{ id = "data_forge", owner = "team-data-forge", '
            'runbooks = ["docs/runbooks/retained-artifact-recovery.md"], '
            'slo_file = "ops/components/data_forge/slo.yaml" }, false]\n',
            encoding="utf-8",
        )
    elif source_kind == "missing-id":
        declared_index.write_text(
            'component = [{ owner = "team-data-forge", '
            'runbooks = ["docs/runbooks/retained-artifact-recovery.md"], '
            'slo_file = "ops/components/data_forge/slo.yaml" }]\n',
            encoding="utf-8",
        )
    elif source_kind == "wrong-id":
        declared_index.write_text(
            'component = [{ id = 7, owner = "team-data-forge", '
            'runbooks = ["docs/runbooks/retained-artifact-recovery.md"], '
            'slo_file = "ops/components/data_forge/slo.yaml" }]\n',
            encoding="utf-8",
        )
    elif source_kind == "empty-id":
        declared_index.write_text(
            'component = [{ id = "", owner = "team-data-forge", '
            'runbooks = ["docs/runbooks/retained-artifact-recovery.md"], '
            'slo_file = "ops/components/data_forge/slo.yaml" }]\n',
            encoding="utf-8",
        )
    elif source_kind == "missing-owner":
        declared_index.write_text(
            'component = [{ id = "data_forge", '
            'runbooks = ["docs/runbooks/retained-artifact-recovery.md"], '
            'slo_file = "ops/components/data_forge/slo.yaml" }]\n',
            encoding="utf-8",
        )
    elif source_kind == "wrong-owner":
        declared_index.write_text(
            'component = [{ id = "data_forge", owner = 7, '
            'runbooks = ["docs/runbooks/retained-artifact-recovery.md"], '
            'slo_file = "ops/components/data_forge/slo.yaml" }]\n',
            encoding="utf-8",
        )
    elif source_kind == "empty-owner":
        declared_index.write_text(
            'component = [{ id = "data_forge", owner = "", '
            'runbooks = ["docs/runbooks/retained-artifact-recovery.md"], '
            'slo_file = "ops/components/data_forge/slo.yaml" }]\n',
            encoding="utf-8",
        )
    elif source_kind == "missing-runbooks":
        declared_index.write_text(
            'component = [{ id = "data_forge", owner = "team-data-forge", '
            'slo_file = "ops/components/data_forge/slo.yaml" }]\n',
            encoding="utf-8",
        )
    elif source_kind == "missing-slo-file":
        declared_index.write_text(
            'component = [{ id = "data_forge", owner = "team-data-forge", '
            'runbooks = ["docs/runbooks/retained-artifact-recovery.md"] }]\n',
            encoding="utf-8",
        )
    elif source_kind == "empty-runbooks":
        declared_index.write_text(
            'component = [{ id = "data_forge", owner = "team-data-forge", '
            'runbooks = [], slo_file = "ops/components/data_forge/slo.yaml" }]\n',
            encoding="utf-8",
        )
    elif source_kind == "wrong-runbooks":
        declared_index.write_text(
            'component = [{ id = "data_forge", owner = "team-data-forge", '
            'runbooks = "not-an-array", slo_file = "ops/components/data_forge/slo.yaml" }]\n',
            encoding="utf-8",
        )
    elif source_kind == "wrong-runbook-member":
        declared_index.write_text(
            'component = [{ id = "data_forge", owner = "team-data-forge", '
            'runbooks = [false], slo_file = "ops/components/data_forge/slo.yaml" }]\n',
            encoding="utf-8",
        )
    elif source_kind in {"wrong-slo-file", "empty-slo-file"}:
        slo_file = "7" if source_kind == "wrong-slo-file" else '""'
        declared_index.write_text(
            'component = [{ id = "data_forge", owner = "team-data-forge", '
            'runbooks = ["docs/runbooks/retained-artifact-recovery.md"], '
            f"slo_file = {slo_file}" + " }]\n",
            encoding="utf-8",
        )
    elif source_kind == "wrong-legacy-slo-files":
        declared_index.write_text(
            'component = [{ id = "data_forge", owner = "team-data-forge", '
            'runbooks = ["docs/runbooks/retained-artifact-recovery.md"], '
            'slo_file = "ops/components/data_forge/slo.yaml", legacy_slo_files = "bad" }]\n',
            encoding="utf-8",
        )
    elif source_kind == "wrong-legacy-slo-member":
        declared_index.write_text(
            'component = [{ id = "data_forge", owner = "team-data-forge", '
            'runbooks = ["docs/runbooks/retained-artifact-recovery.md"], '
            'slo_file = "ops/components/data_forge/slo.yaml", legacy_slo_files = [7] }]\n',
            encoding="utf-8",
        )
    elif source_kind != "missing":
        raise AssertionError(f"unknown source kind: {source_kind}")

    monkeypatch.setattr(phase1_3, "_validate_list_contract", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(phase1_3, "_validate_report_only_gates", lambda _repo: [])
    monkeypatch.setattr(phase1_3, "_summary", lambda _repo, **_kwargs: {})
    output = tmp_path / f"{source_kind}-report.json"
    exit_code = phase1_3.run_cli(
        [
            "--repo-root",
            str(repo),
            "--report",
            "runbook-coverage",
            "--fail-on-contract-errors",
            "--json-output",
            str(output),
        ]
    )
    assert exit_code == 1
    payload = json.loads(output.read_text(encoding="utf-8"))
    errors = [
        item
        for item in payload["contract_errors"]
        if item["check"] == "operability-route"
        and item["subject"] == declared_path
        and item["message"] == expected_message
    ]
    assert len(errors) == 1
    route_summary = payload["summary"]["legacy_operability_routes"]
    assert route_summary["route_index_available"] is False
    assert route_summary["missing_occurrences"] == []
    assert len(route_summary["unresolved_occurrences"]) == route_summary["occurrence_count"]
