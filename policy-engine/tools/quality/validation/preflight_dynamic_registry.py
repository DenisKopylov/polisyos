"""Collect and validate dynamic import registry records and review metadata."""

from __future__ import annotations

import importlib.util
import json
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import date
from importlib.machinery import PathFinder
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight


def collect_dynamic_imports(*, repo_root: Path | None = None) -> list[dict[str, Any]]:
    """Collect dynamic imports from the four selected source trees."""
    from tools.quality.validation import decomposition_preflight as preflight

    selected_root = {} if repo_root is None else {"repo_root": repo_root.resolve()}
    paths = preflight._dynamic_source_paths("src", "tools", "apps", "packages", **selected_root)
    # This invocation owns one complete, byte-pinned source context. There is no
    # cross-call cache: any member or path-set change is reread before pruning.
    source_context = preflight._dynamic_read_source_context(paths, **selected_root)
    source_bindings = preflight._DynamicImportSourceBindings(paths, source_context=source_context)
    local_context = replace(source_context, type_checking_effects=())
    first_entries: list[dict[str, Any]] = []
    shared_effect_sources: dict[str, set[str]] = {}
    for member in local_context.members:
        scanner = preflight._DynamicImportSourceScanner(
            member.path,
            relative_path=member.relative_path,
            source_bindings=source_bindings,
            source_context=local_context,
        )
        first_entries.extend(scanner.scan(local_context.tree_for(member)))
        for module in scanner._type_checking_invalidated_modules:
            shared_effect_sources.setdefault(module, set()).add(member.relative_path)

    shared_class_effects = frozenset(source_bindings.invalidated_source_classes)
    shared_namespace_effects = source_bindings.module_namespace_effects()
    shared_source_mapping_effects = frozenset(source_bindings._source_mapping_effects)
    if (
        not shared_effect_sources
        and not shared_class_effects
        and not shared_namespace_effects
        and not shared_source_mapping_effects
    ):
        entries = first_entries
    else:
        # A different selected source module may change the process-shared
        # typing module before this module evaluates its guard. Keep effect
        # origins so a same-file, later mutation does not rewrite an earlier
        # scalar snapshot; do not guess cross-module reachability or ordering.
        effects = tuple(
            (module, frozenset(source_paths))
            for module, source_paths in sorted(shared_effect_sources.items())
        )
        complete_context = replace(
            source_context,
            type_checking_effects=effects,
            source_class_effects=shared_class_effects,
            module_namespace_effects=shared_namespace_effects,
            source_mapping_effects=shared_source_mapping_effects,
        )
        complete_bindings = preflight._DynamicImportSourceBindings(
            paths,
            source_context=complete_context,
        )
        entries = []
        for member in source_context.members:
            entries.extend(
                preflight._DynamicImportSourceScanner(
                    member.path,
                    relative_path=member.relative_path,
                    source_bindings=complete_bindings,
                    source_context=complete_context,
                ).scan(complete_context.tree_for(member))
            )
    return sorted(entries, key=lambda item: (item["source_file"], item["line"], item["pattern"]))


def _dynamic_notes(source_file: str, pattern: str, allowed_targets: Sequence[str]) -> str:
    if allowed_targets:
        return "Fail-closed whitelist: every target must resolve."
    if "entry_points" in pattern or pattern.startswith("group:"):
        return "Entry-point group is registered; no in-repo target is declared in pyproject."
    if "module_name" in pattern or "args.module" in pattern:
        return "User/plugin supplied module name; call site is inventoried for review."
    if source_file.startswith("tools/"):
        return "Tooling dynamic import; inventoried but no decomposition target."
    return "Dynamic pattern has no static in-repo target."


def _toml_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_array(values: Sequence[str]) -> str:
    if not values:
        return "[]"
    return "[" + ", ".join(_toml_quote(value) for value in values) + "]"


DYNAMIC_IMPORT_REVIEW_FIELDS = ("review_owner", "reviewed_at", "review_expires")


def _valid_dynamic_import_review_field(field: str, value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    if field == "review_owner":
        return True
    if field not in {"reviewed_at", "review_expires"}:
        return False
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return False
    return parsed.isoformat() == value


def _validated_dynamic_import_review_metadata(
    metadata: Mapping[str, object],
) -> dict[str, str]:
    from tools.quality.validation import decomposition_preflight as preflight

    expected_fields = set(DYNAMIC_IMPORT_REVIEW_FIELDS)
    observed_fields = set(metadata)
    if observed_fields != expected_fields:
        missing = sorted(expected_fields - observed_fields)
        unexpected = sorted(observed_fields - expected_fields)
        raise preflight.DynamicImportReviewMetadataError(
            f"review metadata fields differ from contract: missing={missing!r}, "
            f"unexpected={unexpected!r}"
        )
    invalid = [
        field
        for field in DYNAMIC_IMPORT_REVIEW_FIELDS
        if not _valid_dynamic_import_review_field(field, metadata[field])
    ]
    if invalid:
        raise preflight.DynamicImportReviewMetadataError(
            f"review metadata fields are malformed: {invalid!r}"
        )
    return {
        field: metadata[field]
        for field in DYNAMIC_IMPORT_REVIEW_FIELDS
        if isinstance(metadata[field], str)
    }


def render_dynamic_imports_toml(
    entries: Sequence[Mapping[str, Any]],
    *,
    review_metadata: Mapping[str, object] | None = None,
) -> str:
    """Render discovered rows separately from owner-supplied review metadata."""
    validated_review = (
        _validated_dynamic_import_review_metadata(review_metadata)
        if review_metadata is not None
        else None
    )
    lines = [
        "[dynamic_imports]",
        "version = 1",
        'status = "fail_closed"',
        'owner = "team-architecture"',
        'phase = "3A"',
    ]
    if validated_review is not None:
        lines.extend(
            f"{field} = {_toml_quote(validated_review[field])}"
            for field in DYNAMIC_IMPORT_REVIEW_FIELDS
        )
    lines.extend(
        [
            'exception_policy = "Dynamic imports must declare owner, target or allowed_targets, verifier, and notes; unresolved plugin slots require a dated owner review."',
            'issue = "docs/plans/archive/2026-05-07-repository-best-in-class-remediation-master-plan.md#phase-65---exception-and-sunset-cleanup"',
            'adr = "docs/adr/repository-structure-0141-dynamic-import-registry.md"',
            'notes = "Every allowed target must resolve; empty target lists are audited dynamic/plugin slots."',
            'extension_points = "architecture/extension_points.toml"',
            'new_entry_required_fields = ["owner", "target_or_allowed_targets", "verifier"]',
            'target_semantics = "target names the intended import, extension point, or builtin loader; allowed_targets lists concrete importable modules."',
            'verifier_semantics = "verifier names the gate, smoke test, or owner review that proves the dynamic edge remains intentional."',
            "",
        ]
    )
    for entry in entries:
        lines.extend(
            [
                "[[pattern]]",
                f"id = {_toml_quote(str(entry['id']))}",
                f"pattern = {_toml_quote(str(entry['pattern']))}",
                f"source_file = {_toml_quote(str(entry['source_file']))}",
                f"line = {int(entry['line'])}",
                f"call = {_toml_quote(str(entry['call']))}",
                f"owner = {_toml_quote(str(entry['owner']))}",
                f"target = {_toml_quote(str(entry['target']))}",
                f"verifier = {_toml_quote(str(entry['verifier']))}",
                f"allowed_targets = {_toml_array([str(item) for item in entry['allowed_targets']])}",
                f"notes = {_toml_quote(str(entry['notes']))}",
                "",
            ]
        )
    return "\n".join(lines)


def _read_dynamic_import_review_metadata(path: Path) -> dict[str, object] | None:
    from tools.quality.validation import decomposition_preflight as preflight

    try:
        registry_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as error:
        raise preflight.DynamicImportReviewMetadataError(
            f"cannot read existing review metadata from {path}: {type(error).__name__}: {error}"
        ) from error
    try:
        data = tomllib.loads(registry_text)
    except tomllib.TOMLDecodeError as error:
        raise preflight.DynamicImportReviewMetadataError(
            f"cannot parse existing dynamic import registry: {error}"
        ) from error
    header = data.get("dynamic_imports")
    if not isinstance(header, dict):
        return None
    present_fields = set(DYNAMIC_IMPORT_REVIEW_FIELDS) & set(header)
    if not present_fields:
        return None
    metadata = {field: header[field] for field in DYNAMIC_IMPORT_REVIEW_FIELDS if field in header}
    return _validated_dynamic_import_review_metadata(metadata)


def _render_dynamic_import_registry(
    entries: Sequence[Mapping[str, Any]],
    *,
    path: Path,
) -> str:
    from tools.quality.validation import decomposition_preflight as preflight

    return preflight.render_dynamic_imports_toml(
        entries,
        review_metadata=_read_dynamic_import_review_metadata(path),
    )


def _selected_dynamic_target_resolves(module: str, repo_root: Path) -> bool:
    """Resolve a candidate module without executing any candidate initializer."""
    search_locations = [str(repo_root / "src")]
    for part in module.split("."):
        if not part.isidentifier() or not search_locations:
            return False
        # Each lookup sees only the preceding package's selected path. Passing
        # a single component also avoids importing a namespace package parent.
        spec = PathFinder.find_spec(part, search_locations)
        if spec is None:
            return False
        search_locations = list(spec.submodule_search_locations or ())
    return True


def validate_dynamic_imports(*, repo_root: Path | None = None) -> list[preflight.Finding]:
    """Reconcile the dynamic registry against the selected repository sources."""
    from tools.quality.validation import decomposition_preflight as preflight

    if repo_root is not None:
        repo_root = repo_root.resolve()
    registry_path = (
        preflight.DYNAMIC_IMPORTS_PATH
        if repo_root is None
        else repo_root / "architecture" / "imports" / "dynamic.toml"
    )
    registry_label = preflight._diagnostic_path(registry_path, repo_root=repo_root)
    try:
        registry_text = registry_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [
            preflight.Finding(
                "dynamic_imports_gate",
                "dynamic import registry is missing",
                registry_label,
            )
        ]
    except (OSError, UnicodeError) as error:
        return [
            preflight.Finding(
                "dynamic_imports_gate",
                "dynamic import registry cannot be read",
                f"{registry_label}: {type(error).__name__}: {error}",
            )
        ]
    try:
        data = tomllib.loads(registry_text)
    except tomllib.TOMLDecodeError as error:
        return [
            preflight.Finding(
                "dynamic_imports_gate",
                "dynamic import registry is malformed",
                f"{registry_label}: {error}",
            )
        ]

    try:
        current = (
            preflight.collect_dynamic_imports()
            if repo_root is None
            else preflight.collect_dynamic_imports(repo_root=repo_root)
        )
    except preflight.DynamicImportCollectionError as error:
        return [
            preflight.Finding(
                "dynamic_imports_gate",
                "dynamic import source inventory is incomplete",
                str(error),
            )
        ]
    try:
        canonical = tomllib.loads(preflight.render_dynamic_imports_toml(current))
    except (KeyError, TypeError, ValueError) as error:
        return [
            preflight.Finding(
                "dynamic_imports_gate",
                "canonical dynamic import inventory cannot be rendered",
                f"{type(error).__name__}: {error}",
            )
        ]

    findings: list[preflight.Finding] = []
    canonical_header = canonical.get("dynamic_imports")
    header = data.get("dynamic_imports")
    if not isinstance(canonical_header, dict):
        return [
            preflight.Finding(
                "dynamic_imports_gate",
                "canonical dynamic import header is malformed",
                "renderer did not produce a dynamic_imports table",
            )
        ]
    if not isinstance(header, dict):
        findings.append(
            preflight.Finding(
                "dynamic_imports_gate",
                "dynamic import registry header is missing or malformed",
                "dynamic_imports",
            )
        )
        header = {}

    external_review_fields = set(DYNAMIC_IMPORT_REVIEW_FIELDS)
    for field in sorted(set(canonical_header) - set(header)):
        findings.append(
            preflight.Finding(
                "dynamic_imports_gate",
                "dynamic import registry header field is missing",
                f"dynamic_imports.{field}",
            )
        )
    for field in sorted(set(header) - set(canonical_header) - external_review_fields):
        findings.append(
            preflight.Finding(
                "dynamic_imports_gate",
                "dynamic import registry header has an unexpected field",
                f"dynamic_imports.{field}",
            )
        )
    for field in sorted(set(canonical_header) & set(header)):
        actual_value = header[field]
        expected_value = canonical_header[field]
        if type(actual_value) is not type(expected_value) or actual_value != expected_value:
            findings.append(
                preflight.Finding(
                    "dynamic_imports_gate",
                    "dynamic import registry header field differs from canonical contract",
                    f"dynamic_imports.{field}",
                )
            )

    for field in DYNAMIC_IMPORT_REVIEW_FIELDS:
        if field not in header:
            findings.append(
                preflight.Finding(
                    "dynamic_imports_gate",
                    "dynamic import registry header field is missing",
                    f"dynamic_imports.{field}",
                )
            )
        elif not _valid_dynamic_import_review_field(field, header[field]):
            findings.append(
                preflight.Finding(
                    "dynamic_imports_gate",
                    "dynamic import review metadata is malformed",
                    f"dynamic_imports.{field}",
                )
            )

    for field in sorted(set(data) - {"dynamic_imports", "pattern"}):
        findings.append(
            preflight.Finding(
                "dynamic_imports_gate",
                "dynamic import registry has an unexpected top-level field",
                field,
            )
        )

    canonical_rows = canonical.get("pattern", [])
    registered_rows = data.get("pattern", [])
    if not isinstance(canonical_rows, list):
        return findings + [
            preflight.Finding(
                "dynamic_imports_gate",
                "canonical dynamic import rows are malformed",
                "renderer did not produce an array of pattern tables",
            )
        ]
    if not isinstance(registered_rows, list):
        findings.append(
            preflight.Finding(
                "dynamic_imports_gate",
                "dynamic import registry pattern table is malformed",
                "pattern must be an array of tables",
            )
        )
        registered_rows = []

    def signature(entry: Mapping[str, Any]) -> tuple[str, int, str, str] | None:
        source_file = entry.get("source_file")
        line = entry.get("line")
        call = entry.get("call")
        pattern = entry.get("pattern")
        if (
            not isinstance(source_file, str)
            or not source_file
            or type(line) is not int
            or not isinstance(call, str)
            or not call
            or not isinstance(pattern, str)
            or not pattern
        ):
            return None
        return source_file, line, call, pattern

    canonical_by_signature: dict[tuple[str, int, str, str], list[Mapping[str, Any]]] = {}
    for index, entry in enumerate(canonical_rows):
        if not isinstance(entry, dict):
            findings.append(
                preflight.Finding(
                    "dynamic_imports_gate",
                    "canonical dynamic import row is malformed",
                    f"pattern[{index}] must be a table",
                )
            )
            continue
        entry_signature = signature(entry)
        if entry_signature is None:
            findings.append(
                preflight.Finding(
                    "dynamic_imports_gate",
                    "canonical dynamic import row is malformed",
                    f"pattern[{index}] has invalid source_file, line, call, or pattern",
                )
            )
            continue
        canonical_by_signature.setdefault(entry_signature, []).append(entry)

    registered_by_signature: dict[tuple[str, int, str, str], list[Mapping[str, Any]]] = {}
    for index, entry in enumerate(registered_rows):
        if not isinstance(entry, dict):
            findings.append(
                preflight.Finding(
                    "dynamic_imports_gate",
                    "dynamic import registry row is malformed",
                    f"pattern[{index}] must be a table",
                )
            )
            continue
        entry_signature = signature(entry)
        if entry_signature is None:
            findings.append(
                preflight.Finding(
                    "dynamic_imports_gate",
                    "dynamic import registry row is malformed",
                    f"pattern[{index}] has invalid source_file, line, call, or pattern",
                )
            )
            continue
        registered_by_signature.setdefault(entry_signature, []).append(entry)

    canonical_signatures = set(canonical_by_signature)
    registered_signatures = set(registered_by_signature)
    for missing in sorted(canonical_signatures - registered_signatures):
        findings.append(
            preflight.Finding(
                "dynamic_imports_gate", "dynamic import call is not registered", repr(missing)
            )
        )
    for stale in sorted(registered_signatures - canonical_signatures):
        findings.append(
            preflight.Finding(
                "dynamic_imports_gate",
                "registered dynamic import call no longer exists",
                repr(stale),
            )
        )

    for entry_signature in sorted(canonical_signatures & registered_signatures):
        expected_entries = canonical_by_signature[entry_signature]
        observed_entries = registered_by_signature[entry_signature]
        if len(expected_entries) != len(observed_entries):
            findings.append(
                preflight.Finding(
                    "dynamic_imports_gate",
                    "registered dynamic import row count differs from canonical collector",
                    f"{entry_signature!r}: expected {len(expected_entries)}, "
                    f"got {len(observed_entries)}",
                )
            )
        expected_entry = expected_entries[0]
        for observed_entry in observed_entries:
            expected_fields = set(expected_entry)
            observed_fields = set(observed_entry)
            differing_fields = sorted(
                field
                for field in expected_fields | observed_fields
                if field not in expected_fields
                or field not in observed_fields
                or type(expected_entry.get(field)) is not type(observed_entry.get(field))
                or expected_entry.get(field) != observed_entry.get(field)
            )
            if differing_fields:
                findings.append(
                    preflight.Finding(
                        "dynamic_imports_gate",
                        "registered dynamic import row differs from canonical collector",
                        f"{entry_signature!r}: fields={differing_fields!r}",
                    )
                )

    for entry in registered_rows:
        if not isinstance(entry, dict):
            continue
        allowed_targets = entry.get("allowed_targets")
        if not isinstance(allowed_targets, list) or any(
            not isinstance(target, str) for target in allowed_targets
        ):
            continue
        for target in allowed_targets:
            module = target.split(":", 1)[0]
            try:
                found = (
                    importlib.util.find_spec(module) is not None
                    if repo_root is None
                    else _selected_dynamic_target_resolves(module, repo_root)
                )
            except ImportError, OSError, ValueError:
                found = False
            if not found:
                findings.append(
                    preflight.Finding(
                        "dynamic_imports_gate",
                        "allowed dynamic import target does not resolve",
                        f"{entry.get('source_file')}:{entry.get('line')} -> {target}",
                    )
                )
    return findings
