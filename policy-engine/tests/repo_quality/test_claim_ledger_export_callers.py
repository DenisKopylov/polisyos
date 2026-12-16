from __future__ import annotations

import ast
import io
import subprocess
import sys
import tokenize
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

import pytest

from tools.quality.validation.source_census_roles import (
    PythonSourceRole,
    classify_python_source_role,
    python_source_path_census,
)

_ROOT = Path(__file__).resolve().parents[2]
_RETAINED_EVIDENCE_ROLE: PythonSourceRole = "research_only"
_LEGACY_CLAIM_API_NAMES = {
    "append_and_persist_claim_event",
    "append_only_audit_summary",
    "blocked_claim_summary",
    "claim_ledger_inputs",
    "claim_ledger_summary",
    "claim_ledger_v2_inputs",
    "export_claim_ledger",
    "legacy_claim_ledger_export_status",
    "load_append_only_claim_ledger",
    "load_claim_ledger",
    "load_claim_ledger_as_append_only",
    "persist_append_only_claim_ledger",
    "persist_claim_ledger",
    "retention_window_for_export",
}
_PRIVATE_RAW_CLAIM_NAMES = {
    "_format_resolved_claim_ledger",
    "_persist_append_only_claim_ledger",
    "_persist_claim_bridge_pending",
    "_persist_claim_ledger",
}
_CALL_NAMES = (
    _LEGACY_CLAIM_API_NAMES
    | _PRIVATE_RAW_CLAIM_NAMES
    | {
        "ExecutionContext",
        "ClaimCapableExecutionContext",
        "prepare_initial_ledger",
        "finalize_initial_root",
    }
)
_CLAIM_AUTHORITY_MODULE = "src/polisyos/scientist/evidence/claims/head_index.py"
_DENOMINATOR_TEST = "tests/repo_quality/test_claim_ledger_export_callers.py"
_EXPECTED_CONTEXT_CONSTRUCTORS = {
    "src/polisyos/runtime/quality/workspace/loop.py",
    "src/polisyos/scientist/methods/backtesting/composition_bridge.py",
    "src/polisyos/scientist/orchestration/engine/runner/_activity_worker.py",
    "src/polisyos/scientist/orchestration/workflows/builder.py",
}
_EXPECTED_TEST_CLAIM_CONTEXT_CONSTRUCTORS = {
    "tests/_helpers/policy_bundle_views.py": 1,
    "tests/unit/scientist/methods/backtesting/test_composition_bridge.py": 1,
    "tests/unit/scientist/nodes/test_build_policy_output_bundle.py": 1,
    "tests/unit/scientist/orchestration/engine/test_retry.py": 3,
}
_TIMEOUT_WORKER = "src/polisyos/scientist/orchestration/engine/runner/_activity_worker.py"
_REFUSAL_PROBE = (
    "docs/superpowers/journals/gy-eight-gaps-evidence/c3/probes/c3_eval_safety_prerequisite.py"
)
_EXPECTED_INITIAL_ROOT_CALLERS = {
    "src/polisyos/scientist/nodes/builtins/decide/decision_packet/builder.py",
    "src/polisyos/scientist/nodes/builtins/decide/decision_packet/enrichment.py",
}


class _CallSite(NamedTuple):
    path: str
    line: int
    column: int


class _CandidateFileDenominator(NamedTuple):
    git_paths: frozenset[str]
    filesystem_paths: frozenset[str]
    paths_by_role: dict[PythonSourceRole, tuple[Path, ...]]


@lru_cache(maxsize=1)
def _candidate_file_denominator() -> _CandidateFileDenominator:
    """Reconcile every product Python path and retain its analysis role."""
    census = python_source_path_census(_ROOT)
    git_only = census.git_paths - census.filesystem_paths
    filesystem_only = census.filesystem_paths - census.git_paths
    if git_only or filesystem_only:
        raise AssertionError(
            "Git and filesystem Python source denominators differ "
            f"(Git-only={len(git_only)} {sorted(git_only)[:10]}, "
            f"filesystem-only={len(filesystem_only)} {sorted(filesystem_only)[:10]})"
        )

    paths_by_role: dict[PythonSourceRole, list[Path]] = {}
    for relative_path in sorted(census.git_paths):
        role = classify_python_source_role(relative_path)
        paths_by_role.setdefault(role, []).append(_ROOT / relative_path)

    return _CandidateFileDenominator(
        git_paths=census.git_paths,
        filesystem_paths=census.filesystem_paths,
        paths_by_role={role: tuple(paths) for role, paths in paths_by_role.items()},
    )


def _attribute_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _call_column(node: ast.Call) -> int:
    if isinstance(node.func, ast.Attribute) and node.func.end_col_offset is not None:
        return node.func.end_col_offset - len(node.func.attr)
    return node.col_offset


def _resolve_alias(name: str, aliases: dict[str, str]) -> str:
    observed: set[str] = set()
    while name in aliases and name not in observed:
        observed.add(name)
        name = aliases[name]
    return name


def _scan_ast_source(source: str | ast.Module, *, relative: str) -> dict[str, set[_CallSite]]:
    tree = ast.parse(source, filename=relative) if isinstance(source, str) else source
    calls: dict[str, set[_CallSite]] = {}

    class Scanner(ast.NodeVisitor):
        def __init__(self) -> None:
            self.scopes: list[dict[str, str]] = [{}]

        def _aliases(self) -> dict[str, str]:
            merged: dict[str, str] = {}
            for scope in self.scopes:
                merged.update(scope)
            return merged

        def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
            for alias in node.names:
                if alias.name != "*":
                    self.scopes[-1][alias.asname or alias.name] = alias.name

        def visit_Assign(self, node: ast.Assign) -> None:
            self.visit(node.value)
            value = _attribute_name(node.value)
            for target in node.targets:
                if not isinstance(target, ast.Name):
                    self.visit(target)
                    continue
                if value is None:
                    self.scopes[-1].pop(target.id, None)
                else:
                    self.scopes[-1][target.id] = _resolve_alias(value, self._aliases())

        def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
            if node.value is not None:
                self.visit(node.value)
            if isinstance(node.target, ast.Name):
                value = _attribute_name(node.value) if node.value is not None else None
                if value is None:
                    self.scopes[-1].pop(node.target.id, None)
                else:
                    self.scopes[-1][node.target.id] = _resolve_alias(value, self._aliases())

        def _visit_nested_scope(self, body: list[ast.stmt]) -> None:
            self.scopes.append({})
            for statement in body:
                self.visit(statement)
            self.scopes.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            for decorator in node.decorator_list:
                self.visit(decorator)
            for default in (*node.args.defaults, *node.args.kw_defaults):
                if default is not None:
                    self.visit(default)
            self._visit_nested_scope(node.body)

        visit_AsyncFunctionDef = visit_FunctionDef  # noqa: N815

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            for decorator in node.decorator_list:
                self.visit(decorator)
            for base in node.bases:
                self.visit(base)
            self._visit_nested_scope(node.body)

        def visit_Call(self, node: ast.Call) -> None:
            name = _attribute_name(node.func)
            if name is not None:
                canonical = _resolve_alias(name, self._aliases())
                calls.setdefault(canonical, set()).add(
                    _CallSite(relative, node.lineno, _call_column(node))
                )
            self.generic_visit(node)

    Scanner().visit(tree)
    return calls


def _token_statements(source: str) -> tuple[tuple[tokenize.TokenInfo, ...], ...]:
    statements: list[tuple[tokenize.TokenInfo, ...]] = []
    current: list[tokenize.TokenInfo] = []
    ignored = {
        tokenize.ENCODING,
        tokenize.ENDMARKER,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.NL,
        tokenize.COMMENT,
    }
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type in ignored:
            continue
        if token.type == tokenize.NEWLINE:
            if current:
                statements.append(tuple(current))
                current = []
            continue
        current.append(token)
    if current:
        statements.append(tuple(current))
    return tuple(statements)


def _token_aliases(
    statements: tuple[tuple[tokenize.TokenInfo, ...], ...],
) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for statement in statements:
        strings = [token.string for token in statement]
        if strings[:1] == ["from"] and "import" in strings:
            position = strings.index("import") + 1
            while position < len(strings):
                imported = strings[position]
                if not imported.isidentifier():
                    position += 1
                    continue
                local = imported
                if position + 2 < len(strings) and strings[position + 1] == "as":
                    local = strings[position + 2]
                    position += 3
                else:
                    position += 1
                aliases[local] = imported
        if len(strings) >= 3 and strings[0].isidentifier() and strings[1] == "=":
            value_names = [value for value in strings[2:] if value.isidentifier()]
            if value_names:
                aliases[strings[0]] = value_names[-1]
    return aliases


def _scan_tokens_source(source: str, *, relative: str) -> dict[str, set[_CallSite]]:
    statements = _token_statements(source)
    aliases: dict[str, str] = {}
    calls: dict[str, set[_CallSite]] = {}
    for statement in statements:
        strings = [token.string for token in statement]
        for index, token in enumerate(statement[:-1]):
            if token.type != tokenize.NAME or statement[index + 1].string != "(":
                continue
            previous = statement[index - 1].string if index else None
            if previous in {"class", "def"}:
                continue
            canonical = _resolve_alias(token.string, aliases)
            calls.setdefault(canonical, set()).add(
                _CallSite(relative, token.start[0], token.start[1])
            )
        statement_aliases = _token_aliases((statement,))
        assigned = strings[0] if len(strings) >= 2 and strings[1] == "=" else None
        if isinstance(assigned, str) and assigned.isidentifier() and not statement_aliases:
            aliases.pop(assigned, None)
        else:
            for name, target in statement_aliases.items():
                aliases[name] = _resolve_alias(target, aliases)
    return calls


@lru_cache(maxsize=1)
def _walk_denominator() -> tuple[
    dict[str, set[_CallSite]],
    dict[str, set[_CallSite]],
    dict[str, set[str]],
    dict[str, set[str]],
]:
    ast_calls: dict[str, set[_CallSite]] = {}
    token_calls: dict[str, set[_CallSite]] = {}
    imports: dict[str, set[str]] = {}
    exports: dict[str, set[str]] = {}
    paths_by_role = _candidate_file_denominator().paths_by_role
    # Historical research files remain in the reconciled path denominator. They
    # are evidence, not active source, and may contain incomplete archived postimages.
    active_sources = sorted(
        source
        for role, paths in paths_by_role.items()
        if role != _RETAINED_EVIDENCE_ROLE
        for source in paths
    )
    for source in active_sources:
        relative = source.relative_to(_ROOT).as_posix()
        text = source.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(source))
        # Parse every active file, including unrelated syntax failures. An
        # ASCII identifier or alias origin must occur literally in its module.
        # Non-ASCII names may normalize, and export strings may be escaped.
        if (
            text.isascii()
            and "__all__" not in text
            and not any(name in text for name in _CALL_NAMES)
        ):
            continue
        for name, rows in _scan_ast_source(tree, relative=relative).items():
            if name in _CALL_NAMES:
                ast_calls.setdefault(name, set()).update(rows)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name in _LEGACY_CLAIM_API_NAMES:
                        imports.setdefault(alias.name, set()).add(relative)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if not any(
                    isinstance(target, ast.Name) and target.id == "__all__" for target in targets
                ):
                    continue
                value = node.value
                if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
                    for item in value.elts:
                        if isinstance(item, ast.Constant) and item.value in _LEGACY_CLAIM_API_NAMES:
                            exports.setdefault(item.value, set()).add(relative)
        for name, rows in _scan_tokens_source(text, relative=relative).items():
            if name in _CALL_NAMES:
                token_calls.setdefault(name, set()).update(rows)
    return ast_calls, token_calls, imports, exports


def test_raw_claim_persistence_has_zero_production_callers_outside_authority() -> None:
    ast_calls, token_calls, _, _ = _walk_denominator()
    watched = _LEGACY_CLAIM_API_NAMES | _PRIVATE_RAW_CLAIM_NAMES
    external = {
        name: sorted(
            row
            for row in ast_calls.get(name, set()) | token_calls.get(name, set())
            if row.path.startswith("src/") and row.path != _CLAIM_AUTHORITY_MODULE
        )
        for name in sorted(watched)
    }

    assert not {name: rows for name, rows in external.items() if rows}


def test_complete_old_export_caller_denominator_is_zero() -> None:
    ast_calls, token_calls, imports, exports = _walk_denominator()
    external = {
        name: {
            "ast_calls": sorted(ast_calls.get(name, set())),
            "token_calls": sorted(token_calls.get(name, set())),
            "imports": sorted(imports.get(name, set()) - {_CLAIM_AUTHORITY_MODULE}),
            "exports": sorted(exports.get(name, set()) - {_CLAIM_AUTHORITY_MODULE}),
        }
        for name in sorted(_LEGACY_CLAIM_API_NAMES)
    }

    assert all(
        not row["ast_calls"]
        and not row["token_calls"]
        and not row["imports"]
        and not row["exports"]
        for row in external.values()
    ), external


def _context_call(site: _CallSite) -> ast.Call:
    source = (_ROOT / site.path).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=site.path)
    (call,) = (
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and node.lineno == site.line
        and _call_column(node) == site.column
    )
    return call


def _assert_default_owner_bound_to_store(call: ast.Call) -> None:
    kwargs = {item.arg: item.value for item in call.keywords}
    assert None not in kwargs
    assert isinstance(kwargs.get("store"), ast.Name)
    owner = kwargs.get("claim_ledger_owner")
    assert isinstance(owner, ast.Call)
    assert isinstance(owner.func, ast.Name) and owner.func.id == "build_default_claim_ledger_owner"
    assert not owner.args
    (binding,) = owner.keywords
    assert binding.arg == "store" and ast.dump(binding.value) == ast.dump(kwargs["store"])


def test_all_execution_context_constructors_preserve_their_claim_boundary() -> None:
    ast_calls, token_calls, _, _ = _walk_denominator()
    ast_base = ast_calls.get("ExecutionContext", set())
    ast_claim = ast_calls.get("ClaimCapableExecutionContext", set())

    assert ast_base == token_calls.get("ExecutionContext", set())
    assert ast_claim == token_calls.get("ClaimCapableExecutionContext", set())
    # These two explicit base contexts cannot persist a claim. Do not grant
    # an owner port to either a restricted timeout task or a safety refusal probe.
    plain = [row for row in ast_base if not row.path.startswith("tests/")]
    assert Counter(row.path for row in plain) == {_TIMEOUT_WORKER: 1, _REFUSAL_PROBE: 1}
    for row in plain:
        call = _context_call(row)
        kwargs = {item.arg: item.value for item in call.keywords}
        assert not call.args and None not in kwargs and "claim_ledger_owner" not in kwargs
        run = kwargs["run"]
        if row.path == _TIMEOUT_WORKER:
            assert ast.unparse(run) == "lifecycle.worker_view()"
            assert ast.unparse(kwargs["_engine_invocation"]) == "engine_binding"
        else:
            assert isinstance(run, ast.Constant) and run.value is None

    production = [row for row in ast_claim if not row.path.startswith("tests/")]
    assert Counter(row.path for row in production) == dict.fromkeys(
        _EXPECTED_CONTEXT_CONSTRUCTORS, 1
    )
    for site in production:
        _assert_default_owner_bound_to_store(_context_call(site))
    assert (
        Counter(row.path for row in ast_claim if row.path.startswith("tests/"))
        == _EXPECTED_TEST_CLAIM_CONTEXT_CONSTRUCTORS
    )


@pytest.mark.parametrize("owner", ["None", "build_default_claim_ledger_owner(store=other)"])
def test_claim_context_rejects_missing_or_foreign_store_owner(owner: str) -> None:
    call = ast.parse(
        f"ClaimCapableExecutionContext(store=selected, claim_ledger_owner={owner})", mode="eval"
    ).body
    assert isinstance(call, ast.Call)
    with pytest.raises(AssertionError):
        _assert_default_owner_bound_to_store(call)


def test_new_initial_producer_or_unenumerated_legacy_root_fails_denominator() -> None:
    ast_calls, token_calls, _, _ = _walk_denominator()
    observed = ast_calls.get("prepare_initial_ledger", set()) | ast_calls.get(
        "finalize_initial_root", set()
    )
    token_observed = token_calls.get("prepare_initial_ledger", set()) | token_calls.get(
        "finalize_initial_root", set()
    )
    observed = {
        row
        for row in observed
        if row.path.startswith("src/") and row.path != _CLAIM_AUTHORITY_MODULE
    }
    token_observed = {
        row
        for row in token_observed
        if row.path.startswith("src/") and row.path != _CLAIM_AUTHORITY_MODULE
    }

    assert observed == token_observed
    assert {row.path for row in observed} == _EXPECTED_INITIAL_ROOT_CALLERS


def test_complete_denominator_follows_import_and_assignment_aliases() -> None:
    source = """
from owner import persist_claim_ledger as save
from context import ExecutionContext as EC
save()
Alias = EC
Alias()
"""

    ast_calls = _scan_ast_source(source, relative="candidate.py")
    token_calls = _scan_tokens_source(source, relative="candidate.py")

    assert ast_calls == token_calls
    assert set(ast_calls) == {"ExecutionContext", "persist_claim_ledger"}


def test_complete_denominator_uses_reaching_alias_not_later_reassignment() -> None:
    source = """
from context import ExecutionContext as EC
EC()
EC = OtherContext
EC()
"""

    ast_calls = _scan_ast_source(source, relative="candidate.py")
    token_calls = _scan_tokens_source(source, relative="candidate.py")

    assert ast_calls == token_calls
    assert ast_calls["ExecutionContext"] == {_CallSite("candidate.py", 3, 0)}
    assert ast_calls["OtherContext"] == {_CallSite("candidate.py", 5, 0)}


def test_candidate_file_denominators_reconcile_independently() -> None:
    denominator = _candidate_file_denominator()
    classified = {
        source.relative_to(_ROOT).as_posix()
        for paths in denominator.paths_by_role.values()
        for source in paths
    }

    assert denominator.git_paths == denominator.filesystem_paths
    assert classified == denominator.git_paths
    retained_evidence = denominator.paths_by_role.get(_RETAINED_EVIDENCE_ROLE, ())
    assert retained_evidence
    assert all(
        classify_python_source_role(source.relative_to(_ROOT).as_posix()) == _RETAINED_EVIDENCE_ROLE
        for source in retained_evidence
    )
    assert all(
        source.relative_to(_ROOT).as_posix().startswith("docs/research/")
        for source in retained_evidence
    )


def test_candidate_file_reconciliation_honors_git_ignores(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = tmp_path / "repository"
    product = repository / "policy-engine"
    repository.mkdir()
    product.mkdir()
    subprocess.run(["git", "init", "-q", str(repository)], check=True)
    (repository / ".gitignore").write_text("/policy-engine/src/ignored/\n", encoding="utf-8")
    ignored = product / "src" / "ignored"
    ignored.mkdir(parents=True)
    force_tracked = ignored / "force_tracked.py"
    force_tracked.write_text("TRACKED = True\n", encoding="utf-8")
    ignored_untracked = ignored / "ignored_untracked.py"
    ignored_untracked.write_text("IGNORED = True\n", encoding="utf-8")
    admissible_untracked = product / "src" / "admissible.py"
    admissible_untracked.write_text("ADMISSIBLE = True\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repository), "add", ".gitignore", "policy-engine/src/admissible.py"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repository), "add", "-f", "policy-engine/src/ignored/force_tracked.py"],
        check=True,
    )

    with monkeypatch.context() as context:
        context.setattr(sys.modules[__name__], "_ROOT", product)
        _candidate_file_denominator.cache_clear()
        _walk_denominator.cache_clear()
        try:
            denominator = _candidate_file_denominator()
        finally:
            _candidate_file_denominator.cache_clear()
            _walk_denominator.cache_clear()

    expected = {"src/admissible.py", "src/ignored/force_tracked.py"}
    classified = {
        source.relative_to(product).as_posix()
        for paths in denominator.paths_by_role.values()
        for source in paths
    }
    assert denominator.git_paths == expected
    assert denominator.filesystem_paths == expected
    assert classified == expected
    classified_paths = {source for paths in denominator.paths_by_role.values() for source in paths}
    assert ignored_untracked not in classified_paths

    force_tracked.unlink()
    with monkeypatch.context() as context:
        context.setattr(sys.modules[__name__], "_ROOT", product)
        _candidate_file_denominator.cache_clear()
        _walk_denominator.cache_clear()
        try:
            with pytest.raises(AssertionError, match="denominators differ"):
                _candidate_file_denominator()
        finally:
            _candidate_file_denominator.cache_clear()
            _walk_denominator.cache_clear()


def test_candidate_file_denominator_rejects_unknown_source_family(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = tmp_path / "repository"
    product = repository / "policy-engine"
    unknown = product / "unallocated" / "new.py"
    unknown.parent.mkdir(parents=True)
    unknown.write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repository)], check=True)

    with monkeypatch.context() as context:
        context.setattr(sys.modules[__name__], "_ROOT", product)
        _candidate_file_denominator.cache_clear()
        try:
            with pytest.raises(AssertionError, match="unclassified Python/stub path"):
                _candidate_file_denominator()
        finally:
            _candidate_file_denominator.cache_clear()


def test_active_malformed_python_source_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = tmp_path / "repository"
    product = repository / "policy-engine"
    malformed = product / "src" / "malformed.py"
    malformed.parent.mkdir(parents=True)
    malformed.write_text("def incomplete(:\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repository)], check=True)

    with monkeypatch.context() as context:
        context.setattr(sys.modules[__name__], "_ROOT", product)
        _candidate_file_denominator.cache_clear()
        _walk_denominator.cache_clear()
        try:
            with pytest.raises(SyntaxError):
                _walk_denominator()
            malformed.write_text(
                "from owner import persist_claim_ledger as save\nsave()\n", encoding="utf-8"
            )
            # Neither the split export nor the normalized identifier has
            # a literal watched name in its source.
            other = malformed.with_name("other.py")
            other.write_text("__all__ = ['load_' 'claim_ledger']\n", encoding="utf-8")
            malformed.with_name("normalized.py").write_text(
                "\N{FULLWIDTH LATIN CAPITAL LETTER E}xecutionContext()\n", encoding="utf-8"
            )
            _candidate_file_denominator.cache_clear()
            ast_calls, token_calls, imports, exports = _walk_denominator()
            assert (
                ast_calls["persist_claim_ledger"]
                == token_calls["persist_claim_ledger"]
                == {_CallSite("src/malformed.py", 2, 0)}
            )
            assert imports["persist_claim_ledger"] == {"src/malformed.py"}
            assert exports["load_claim_ledger"] == {"src/other.py"}
            assert ast_calls["ExecutionContext"] == {_CallSite("src/normalized.py", 1, 0)}
        finally:
            _candidate_file_denominator.cache_clear()
            _walk_denominator.cache_clear()


def test_public_export_api_accepts_owner_key_not_ledger_bytes_or_ref() -> None:
    from polisyos.scientist.evidence.claims.head_index import ClaimLedgerExportService

    tree = ast.parse((_ROOT / _CLAIM_AUTHORITY_MODULE).read_text(encoding="utf-8"))
    service = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == ClaimLedgerExportService.__name__
    )
    export = next(
        node for node in service.body if isinstance(node, ast.FunctionDef) and node.name == "export"
    )
    parameters = {argument.arg for argument in (*export.args.args, *export.args.kwonlyargs)}

    assert parameters == {"self", "owner_key", "audience"}


def test_fake_head_or_artifact_store_cannot_enter_export_method() -> None:
    from polisyos.scientist.evidence.claims.head_index import ClaimLedgerExportService

    annotations = ClaimLedgerExportService.export.__annotations__

    assert "store" not in annotations
    assert "ledger" not in annotations
    assert "head" not in annotations
    assert "ledger_ref" not in annotations
