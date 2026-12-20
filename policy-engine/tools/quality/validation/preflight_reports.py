"""Check published baselines, compare public surfaces and generate the decomposition blueprint."""

from __future__ import annotations

import ast
import json
import math
import tomllib
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tools.lib.fs import atomic_write_json, atomic_write_text
from tools.quality.validation.preflight_dynamic_registry import (
    _toml_array,
    _toml_quote,
)

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight
    from tools.quality.validation.decomposition_preflight_import_graph_inputs import (
        _ImportSourceSnapshot,
    )


def render_lazy_toml(import_graph: Mapping[str, Any]) -> str:
    lines = [
        "[lazy_imports]",
        "version = 1",
        'status = "fail_closed"',
        'owner = "team-architecture"',
        'phase = "3A"',
        'notes = "Registered deferred SCCs are retained; new full-graph SCCs and source-resolved module-eager cycles fail the gate, as does source-known not-established module-time dispatch."',
        "",
    ]
    for cycle in import_graph.get("cycles", []):
        modules = [str(module) for module in cycle["modules"]]
        lines.extend(
            [
                "[[allowed_cycle]]",
                f"id = {_toml_quote(str(cycle['id']))}",
                f"modules = {_toml_array(modules)}",
                'reason = "Pre-existing lazy import cycle captured before scientist/foundry decomposition."',
                "",
            ]
        )
    return "\n".join(lines)


def validate_import_cycles(
    *, source_snapshot: _ImportSourceSnapshot | None = None, repo_root: Path | None = None
) -> list[preflight.Finding]:
    """Check the selected source graph against the same repository's cycle registry."""
    from tools.quality.validation import decomposition_preflight as preflight

    if repo_root is not None:
        repo_root = repo_root.resolve()
    if source_snapshot is not None:
        if repo_root is not None and source_snapshot.repo_root != repo_root:
            raise ValueError("import source snapshot does not belong to the selected repository")
        repo_root = source_snapshot.repo_root
    registry_path = (
        preflight.LAZY_IMPORTS_PATH
        if repo_root is None
        else repo_root / "architecture" / "imports" / "lazy.toml"
    )
    findings: list[preflight.Finding] = []
    if not registry_path.exists():
        findings.append(
            preflight.Finding(
                "import_cycles_gate",
                "lazy import registry is missing",
                preflight._diagnostic_path(registry_path, repo_root=repo_root),
            )
        )
    else:
        data = tomllib.loads(registry_path.read_text(encoding="utf-8"))
        allowed = {tuple(sorted(entry["modules"])) for entry in data.get("allowed_cycle", [])}
        snapshot = source_snapshot or preflight._shared_import_source_snapshot(repo_root=repo_root)
        full_graph = preflight.collect_import_graph(source_snapshot=snapshot, allow_incomplete=True)
        eager_graph = preflight.collect_import_graph(
            runtime_only=True, source_snapshot=snapshot, allow_incomplete=True
        )
        full_cycles = {tuple(sorted(cycle["modules"])) for cycle in full_graph.get("cycles", [])}
        eager_cycles = {tuple(sorted(cycle["modules"])) for cycle in eager_graph.get("cycles", [])}

        for cycle in sorted(full_cycles - allowed):
            message = (
                "new module-eager import cycle"
                if cycle in eager_cycles
                else "new import cycle without deferred-cycle registration"
            )
            findings.append(preflight.Finding("import_cycles_gate", message, ", ".join(cycle)))
        allowed_components = {frozenset(cycle) for cycle in allowed}
        for cycle in sorted(eager_cycles):
            eager_component = frozenset(cycle)
            if any(eager_component <= registered for registered in allowed_components):
                findings.append(
                    preflight.Finding(
                        "import_cycles_gate",
                        "registered deferred-cycle signature contains a module-eager cycle",
                        ", ".join(cycle),
                    )
                )
        for dispatch in eager_graph["dispatch_resolution"]["unresolved"]:
            findings.append(
                preflight.Finding(
                    "import_cycles_gate",
                    "module-time source-known dispatch is not established",
                    (
                        f"{dispatch['source_path']}:{dispatch['line']}:{dispatch['column']} "
                        f"{dispatch['expression']} [{dispatch['reason']}]"
                    ),
                )
            )
        for error in preflight._import_source_errors(snapshot):
            findings.append(
                preflight.Finding(
                    "import_cycles_gate",
                    "selected source input is incomplete",
                    (
                        f"{error.get('path')} [{error.get('outcome')}] "
                        f"{error.get('error_type', '')}: {error.get('error', '')}"
                    ).strip(),
                )
            )
    return findings


def validate_public_surface_snapshot() -> list[preflight.Finding]:
    from tools.quality.validation import decomposition_preflight as preflight

    return _compare_json_snapshot(
        "public_surface_snapshot_gate",
        preflight.PUBLIC_SURFACE_BASELINE_PATH,
        preflight.collect_public_surface_snapshot(),
        ignore_keys={"generated_at"},
        normalizer=_normalize_public_surface_snapshot,
        drift_detail=_public_surface_snapshot_drift_detail,
    )


def validate_schema_diff() -> list[preflight.Finding]:
    from tools.quality.validation import decomposition_preflight as preflight

    baseline = json.loads(preflight.SCHEMA_BASELINE_PATH.read_text(encoding="utf-8"))
    current = preflight.collect_schema_baseline()
    if _normalize_snapshot(baseline, {"generated_at"}) == _normalize_snapshot(
        current, {"generated_at"}
    ):
        return []
    allowed_fqns = set(_blueprint_source_and_targets())
    findings: list[preflight.Finding] = []
    baseline_schemas = {entry["path"]: entry for entry in baseline.get("schemas", [])}
    for entry in current.get("schemas", []):
        old = baseline_schemas.get(entry["path"])
        if old is None:
            findings.append(
                preflight.Finding("schema_diff_gate", "new schema baseline path", entry["path"])
            )
            continue
        added = set(entry.get("defs_keys", [])) - set(old.get("defs_keys", []))
        removed = set(old.get("defs_keys", [])) - set(entry.get("defs_keys", []))
        unexpected = [key for key in sorted(added | removed) if key not in allowed_fqns]
        if unexpected:
            findings.append(
                preflight.Finding(
                    "schema_diff_gate",
                    "unexpected schema definition diff",
                    ", ".join(unexpected[:20]),
                )
            )
        elif entry.get("sha256") != old.get("sha256"):
            findings.append(
                preflight.Finding(
                    "schema_diff_gate",
                    "schema hash changed without definition-key drift",
                    str(entry["path"]),
                )
            )
    return findings


def _blueprint_source_and_targets() -> list[str]:
    from tools.quality.validation import decomposition_preflight as preflight

    return [str(item["source_fqn"]) for item in preflight.collect_move_map()] + [
        str(item["target_fqn"]) for item in preflight.collect_move_map()
    ]


def validate_reexport_shim_shapes(*, repo_root: Path | None = None) -> list[preflight.Finding]:
    """Validate Python re-export shims selected by the repository's manifest."""
    from tools.quality.validation import decomposition_preflight as preflight

    findings: list[preflight.Finding] = []
    root = preflight.REPO_ROOT if repo_root is None else repo_root.resolve()
    shims_path = root / "architecture" / "shims.toml"
    if not shims_path.exists():
        return findings
    data = tomllib.loads(shims_path.read_text(encoding="utf-8"))
    for shim in data.get("shim", []):
        if shim.get("type") != "python_reexport":
            continue
        source_path = preflight._shim_source_python_path(root / str(shim.get("source_path", "")))
        if repo_root is not None and not source_path.resolve().is_relative_to(root):
            findings.append(
                preflight.Finding(
                    "reexport_shim_shape_gate",
                    "shim source is outside the selected repository",
                    str(shim.get("source_path", "")),
                )
            )
            continue
        tree = preflight._parse_python(source_path)
        if tree is None:
            findings.append(
                preflight.Finding(
                    "reexport_shim_shape_gate", "shim source is not parseable", str(source_path)
                )
            )
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names):
                findings.append(
                    preflight.Finding(
                        "reexport_shim_shape_gate",
                        "python re-export shim uses star import",
                        f"{preflight._rel(source_path, repo_root=root)}:{node.lineno}",
                    )
                )
    return findings


def validate_import_time_regression(
    threshold: float = 0.15, *, live: bool = False
) -> list[preflight.Finding]:
    from tools.quality.validation import decomposition_preflight as preflight

    if not live:
        return []

    gate = "import_time_regression_gate"
    limits: dict[str, tuple[float, float]] = {}
    try:
        if type(threshold) not in (int, float) or not math.isfinite(threshold) or threshold < 0:
            raise ValueError("regression threshold must be finite and nonnegative")
        baseline = json.loads(preflight.IMPORT_TIME_BASELINE_PATH.read_text(encoding="utf-8"))
        for package in ("polisyos.scientist", "polisyos.foundry"):
            median_wall_ms = baseline[package]["median_wall_ms"]
            if (
                type(median_wall_ms) not in (int, float)
                or not math.isfinite(median_wall_ms)
                or median_wall_ms <= 0
            ):
                raise ValueError(f"{package}: baseline median must be finite and positive")
            old = float(median_wall_ms)
            limit = old * (1.0 + threshold)
            if not math.isfinite(limit):
                raise ValueError(f"{package}: import-time limit must be finite")
            limits[package] = (old, limit)
    except (KeyError, OSError, OverflowError, TypeError, ValueError) as error:
        return [preflight.Finding(gate, "import-time budget is invalid", str(error))]

    try:
        current = preflight.measure_import_time(runs=3)
    except (OSError, RuntimeError) as error:
        return [preflight.Finding(gate, "import-time measurement unavailable", str(error))]

    findings: list[preflight.Finding] = []
    for package, (old, limit) in limits.items():
        new = float(current[package]["median_wall_ms"])
        if new > limit:
            findings.append(
                preflight.Finding(
                    gate,
                    "import-time median regressed",
                    f"{package}: baseline={old:.3f}ms current={new:.3f}ms",
                )
            )
    return findings


def _compare_json_snapshot(
    gate: str,
    baseline_path: Path,
    current: Mapping[str, Any],
    *,
    ignore_keys: set[str],
    normalizer: Callable[[Any], Any] | None = None,
    drift_detail: Callable[[Any, Any], str] | None = None,
) -> list[preflight.Finding]:
    from tools.quality.validation import decomposition_preflight as preflight

    if not baseline_path.exists():
        return [
            preflight.Finding(gate, "baseline snapshot is missing", preflight._rel(baseline_path))
        ]
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    baseline_value = baseline if normalizer is None else normalizer(baseline)
    current_value = current if normalizer is None else normalizer(current)
    compared_baseline = _normalize_snapshot(baseline_value, ignore_keys)
    compared_current = _normalize_snapshot(current_value, ignore_keys)
    if compared_baseline != compared_current:
        detail = preflight._rel(baseline_path)
        if drift_detail is not None:
            summary = drift_detail(compared_baseline, compared_current)
            if summary:
                detail = f"{detail}; {summary}"
        return [preflight.Finding(gate, "snapshot drift detected", detail)]
    return []


def _normalize_snapshot(value: Any, ignore_keys: set[str]) -> Any:
    if isinstance(value, dict):
        return {
            key: _normalize_snapshot(item, ignore_keys)
            for key, item in sorted(value.items())
            if key not in ignore_keys
        }
    if isinstance(value, list):
        return [_normalize_snapshot(item, ignore_keys) for item in value]
    return value


def _is_public_surface_object_record(value: Any) -> bool:
    """Return whether a v1 object row has the collector's source-coordinate shape."""
    if not isinstance(value, dict):
        return False
    line = value.get("line")
    if not isinstance(line, int) or isinstance(line, bool) or line <= 0:
        return False
    if not isinstance(value.get("name"), str) or not isinstance(value.get("fqn"), str):
        return False
    if value.get("kind") == "class":
        return isinstance(value.get("bases"), list) and isinstance(value.get("pydantic"), bool)
    return value.get("kind") in {"function", "async_function"} and isinstance(
        value.get("signature"), str
    )


def _normalize_public_surface_snapshot(value: Any) -> Any:
    """Drop only the v1 object-row source coordinate before snapshot comparison."""
    normalized = _normalize_snapshot(value, set())
    if not isinstance(normalized, dict):
        return normalized
    schema_version = normalized.get("version")
    if type(schema_version) is not int or schema_version != 1:
        return normalized
    packages = normalized.get("packages")
    if not isinstance(packages, list):
        return normalized
    for package in packages:
        if not isinstance(package, dict):
            continue
        modules = package.get("modules")
        if not isinstance(modules, list):
            continue
        for module in modules:
            if not isinstance(module, dict):
                continue
            objects = module.get("objects")
            if not isinstance(objects, list):
                continue
            for object_record in objects:
                if _is_public_surface_object_record(object_record):
                    object_record.pop("line")
    return normalized


def _public_surface_snapshot_drift_detail(baseline: Any, current: Any) -> str:
    """Describe public surface changes without changing the fail-closed comparison."""
    objects_by_fqn: list[dict[str, Mapping[str, Any]]] = []
    modules_by_name: list[dict[str, Mapping[str, Any]]] = []
    for snapshot in (baseline, current):
        objects: dict[str, Mapping[str, Any]] = {}
        modules: dict[str, Mapping[str, Any]] = {}
        packages = snapshot.get("packages", []) if isinstance(snapshot, Mapping) else []
        if isinstance(packages, list):
            for package in packages:
                if not isinstance(package, Mapping):
                    continue
                package_name = package.get("package")
                package_modules = package.get("modules", [])
                if not isinstance(package_modules, list):
                    continue
                for module in package_modules:
                    if not isinstance(module, Mapping):
                        continue
                    module_name = module.get("module")
                    if isinstance(module_name, str):
                        modules[module_name] = {
                            "package": package_name,
                            "source_file": module.get("source_file"),
                            "__all__": module.get("__all__"),
                        }
                    module_objects = module.get("objects", [])
                    if not isinstance(module_objects, list):
                        continue
                    for record in module_objects:
                        if isinstance(record, Mapping) and isinstance(record.get("fqn"), str):
                            objects[str(record["fqn"])] = record
        objects_by_fqn.append(objects)
        modules_by_name.append(modules)

    before_objects, after_objects = objects_by_fqn
    before_modules, after_modules = modules_by_name
    added_objects = sorted(after_objects.keys() - before_objects.keys())
    removed_objects = sorted(before_objects.keys() - after_objects.keys())
    changed_objects = sorted(
        fqn
        for fqn in before_objects.keys() & after_objects.keys()
        if before_objects[fqn] != after_objects[fqn]
    )
    changed_fields = {
        fqn: sorted(
            key
            for key in before_objects[fqn].keys() | after_objects[fqn].keys()
            if before_objects[fqn].get(key) != after_objects[fqn].get(key)
        )
        for fqn in changed_objects
    }
    added_modules = sorted(after_modules.keys() - before_modules.keys())
    removed_modules = sorted(before_modules.keys() - after_modules.keys())
    changed_modules = sorted(
        name
        for name in before_modules.keys() & after_modules.keys()
        if before_modules[name] != after_modules[name]
    )

    counts = (
        f"objects added={len(added_objects)}, removed={len(removed_objects)}, "
        f"changed={len(changed_objects)}; modules added={len(added_modules)}, "
        f"removed={len(removed_modules)}, changed={len(changed_modules)}"
    )
    examples: list[str] = []
    examples.extend(f"added {fqn}" for fqn in added_objects)
    examples.extend(f"removed {fqn}" for fqn in removed_objects)
    examples.extend(f"changed {fqn} ({', '.join(changed_fields[fqn])})" for fqn in changed_objects)
    examples.extend(f"module added {name}" for name in added_modules)
    examples.extend(f"module removed {name}" for name in removed_modules)
    examples.extend(f"module surface changed {name}" for name in changed_modules)
    if not examples:
        examples.append("non-object snapshot metadata differs")
    shown = "; ".join(examples[:12])
    remaining = len(examples) - 12
    suffix = f"; and {remaining} more" if remaining > 0 else ""
    return f"{counts}; {shown}{suffix}"


def generate_blueprint(*, import_source_snapshot: _ImportSourceSnapshot | None = None) -> str:
    from tools.quality.validation import decomposition_preflight as preflight

    move_map = preflight.collect_move_map()
    move_paths = [preflight.REPO_ROOT / item["source_path"] for item in move_map]
    importers = preflight.collect_external_importers(move_map)
    pydantic_models = preflight.collect_pydantic_models(move_paths)
    schema_usage = preflight.collect_openapi_model_usage(pydantic_models)
    registrations = preflight.collect_registration_audit(move_paths)
    pickle_inventory = preflight.collect_pickle_inventory()
    import_graph = preflight.collect_import_graph(source_snapshot=import_source_snapshot)
    dynamic_entries = preflight.collect_dynamic_imports()
    max_lifetime_days = _max_workflow_lifetime_days()
    shim_sunset_days = max(60, 2 * max_lifetime_days)
    target_sunset = "2026-07-02" if shim_sunset_days == 60 else f"created + {shim_sunset_days} days"

    lines = [
        "---",
        "title: Decomposition Blueprint",
        "status: accepted",
        "adr: ADR-0143",
        "owner: team-scientist/team-foundry",
        "created: 2026-05-03",
        "last_verified: 2026-05-03",
        "stability: phase-3a-baseline",
        "---",
        "",
        "# Decomposition Blueprint",
        "",
        "This is the accepted Phase 3A plan-first artifact for scientist/foundry decomposition.",
        "It authorizes no physical `.py` moves in `src/polisyos/scientist/` or",
        "`src/polisyos/foundry/`; it only freezes contracts for Phase 5/6.",
        "",
        "## ADR-0143 Decision",
        "",
        "- Phase 5/6 may start only after all Phase 3A gates are green.",
        "- Current audited counts are 12 Scientist non-facade root modules and 28 Foundry",
        "  non-facade root modules. These counts supersede older draft text that mentioned",
        "  17/22 modules.",
        "- Every old source FQN gets a targeted Python re-export shim; star imports in shims",
        "  are forbidden by ADR-0144.",
        f"- Shim sunset arithmetic: max(60 days, 2 x max workflow lifetime) = {shim_sunset_days} days.",
        f"  Draft sunset date for Phase 5/6 shims: {target_sunset}.",
        "",
        "## Move Map",
        "",
        "| Source FQN | Target FQN | Type | Reasoning |",
        "| --- | --- | --- | --- |",
    ]
    for item in move_map:
        lines.append(
            f"| `{item['source_fqn']}` | `{item['target_fqn']}` | {item['type']} | {item['reasoning']} |"
        )
    lines.extend(["", "## External Importers", ""])
    for item in move_map:
        entries = importers[item["source_fqn"]]
        lines.append(f"### `{item['source_fqn']}`")
        if entries:
            for importer in entries:
                lines.append(f"- `{importer['path']}:{importer['line']}` ({importer['kind']})")
        else:
            lines.append(
                "- No external importers found in `src/`, `tests/`, `tools/`, `apps/`, or `packages/`."
            )
        lines.append("")
    lines.extend(
        [
            "## Planned Re-export Shims",
            "",
            "| Shim FQN | Target FQN | Shape | Draft sunset |",
            "| --- | --- | --- | --- |",
        ]
    )
    for item in move_map:
        lines.append(
            f"| `{item['source_fqn']}` | `{item['target_fqn']}` | targeted names only | {target_sunset} |"
        )
    lines.extend(["", "## Pydantic Models And Runtime API Schema Usage", ""])
    if pydantic_models:
        usage_by_fqn = {entry["model_fqn"]: entry["schema_hits"] for entry in schema_usage}
        lines.extend(["| Model FQN | Source | OpenAPI usage |", "| --- | --- | --- |"])
        for model in pydantic_models:
            hits = ", ".join(usage_by_fqn.get(model["fqn"], [])) or "none"
            lines.append(
                f"| `{model['fqn']}` | `{model['source_file']}:{model['line']}` | {hits} |"
            )
    else:
        lines.append("No Pydantic models were found in planned move files.")
    lines.extend(["", "## JAX/Pydantic Top-level Registrations", ""])
    if registrations:
        for registration in registrations:
            lines.append(
                f"- `{registration['source_file']}:{registration['line']}` "
                f"{', '.join(registration['patterns'])}: `{registration['text']}`"
            )
    else:
        lines.append("- No JAX/Pydantic top-level registrations were found in planned move files.")
    lines.extend(
        [
            "",
            "## Pickle And Checkpoint Inventory",
            "",
            f"- Call sites: {len(pickle_inventory['call_sites'])}",
            f"- Live artifacts: {len(pickle_inventory['live_artifacts'])}",
            f"- Canonical fixtures: `{preflight._rel(preflight.CHECKPOINT_FIXTURE_ROOT)}`",
            "",
            "## Dynamic Imports",
            "",
            f"- Registered dynamic import patterns: {len(dynamic_entries)}",
            "- Registry: `architecture/imports/dynamic.toml`",
            "",
            "## Import Cycles",
            "",
            f"- Modules in scientist/foundry graph: {import_graph['module_count']}",
            f"- Edges in graph: {import_graph['edge_count']}",
            "- Deferred SCCs remain in the full AST baseline and the historical inventory in `architecture/imports/lazy.toml`.",
            "- The blocking gate checks source-resolved module-initialization calls supported by the deterministic AST binding collector, including direct construction, tracked instances, and joined class-member values.",
            "- Source-known calls whose factory return, inherited method, custom-`__new__` allocation, rebound receiver, or possible binding target remains unresolved produce machine-readable `not_established` rows and fail the gate.",
            "- One `_BindingKnowledge` value carries every known value variant and the possible-unknown bit through function, module, and class-member exports; joins union targets and OR uncertainty, so one known candidate cannot erase another path.",
            "- Targetless reflective or callback-valued receivers remain machine-reported as "
            "`not_established` outside the source-resolved gate scope; this collector does not "
            "claim whole-language module-eager completeness. `TYPE_CHECKING` and uncalled "
            "function bodies are deferred.",
            "- A deferred-cycle entry never suppresses a source-resolved module-eager cycle.",
            "- The baseline graph records the collector mode; this workspace uses the internal",
            "  deterministic AST graph because `pydeps`/`import-linter` are not required dev",
            "  dependencies here.",
            "",
            "## Baselines",
            "",
            "- `architecture/baselines/structure_remediation/import_graph_pre_decomp.json`",
            "- `architecture/baselines/structure_remediation/import_time_pre_decomp.json`",
            "- `architecture/baselines/structure_remediation/pickle_checkpoint_inventory.json`",
            "- `architecture/baselines/structure_remediation/public_surface_pre_decomp.json`",
            "- `architecture/baselines/structure_remediation/schema_diff_pre_decomp.json`",
            "- `architecture/baselines/structure_remediation/tests_baseline.txt`",
            "",
            "`tests_baseline.txt` intentionally records a deferred full-suite baseline:",
            "the local `pytest tests/unit tests/integration tests/property tests/contract tests/repo_quality -q`",
            "run was not completed because of thermal load on the laptop. The full baseline",
            "must be run in cloud infrastructure during the final Phase 7 closeout; it is",
            "not a local Phase 3A prerequisite.",
            "",
            "## Phase 5/6 Entry Criteria",
            "",
            "- `dynamic_imports_gate` green.",
            "- `pickle_compat_gate` green.",
            "- `public_surface_snapshot_gate` green.",
            "- `import_cycles_gate` green.",
            "- `import_time_regression_gate` green in live CI mode.",
            "- `reexport_shim_shape_gate` green.",
            "- Full-suite baseline remains explicitly deferred to the Phase 7 cloud closeout.",
            "- No `.py` files in `src/polisyos/scientist/` or `src/polisyos/foundry/` moved during Phase 3A.",
        ]
    )
    return "\n".join(lines) + "\n"


def _max_workflow_lifetime_days() -> int:
    from tools.quality.validation import decomposition_preflight as preflight

    candidates: list[int] = []
    shims_path = preflight.REPO_ROOT / "architecture" / "shims.toml"
    if shims_path.exists():
        data = tomllib.loads(shims_path.read_text(encoding="utf-8"))
        for shim in data.get("shim", []):
            created = _parse_date(str(shim.get("created", "")))
            sunset = _parse_date(str(shim.get("sunset_date", "")))
            if created and sunset:
                candidates.append(max(1, (sunset - created).days))
    runs_root = preflight.REPO_ROOT / ".polisyos" / "runs"
    if runs_root.exists():
        for manifest in runs_root.glob("*/manifest.json"):
            try:
                payload = json.loads(manifest.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            started = _parse_datetime(
                str(payload.get("created_at") or payload.get("started_at") or "")
            )
            ended = _parse_datetime(
                str(payload.get("finished_at") or payload.get("updated_at") or "")
            )
            if started and ended:
                candidates.append(max(1, (ended - started).days))
    return max(candidates or [30])


def _parse_date(value: str) -> Any:
    try:
        return datetime.fromisoformat(value).date()
    except ValueError:
        return None


def _parse_datetime(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def write_phase3a_artifacts(
    *, import_runs: int = 10, include_import_time: bool = True
) -> dict[str, Any]:
    from tools.quality.validation import decomposition_preflight as preflight

    import_source_snapshot = preflight._collect_import_source_snapshot()
    import_graph = preflight.collect_import_graph(source_snapshot=import_source_snapshot)
    dynamic_entries = preflight.collect_dynamic_imports()
    dynamic_registry_text = preflight._render_dynamic_import_registry(
        dynamic_entries,
        path=preflight.DYNAMIC_IMPORTS_PATH,
    )
    preflight.BASELINE_DIR.mkdir(parents=True, exist_ok=True)
    (preflight.REPO_ROOT / "architecture" / "imports").mkdir(parents=True, exist_ok=True)
    preflight.create_checkpoint_fixtures()
    atomic_write_text(preflight.DYNAMIC_IMPORTS_PATH, dynamic_registry_text)
    atomic_write_text(preflight.LAZY_IMPORTS_PATH, preflight.render_lazy_toml(import_graph))
    atomic_write_json(preflight.IMPORT_GRAPH_BASELINE_PATH, import_graph)
    atomic_write_json(preflight.PICKLE_INVENTORY_PATH, preflight.collect_pickle_inventory())
    atomic_write_json(
        preflight.PUBLIC_SURFACE_BASELINE_PATH, preflight.collect_public_surface_snapshot()
    )
    atomic_write_json(preflight.SCHEMA_BASELINE_PATH, preflight.collect_schema_baseline())
    if include_import_time:
        atomic_write_json(
            preflight.IMPORT_TIME_BASELINE_PATH, preflight.measure_import_time(runs=import_runs)
        )
    elif not preflight.IMPORT_TIME_BASELINE_PATH.exists():
        atomic_write_json(preflight.IMPORT_TIME_BASELINE_PATH, {"version": 1, "runs": 0})
    atomic_write_text(
        preflight.BLUEPRINT_PATH,
        preflight.generate_blueprint(import_source_snapshot=import_source_snapshot),
    )
    return preflight._import_graph_input_receipt(import_source_snapshot)
