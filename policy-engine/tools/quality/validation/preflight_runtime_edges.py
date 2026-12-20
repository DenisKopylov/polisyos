"""Collect eager source edges, value sinks and dependency components."""

from __future__ import annotations

import ast
import importlib.util
import shutil
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tools.quality.validation.preflight_import_values import (
    _DYNAMIC_UNKNOWN,
)
from tools.quality.validation.preflight_runtime_bindings import (
    _BindingKnowledge,
    _BindingTarget,
    _callable_definitions,
    _instance_class_for_target,
    _resolve_relative_import,
)

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight
    from tools.quality.validation.decomposition_preflight_import_graph_inputs import (
        _ImportSourceSnapshot,
    )


def _collect_runtime_import_edges(
    trees: Mapping[str, ast.Module],
    module_paths: Mapping[str, Path],
    *,
    source_value_observation_sites: Mapping[str, set[tuple[int, int]]] | None = None,
    source_value_target_names: frozenset[str] | None = None,
    source_value_observations: list[dict[str, Any]] | None = None,
    include_unentered_source_functions: bool = False,
    repo_root: Path | None = None,
) -> tuple[dict[str, set[str]], list[dict[str, Any]]]:
    """Build module-eager edges using source-identified, flow-joined call targets."""

    module_names = set(module_paths)
    functions_by_module: dict[
        str, dict[tuple[str, str, int, int], ast.FunctionDef | ast.AsyncFunctionDef]
    ] = {}
    classes_by_module: dict[str, set[str]] = {}
    callable_index: set[tuple[str, str]] = set()
    for module, tree in trees.items():
        functions, classes = _callable_definitions(tree, module)
        functions_by_module[module] = functions
        classes_by_module[module] = classes
        callable_index.update((reference[0], reference[1]) for reference in functions)
    source_functions = {
        reference: function
        for module_functions in functions_by_module.values()
        for reference, function in module_functions.items()
    }
    class_index = {
        (module, class_name)
        for module, class_names in classes_by_module.items()
        for class_name in class_names
    }
    source_class_bases: dict[tuple[str, str], set[tuple[str, str]]] = {}
    source_class_base_unknown: set[tuple[str, str]] = set()
    source_class_metaclasses: dict[tuple[str, str], _BindingKnowledge] = {}

    def run_collectors(
        external_module_exports: Mapping[str, Mapping[str, _BindingKnowledge]] | None = None,
        external_class_exports: Mapping[str, Mapping[str, Mapping[str, _BindingKnowledge]]]
        | None = None,
        external_owner_member_exports: Mapping[
            _BindingTarget, Mapping[str, Mapping[str, _BindingKnowledge]]
        ]
        | None = None,
        external_function_default_bindings: Mapping[
            tuple[str, str, int, int], Mapping[str, _BindingKnowledge]
        ]
        | None = None,
    ) -> dict[str, preflight._RuntimeImportCollector]:
        from tools.quality.validation import decomposition_preflight as preflight

        collectors = {
            module: preflight._RuntimeImportCollector(
                module,
                module_names,
                callable_index,
                functions_by_module[module],
                source_functions,
                classes_by_module[module],
                class_index,
                source_class_bases,
                source_class_base_unknown,
                source_class_metaclasses,
                is_package=module_paths[module].name == "__init__.py",
                source_path=preflight._import_source_path(
                    module_paths[module], repo_root=repo_root
                ),
                source_value_observation_sites=(source_value_observation_sites or {}).get(
                    module, set()
                ),
                source_value_target_names=source_value_target_names,
                resolve_import_name_guards=not include_unentered_source_functions,
            )
            for module in trees
        }
        for collector in collectors.values():
            collector.external_module_exports = external_module_exports or {}
            collector.external_class_exports = external_class_exports or {}
            collector.external_owner_member_exports = external_owner_member_exports or {}
            collector.external_function_default_bindings = external_function_default_bindings or {}
        for module, tree in trees.items():
            collectors[module].set_future_annotations(tree)
            collectors[module].visit(tree)
            if include_unentered_source_functions:
                entered_references = {
                    reference for reference, _state in collectors[module].visited_functions
                }
                for reference, function in sorted(collectors[module].functions.items()):
                    if reference in entered_references:
                        continue
                    parameters = (
                        *function.args.posonlyargs,
                        *function.args.args,
                        *function.args.kwonlyargs,
                        *((function.args.vararg,) if function.args.vararg else ()),
                        *((function.args.kwarg,) if function.args.kwarg else ()),
                    )
                    collectors[module].visit_callable(
                        reference,
                        parameter_bindings={
                            parameter.arg: _BindingKnowledge(
                                possible_unknown=True,
                                source_value=_DYNAMIC_UNKNOWN,
                            )
                            for parameter in parameters
                        },
                    )
        return collectors

    def module_binding_exports(
        selected: Mapping[str, preflight._RuntimeImportCollector],
    ) -> dict[str, dict[str, _BindingKnowledge]]:
        return {
            module: collector._binding_knowledge_snapshot()
            for module, collector in selected.items()
        }

    def class_member_exports(
        selected: Mapping[str, preflight._RuntimeImportCollector],
    ) -> dict[str, dict[str, dict[str, _BindingKnowledge]]]:
        return {
            module: {
                class_name: members.copy()
                for class_name, members in collector.class_member_bindings.items()
            }
            for module, collector in selected.items()
        }

    def owner_member_exports(
        selected: Mapping[str, preflight._RuntimeImportCollector],
    ) -> dict[_BindingTarget, dict[str, dict[str, _BindingKnowledge]]]:
        # Retain exporter order within each owner for the second-pass join.
        exports: dict[_BindingTarget, dict[str, dict[str, _BindingKnowledge]]] = {}
        for module, collector in selected.items():
            for owner, members in collector.owner_member_bindings.items():
                exports.setdefault(owner, {})[module] = members.copy()
        return exports

    def function_default_exports(
        selected: Mapping[str, preflight._RuntimeImportCollector],
    ) -> dict[tuple[str, str, int, int], dict[str, _BindingKnowledge]]:
        return {
            reference: defaults.copy()
            for collector in selected.values()
            for reference, defaults in collector.function_default_bindings.items()
        }

    first_pass = run_collectors()
    first_module_exports = module_binding_exports(first_pass)
    first_class_exports = class_member_exports(first_pass)
    first_owner_member_exports = owner_member_exports(first_pass)
    first_function_default_exports = function_default_exports(first_pass)
    # Recollect with first-pass namespaces and owner/member snapshots. External
    # mutable-owner snapshots remain uncertain at reads because module execution
    # and mutation order is not established by this whole-tree export pass.
    collectors = run_collectors(
        first_module_exports,
        first_class_exports,
        first_owner_member_exports,
        first_function_default_exports,
    )
    module_exports = module_binding_exports(collectors)
    class_exports = class_member_exports(collectors)

    def resolve_reference(
        reference: tuple[str, str, int, int],
        seen: set[tuple[str, str, int, int]] | None = None,
    ) -> set[tuple[str, str, int, int]]:
        if reference[2] >= 0:
            return {reference}
        seen = set() if seen is None else seen
        if reference in seen:
            return set()
        seen.add(reference)
        module, symbol, _line, _column = reference
        class_name, separator, member = symbol.rpartition(".")
        knowledge = (
            class_exports.get(module, {}).get(class_name, {}).get(member) if separator else None
        )
        if knowledge is None:
            knowledge = module_exports.get(module, {}).get(symbol)
        if knowledge is None:
            return {reference} if (module, symbol) in callable_index else set()
        return resolve_binding_knowledge(knowledge, seen)

    def resolve_class_members(
        module: str,
        class_name: str,
        members: Sequence[str],
        seen: set[tuple[str, str, int, int]],
    ) -> set[tuple[str, str, int, int]]:
        resolved: set[tuple[str, str, int, int]] = set()
        for member in members:
            resolved.update(
                resolve_reference((module, f"{class_name}.{member}", -1, -1), seen.copy())
            )
        return resolved

    def resolve_binding_knowledge(
        knowledge: _BindingKnowledge,
        seen: set[tuple[str, str, int, int]],
    ) -> set[tuple[str, str, int, int]]:
        resolved: set[tuple[str, str, int, int]] = set()
        for target in knowledge.known_possible_targets:
            if target.kind in {"callable", "source_call"} and target.symbol is not None:
                resolved.update(
                    resolve_reference(
                        (target.module, target.symbol, target.line, target.column),
                        seen.copy(),
                    )
                )
            elif target.kind == "import" and target.symbol is not None:
                resolved.update(
                    resolve_reference((target.module, target.symbol, -1, -1), seen.copy())
                )
            elif target.kind == "class" and target.symbol is not None:
                resolved.update(
                    resolve_class_members(
                        target.module,
                        target.symbol,
                        ("__new__", "__init__"),
                        seen.copy(),
                    )
                )
            elif target.kind == "instance" and target.symbol is not None:
                instance_class = _instance_class_for_target(target)
                if instance_class is not None:
                    resolved.update(
                        resolve_class_members(
                            instance_class[0],
                            instance_class[1],
                            ("__call__",),
                            seen.copy(),
                        )
                    )
        return resolved

    visited: set[tuple[str, str, int, int]] = set()
    visited_contexts: set[
        tuple[tuple[str, str, int, int], tuple[tuple[str, _BindingKnowledge], ...]]
    ] = set()
    while True:
        finalized_constructor_calls = False
        for collector in collectors.values():
            finalized_constructor_calls = (
                collector.resolve_pending_class_constructor_calls() or finalized_constructor_calls
            )
        pending_contexts = [
            context
            for collector in collectors.values()
            for context in collector.called_with_bindings
            if context not in visited_contexts
        ]
        if pending_contexts:
            reference, context = pending_contexts.pop()
            visited_contexts.add((reference, context))
            target_collector = collectors.get(reference[0])
            if target_collector is not None:
                target_collector.visit_callable(reference, parameter_bindings=dict(context))
            continue
        pending = [
            target
            for collector in collectors.values()
            for target in collector.called
            if target not in visited
        ]
        if not pending:
            if finalized_constructor_calls:
                continue
            break
        target = pending.pop()
        for resolved_target in resolve_reference(target):
            if resolved_target in visited:
                continue
            visited.add(resolved_target)
            collector = collectors.get(resolved_target[0])
            if collector is None:
                continue
            collector.visit_callable(resolved_target)
    edges = {
        module: set(collectors[module].edges) if module in collectors else set()
        for module in module_names
    }
    if source_value_observations is not None:
        source_value_observations.clear()
        for module, collector in sorted(collectors.items()):
            for (line, column), observation in sorted(
                collector.source_value_call_observations.items()
            ):
                source_value_observations.append(
                    {
                        "module": module,
                        "source_path": collector.source_path,
                        "line": line,
                        "column": column,
                        "slots": dict(sorted(observation["slots"].items())),
                        "call_targets": list(observation["call_targets"]),
                        "call_target_unknown": bool(observation["call_target_unknown"]),
                    }
                )
    dispatch_observations = sorted(
        (
            dict(row)
            for collector in collectors.values()
            for row in collector.dispatch_observations.values()
        ),
        key=lambda row: (
            str(row["source_path"]),
            int(row["line"]),
            int(row["column"]),
            str(row["reason"]),
        ),
    )
    return edges, dispatch_observations


def collect_source_value_call_observations(
    trees: Mapping[str, ast.Module],
    module_paths: Mapping[str, Path],
    *,
    value_target_names: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Join every declared AST call to the existing source/value context owner.

    The expected set is derived from the supplied complete AST trees. The existing
    runtime collector and its formal-call worklist produce targets for every call;
    `value_target_names` can restrict retained argument payloads to owner-resolved
    consumers. A call with no observation is returned as a refusal, never absence.
    """
    from tools.quality.validation import decomposition_preflight as preflight

    call_sites = {
        module: {
            (node.lineno, node.col_offset) for node in ast.walk(tree) if isinstance(node, ast.Call)
        }
        for module, tree in trees.items()
    }
    observations: list[dict[str, Any]] = []
    preflight._collect_runtime_import_edges(
        trees,
        module_paths,
        source_value_observation_sites=call_sites,
        source_value_target_names=(
            frozenset(value_target_names) if value_target_names is not None else None
        ),
        source_value_observations=observations,
        include_unentered_source_functions=True,
    )
    observed_sites = {
        (str(row["module"]), int(row["line"]), int(row["column"])) for row in observations
    }
    missing = [
        {
            "module": module,
            "line": line,
            "column": column,
            "reason": "declared AST call has no joined R8 observation",
        }
        for module, positions in sorted(call_sites.items())
        for line, column in sorted(positions)
        if (module, line, column) not in observed_sites
    ]
    return observations, missing


def collect_source_value_sink_observations(
    trees: Mapping[str, ast.Module],
    module_paths: Mapping[str, Path],
    sink_sites: Mapping[str, set[tuple[int, int]]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Compatibility wrapper for callers that still declare recognized sink spans.

    New completeness consumers should use `collect_source_value_call_observations`
    so unsupported call sources cannot disappear before the consumer gate.
    """
    from tools.quality.validation import decomposition_preflight as preflight

    observations: list[dict[str, Any]] = []
    preflight._collect_runtime_import_edges(
        trees,
        module_paths,
        source_value_observation_sites=sink_sites,
        source_value_observations=observations,
        include_unentered_source_functions=True,
    )
    observed_sites = {
        (str(row["module"]), int(row["line"]), int(row["column"])) for row in observations
    }
    missing = [
        {
            "module": module,
            "line": line,
            "column": column,
            "reason": "R8 sink site has no source-value observation",
        }
        for module, positions in sorted(sink_sites.items())
        for line, column in sorted(positions)
        if (module, line, column) not in observed_sites
    ]
    return observations, missing


def collect_import_graph(
    *,
    runtime_only: bool = False,
    source_snapshot: _ImportSourceSnapshot | None = None,
    allow_incomplete: bool = False,
) -> dict[str, Any]:
    """Collect the full AST baseline graph or its module-initialization import graph."""
    from tools.quality.validation import decomposition_preflight as preflight

    snapshot = source_snapshot or preflight._collect_import_source_snapshot()
    input_errors = preflight._import_source_errors(snapshot)
    if input_errors and not allow_incomplete:
        first = input_errors[0]
        raise preflight.ImportGraphInputError(
            f"cannot build a complete import graph: {first.get('path')} [{first.get('outcome')}]",
            source_snapshot=snapshot,
        )
    module_paths = snapshot.module_paths
    trees = snapshot.trees
    module_names = set(module_paths)
    dispatch_observations: list[dict[str, Any]] = []
    if runtime_only:
        edges, dispatch_observations = preflight._collect_runtime_import_edges(
            trees, module_paths, repo_root=snapshot.repo_root
        )
    else:
        edges = {module: set() for module in module_names}
        for module, tree in trees.items():
            for node in ast.walk(tree):
                candidates: list[str] = []
                if isinstance(node, ast.Import):
                    candidates.extend(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    base = _resolve_relative_import(module, node.module, node.level)
                    candidates.append(base)
                    candidates.extend(
                        f"{base}.{alias.name}" for alias in node.names if alias.name != "*"
                    )
                for candidate in candidates:
                    resolved = _nearest_known_module(candidate, module_names)
                    if resolved and resolved != module:
                        edges[module].add(resolved)
    edge_rows = [
        {"source": source, "target": target}
        for source, targets in sorted(edges.items())
        for target in sorted(targets)
    ]
    cycles = _strongly_connected_components(edges)
    cycle_rows = [
        {"id": f"cycle-{preflight._sha('|'.join(cycle))}", "modules": cycle}
        for cycle in sorted(cycles, key=lambda item: (len(item), item))
    ]
    graph: dict[str, Any] = {
        "version": 1,
        "generated_at": datetime.now(UTC).isoformat(),
        "collector": "tools.quality.validation.decomposition_preflight.collect_import_graph",
        "collector_mode": (
            "internal_ast_runtime_import_graph" if runtime_only else "internal_ast_import_graph"
        ),
        "pydeps_available": shutil.which("pydeps") is not None,
        "import_linter_available": importlib.util.find_spec("importlinter") is not None
        or importlib.util.find_spec("import_linter") is not None,
        "notes": (
            "Module-eager graph includes module/class bodies and source-resolved calls within "
            "the AST binding collector's supported forms; targetless reflective/callback "
            "dispatch remains separately not_established. TYPE_CHECKING and deferred function "
            "bodies are omitted. Main guards use the import FQN until an explicit binding or "
            "reached namespace access makes it unknown. Mutations by opaque external import "
            "hooks or code in other modules are outside this collector's established scope."
            if runtime_only
            else (
                "Phase 3A uses a deterministic AST import graph collector because pydeps/import-linter "
                "are not required dev dependencies in this workspace."
            )
        ),
        "module_count": len(module_names),
        "edge_count": len(edge_rows),
        "cycles": cycle_rows,
        "edges": edge_rows,
    }
    if runtime_only:
        graph["dispatch_resolution"] = {
            "scope": "source-resolved module-initialization calls supported by the AST binding collector",
            "status": "not_established"
            if any(row["status"] == "not_established" for row in dispatch_observations)
            else "resolved_within_scope",
            "resolved_count": sum(row["status"] == "resolved" for row in dispatch_observations),
            "unresolved_count": sum(
                row["status"] == "not_established" for row in dispatch_observations
            ),
            "observations": dispatch_observations,
            "unresolved": [
                row for row in dispatch_observations if row["status"] == "not_established"
            ],
            "unmodeled_dispatch_forms": [
                {
                    "form": "reflective_or_callback_valued_receiver",
                    "status": "not_established",
                    "reason": "no source-resolved target is available for enumeration",
                }
            ],
        }
    return graph


def _nearest_known_module(candidate: str, module_names: set[str]) -> str | None:
    if not candidate.startswith(("polisyos.scientist", "polisyos.foundry")):
        return None
    parts = candidate.split(".")
    while parts:
        rendered = ".".join(parts)
        if rendered in module_names:
            return rendered
        parts.pop()
    return None


def _strongly_connected_components(edges: Mapping[str, set[str]]) -> list[list[str]]:
    index = 0
    stack: list[str] = []
    indices: dict[str, int] = {}
    lowlinks: dict[str, int] = {}
    on_stack: set[str] = set()
    components: list[list[str]] = []

    def visit(node: str) -> None:
        nonlocal index
        indices[node] = index
        lowlinks[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for target in edges.get(node, set()):
            if target not in indices:
                visit(target)
                lowlinks[node] = min(lowlinks[node], lowlinks[target])
            elif target in on_stack:
                lowlinks[node] = min(lowlinks[node], indices[target])
        if lowlinks[node] != indices[node]:
            return
        component: list[str] = []
        while True:
            target = stack.pop()
            on_stack.remove(target)
            component.append(target)
            if target == node:
                break
        if len(component) > 1:
            components.append(sorted(component))

    for node in sorted(edges):
        if node not in indices:
            visit(node)
    return components
