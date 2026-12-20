"""Inspect pytest source selectors without importing test modules or claiming execution."""

from __future__ import annotations

import ast


def classify_skip_sites(
    tree: ast.Module,
    path: str,
) -> tuple[list[int], list[dict[str, object]]]:
    """Distinguish source-level prerequisites from unconditional or module-wide skips.

    This scan neither executes the condition nor establishes that a required
    profile ran. Keep the exact branch and reason available to lane reviewers.
    """
    pytest_names, mark_names, _, _ = _pytest_import_aliases(tree)
    direct = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "pytest"
        for alias in node.names
        if alias.name == "skip"
    }
    # Resolve simple assigned aliases to a fixed point, without evaluating code.
    while True:
        before = len(direct)
        for alias_node in ast.walk(tree):
            if not isinstance(alias_node, (ast.Assign, ast.AnnAssign)):
                continue
            value = alias_node.value
            if not (
                (isinstance(value, ast.Name) and value.id in direct)
                or (
                    isinstance(value, ast.Attribute)
                    and value.attr == "skip"
                    and isinstance(value.value, ast.Name)
                    and value.value.id in pytest_names
                )
            ):
                continue
            targets = (
                alias_node.targets if isinstance(alias_node, ast.Assign) else [alias_node.target]
            )
            direct.update(x.id for x in targets if isinstance(x, ast.Name))
        if len(direct) == before:
            break
    permanent: list[int] = []
    conditional: list[dict[str, object]] = []
    parents: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Call, ast.Attribute)):
            continue
        expr = node.func if isinstance(node, ast.Call) else node
        marker = _pytest_mark_name_from_expr_aliases(
            expr, pytest_names=pytest_names, mark_names=mark_names
        )
        runtime = isinstance(node, ast.Call) and _is_pytest_helper_call(
            node, "skip", pytest_names, direct
        )
        if marker not in {"skip", "skipif"} and not runtime:
            continue
        if not parents:
            parents = {
                child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)
            }
        parent = parents.get(node)
        if isinstance(parent, ast.Call) and parent.func is node:
            continue
        condition: ast.expr | None = None
        reason: ast.expr | None = None
        if isinstance(node, ast.Call):
            kws = {kw.arg: kw.value for kw in node.keywords}
            reason = kws.get("reason")
            if runtime:
                reason = node.args[0] if node.args else reason
                if isinstance(parent, ast.Expr) and isinstance(
                    guard := parents.get(parent), ast.If
                ):
                    scope = parents.get(guard)
                    while scope is not None and not isinstance(
                        scope, (ast.FunctionDef, ast.AsyncFunctionDef)
                    ):
                        scope = parents.get(scope)
                    if (
                        scope is not None
                        and parent in guard.body
                        and "allow_module_level" not in kws
                    ):
                        condition = guard.test
            elif marker == "skipif" and len(node.args) <= 1:
                if (
                    isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node in parent.decorator_list
                ):
                    condition = node.args[0] if node.args else kws.get("condition")
                elif isinstance(parent, ast.Assign) and len(parent.targets) == 1:
                    name = parent.targets[0]
                    if isinstance(name, ast.Name) and name.id != "pytestmark":
                        uses = [
                            n
                            for n in parents
                            if isinstance(n, ast.Name)
                            and n.id == name.id
                            and isinstance(n.ctx, ast.Load)
                        ]
                        if uses and all(
                            isinstance(parents[use], (ast.FunctionDef, ast.AsyncFunctionDef))
                            and use in parents[use].decorator_list
                            for use in uses
                        ):
                            condition = node.args[0] if node.args else kws.get("condition")
        if condition is not None and _has_runtime_prerequisite(condition, tree):
            conditional.append(
                {
                    "path": path,
                    "line": node.lineno,
                    "condition": ast.unparse(condition),
                    "reason": (_literal_string(reason, tree) or ast.unparse(reason))
                    if reason is not None
                    else "unspecified",
                }
            )
            continue
        permanent.append(node.lineno)
    return permanent, conditional


def _has_runtime_prerequisite(condition: ast.expr, tree: ast.Module) -> bool:
    """Require a nonconstant prerequisite, rejecting literal skip switches."""
    if isinstance(condition, ast.BoolOp):
        return all(_has_runtime_prerequisite(part, tree) for part in condition.values)
    if isinstance(condition, ast.UnaryOp) and isinstance(condition.op, ast.Not):
        return _has_runtime_prerequisite(condition.operand, tree)
    if not isinstance(condition, (ast.Compare, ast.Call, ast.Name, ast.Attribute, ast.Subscript)):
        return False
    return any(
        isinstance(item, ast.Name)
        and not isinstance(_module_literal_expression(tree, item.id), ast.Constant)
        for item in ast.walk(condition)
    )


def classify_test_tier(tree: ast.Module, path: str) -> tuple[bool, bool, bool]:
    """Return known slow node-ID evidence and unresolved explicit selectors."""
    pytest_names, mark_names, param_names, fixture_names = _pytest_import_aliases(tree)
    marker_names = {
        marker
        for node in ast.walk(tree)
        if (
            marker := _pytest_mark_name_from_expr_aliases(
                node.func if isinstance(node, ast.Call) else node,
                pytest_names=pytest_names,
                mark_names=mark_names,
            )
        )
        is not None
    }
    slow_parameter_id, dynamic_ids, default_ids_unresolved = _pytest_parameter_nodeid_signals(
        tree,
        pytest_names=pytest_names,
        mark_names=mark_names,
        param_names=param_names,
        fixture_names=fixture_names,
    )
    local_collection_hook = any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in {"pytest_generate_tests", "pytest_collection_modifyitems"}
        for node in ast.walk(tree)
    )
    slow_nodeid_name = any(
        isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and "slow" in node.name.casefold()
        and (
            (isinstance(node, ast.ClassDef) and node.name.startswith("Test"))
            or (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name.startswith("test_")
            )
        )
        for node in ast.walk(tree)
    )
    path_requires_non_fast = (
        path.startswith(
            (
                "tests/integration/",
                "tests/performance/",
                "tests/unit/runtime/http/",
                "tests/unit/fabric/connectors/reference/",
            )
        )
        or "slow" in path.casefold()
    )
    marked_slow = bool(marker_names & {"slow", "integration", "performance", "benchmark"})
    return (
        path_requires_non_fast or slow_nodeid_name or marked_slow or slow_parameter_id,
        dynamic_ids or local_collection_hook,
        default_ids_unresolved,
    )


def _pytest_import_aliases(
    tree: ast.Module,
) -> tuple[set[str], set[str], set[str], set[str]]:
    """Resolve direct import aliases used by pytest markers and parameter helpers."""
    pytest_names = {"pytest"}
    mark_names: set[str] = set()
    param_names: set[str] = set()
    fixture_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "pytest":
                    pytest_names.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "pytest":
            for alias in node.names:
                name = alias.asname or alias.name
                if alias.name == "mark":
                    mark_names.add(name)
                elif alias.name == "param":
                    param_names.add(name)
                elif alias.name == "fixture":
                    fixture_names.add(name)
    return pytest_names, mark_names, param_names, fixture_names


def _pytest_mark_name_from_expr_aliases(
    expr: ast.expr,
    *,
    pytest_names: set[str],
    mark_names: set[str],
) -> str | None:
    if not isinstance(expr, ast.Attribute):
        return None
    owner = expr.value
    if (
        isinstance(owner, ast.Attribute)
        and owner.attr == "mark"
        and isinstance(owner.value, ast.Name)
        and owner.value.id in pytest_names
    ) or (isinstance(owner, ast.Name) and owner.id in mark_names):
        return expr.attr
    return None


def _pytest_parameter_nodeid_signals(
    tree: ast.Module,
    *,
    pytest_names: set[str],
    mark_names: set[str],
    param_names: set[str],
    fixture_names: set[str],
) -> tuple[bool, bool, bool]:
    """Inspect literal IDs and separate unknown explicit and default selectors."""
    slow_id = False
    unresolved = False
    default_ids_unresolved = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        marker = _pytest_mark_name_from_expr_aliases(
            node.func,
            pytest_names=pytest_names,
            mark_names=mark_names,
        )
        is_fixture = _is_pytest_helper_call(node, "fixture", pytest_names, fixture_names)
        if marker != "parametrize" and not is_fixture:
            continue
        values = (
            next((keyword.value for keyword in node.keywords if keyword.arg == "params"), None)
            if is_fixture
            else node.args[1]
            if len(node.args) > 1
            else next(
                (keyword.value for keyword in node.keywords if keyword.arg == "argvalues"),
                None,
            )
        )
        ids = (
            node.args[3]
            if not is_fixture and len(node.args) > 3
            else next((kw.value for kw in node.keywords if kw.arg == "ids"), None)
        )
        rows = _literal_sequence(values, tree)
        named = _literal_sequence(ids, tree)
        dynamic_ids = ids is not None and not _is_none(ids) and named is None
        unresolved |= dynamic_ids or any(kw.arg is None for kw in node.keywords)
        if rows is None:
            # Explicit IDs can still be read when values come from a generator.
            default_ids_unresolved |= values is not None and (
                not named or any(_is_none(x) for x in named)
            )
            for item in named or ():
                label = _literal_string(item, tree)
                slow_id |= label is not None and "slow" in label.casefold()
                unresolved |= label is None and not isinstance(item, ast.Constant)
            continue
        for index, row in enumerate(rows):
            # Pytest resolves a row's own ID before the decorator's IDs. A
            # None entry falls back to the value-derived ID for that row.
            explicit = None
            parts = [row]
            if isinstance(row, ast.Call) and _is_pytest_helper_call(
                row, "param", pytest_names, param_names
            ):
                explicit = next((kw.value for kw in row.keywords if kw.arg == "id"), None)
                unresolved |= any(kw.arg is None for kw in row.keywords)
                parts = row.args
            elif isinstance(row, (ast.List, ast.Tuple)) and not is_fixture:
                parts = row.elts
            if explicit is None or _is_none(explicit):
                explicit = named[index] if named and index < len(named) else None
            if explicit is not None and not _is_none(explicit):
                label = _literal_string(explicit, tree)
                slow_id |= label is not None and "slow" in label.casefold()
                unresolved |= label is None and not isinstance(explicit, ast.Constant)
                continue
            for part in parts:
                label = _literal_string(part, tree)
                slow_id |= label is not None and "slow" in label.casefold()
                default_ids_unresolved |= label is None and not isinstance(part, ast.Constant)
    return slow_id, unresolved, default_ids_unresolved


def _is_none(expression: ast.expr) -> bool:
    return isinstance(expression, ast.Constant) and expression.value is None


def _literal_sequence(expression: ast.expr | None, tree: ast.Module) -> list[ast.expr] | None:
    if isinstance(expression, ast.Name):
        expression = _module_literal_expression(tree, expression.id)
    if isinstance(expression, (ast.List, ast.Tuple)):
        return expression.elts
    return None


def _module_literal_expression(tree: ast.Module, name: str) -> ast.expr | None:
    matches: list[ast.expr] = []
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)
        ) or (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
            and node.value is not None
        ):
            matches.append(node.value)
    return matches[0] if len(matches) == 1 else None


def _literal_string(expression: ast.expr, tree: ast.Module) -> str | None:
    if isinstance(expression, ast.Constant) and isinstance(expression.value, str):
        return expression.value
    if isinstance(expression, ast.Name):
        literal = _module_literal_expression(tree, expression.id)
        if isinstance(literal, ast.Constant) and isinstance(literal.value, str):
            return literal.value
    return None


def _is_pytest_helper_call(
    expression: ast.Call, name: str, pytest_names: set[str], aliases: set[str]
) -> bool:
    func = expression.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr == name
        and isinstance(func.value, ast.Name)
        and func.value.id in pytest_names
    ) or (isinstance(func, ast.Name) and func.id in aliases)
