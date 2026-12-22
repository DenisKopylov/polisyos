"""Source-census evidence shared by the generation controller and its build readers.

Keep the direct-reference observation independent of controller execution. Both
checkout and installed readers use this same rule over their selected bytes.
"""

from __future__ import annotations

import ast
import hashlib
import json
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path


def _n6_source_census_semantic_digest(
    *,
    rule: str,
    source_path_set_sha256: str,
    source_path_count: int,
    source_path_enumeration_complete: bool,
    observed_direct_calls: Sequence[str],
    unresolved_by_construction: Sequence[str],
) -> str:
    """Hash the one canonical source-census semantic projection."""

    payload = {
        "rule": rule,
        "source_path_set_sha256": source_path_set_sha256,
        "source_path_count": source_path_count,
        "source_path_enumeration_complete": source_path_enumeration_complete,
        "observed_direct_calls": observed_direct_calls,
        "unresolved_by_construction": unresolved_by_construction,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


class N6SourceCensusGateResult(BaseModel):
    """Rootless N6 source observations with production conclusions held UNRUN.

    The AST scan records direct references inside the declared checkout slice.
    It does not establish the served entrypoint set, rebinding effects, or the
    loaded deployment identity, so production reachability and production-root
    completeness are not inferred from a complete file walk.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)

    schema_version: Literal["policyos.runtime.generation_cycle.n6_source_census.v4"] = (
        "policyos.runtime.generation_cycle.n6_source_census.v4"
    )
    source_verdict: Literal["UNRUN"] = "UNRUN"
    production_path_verdict: Literal["UNRUN"] = "UNRUN"
    production_root_and_binding_denominator: Literal["not_established"] = "not_established"
    source_scope: Literal["src/polisyos"] = "src/polisyos"
    source_path_pattern: Literal["src/polisyos/**/*.py"] = "src/polisyos/**/*.py"
    source_path_count: int = Field(ge=0)
    source_path_enumeration_complete: bool
    source_path_set_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    census_rule: Literal["n6_direct_reference_observation_v4"] = (
        "n6_direct_reference_observation_v4"
    )
    semantic_census_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    observed_direct_calls: tuple[str, ...] = ()
    unresolved_by_construction: tuple[str, ...] = ()
    authority_currentness: Literal["UNRUN"] = "UNRUN"
    canonical_identity_binding: Literal["not_established"] = "not_established"
    identity_binding_reason: Literal["n6_census_issuer_not_appointed"] = (
        "n6_census_issuer_not_appointed"
    )
    inputs: dict[str, str | int | bool]

    def verify_content_binding(self) -> None:
        """Reconcile the existing typed projection before it is consumed."""

        expected = _n6_source_census_semantic_digest(
            rule=self.census_rule,
            source_path_set_sha256=self.source_path_set_sha256,
            source_path_count=self.source_path_count,
            source_path_enumeration_complete=self.source_path_enumeration_complete,
            observed_direct_calls=self.observed_direct_calls,
            unresolved_by_construction=self.unresolved_by_construction,
        )
        mirrored = {
            "source_path_set_sha256": self.source_path_set_sha256,
            "source_path_count": self.source_path_count,
            "source_path_enumeration_complete": self.source_path_enumeration_complete,
        }
        if self.semantic_census_sha256 != expected or any(
            type(self.inputs.get(key)) is not type(value) or self.inputs.get(key) != value
            for key, value in mirrored.items()
        ):
            raise ValueError("n6_source_census_content_binding_mismatch")


def _inspect_n6_source_member_census(
    members: tuple[tuple[str, Path], ...],
    *,
    source_root_present: bool = True,
    enumeration_issues: set[str] | None = None,
) -> N6SourceCensusGateResult:
    """Recompute the v4 diagnostic from source coordinates and actual file bytes."""
    unresolved = {
        *(enumeration_issues or ()),
        "n6_production_entrypoint_and_binding_denominator_not_established",
        "n6_module_and_class_attribute_rebinding_not_reconciled",
        "n6_direct_call_observations_not_reachability_proof",
    }
    direct_calls: set[str] = set()
    source_bytes_by_path: dict[str, str] = {}
    relative_paths = tuple(relative for relative, _ in members)
    path_set_digest = hashlib.sha256("\n".join(relative_paths).encode("utf-8")).hexdigest()
    if not relative_paths:
        unresolved.add("source_denominator_empty")
    path_enumeration_complete = not any(
        item.startswith("source_denominator_") for item in unresolved
    )

    for relative, path in members:
        try:
            source_bytes = path.read_bytes()
            source_bytes_by_path[relative] = hashlib.sha256(source_bytes).hexdigest()
            tree = ast.parse(source_bytes.decode("utf-8"), filename=relative)
        except OSError, SyntaxError, UnicodeDecodeError:
            unresolved.add("source_read_or_parse_incomplete")
            continue
        parent_by_node = {
            child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)
        }
        imported_owner_aliases: set[str] = set()
        unresolved_import_aliases: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    bound_name = alias.asname or alias.name
                    if (
                        node.module == "polisyos.runtime.quality.workspace.loop"
                        and alias.name == "WorkspaceLoop"
                    ):
                        imported_owner_aliases.add(bound_name)
                    elif alias.name == "run_fixture":
                        unresolved_import_aliases.add(bound_name)
        if unresolved_import_aliases:
            unresolved.add("same_named_import_owner_not_resolved")
        shadowed_owner_aliases: set[str] = set()
        if imported_owner_aliases:
            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and node.id in imported_owner_aliases:
                    if isinstance(node.ctx, ast.Store):
                        shadowed_owner_aliases.add(node.id)
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                    argument.arg in imported_owner_aliases for argument in node.args.args
                ):
                    shadowed_owner_aliases.update(
                        argument.arg
                        for argument in node.args.args
                        if argument.arg in imported_owner_aliases
                    )
        if shadowed_owner_aliases:
            unresolved.add("lexical_alias_shadowing_not_reconciled")
        called_function_nodes = {
            id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)
        }
        for node in ast.walk(tree):
            if (
                (isinstance(node, ast.Attribute) and node.attr == "run_fixture")
                or (isinstance(node, ast.Name) and node.id == "run_fixture")
            ) and id(node) not in called_function_nodes:
                unresolved.add("non_call_fixture_reference")
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "run_fixture"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in imported_owner_aliases
            ):
                if node.func.value.id in shadowed_owner_aliases:
                    unresolved.add("lexical_alias_shadowing_not_reconciled")
                else:
                    direct_calls.add(f"{relative}:{node.lineno}")
            elif isinstance(node.func, ast.Attribute) and node.func.attr == "run_fixture":
                if _is_allowed_n6_fixture_owner_dispatch(relative, node, parent_by_node):
                    unresolved.add("allowed_fixture_reachability_not_established")
                else:
                    unresolved.add("dynamic_attribute_dispatch")
            elif isinstance(node.func, ast.Name) and node.func.id == "getattr":
                if len(node.args) < 2:
                    unresolved.add("dynamic_attribute_dispatch")
                    continue
                try:
                    attribute = ast.literal_eval(node.args[1])
                except ValueError, TypeError, SyntaxError:
                    unresolved.add("dynamic_attribute_dispatch")
                else:
                    if attribute == "run_fixture":
                        unresolved.add("dynamic_attribute_dispatch")
            elif isinstance(node.func, ast.Name) and node.func.id in unresolved_import_aliases:
                unresolved.add("same_named_import_owner_not_resolved")
            elif isinstance(node.func, ast.Name) and node.func.id == "run_fixture":
                unresolved.add("unbound_run_fixture_name")

    ordered_calls = tuple(sorted(direct_calls))
    ordered_unresolved = tuple(sorted(unresolved))
    source_bytes_digest = "UNRUN"
    if members and len(source_bytes_by_path) == len(members):
        source_bytes_digest = hashlib.sha256(
            json.dumps(
                sorted(source_bytes_by_path.items()),
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
    semantic_digest = _n6_source_census_semantic_digest(
        rule="n6_direct_reference_observation_v4",
        source_path_set_sha256=path_set_digest,
        source_path_count=len(members),
        source_path_enumeration_complete=path_enumeration_complete,
        observed_direct_calls=ordered_calls,
        unresolved_by_construction=ordered_unresolved,
    )
    return N6SourceCensusGateResult(
        source_verdict="UNRUN",
        production_path_verdict="UNRUN",
        production_root_and_binding_denominator="not_established",
        source_path_count=len(members),
        source_path_enumeration_complete=path_enumeration_complete,
        source_path_set_sha256=path_set_digest,
        semantic_census_sha256=semantic_digest,
        observed_direct_calls=ordered_calls,
        unresolved_by_construction=ordered_unresolved,
        inputs={
            "declared_source_root": "repo_root/src/polisyos",
            "source_path_pattern": "src/polisyos/**/*.py",
            "source_path_count": len(members),
            "source_path_enumeration_complete": path_enumeration_complete,
            "source_path_set_sha256": path_set_digest,
            "source_bytes_sha256": source_bytes_digest,
            "read_inputs": (
                "UTF-8 byte reads and AST parse attempts for every enumerated Python source path"
            ),
            "searched_ast_forms": (
                "WorkspaceLoop import/alias, name stores and parameters, run_fixture "
                "attribute/name references, direct calls, and getattr calls"
            ),
            "not_reconciled": (
                "served entrypoint denominator; module/class attribute rebinding; "
                "dynamic runtime binding; loaded-code manifest and lock identity"
            ),
            "production_root_and_binding_denominator": "not_established",
            "canonical_identity_binding": "not_established",
            "identity_binding_reason": "n6_census_issuer_not_appointed",
            "repository_source_root_present": source_root_present,
        },
    )


def _is_allowed_n6_fixture_owner_dispatch(
    relative: str,
    call: ast.Call,
    parents: Mapping[ast.AST, ast.AST],
) -> bool:
    """Allow only the two existing internal WorkspaceLoop fixture delegations."""

    if (
        relative != "src/polisyos/runtime/quality/workspace/loop.py"
        or not isinstance(call.func, ast.Attribute)
        or call.func.attr != "run_fixture"
        or not isinstance(call.func.value, ast.Name)
        or call.func.value.id != "self"
    ):
        return False
    function_name: str | None = None
    class_name: str | None = None
    current = parents.get(call)
    while current is not None:
        if function_name is None and isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function_name = current.name
        if isinstance(current, ast.ClassDef):
            class_name = current.name
            break
        current = parents.get(current)
    return class_name == "WorkspaceLoop" and function_name in {
        "decompose_fixture",
        "run_control_plane_fixture",
    }
