"""Reconcile the Phase-2 return paths against the current caller census."""

from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
from typing import Any

_RETURN_PREDECESSOR = "e2cf7f10f2853b7561034b8e0ba699e6bacd32ba"
_RETURN_LOOP = "src/polisyos/runtime/quality/workspace/loop.py"
_RETURN_CONSTRAINT = "src/polisyos/runtime/quality/workspace/foundry_consumption.py"
_RETURN_SCM = "src/polisyos/foundry/methods/catalog/causal/synthetic_control.py"
_RETURN_ENGINE = "src/polisyos/scientist/orchestration/engine/"
_RETURN_EVIDENCE = "docs/superpowers/journals/gy-eight-gaps-evidence/"
_RETURN_SNAPSHOT_ISSUER = object()

# Require both sides of delegated reads. A decoder in an unused helper does
# not cover a cache hit, a timeout worker, or a journaled result.
_WIRE_DECODER = "polisyos.scientist.orchestration.engine.protocol.decode_node_outcome"
_WIRE_DESERIALIZER = (
    "polisyos.scientist.orchestration.engine.runner.serialization.deserialize_outcome"
)
_WIRE_ROUTES = (
    ("executor.py", "WorkflowExecutor._execute_admitted", _WIRE_DECODER),
    ("async_executor.py", "AsyncWorkflowExecutor._execute_node_with_reader", _WIRE_DECODER),
    ("idempotency.py", "NodeResultCache.get", "NodeResultCache._read_entry"),
    ("idempotency.py", "NodeResultCache.load_entry", "NodeResultCache._read_entry"),
    ("idempotency.py", "NodeResultCache._read_entry", _WIRE_DECODER),
    *(
        ("retry.py", caller, target)
        for caller in ("_execute_with_timeout_process", "_execute_with_timeout_process_async")
        for target in (
            "_decode_worker_node_outcome",
            "_admit_spawn_timeout_worker_result",
            "_admit_fork_timeout_worker_result",
        )
    ),
    ("retry.py", "_admit_spawn_timeout_worker_result", "_admit_worker_execution_receipt"),
    ("retry.py", "_admit_fork_timeout_worker_result", "_admit_worker_execution_receipt"),
    ("retry.py", "_admit_worker_execution_receipt", "_decode_worker_execution_receipt"),
    ("retry.py", "_execute_with_timeout_process_async", "_decode_worker_execution_receipt"),
    ("retry.py", "_decode_worker_execution_receipt", _WIRE_DESERIALIZER),
    ("retry.py", "_decode_worker_node_outcome", _WIRE_DECODER),
    ("retry.py", "_decode_worker_node_outcome", _WIRE_DESERIALIZER),
    ("runner/serialization.py", "deserialize_outcome", _WIRE_DECODER),
    ("runner/serialization.py", "deserialize_outcome", "_decode_journaled_outcome"),
    ("runner/serialization.py", "_decode_journaled_outcome", _WIRE_DECODER),
)
_WIRE_HELPERS = frozenset(target.rsplit(".", 1)[-1] for _, _, target in _WIRE_ROUTES)


class _Phase2ReturnStrangleSnapshot:
    """A single same-family measurement; JSON or a caller census cannot issue it."""

    def __init__(self, repo_root: Path, payload: dict[str, Any], *, issuer: object) -> None:
        if issuer is not _RETURN_SNAPSHOT_ISSUER:
            raise ValueError("phase2_return_snapshot_not_owner_issued")
        self.__root = repo_root.resolve()
        self.__payload = json.dumps(payload, sort_keys=True, allow_nan=False).encode()
        self.__basis = payload["caller_basis"]["source_basis_hash"]
        self._require_current_source()

    def _require_current_source(self) -> None:
        hashes = {
            path.relative_to(self.__root).as_posix(): "sha256:"
            + hashlib.sha256(path.read_bytes()).hexdigest()
            for scope in ("src", "tools", "tests")
            for path in (self.__root / scope).rglob("*.py")
        }
        current = (
            "sha256:" + hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
        )
        if current != self.__basis:
            raise ValueError("phase2_return_snapshot_source_changed")

    def project(self, repo_root: Path, *, task_id: str | None = None) -> dict[str, Any]:
        if repo_root.resolve() != self.__root:
            raise ValueError("phase2_return_snapshot_root_mismatch")
        self._require_current_source()
        payload = json.loads(self.__payload)
        if task_id is None:
            return payload
        payload["receipts"] = [row for row in payload["receipts"] if row["task_id"] == task_id]
        if not payload["receipts"]:
            raise ValueError("phase2_return_snapshot_task_not_owned")
        indices = sorted(
            {
                int(pointer.rsplit("/", 1)[-1])
                for row in payload["receipts"]
                for pointer in row["remaining_callers"]
            }
        )
        mapping = {original: selected for selected, original in enumerate(indices)}
        basis = payload["caller_basis"]
        basis["references"] = [basis["references"][index] for index in indices]
        basis["reference_projection_task"] = task_id
        for receipt in payload["receipts"]:
            receipt["remaining_callers"] = [
                f"#/caller_basis/references/{mapping[int(pointer.rsplit('/', 1)[-1])]}"
                for pointer in receipt["remaining_callers"]
            ]
        return payload


def _recompute_return_snapshot(repo_root: Path) -> _Phase2ReturnStrangleSnapshot:
    return _Phase2ReturnStrangleSnapshot(
        repo_root, _measure_phase2_return_strangles(repo_root), issuer=_RETURN_SNAPSHOT_ISSUER
    )


def recompute_phase2_return_strangles(
    repo_root: Path, *, task_id: str | None = None
) -> dict[str, Any]:
    """Recompute standalone; family production reuses its one private source-bound snapshot."""
    return _recompute_return_snapshot(repo_root).project(repo_root, task_id=task_id)


def _project_return_strangles(
    repo_root: Path, task_id: str, snapshot: _Phase2ReturnStrangleSnapshot | None
) -> dict[str, Any]:
    if snapshot is None:
        return recompute_phase2_return_strangles(repo_root, task_id=task_id)
    if type(snapshot) is not _Phase2ReturnStrangleSnapshot:
        raise ValueError("phase2_return_snapshot_not_owner_issued")
    return snapshot.project(repo_root, task_id=task_id)


def _return_function_nodes(source: str) -> dict[str, Any]:
    result: dict[str, Any] = {}

    def visit(node: ast.AST, scope: tuple[str, ...] = ()) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = (*scope, node.name)
            result[".".join(scope)] = node
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(ast.parse(source))
    return result


def _phase2_return_caller_basis(repo_root: Path) -> dict[str, Any]:
    """Reconcile every current Python path and relevant literal call/reference."""
    import io
    import tokenize

    roots = ("src", "tools", "tests")
    paths = {path for root in roots for path in (repo_root / root).rglob("*.py")}
    independent = {
        Path(directory) / name
        for root in roots
        for directory, _, names in os.walk(repo_root / root)
        for name in names
        if name.endswith(".py")
    }
    if not paths or paths != independent:
        raise ValueError("phase2_return_caller_denominator_unresolved")
    functions = {
        "select_value_method_for_problem",
        "select_method_for_input_contract",
        "_phase2_value_method_selection",
        "evaluate_constraint_store_for_phase2",
        "_phase2_constraint_blockers",
        *_WIRE_HELPERS,
        "_fit_scm_weights",
        "augmented_synthetic_control",
    }
    owner_types = {"ConstraintStoreIngestor", "NodeOutcome", "SyntheticControlMethod"}
    terminals = functions | owner_types
    references = []
    snapshots = {}
    ast_terminals, token_terminals = set(), set()

    def scan(path: Path) -> None:
        relative = path.relative_to(repo_root).as_posix()
        raw = path.read_bytes()
        source = raw.decode("utf-8")
        source_lines = source.splitlines()
        snapshots[relative] = "sha256:" + hashlib.sha256(raw).hexdigest()
        tree = ast.parse(source, filename=relative)
        scopes: list[str] = []
        aliases: list[dict[str, str]] = [{}]

        def resolve(node: ast.AST | None) -> str:
            if isinstance(node, ast.Name):
                for table in reversed(aliases):
                    if node.id in table:
                        return table[node.id]
                return node.id
            if isinstance(node, ast.Attribute):
                return resolve(node.value) + "." + node.attr
            if isinstance(node, ast.Call):
                if (
                    isinstance(node.func, ast.Name)
                    and node.func.id == "getattr"
                    and len(node.args) >= 2
                ):
                    member = node.args[1]
                    if isinstance(member, ast.Constant) and isinstance(member.value, str):
                        return resolve(node.args[0]) + "." + member.value
                target = resolve(node.func)
                return target if target.rsplit(".", 1)[-1] in owner_types else "<returned>"
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
                choices = [resolve(node.left), resolve(node.right)]
                return next(
                    (item for item in choices if item.rsplit(".", 1)[-1] in owner_types), "<union>"
                )
            return "<dynamic>"

        def relevant(target: str) -> bool:
            return target.rsplit(".", 1)[-1] in functions or any(
                part in owner_types for part in target.split(".")
            )

        def record(node: ast.AST, target: str, role: str) -> None:
            references.append(
                {
                    "path": relative,
                    "function": ".".join(scopes),
                    "line": node.lineno,
                    "column": node.col_offset,
                    "target": target,
                    "role": role,
                    "star_keyword": isinstance(node, ast.Call)
                    and any(item.arg is None for item in node.keywords),
                }
            )
            if isinstance(node, ast.Call) and target == _WIRE_DECODER:
                references[-1]["decoder_input"] = (
                    ast.unparse(node.args[0]) if len(node.args) == 1 and not node.keywords else None
                )

        class Walk(ast.NodeVisitor):
            def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
                for item in node.names:
                    aliases[-1][item.asname or item.name] = f"{node.module}.{item.name}"

            def visit_Import(self, node: ast.Import) -> None:
                for item in node.names:
                    aliases[-1][item.asname or item.name.split(".")[0]] = (
                        item.name if item.asname else item.name.split(".")[0]
                    )

            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                scopes.append(node.name)
                aliases.append({"self": node.name})
                self.generic_visit(node)
                aliases.pop()
                scopes.pop()

            def visit_FunctionDef(self, node: Any) -> None:
                scopes.append(node.name)
                aliases.append({})
                for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                    target = resolve(arg.annotation)
                    if relevant(target):
                        aliases[-1][arg.arg] = target
                self.generic_visit(node)
                aliases.pop()
                scopes.pop()

            def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
                self.visit_FunctionDef(node)

            def visit_Assign(self, node: ast.Assign) -> None:
                self.generic_visit(node)
                target = resolve(node.value)
                if relevant(target):
                    for item in node.targets:
                        if isinstance(item, ast.Name):
                            aliases[-1][item.id] = target

            def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
                self.generic_visit(node)
                target = resolve(node.annotation) if node.annotation else resolve(node.value)
                if isinstance(node.target, ast.Name) and relevant(target):
                    aliases[-1][node.target.id] = target

            def visit_Call(self, node: ast.Call) -> None:
                target = resolve(node.func)
                if relevant(target):
                    record(node, target, "call")
                self.generic_visit(node)

            def visit_Name(self, node: ast.Name) -> None:
                if node.id in terminals:
                    ast_terminals.add((relative, node.lineno, node.col_offset, node.id))
                if isinstance(node.ctx, ast.Load) and relevant(resolve(node)):
                    record(node, resolve(node), "reference")

            def visit_Attribute(self, node: ast.Attribute) -> None:
                if node.attr in terminals:
                    ast_terminals.add(
                        (relative, node.end_lineno, node.end_col_offset - len(node.attr), node.attr)
                    )
                if isinstance(node.ctx, ast.Load) and relevant(resolve(node)):
                    record(node, resolve(node), "reference")
                self.generic_visit(node)

        Walk().visit(tree)
        # Independent lexical reconciliation covers the literal target-token
        # population, with AST context used only to classify calls/aliases.
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.NAME and token.string in terminals:
                token_terminals.add((relative, *token.start, token.string))
        # Definitions/import tokens do not constitute load/store expressions.
        for node in ast.walk(tree):
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.name in terminals
            ):
                line = source_lines[node.lineno - 1]
                start = line.index(node.name, node.col_offset)
                ast_terminals.add((relative, node.lineno, start, node.name))
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = (
                    set((node.module or "").split("."))
                    if isinstance(node, ast.ImportFrom)
                    else set()
                )
                for item in node.names:
                    names.update(item.name.split("."))
                    if item.asname:
                        names.add(item.asname)
                if names.intersection(terminals):
                    lines = source_lines[node.lineno - 1 : node.end_lineno]
                    lines[0] = lines[0][node.col_offset :]
                    lines[-1] = lines[-1][
                        : node.end_col_offset - (node.col_offset if len(lines) == 1 else 0)
                    ]
                    for token in tokenize.generate_tokens(io.StringIO("\n".join(lines)).readline):
                        if token.type == tokenize.NAME and token.string in terminals:
                            ast_terminals.add(
                                (
                                    relative,
                                    node.lineno + token.start[0] - 1,
                                    token.start[1]
                                    + (node.col_offset if token.start[0] == 1 else 0),
                                    token.string,
                                )
                            )

    for path in sorted(paths):
        scan(path)
    if ast_terminals != token_terminals:
        raise ValueError(
            "phase2_return_literal_identity_reconciliation_failed:"
            + repr(
                {
                    "only_ast": sorted(ast_terminals - token_terminals),
                    "only_token": sorted(token_terminals - ast_terminals),
                }
            )
        )
    changed = [
        relative
        for relative, value in snapshots.items()
        if "sha256:" + hashlib.sha256((repo_root / relative).read_bytes()).hexdigest() != value
    ]
    reread = {path for root in roots for path in (repo_root / root).rglob("*.py")}
    if changed or reread != paths:
        raise ValueError("phase2_return_caller_source_changed")
    return {
        "source_denominator": {
            "roots": list(roots),
            "file_type": "all current .py",
            "rglob": len(paths),
            "os_walk": len(independent),
        },
        "literal_identity_reconciliation": {
            "ast": len(ast_terminals),
            "tokenize": len(token_terminals),
        },
        "source_basis_hash": "sha256:"
        + hashlib.sha256(json.dumps(snapshots, sort_keys=True).encode()).hexdigest(),
        "references": sorted(
            references, key=lambda row: (row["path"], row["line"], row["column"], row["role"])
        ),
        "source_changed": [],
    }


def _phase2_return_fence_issues(basis: dict[str, Any]) -> list[dict[str, Any]]:
    issues = []
    engine_allowed = {
        (_RETURN_ENGINE + "protocol.py", "decode_node_outcome"),
        (
            "src/polisyos/runtime/quality/workspace/scientist_node_adapters.py",
            "_validated_node_outcome",
        ),
    }
    for row in basis["references"]:
        if not row["path"].startswith("src/"):
            continue
        terminal = row["target"].rsplit(".", 1)[-1]
        if terminal == "select_value_method_for_problem" and row["path"].startswith(
            "src/polisyos/runtime/quality/workspace/"
        ):
            issues.append({"code": "phase2_causal_n8_predecessor_reached", **row})
        if "ConstraintStoreIngestor.ingest" in row["target"]:
            issues.append({"code": "phase2_retired_constraint_ingress_reached", **row})
        if (
            row["target"].endswith("NodeOutcome.model_validate")
            and (row["path"], row["function"]) not in engine_allowed
        ):
            issues.append({"code": "phase2_unclassified_base_outcome_reconstruction", **row})
        if (
            row["role"] == "call"
            and row["target"].rsplit(".", 1)[-1] == "NodeOutcome"
            and row.get("star_keyword")
        ):
            issues.append({"code": "phase2_base_outcome_star_reconstruction", **row})
    expected = (
        (_RETURN_SCM, "augmented_synthetic_control", "_fit_scm_weights"),
        (_RETURN_SCM, "SyntheticControlMethod.pure_step", "_fit_scm_weights"),
        (_RETURN_LOOP, "_phase2_value_method_selection", "select_method_for_input_contract"),
        (_RETURN_LOOP, "WorkspaceLoop.run_intent", "ConstraintStoreIngestor.produce"),
        (_RETURN_LOOP, "WorkspaceLoop.run_intent", "ConstraintStoreIngestor.reconcile_method"),
        (_RETURN_LOOP, "_phase2_constraint_blockers", "evaluate_constraint_store_for_phase2"),
        (
            _RETURN_CONSTRAINT,
            "evaluate_constraint_store_for_phase2",
            "ConstraintStoreIngestor.require",
        ),
        *((_RETURN_ENGINE + file, function, target) for file, function, target in _WIRE_ROUTES),
    )
    for path, function, target in expected:
        wire = path.startswith(_RETURN_ENGINE)
        calls = [
            row
            for row in basis["references"]
            if row["path"] == path
            and row["function"] == function
            and row["role"] == "call"
            and (row["target"] == target if wire else row["target"].endswith(target))
        ]
        if function == "NodeResultCache._read_entry" and target == _WIRE_DECODER:
            # Inline and referenced payloads must each be decoded independently.
            complete = len(calls) == 2 and {row.get("decoder_input") for row in calls} == {
                "entry.outcome_payload",
                "offered",
            }
        else:
            complete = len(calls) == 1 if wire else bool(calls)
        if not complete:
            issues.append(
                {
                    "code": "phase2_replacement_default_not_consulted",
                    "path": path,
                    "function": function,
                    "target": target,
                }
            )
    return issues


def _phase2_return_delta(repo_root: Path, path: str, name: str) -> dict[str, Any]:
    import difflib
    import subprocess

    original = subprocess.check_output(
        ["git", "show", f"{_RETURN_PREDECESSOR}:policy-engine/{path}"], cwd=repo_root, text=True
    )
    current = (repo_root / path).read_text()
    old, new = _return_function_nodes(original)[name], _return_function_nodes(current)[name]
    before, after = (
        original.splitlines()[old.lineno - 1 : old.end_lineno],
        current.splitlines()[new.lineno - 1 : new.end_lineno],
    )
    removed = sum(
        line.startswith("-") and not line.startswith("---")
        for line in difflib.unified_diff(before, after)
    )
    independent = sum(
        end - start
        for tag, start, end, _, _ in difflib.SequenceMatcher(a=before, b=after).get_opcodes()
        if tag in {"replace", "delete"}
    )
    if not removed or removed != independent:
        raise ValueError("phase2_return_predecessor_not_removed:" + name)
    return {
        "predecessor_ref": f"{path}@{_RETURN_PREDECESSOR}#{name}",
        "replacement_ref": f"{path}@sha256:{hashlib.sha256(current.encode()).hexdigest()}#{name}",
        "removed_loc": {"unified_diff": removed, "sequence_opcodes": independent},
    }


def _measure_scm_call_preservation(repo_root: Path) -> dict[str, Any]:
    """Reconcile the complete old/current numerical call-expression population."""
    import io
    import subprocess
    import tokenize
    from collections import Counter

    previous = subprocess.check_output(
        ["git", "show", f"{_RETURN_PREDECESSOR}:policy-engine/{_RETURN_SCM}"],
        cwd=repo_root,
        text=True,
    )
    current = (repo_root / _RETURN_SCM).read_text()

    def calls(source: str) -> Counter[tuple[str, str]]:
        result: Counter[tuple[str, str]] = Counter()
        scopes: list[str] = []

        class Walk(ast.NodeVisitor):
            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                scopes.append(node.name)
                self.generic_visit(node)
                scopes.pop()

            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                scopes.append(node.name)
                self.generic_visit(node)
                scopes.pop()

            def visit_Call(self, node: ast.Call) -> None:
                if isinstance(node.func, ast.Name) and node.func.id == "_fit_scm_weights":
                    result[(".".join(scopes), ast.dump(node, include_attributes=False))] += 1
                self.generic_visit(node)

        Walk().visit(ast.parse(source))
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
        independent = sum(
            token.type == tokenize.NAME
            and token.string == "_fit_scm_weights"
            and tokens[index + 1].string == "("
            and tokens[index - 1].string != "def"
            for index, token in enumerate(tokens)
        )
        if not result or result.total() != independent:
            raise ValueError("phase2_scm_numerical_call_population_unresolved")
        return result

    before, after = calls(previous), calls(current)
    if before != after:
        raise ValueError(
            "phase2_scm_numerical_call_population_changed:"
            + repr(
                {
                    "removed": list((before - after).elements()),
                    "added": list((after - before).elements()),
                }
            )
        )
    return {
        "preserved_owner_call_count": after.total(),
        "independent_token_call_count": after.total(),
        "call_expression_identity_delta": [],
        "meaning": "complete numerical owner call population preserved from the pinned predecessor; current targets use the sole verified helper",
    }


def _measure_current_scm_epoch(repo_root: Path) -> dict[str, Any]:
    """Read the real registered successor and exercise retired exact lookup."""
    from polisyos.foundry.methods import MethodNotFoundError, MethodRegistry
    from polisyos.foundry.methods.catalog.causal import ensure_causal_methods_registered
    from polisyos.foundry.methods.catalog.causal.synthetic_control import SyntheticControlMethod

    registry = MethodRegistry.get_instance()
    ensure_causal_methods_registered(registry)
    current = registry.get("causal.inference.synthetic_control@2.0.0")
    if (
        current is not SyntheticControlMethod
        or current.signature.fqn != "causal.inference.synthetic_control@2.0.0"
    ):
        raise ValueError("phase2_scm_current_registration_mismatch")
    try:
        registry.get("causal.inference.synthetic_control@1.0.0")
    except MethodNotFoundError:
        retired = "MethodNotFoundError"
    else:
        raise ValueError("phase2_scm_retired_epoch_still_registered")
    return {
        "current_method_fqn": current.signature.fqn,
        "current_signature_digest": current.signature.stable_digest(),
        "retired_method_fqn": "causal.inference.synthetic_control@1.0.0",
        "retired_lookup_outcome": retired,
        "predicate_class": "recomputed",
        "numerical_call_custody": _measure_scm_call_preservation(repo_root),
        "scope": "actual current registry lookup; numerical adequacy is separately exercised by native and actual recorded-consumer controls",
    }


def _measure_phase2_return_strangles(repo_root: Path) -> dict[str, Any]:
    """Emit current defaults/caller fences, bound to actual prior semantic removals."""
    basis = _phase2_return_caller_basis(repo_root)
    issues = _phase2_return_fence_issues(basis)
    if issues:
        raise ValueError("phase2_return_predecessor_unfenced:" + json.dumps(issues, sort_keys=True))
    ingress = _return_function_nodes((repo_root / _RETURN_CONSTRAINT).read_text())[
        "ConstraintStoreIngestor.ingest"
    ]
    executable = [
        node
        for node in ingress.body
        if not (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        )
    ]
    if len(executable) != 1 or not isinstance(executable[0], ast.Raise):
        raise ValueError("phase2_retired_constraint_ingress_not_unconditionally_refused")
    scm_epoch = _measure_current_scm_epoch(repo_root)
    specifications = (
        (
            "c3-scm-numerical-solution",
            "GY-C3",
            "raw_objective_and_optimizer_success_flag",
            "single_v2_registration_common_objective_exact_convex_gap",
            [(_RETURN_SCM, "_fit_scm_weights")],
            ["c3/return/scm-solver-removal.json"],
        ),
        (
            "c1-causal-input-selection",
            "GY-C1",
            "n8_value_method_population",
            "input_contract_and_report_port_candidate_population",
            [(_RETURN_LOOP, "_phase2_value_method_selection")],
            ["c1/return/selector-route-removal.json"],
        ),
        (
            "c3-constraint-owner-admission",
            "GY-C3",
            "caller_status_or_resolved_reference",
            "complete_owner_basis_cas_recomputation_and_consumed_decision",
            [
                (_RETURN_CONSTRAINT, "ConstraintStoreIngestor.ingest"),
                (_RETURN_CONSTRAINT, "evaluate_constraint_store_for_phase2"),
            ],
            [
                "c3/return/constraints-decision-consumption-removal.json",
                "c3/return/constraints-method-reconciliation-removal.json",
                "c3/return/constraints-emission-content-removal.json",
            ],
        ),
        (
            "c1-output-aware-wire",
            "GY-C1",
            "base_outcome_reconstruction_drops_supplied_subtype",
            "strict_protocol_decoder_and_current_attempt_output_disposition",
            [
                (_RETURN_ENGINE + "idempotency.py", "NodeResultCache.get"),
                (_RETURN_ENGINE + "retry.py", "_execute_with_timeout_process"),
                (_RETURN_ENGINE + "retry.py", "_execute_with_timeout_process_async"),
                (_RETURN_ENGINE + "runner/serialization.py", "deserialize_outcome"),
            ],
            [
                "c3/return/output-current-emission-removal.json",
                "c3/return/output-wire-decoder-removal.json",
                "c3/return/output-cache-custody-removal.json",
            ],
        ),
    )
    receipts = []
    for identifier, task, before, after, paths, evidence in specifications:
        verification = []
        for relative in evidence:
            path = repo_root / (_RETURN_EVIDENCE + relative)
            raw = path.read_bytes()
            receipt = json.loads(raw)
            # These are retained prior semantic witnesses, not runtime
            # authority established by an exit code or nonempty stdout. Their
            # command disposition excludes a timeout or missing recorded output;
            # it does not establish which assertion failed. Actual current
            # proofs and reconciled native controls remain independent.
            if (
                receipt.get("returncode") != 1
                or receipt.get("timed_out") is not False
                or not receipt.get("stdout")
            ):
                raise ValueError("phase2_return_semantic_removal_receipt_invalid:" + relative)
            verification.append(
                {
                    "ref": f"{_RETURN_EVIDENCE}{relative}@sha256:{hashlib.sha256(raw).hexdigest()}",
                    "meaning": "retained_prior_semantic_removal_witness_not_current_runtime_authority",
                }
            )
        members = [_phase2_return_delta(repo_root, path, name) for path, name in paths]
        group = (
            "scm"
            if identifier == "c3-scm-numerical-solution"
            else "constraint"
            if task == "GY-C3"
            else "wire"
            if identifier == "c1-output-aware-wire"
            else "selector"
        )
        caller_indices = []
        for index, row in enumerate(basis["references"]):
            target = row["target"]
            caller_group = (
                "scm"
                if "SyntheticControlMethod" in target.split(".")
                or target.endswith(("_fit_scm_weights", "augmented_synthetic_control"))
                else "constraint"
                if (
                    "ConstraintStoreIngestor" in target
                    or target.endswith(
                        ("evaluate_constraint_store_for_phase2", "_phase2_constraint_blockers")
                    )
                )
                else "wire"
                if ("NodeOutcome" in target or target.rsplit(".", 1)[-1] in _WIRE_HELPERS)
                else "selector"
            )
            if caller_group == group:
                caller_indices.append(index)
        receipts.append(
            {
                "receipt_id": "layer3-gy-" + identifier + "-strangle",
                "pattern_id": "P28",
                "task_id": task,
                "predecessor_ref": [member["predecessor_ref"] for member in members],
                "replacement_ref": [member["replacement_ref"] for member in members],
                "disposition": "fenced_default_flipped",
                "default_before": before,
                "default_after": after,
                "replaced_members": members,
                "removed_loc": {
                    "unified_diff": sum(
                        member["removed_loc"]["unified_diff"] for member in members
                    ),
                    "sequence_opcodes": sum(
                        member["removed_loc"]["sequence_opcodes"] for member in members
                    ),
                },
                "remaining_callers": [
                    f"#/caller_basis/references/{index}" for index in caller_indices
                ],
                "guard_ref": "_phase2_return_fence_issues; actual native route/readback/decoder controls",
                "remaining_callers_disposition": (
                    "Every enumerated SCM helper/class caller resolves the single current owner; explicit retired registry lookup refuses. No N8 authority or historical artifact is reissued here."
                    if group == "scm"
                    else "N8 value callers remain their unchanged owner; retired constraint ingress has no admitted caller; ordinary outcome construction/in-memory validation retains its original contract"
                ),
                "verified_by": verification,
                **({"method_epoch": scm_epoch} if group == "scm" else {}),
            }
        )
    # Keep the indexed complete basis intact: per-receipt caller pointers must
    # resolve to the exact enumerated identity after serialization.
    return {
        "schema_version": "policyos.gy.phase2.return_strangles.v1",
        "caller_basis": basis,
        "receipts": receipts,
        "semantic_basis": "current actual loop/CAS proof plus independently retained actual removal outputs; static tokens alone do not establish the property",
    }


def recompute_playbook_admission_strangle(repo_root: Path) -> dict[str, Any]:
    """Enumerate production constructor/raw-execution callers without git exclusions."""
    source_root = repo_root / "src"
    paths = set(source_root.rglob("*.py"))
    independent = {
        Path(directory) / filename
        for directory, _, filenames in os.walk(source_root)
        for filename in filenames
        if filename.endswith(".py")
    }
    if not paths or paths != independent:
        raise AssertionError("c1_strangle_source_denominator_unresolved")
    allowed = {
        "execute_candidate": (
            "src/polisyos/runtime/quality/workspace/scientist_node_adapters.py",
            "validate_adapter_semantic_preservation",
        ),
        "PlaybookStep": (
            "src/polisyos/runtime/quality/workspace/workflow_playbook_projection.py",
            "admit_playbook_step",
        ),
    }
    callers = []
    for path in sorted(paths):
        relative = path.relative_to(repo_root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=relative)
        aliases = {
            alias.asname or alias.name: alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
        }
        while True:
            previous = dict(aliases)
            for node in ast.walk(tree):
                if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                    continue
                value = node.value
                target = (
                    value.attr
                    if isinstance(value, ast.Attribute)
                    else aliases.get(value.id, value.id)
                    if isinstance(value, ast.Name)
                    else ""
                )
                if target in allowed:
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target_node in targets:
                        if isinstance(target_node, ast.Name):
                            aliases[target_node.id] = target
            if previous == aliases:
                break

        class Calls(ast.NodeVisitor):
            def __init__(self, source_path: str, import_aliases: dict[str, str]) -> None:
                self.scope: list[str] = []
                self.source_path = source_path
                self.aliases = import_aliases

            def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
                self.scope.append(node.name)
                self.generic_visit(node)
                self.scope.pop()

            def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
                self.visit_FunctionDef(node)

            def record(self, node: ast.AST, name: str) -> None:
                scope = ".".join(self.scope)
                callers.append(
                    {
                        "path": self.source_path,
                        "function": scope,
                        "line": node.lineno,
                        "column": node.col_offset,
                        "target": name,
                        "disposition": (
                            "verifier_smoke_only"
                            if name == "execute_candidate"
                            else "verified_admission_only"
                        )
                        if (self.source_path, scope) == allowed[name]
                        else "unfenced",
                    }
                )

            def visit_Attribute(self, node: ast.Attribute) -> None:
                # Fence the raw method reference itself; assigning it to a new
                # callable name must not create an uncounted sibling path.
                if node.attr == "execute_candidate" and isinstance(node.ctx, ast.Load):
                    self.record(node, node.attr)
                self.generic_visit(node)

            def visit_Call(self, node: ast.Call) -> None:
                name = (
                    node.func.attr
                    if isinstance(node.func, ast.Attribute)
                    else self.aliases.get(node.func.id, node.func.id)
                    if isinstance(node.func, ast.Name)
                    else ""
                )
                if name in allowed and not (
                    name == "execute_candidate" and isinstance(node.func, ast.Attribute)
                ):
                    self.record(node, name)
                if name == "getattr" and len(node.args) > 1:
                    member = node.args[1]
                    if isinstance(member, ast.Constant) and member.value in allowed:
                        self.record(node, member.value)
                self.generic_visit(node)

        Calls(relative, aliases).visit(tree)
    callers.sort(key=lambda item: (item["path"], item["line"], item["column"]))
    return {
        "receipt_id": "layer3-gy-c1-operation-admission-strangle",
        "pattern_id": "P28",
        "predecessor_ref": "WorkspaceLoop.run_intent->ScientistNodeAdapter.execute_candidate",
        "replacement_ref": "workflow_playbook_projection.admit_playbook_step",
        "disposition": "fenced_default_flipped",
        "default_before": "shape_only_step_then_direct_candidate_execution",
        "default_after": "verified_admission_then_reuse_checked_execution",
        "guard_ref": "recompute_playbook_admission_strangle",
        "source_denominator": {"rglob_py": len(paths), "os_walk_py": len(independent)},
        "remaining_callers": callers,
        "unexpected_callers": [item for item in callers if item["disposition"] == "unfenced"],
        "verified_by": [
            "test_c1_playbook_proof_binds_the_admission_the_consumer_used",
            "test_c1_playbook_proof_refuses_changed_receipt_with_markers_intact",
        ],
    }
