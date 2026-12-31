"""Distinguish retained N5 initializer import evidence from matching live aliases."""

from __future__ import annotations

import ast
import hashlib
import importlib
import json
import subprocess
import sys
import types
import zipfile
from pathlib import Path
from typing import Any

import pytest

from polisyos.runtime.quality import confidence_ledger as ledger


@pytest.mark.integration
def test_retained_signing_defaults_bind_warmed_native_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Project the four real Signing paths through their installed consumers."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    if sys.platform == "win32":
        pytest.skip("requires the CPython PosixPath profile")

    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    signing = importlib.import_module("polisyos.core.artifacts.signing")
    provenance = importlib.import_module("polisyos.core.audit._assembler_provenance")
    rotation = importlib.import_module("polisyos.core.security.rotation")
    crypto = importlib.import_module("polisyos.core.components._cli_crypto")
    modules = (signing, provenance, rotation, crypto)
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix()) for module in modules
    )
    selected = {
        "DEFAULT_PRIVATE_KEY_PATH": ("private_key_file", crypto),
        "DEFAULT_TRUST_DIR": ("trust_dir", rotation),
        "DEFAULT_REVOKED_DIR": ("revoked_dir", rotation),
        "DEFAULT_IDENTITIES_PATH": ("identities_path", rotation),
    }
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    capture = observed.capture
    for module, (name, relative) in zip(modules, closure, strict=True):
        assert observed.retains_repository_source(module, name, Path(relative))
    config = signing.SigningConfig()
    for name, (field, consumer) in selected.items():
        value = capture.completed_binding(signing.__name__, name)
        assert value is vars(signing)[name] is vars(consumer)[name]
        assert value is signing.SigningConfig.model_fields[field].default
        assert value is getattr(config, field)
        assert type(value).__name__ == "PosixPath"
        [event] = [
            item
            for item in observed.events[(consumer.__name__, signing.__name__)]
            if item.caller_code is capture.completed(consumer.__name__).code
            and name in item.requested_exports
        ]
        capture.assert_import_binding(event, importer_attribute=name, provider_export=name)

    def project(
        recorded: ledger._N5LockedOptionalImports | None = observed,
    ) -> tuple[str, tuple[tuple[str, str], ...]]:
        return ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=recorded
        )

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        first = project()
        rows = json.loads(first[0])["bindings"]
        assert {
            row["attribute"]
            for row in rows
            if row["provider"] == signing.__name__
            and row["selected"] == "true"
            and row["attribute"] in selected
        } == set(selected)
        refusal = (
            r"side-effecting direct source assignment is unresolved: .*\.DEFAULT_IDENTITIES_PATH"
        )
        value = signing.DEFAULT_IDENTITIES_PATH
        assert type(value._raw_paths) is list and len(value._raw_paths) == 1
        assert value._str == value._raw_paths[0] and value._hash == hash(value._str)

        with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
            project(None)
        with monkeypatch.context() as mutation:
            mutation.delitem(observed.events, (signing.__name__, "pathlib"))
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                project()
        with monkeypatch.context() as mutation:

            def foreign_path(*_args: object, **_kwargs: object) -> None:
                pytest.fail("selected constructor must never be called during qualification")

            mutation.setattr(signing, "Path", foreign_path)
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                project()

        for slot, replacement in (
            ("_raw_paths", ["foreign.json"]),
            ("_str", "foreign.json"),
            ("_str_normcase_cached", "foreign.json"),
            ("_info", object()),
        ):
            with monkeypatch.context() as mutation:
                mutation.setattr(value, slot, replacement, raising=slot != "_info")
                with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                    project()

        with monkeypatch.context() as mutation:
            mutation.delattr(value, "_str")
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                project()
            assert not hasattr(value, "_str")

        pathlib = importlib.import_module("pathlib")
        posixpath = importlib.import_module("posixpath")
        alternate_parser = types.ModuleType("alternate_posix_parser")
        vars(alternate_parser).update(vars(posixpath))
        # Rebinding the class parser may change hashes of verifier-owned Path
        # keys. Keep the mutated check's caches out of the stable analysis pass.
        parser_analysis = ledger._IntegrityAnalysisContext()
        parser_recorded = ledger._n5_locked_optional_imports(root, parser_analysis)
        assert parser_recorded is not None
        parser_token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(parser_analysis)
        try:
            with monkeypatch.context() as mutation:
                mutation.setattr(pathlib.PurePosixPath, "parser", alternate_parser)
                assert (
                    parser_recorded.capture.completed_binding(
                        signing.__name__, "DEFAULT_IDENTITIES_PATH"
                    )
                    is value
                )
                with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                    project(parser_recorded)
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(parser_token)

        original_splitroot = posixpath.splitroot

        def replaced_splitroot(path: str) -> tuple[str, str, str]:
            if path == value._raw_paths[0]:
                pytest.fail("qualification must not call the replaced lexical parser")
            return original_splitroot(path)

        with monkeypatch.context() as mutation:
            mutation.setattr(posixpath, "splitroot", replaced_splitroot)
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                project()

        original_str = type(value).__str__

        def selected_str(path: Path) -> str:
            if path is value:
                pytest.fail("qualification must not render the selected path")
            return original_str(path)

        with monkeypatch.context() as mutation:
            mutation.setattr(type(value), "__str__", selected_str)
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                project()

        class ShadowStringType(type):
            def __instancecheck__(cls, candidate: object) -> bool:
                return isinstance(candidate, str)

            def __call__(cls, candidate: object) -> str:
                if candidate is value:
                    pytest.fail("qualification must not call a shadowed global on selected path")
                return str(candidate)

        class ShadowString(metaclass=ShadowStringType):
            pass

        with monkeypatch.context() as mutation:
            mutation.setattr(pathlib, "str", ShadowString, raising=False)
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                project()
        assert project() == first
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


def test_retained_path_literal_requires_earlier_native_constructor(tmp_path: Path) -> None:
    """Distinguish source order and the actual held type from equal-looking coordinates."""
    if sys.platform == "win32":
        pytest.skip("requires the CPython PosixPath profile")
    product = Path(__file__).resolve().parents[4]
    program = r'''
import hashlib
import importlib
import importlib.util
from pathlib import Path, PosixPath
import sys

product, root = (Path(argument).resolve() for argument in sys.argv[1:])
root = root / "checkout"
root.mkdir()
site = Path(sys.prefix) / "lib/python3.14/site-packages"
sys.path[:0] = [str(root), str(product / "src"), str(site)]
original_meta_path = sys.meta_path[:]

def load_source(name, relative):
    spec = importlib.util.spec_from_file_location(name, product / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module

ledger = load_source("_path_fixture_ledger", "src/polisyos/runtime/quality/confidence_ledger.py")
recorder = load_source("_path_fixture_recorder", "tools/loaded_execution_capture.py")
sys.meta_path[:] = original_meta_path
name = "tools._retained_path_literals"
sources = {
    "tools": ("tools/__init__.py", b""),
    name: ("tools/_retained_path_literals.py", b"""from pathlib import Path as Constructor, PosixPath

STOCK = Constructor("//anchor/./directory/..//")
MULTIPLE = Constructor("first", "second")

globals()["Late"] = Constructor
LATE = Late("late")
from pathlib import Path as Late

class CustomPath(PosixPath):
    __slots__ = ()
    def __str__(self):
        raise AssertionError("path verifier called the selected object")
    def __fspath__(self):
        raise AssertionError("path verifier used the selected object's filesystem protocol")

WRONG_CLASS = Constructor("foreign")
WRONG_CLASS.__class__ = CustomPath
"""),
}
roster = {}
for module, (relative, data) in sources.items():
    source = root / relative
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(data)
    roster[module] = recorder.ExpectedSource(relative, hashlib.sha256(data).hexdigest())
exports = ("STOCK", "MULTIPLE", "LATE", "WRONG_CLASS")
assert "tools" not in sys.modules
capture = recorder.SourceExecutionCapture(root, roster, exports={name: set(exports)})
capture.install()
provider = importlib.import_module(name)
assert type(provider.WRONG_CLASS) is provider.CustomPath
assert capture.completed_binding(name, "WRONG_CLASS") is provider.WRONG_CLASS
assert type(provider.STOCK) is PosixPath and not hasattr(provider.STOCK, "_str")
analysis = ledger._IntegrityAnalysisContext()
observed = ledger._N5LockedOptionalImports(root, analysis, capture, lambda _: None)
tree = analysis.source_tree(root / sources[name][0])
[(kind, late_import, _)] = ledger._module_scope_direct_binding_sites(tree, "Late")
[(_, late_call, _)] = ledger._module_scope_direct_binding_sites(tree, "LATE")
assert kind == "import_from" and late_import.lineno > late_call.lineno
index = ledger._AuthorityImportClosureSourceIndex({}, {}, n5_recorded_optional_imports=observed)
token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
try:
    def route(export):
        return ledger._source_module_import_route(
            root, name, export, directory_entries={}, source_index=index
        )
    def refuse(export):
        try:
            route(export)
        except ledger.ConfidenceLedgerError as exc:
            assert exc.detail == f"side-effecting direct source assignment is unresolved: {name}.{export}"
        else:
            raise AssertionError(f"unqualified path admitted: {export}")

    refuse("STOCK")
    assert not hasattr(provider.STOCK, "_str")
    assert str(provider.STOCK) == "//anchor/directory/.."
    assert hash(provider.STOCK) == hash("//anchor/directory/..")
    selected = ("symbol", name, "STOCK")
    assert route("STOCK") == selected
    for export in ("MULTIPLE", "LATE", "WRONG_CLASS"):
        refuse(export)
    assert capture.diagnostic().phase == "collecting"
    assert route("STOCK") == selected
finally:
    ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

# A fresh analysis must bind the same physical repository file as the recorder.
relative = Path(sources[name][0])
assert observed.retains_repository_source(provider, name, relative)
held = root / relative
external = root.parent / "same-bytes.py"
held.replace(external)
held.symlink_to(external)
assert held.read_bytes() == sources[name][1]
fresh = ledger._N5LockedOptionalImports(root, ledger._IntegrityAnalysisContext(), capture, lambda _: None)
assert not fresh.retains_repository_source(provider, name, relative)
'''
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", program, str(product), str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "profile",
    [
        "locked-provider",
        "locked-provider-exception",
        "ordinary-fallback",
        "ordinary-fallback-exception",
        "first-party-alias",
        "first-party-loader",
        "package-reexport",
        "unconsumed-alias",
        "module-alias",
        "atomic-bank",
    ],
)
def test_n5_capture_requires_actual_initializer_and_locked_members(
    tmp_path: Path, profile: str
) -> None:
    """Retain the selected import relationship across local and wheel source."""
    root = tmp_path.resolve()
    product = Path(__file__).resolve().parents[4]
    sources = {
        "tools/__init__.py": "",
        "tools/_e02_locked_wrapper.py": (
            "try:\n"
            + "    from e02_locked_provider import Model, SVC\n"
            + "    AVAILABLE = True\n"
            + ("except Exception:\n" if profile.endswith("-exception") else "except ImportError:\n")
            + "    AVAILABLE = False\n"
            + "    class Model:\n"
            + "        def predict(self): return -17\n"
        ),
        "tools/_e02_locked_consumer.py": (
            "from tools._e02_locked_wrapper import AVAILABLE, Model as Selected\n"
            "def observed(): return Selected().predict()\n"
        ),
        "tools/_e02_first_party_optional.py": (
            "try:\n"
            "    from ._e02_first_party_forward import selected\n"
            "except ModuleNotFoundError:\n"
            "    def selected(): return -23\n"
        ),
        "tools/_e02_first_party_forward.py": "from ._e02_first_party_base import selected\n",
        "tools/_e02_first_party_base.py": "def selected(): return 23\n",
        "tools/_e02_first_party_consumer.py": (
            "from ._e02_first_party_optional import selected\ndef observed(): return selected()\n"
        ),
        "tools/_e02_package_reexport/__init__.py": (
            "from enum import Enum\n"
            "class Domain(str, Enum):\n    VALUE = 'policy'\n"
            "def measure(): return 29\n"
        ),
        "tools/_e02_package_forward.py": "from ._e02_package_reexport import measure as selected\n",
        "tools/_e02_package_consumer.py": (
            "from ._e02_package_forward import selected as run\ndef observed(): return run()\n"
        ),
        "tools/_e02_module_aliases.py": (
            "import e02_locked_provider as family\nimport e02_locked_provider.base as leaf\n"
        ),
    }
    if profile == "atomic-bank":
        sources["tools/_e02_atomic_wrapper.py"] = (
            "from __future__ import annotations\n"
            "ROOT_ERROR: Exception | None = None\n"
            "BANK_ERROR: Exception | None = None\n"
            "try:\n"
            "    import e02_locked_provider\n"
            "except Exception as exc:\n"
            "    e02_locked_provider = None\n"
            "    ROOT_ERROR = exc\n"
            "try:\n"
            "    if e02_locked_provider is None:\n"
            "        raise RuntimeError('provider required')\n"
            "    from e02_locked_provider import Model, measure\n"
            "    from e02_locked_provider.base import SVC\n"
            "except Exception as exc:\n"
            "    Model = None\n"
            "    measure = None\n"
            "    SVC = None\n"
            "    BANK_ERROR = exc\n"
        )
        sources["tools/_e02_atomic_consumer.py"] = (
            "from tools._e02_atomic_wrapper import Model, measure\n"
            "def observed(): return Model().predict() + measure(4)\n"
            "def deferred():\n"
            "    from tools._e02_atomic_wrapper import SVC\n"
            "    return SVC().predict()\n"
        )
    for relative, content in sources.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    wheel_sources = {
        "e02_locked_provider/__init__.py": (
            "from .base import Model, SVC, measure\n"
            if profile == "atomic-bank"
            else "from .base import Model, SVC\n"
        ),
        "e02_locked_provider/base.py": (
            "class Model:\n    def predict(self): return 17\n"
            "class SVC:\n    def predict(self): return 29\n"
            + ("def measure(value): return value * 2\n" if profile == "atomic-bank" else "")
        ),
        "e02_locked_provider-1.0.dist-info/METADATA": (
            "Metadata-Version: 2.1\nName: e02-locked-provider\nVersion: 1.0\n\n"
        ),
        "e02_locked_provider-1.0.dist-info/WHEEL": (
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n\n"
        ),
        "e02_locked_provider-1.0.dist-info/RECORD": (
            "e02_locked_provider/__init__.py,,\ne02_locked_provider/base.py,,\n"
        ),
    }
    wheel = root / "e02_locked_provider-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for relative, content in wheel_sources.items():
            archive.writestr(relative, content)
            path = root / "site" / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    lock = root / "uv.lock"
    lock.write_text(
        '[[package]]\nname = "e02-locked-provider"\nversion = "1.0"\n'
        f'wheels = [{{ url = "https://example.invalid/{wheel.name}", '
        f'hash = "sha256:{digest}", size = {wheel.stat().st_size} }}]\n',
        encoding="utf-8",
    )
    result = subprocess.run(  # noqa: S603 - fixed local interpreter and source probe
        [sys.executable, "-I", "-S", "-B", "-c", _PROBE, str(product), str(root), profile],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("profile", ["provider", "fallback"])
def test_observability_optional_candidate_keeps_live_selected_binding(
    tmp_path: Path, profile: str
) -> None:
    """Source discovery stays cold while runtime binds provider or the real fallback."""
    product = Path(__file__).resolve().parents[4]
    result = subprocess.run(  # noqa: S603 - fixed local interpreter and source probe
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            _OBSERVABILITY_PROBE,
            str(product),
            str(tmp_path),
            profile,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_n11_atomic_optional_search_candidates_nominate_only_the_owner() -> None:
    """The real dependency bank is discoverable without executing either arm."""

    root = ledger._loaded_policy_engine_root()
    owner = "polisyos.scientist.methods.search.strategies._deps"
    exports = (
        "torch",
        "ExactMarginalLogLikelihood",
        "ExpectedHypervolumeImprovement",
        "ExpectedImprovement",
        "ModelListGP",
        "NondominatedPartitioning",
        "Normalize",
        "ProbabilityOfImprovement",
        "SingleTaskGP",
        "Standardize",
        "SumMarginalLogLikelihood",
        "UpperConfidenceBound",
        "fit_gpytorch_mll",
        "is_non_dominated",
        "optimize_acqf",
        "qExpectedHypervolumeImprovement",
        "qExpectedImprovement",
    )
    modules_before = {
        name: sys.modules.get(name) for name in (owner, "torch", "botorch", "gpytorch")
    }
    index = ledger._AuthorityImportClosureSourceIndex({}, {}, source_closure_candidate=True)
    for export in exports:
        result = ledger._source_module_import_route_candidate(
            root, owner, export, directory_entries={}, source_index=index, discovery_only=True
        )
        assert result.route == ("module", owner, None)
        assert result.binding_basis == "source_expression"
        with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported direct source binding"):
            ledger._source_module_import_route(
                root, owner, export, directory_entries={}, source_index=index
            )
    with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported direct source binding"):
        ledger._source_module_import_route_candidate(
            root,
            owner,
            "ExactMarginalLogLikelihood",
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
            discovery_only=True,
        )

    assert all(sys.modules.get(name) is previous for name, previous in modules_before.items())


@pytest.mark.parametrize(
    "changes",
    [
        (
            (
                "from gpytorch.mlls import ExactMarginalLogLikelihood, SumMarginalLogLikelihood",
                "from gpytorch.mlls import SumMarginalLogLikelihood",
            ),
        ),
        (
            (
                "if torch is None:  # type: ignore[truthy-function]\n        raise RuntimeError",
                "if torch is not None:  # type: ignore[truthy-function]\n        raise RuntimeError",
            ),
        ),
        (
            (
                "    from botorch import fit_gpytorch_mll",
                "    note_selection()\n    from botorch import fit_gpytorch_mll",
            ),
        ),
        (("BOTORCH_IMPORT_ERROR = exc", "BOTORCH_IMPORT_ERROR = None"),),
        (("def require_torch()", "torch = None\n\n\ndef require_torch()"),),
        (("def require_torch()", "RuntimeError = Exception\n\n\ndef require_torch()"),),
        (
            (
                "def require_torch()",
                "TYPE_CHECKING = True\nif TYPE_CHECKING:\n"
                "    RuntimeError = Exception\n\ndef require_torch()",
            ),
        ),
        (("def require_torch()", "globals()['torch'] = None\n\n\ndef require_torch()"),),
        (
            (
                "from botorch import fit_gpytorch_mll",
                "from botorch import fit_gpytorch_mll as RuntimeError",
            ),
            ("fit_gpytorch_mll = None", "RuntimeError = None"),
        ),
    ],
    ids=(
        "import_removed",
        "opposite_guard",
        "extra_success_effect",
        "caught_cause_replaced",
        "prerequisite_rebound",
        "guard_exception_rebound",
        "outer_conditional_exception_rebound",
        "indirect_outer_rebind",
        "guard_exception_bound_in_arm",
    ),
)
def test_n11_atomic_optional_source_candidate_requires_the_complete_arm(
    tmp_path: Path, changes: tuple[tuple[str, str], ...]
) -> None:
    """A remaining None slot does not name a provider when the arm is invalid."""

    root = ledger._loaded_policy_engine_root()
    source = (root / "src/polisyos/scientist/methods/search/strategies/_deps.py").read_text()
    for original, replacement in changes:
        assert source.count(original) == 1
        source = source.replace(original, replacement)

    package = tmp_path / "tools"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "_deps.py").write_text(source)

    with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported direct source binding"):
        ledger._source_module_import_route_candidate(
            tmp_path,
            "tools._deps",
            "ExactMarginalLogLikelihood",
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex(
                {}, {}, source_closure_candidate=True
            ),
            discovery_only=True,
        )


def test_n11_callable_facades_have_only_finite_cold_candidates() -> None:
    """The N11 source view keeps actual initialization and child routes unqualified."""
    root = ledger._loaded_policy_engine_root()
    execute = "polisyos.foundry.execute"
    compile_facade = "polisyos.foundry.compile"
    before = frozenset(sys.modules)
    index = ledger._AuthorityImportClosureSourceIndex({}, {}, source_closure_candidate=True)
    for module, export, expected in (
        (execute, "apply_state_delta", f"{execute}._internal.patching"),
        (execute, "load_state_snapshot", f"{execute}._internal.snapshots"),
        (compile_facade, "compile", f"{compile_facade}.api"),
    ):
        candidate = ledger._source_module_import_route_candidate(
            root, module, export, directory_entries={}, source_index=index, discovery_only=True
        )
        assert candidate.route == ("symbol", expected, export)
        assert candidate.package_initializer_effect_unknown
        with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported source facade map"):
            # A source candidate is not a runtime-qualified import route.
            ledger._source_module_import_route(
                root, module, export, directory_entries={}, source_index=index
            )
    with pytest.raises(ledger.ConfidenceLedgerError, match="missing repository re-export binding"):
        ledger._source_module_import_route_candidate(
            root, execute, "api", directory_entries={}, source_index=index, discovery_only=True
        )
    assert not any(name.startswith("polisyos.foundry") for name in sys.modules.keys() - before)


@pytest.mark.integration
def test_retained_import_arm_binds_telemetry_exports_as_one_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing sibling event or a duplicate event invalidates the selected arm."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    from polisyos.core import observability

    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    recorded = ledger._n5_locked_optional_imports(root, analysis)
    assert recorded is not None
    name = observability.__name__
    closure = tuple(
        (owner, source)
        for owner, source in ledger._resolve_authority_import_closure(
            root, name, _allow_unrecorded_optional_import_candidates=True
        )
        if owner == name or owner.startswith(f"{name}.")
    )

    def project() -> tuple[str, tuple[tuple[str, str], ...]]:
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            return ledger._source_facade_runtime_projection(
                root, closure, n5_recorded_optional_imports=recorded
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    expected = project()
    assert recorded.first_party_direct_rows[name, "traced"][0][3:] == (
        f"{name}.decorators",
        "traced",
        "traced",
    )
    assert [edge[3] for edge in recorded.first_party_direct_rows[name, "MetricsRegistry"]] == [
        f"{name}.metrics",
        f"{name}.metrics_parts",
    ]
    with monkeypatch.context() as changed:
        changed.delitem(recorded.events, (f"{name}.metrics", f"{name}.metrics_parts"))
        with pytest.raises(ledger.ConfidenceLedgerError):
            project()
    assert project() == expected
    recorded.first_party_direct_rows.clear()
    with monkeypatch.context() as changed:
        changed.delitem(recorded.events, (name, f"{name}.tracer"))
        with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported selected import scope"):
            project()
        assert (name, "traced") not in recorded.first_party_direct_rows
    assert project() == expected
    key = (name, f"{name}.decorators")
    with monkeypatch.context() as changed:
        changed.setitem(recorded.events, key, recorded.events[key] * 2)
        with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported selected import scope"):
            project()
    assert project() == expected
    analysis.assert_sources_unchanged()


def test_guarded_repository_imports_require_every_recorded_world_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify each actual provider and refuse an incomplete or ambiguous sibling set."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    from polisyos.fabric import world
    from polisyos.fabric.world import materialize

    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    recorded = ledger._n5_locked_optional_imports(root, analysis)
    assert recorded is not None
    name = world.__name__
    provider = materialize.__name__
    relative = Path(world.__file__).relative_to(root)
    tree = analysis.source_tree(root / relative)
    imports = {
        alias.asname or alias.name: (node, alias)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == provider
        for alias in node.names
    }
    assert len(imports) == 18
    assert tuple(imports) == vars(world)["_MATERIALIZE_EXPORTS"]

    def observe(symbol: str) -> bool:
        node, alias = imports[symbol]
        terminal = vars(materialize)[symbol].__module__
        return recorded.reconcile_selected_import_arm(
            name, relative, tree, node, alias, provider, (terminal, symbol)
        )

    key = (name, provider)
    events = recorded.events[key]
    assert len(events) == len(imports)
    for incomplete in (events[:-1], (*events, events[-1])):
        with monkeypatch.context() as changed:
            changed.setitem(recorded.events, key, incomplete)
            assert not observe("MergeStrategy")
            assert (name, "MergeStrategy") not in recorded.first_party_direct_rows
    for symbol in imports:
        assert observe(symbol)
        edges = recorded.first_party_direct_rows[name, symbol]
        assert edges[0][3:] == (provider, symbol, symbol)
        assert edges[-1][3] == vars(materialize)[symbol].__module__
        assert vars(world)[symbol] is vars(materialize)[symbol]
    # A complete early observation identifies code. It cannot appoint the
    # source-census issuer or authorize a protected operation.
    observed = ledger.capture_loaded_deployment_identity()
    assert observed.status == "established"
    current = ledger.observe_n6_deployment_currentness(
        recorded_identity_status=observed.status,
        recorded_deployment_identity=observed.deployment_identity,
    )
    assert current.status == "not_established"
    assert current.reason_code == "n6_census_issuer_not_appointed"
    with pytest.raises(ledger.ConfidenceLedgerError, match="n6_census_issuer_not_appointed"):
        ledger._require_protected_execution_current()
    analysis.assert_sources_unchanged()


def test_n11_observability_reexport_has_a_provisional_source_route() -> None:
    """Discover the real nested owner while leaving the unrecorded route unqualified."""
    root = ledger._loaded_policy_engine_root()
    facade = "polisyos.core.observability"
    forwarding = "polisyos.foundry.runtime.fingerprint"
    expected = (
        ("DeterminismTier", "DeterminismTier"),
        ("_get_determinism_tier", "get_determinism_tier"),
    )
    source_index = ledger._AuthorityImportClosureSourceIndex({}, {}, source_closure_candidate=True)
    for export, terminal in expected:
        route = ledger._source_module_import_route_candidate(
            root,
            forwarding,
            export,
            directory_entries={},
            source_index=source_index,
            discovery_only=True,
        )
        assert route.route == ("symbol", f"{facade}.determinism", terminal)
        with pytest.raises(
            ledger.ConfidenceLedgerError,
            match=f"package initializer namespace effect is unresolved: {facade}.{terminal}",
        ):
            ledger._source_module_import_route(
                root,
                forwarding,
                export,
                directory_entries={},
                source_index=source_index,
            )
        with pytest.raises(
            ledger.ConfidenceLedgerError, match="package initializer namespace effect is unresolved"
        ):
            ledger._source_module_import_route_candidate(
                root,
                forwarding,
                export,
                directory_entries={},
                source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
                discovery_only=True,
            )


def test_n11_finds_the_causal_interference_contracts_source_child() -> None:
    """Keep ordinary package-child imports discoverable from the causal source."""
    root = ledger._loaded_policy_engine_root()
    package = "polisyos.foundry.methods.catalog.causal"
    export = "_interference_contracts"
    source_index = ledger._AuthorityImportClosureSourceIndex({}, {}, source_closure_candidate=True)
    before = frozenset(sys.modules)
    candidate = ledger._source_module_import_route_candidate(
        root,
        package,
        export,
        directory_entries={},
        source_index=source_index,
        discovery_only=True,
    )
    assert candidate.route == ("module", f"{package}.{export}", None)
    assert not candidate.package_initializer_effect_unknown
    assert (
        ledger._source_module_import_route(
            root, package, export, directory_entries={}, source_index=source_index
        )
        == candidate.route
    )
    assert (
        ledger._source_module_import_route(
            root, package, f"{export}_absent", directory_entries={}, source_index=source_index
        )
        is None
    )
    assert not any(name.startswith(package) for name in sys.modules.keys() - before)


@pytest.mark.integration
def test_retained_calibration_availability_reaches_facade_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Consume the real held scikit-learn branch without reinterpreting its flag."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")

    calibration = importlib.import_module("polisyos.calibration.recalibration")
    wrapper = importlib.import_module(f"{calibration.__name__}._sklearn_compat")
    sklearn = importlib.import_module("sklearn.linear_model")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None, sys.__dict__["_polisyos_loaded_host_v1"]["last_owner_diagnostic"]
    assert calibration.SKLEARN_AVAILABLE is wrapper.SKLEARN_AVAILABLE is True
    assert (
        calibration.LogisticRegression is wrapper.LogisticRegression is sklearn.LogisticRegression
    )
    importer_name, wrapper_name = calibration.__name__, wrapper.__name__
    importer_relative = Path(calibration.__file__).relative_to(root)
    wrapper_relative = Path(wrapper.__file__).relative_to(root)
    tree = analysis.source_tree(root / importer_relative)
    wrapper_tree = analysis.source_tree(root / wrapper_relative)
    (statement,) = (
        node
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module == wrapper_name
    )
    arms = ledger._source_locked_optional_arms(wrapper_tree)
    closure = (
        (importer_name, importer_relative.as_posix()),
        (wrapper_name, wrapper_relative.as_posix()),
    )

    def project() -> tuple[str, tuple[tuple[str, str], ...]]:
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            return ledger._source_facade_runtime_projection(
                root, closure, n5_recorded_optional_imports=observed
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    # This mirrors the closure resolver selecting the actual initializer site.
    for alias in statement.names:
        observed.reconcile(
            importer_name,
            importer_relative,
            statement,
            alias,
            wrapper_name,
            wrapper_relative,
            wrapper_tree,
            arms[alias.name],
        )
    rows = observed.rows.copy()
    assert len(rows) == 2
    flag_edge = next(edge for edge in rows if edge[-2] == "SKLEARN_AVAILABLE")
    ((symbol, _edges, members),) = rows[flag_edge]["locked_class_imports"]
    assert symbol == "LogisticRegression"
    assert tuple(member[0] for member in members) == (
        "sklearn.linear_model",
        "sklearn.linear_model._logistic",
    )
    first = project()
    assert project() == first
    assert observed.rows == rows

    refused = r"locked optional import site is unqualified: .*\.SKLEARN_AVAILABLE"
    with monkeypatch.context() as mutation:
        mutation.delitem(observed.rows, flag_edge)
        with pytest.raises(ledger.ConfidenceLedgerError, match=refused) as missing_row:
            project()
        assert str(missing_row.value.__cause__) == "n5_locked_optional_import_row_changed"
    with monkeypatch.context() as mutation:
        mutation.delitem(observed.events, (wrapper_name, sklearn.__name__))
        assert wrapper.SKLEARN_AVAILABLE is True
        assert wrapper.LogisticRegression is sklearn.LogisticRegression
        with pytest.raises(ledger.ConfidenceLedgerError, match=refused) as missing_provider:
            project()
        assert (
            str(missing_provider.value.__cause__) == "n5_optional_initializer_edge_not_established"
        )
    assert project() == first


@pytest.mark.integration
def test_retained_training_external_module_aliases(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reconcile the exact locked wheel members of the live training module aliases."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")

    training = importlib.import_module("polisyos.foundry.plugins.training_adapter")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None, sys.__dict__["_polisyos_loaded_host_v1"]["last_owner_diagnostic"]
    relative = Path(training.__file__).relative_to(root).as_posix()
    closure = ((training.__name__, relative),)

    def project(
        recorded: ledger._N5LockedOptionalImports | None,
    ) -> tuple[str, tuple[tuple[str, str], ...]]:
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            return ledger._source_facade_runtime_projection(
                root, closure, n5_recorded_optional_imports=recorded
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    with pytest.raises(ledger.ConfidenceLedgerError, match="module alias binding is unresolved"):
        project(None)

    projected = project(observed)
    assert not projected[1]
    rows = json.loads(projected[0])["locked_module_aliases"]
    assert [tuple(row["consumer_import"][3:]) for row in rows] == [
        ("equinox", "eqx"),
        ("jax.numpy", "jnp"),
    ]
    for row, returned, members in zip(
        rows, ("equinox", "jax"), (("equinox",), ("jax.numpy", "jax")), strict=True
    ):
        assert row["consumer_import"][0] == training.__name__
        assert row["returned_module"] == returned
        assert tuple(member[0] for member in row["locked_members"]) == members
        for member in row["locked_members"]:
            assert tuple(member) == observed.member(member[0])
    assert training.eqx is sys.modules["equinox"]
    assert training.jnp is sys.modules["jax.numpy"] and training.jnp is not sys.modules["jax"]
    assert project(observed) == projected

    without_edge = ledger._n5_locked_optional_imports(root, analysis)
    assert without_edge is not None
    without_edge.events.pop((training.__name__, "jax.numpy"))
    with pytest.raises(
        ledger.ConfidenceLedgerError, match="locked module alias binding is unresolved"
    ) as missing:
        project(without_edge)
    assert str(missing.value.__cause__) == "locked_module_alias_initializer_edge_not_established"

    foreign = types.ModuleType("jax.numpy")
    vars(foreign).update(vars(training.jnp))
    with monkeypatch.context() as mutation:
        mutation.setattr(training, "jnp", foreign)
        with pytest.raises(
            ledger.ConfidenceLedgerError, match="locked module alias binding is unresolved"
        ):
            project(observed)
    assert observed.capture.failure_reason == "retained_export_changed"


@pytest.mark.integration
def test_retained_observability_reexport_binds_actual_consumer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bind the executed telemetry facade import through Foundry to its original enum."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")

    consumer = importlib.import_module("polisyos.foundry.runtime.fingerprint")
    facade = importlib.import_module("polisyos.core.observability")
    provider = importlib.import_module("polisyos.core.observability.determinism")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None, sys.__dict__["_polisyos_loaded_host_v1"]["last_owner_diagnostic"]
    original = provider.DeterminismTier
    assert original is facade.DeterminismTier is consumer.DeterminismTier
    assert provider.parse_determinism_tier(" statistical ") is original.STATISTICAL
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix())
        for module in (facade, provider, consumer)
    )

    def project(
        observed_imports: ledger._N5LockedOptionalImports | None,
    ) -> tuple[str, tuple[tuple[str, str], ...]]:
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            source_index = ledger._AuthorityImportClosureSourceIndex(
                {}, {}, n5_recorded_optional_imports=observed_imports
            )
            route = ledger._source_module_import_route(
                root,
                consumer.__name__,
                "DeterminismTier",
                directory_entries={},
                source_index=source_index,
            )
            assert route == ("symbol", provider.__name__, "DeterminismTier")
            return ledger._source_facade_runtime_projection(
                root, closure, n5_recorded_optional_imports=observed_imports
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    with pytest.raises(
        ledger.ConfidenceLedgerError, match="package initializer namespace effect is unresolved"
    ):
        project(None)
    first = project(observed)
    bindings = json.loads(first[0])["bindings"]
    assert any(
        row["facade"] == facade.__name__
        and row["export"] == "DeterminismTier"
        and row["provider"] == provider.__name__
        and any(importer["module"] == consumer.__name__ for importer in row["importers"])
        for row in bindings
    )
    ((module, export, edges),) = observed.canonical_first_party_direct_rows()
    assert (module, export) == (consumer.__name__, "DeterminismTier")
    assert [(edge[0], *edge[3:]) for edge in edges] == [
        (consumer.__name__, facade.__name__, "DeterminismTier", "DeterminismTier"),
        (facade.__name__, provider.__name__, "DeterminismTier", "DeterminismTier"),
    ]
    assert project(observed) == first

    without_edge = ledger._n5_locked_optional_imports(root, analysis)
    assert without_edge is not None
    without_edge.events.pop((consumer.__name__, facade.__name__))
    with pytest.raises(
        ledger.ConfidenceLedgerError, match="package initializer namespace effect is unresolved"
    ) as removed:
        project(without_edge)
    assert str(removed.value.__cause__) == "n5_optional_initializer_edge_not_established"
    assert without_edge.canonical_first_party_direct_rows() == ()

    with monkeypatch.context() as mutation:
        mutation.setattr(consumer, "DeterminismTier", original.STATISTICAL)
        with pytest.raises(
            ledger.ConfidenceLedgerError, match="package initializer namespace effect is unresolved"
        ):
            project(observed)
    assert observed.capture.failure_reason == "retained_export_changed"


@pytest.mark.integration
def test_retained_berl_initializer_imports_bind_local_definitions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Require the executed BERL re-export for each locally defined service symbol."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")

    importer = importlib.import_module("polisyos.berl")
    provider = importlib.import_module("polisyos.berl.service")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None, sys.__dict__["_polisyos_loaded_host_v1"]["last_owner_diagnostic"]

    exports = ("ExplanationOrchestrator", "ExplanationRequest", "explain_and_persist")
    for name in exports:
        assert vars(importer)[name] is vars(provider)[name]
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix())
        for module in (importer, provider)
    )

    def project(
        recorded: ledger._N5LockedOptionalImports | None,
    ) -> tuple[str, tuple[tuple[str, str], ...]]:
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            return ledger._source_facade_runtime_projection(
                root, closure, n5_recorded_optional_imports=recorded
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    failure = r"unreconciled package initializer effect: polisyos\.berl\.service"
    with pytest.raises(ledger.ConfidenceLedgerError, match=failure):
        project(None)

    projected = project(observed)
    assert not projected[1]
    bindings = json.loads(projected[0])["bindings"]
    assert {
        row["export"]
        for row in bindings
        if row["facade"] == provider.__name__
        and row["provider"] == provider.__name__
        and row["attribute"] == row["export"]
        and row["selected"] == "true"
        and any(
            site["module"] == importer.__name__ and site["name"] == row["export"]
            for site in row["importers"]
        )
    } == set(exports)
    rows = observed.canonical_first_party_direct_rows()
    assert [
        (module, export, tuple((edge[0], *edge[3:]) for edge in edges))
        for module, export, edges in rows
    ] == [
        (importer.__name__, name, ((importer.__name__, provider.__name__, name, name),))
        for name in exports
    ]
    assert project(observed) == projected
    assert observed.canonical_first_party_direct_rows() == rows

    without_edge = ledger._n5_locked_optional_imports(root, analysis)
    assert without_edge is not None
    without_edge.events.pop((importer.__name__, provider.__name__))
    with pytest.raises(ledger.ConfidenceLedgerError, match=failure) as removed:
        project(without_edge)
    assert str(removed.value.__cause__) == "n5_optional_initializer_edge_not_established"
    assert not without_edge.canonical_first_party_direct_rows()

    replacement = type("ExplanationOrchestrator", (), {"__module__": provider.__name__})
    with monkeypatch.context() as mutation:
        mutation.setattr(provider, "ExplanationOrchestrator", replacement)
        with pytest.raises(ledger.ConfidenceLedgerError, match=failure):
            project(observed)
    assert observed.capture.failure_reason == "retained_export_changed"


@pytest.mark.integration
def test_retained_berl_inherited_dataclass_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bind the real TreeSHAP class, inherited slots, and executed base import."""
    from collections.abc import Mapping
    from dataclasses import fields, replace

    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")

    facade = importlib.import_module("polisyos.berl.adapters")
    child = importlib.import_module("polisyos.berl.adapters.shap_tree")
    base = importlib.import_module("polisyos.berl.adapters.shap_kernel")
    protocol = importlib.import_module("polisyos.berl.adapters.protocol")
    consumer = importlib.import_module("polisyos.berl.service.results")
    service = importlib.import_module("polisyos.berl.service")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None, sys.__dict__["_polisyos_loaded_host_v1"]["last_owner_diagnostic"]
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix())
        for module in (facade, child, base, protocol, consumer)
    )

    selected = child.TreeSHAPAdapter
    adapter = service.default_adapters()["tree_shap"]
    assert type(adapter) is selected is facade.TreeSHAPAdapter is consumer.TreeSHAPAdapter
    assert selected.__bases__ == (base.KernelSHAPAdapter,)
    assert selected.__slots__ == ()
    assert [(item.name, item.default) for item in fields(selected)] == [
        ("method_id", "tree_shap"),
        ("max_exact_features", 10),
    ]
    assert replace(adapter, max_exact_features=2).max_exact_features == 2

    def model(values: Mapping[str, float]) -> float:
        return 2 * values["x1"] + 3 * values["x2"]

    explanation = adapter.explain(
        model,
        {"x1": 1.0, "x2": 2.0},
        facade.ExplanationContext(
            feature_names=("x1", "x2"),
            output_scale="score",
            perturbation_distribution="conditional_empirical_local",
            feature_dependence_policy="marginal_interventional",
            params={"background_rows": ({"x1": 0.0, "x2": 0.0},)},
        ),
    )
    assert explanation.attributions == {"x1": 2.0, "x2": 6.0}
    assert explanation.requested_method_id == "tree_shap"
    assert explanation.effective_method_id == "kernel_shap"
    assert explanation.fallback and explanation.fallback_reason == child.TREE_SHAP_FALLBACK_REASON
    assert explanation.assumptions["tree_exactness_claimed"] is False

    def project(
        recorded: ledger._N5LockedOptionalImports | None,
    ) -> tuple[str, tuple[tuple[str, str], ...]]:
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            return ledger._source_facade_runtime_projection(
                root, closure, n5_recorded_optional_imports=recorded
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    failure = (
        r"decorated direct source binding is unresolved: "
        r"polisyos\.berl\.adapters\.shap_tree\.TreeSHAPAdapter"
    )
    with pytest.raises(ledger.ConfidenceLedgerError, match=failure):
        project(None)
    projected = project(observed)
    assert {
        site["module"]
        for row in json.loads(projected[0])["bindings"]
        if row["provider"] == child.__name__ and row["attribute"] == selected.__name__
        for site in row["importers"]
    } == {facade.__name__, consumer.__name__}
    (edge,) = observed.first_party_direct_rows[(child.__name__, "KernelSHAPAdapter")]
    assert (edge[0], *edge[3:]) == (
        child.__name__,
        base.__name__,
        "KernelSHAPAdapter",
        "KernelSHAPAdapter",
    )
    assert project(observed) == projected

    without_edge = ledger._n5_locked_optional_imports(root, analysis)
    assert without_edge is not None
    assert without_edge.events.pop((child.__name__, base.__name__))
    with pytest.raises(ledger.ConfidenceLedgerError, match=failure):
        project(without_edge)
    assert (child.__name__, "KernelSHAPAdapter") not in without_edge.first_party_direct_rows

    with monkeypatch.context() as mutation:
        mutation.setitem(selected.__dataclass_fields__, "extra", fields(selected)[0])
        with pytest.raises(ledger.ConfidenceLedgerError, match=failure):
            project(observed)

    def forbidden_hook(_cls: type) -> None:
        raise AssertionError("an unqualified subclass hook executed")

    with monkeypatch.context() as mutation:
        mutation.setattr(
            base.KernelSHAPAdapter, "__init_subclass__", classmethod(forbidden_hook), raising=False
        )
        with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
            project(observed)

    with monkeypatch.context() as mutation:
        foreign = type("KernelSHAPAdapter", (), {"__module__": base.__name__})
        mutation.setattr(child, "KernelSHAPAdapter", foreign)
        with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
            project(observed)


@pytest.mark.integration
def test_retained_artifact_store_protocol_uses_captured_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bind the real shared CAS protocol to its recorded source and live consumer."""
    from importlib.machinery import SourceFileLoader

    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")

    consumer = importlib.import_module("polisyos.berl.persistence")
    facade = importlib.import_module("polisyos.core.artifacts")
    protocol = importlib.import_module("polisyos.core.artifacts.protocol")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None, sys.__dict__["_polisyos_loaded_host_v1"]["last_owner_diagnostic"]
    assert consumer.CoreArtifactStore is facade.ArtifactStore is protocol.ArtifactStore
    assert protocol.ArtifactStore.__bases__[0] is protocol.ArtifactReader
    spec = protocol.__spec__
    assert spec is not None
    assert type(spec.loader) is not SourceFileLoader
    assert observed.capture.completed(protocol.__name__).loader is spec.loader

    selected_proto = protocol.ArtifactStore
    expected_members = {
        "has",
        "get_bytes",
        "get_manifest",
        "put_bytes",
        "put_json",
        "verify",
        "iter_artifact_ids",
    }
    assert protocol.runtime_protocol_requirements(selected_proto) == dict.fromkeys(
        expected_members, True
    )
    cas_root = tmp_path / "cas"
    writer = facade.FileSystemCAS(cas_root)
    assert protocol.matches_runtime_protocol(writer, selected_proto)
    payload = b"selected ArtifactStore protocol"
    ref = writer.put_bytes(
        payload,
        facade.PutOptions(
            kind="test.artifact_store_protocol", media_type="application/octet-stream"
        ),
        return_selected_profile=True,
    )
    assert ref.manifest_profile_sha256 is not None
    reader = facade.FileSystemCAS.open_existing_read_only(cas_root)
    assert protocol.matches_runtime_protocol(reader, protocol.ArtifactReader)
    assert not protocol.matches_runtime_protocol(reader, selected_proto)
    assert reader.get_bytes(ref) == payload and reader.verify(ref).ok

    def route(name: str) -> tuple[str, str, str | None] | None:
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            return ledger._source_module_import_route(
                root,
                protocol.__name__,
                name,
                directory_entries={},
                source_index=ledger._AuthorityImportClosureSourceIndex(
                    {}, {}, n5_recorded_optional_imports=observed
                ),
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    protocols = (
        "ArtifactStore",
        "ArtifactReader",
        "VerifiableArtifactReader",
        "RootedArtifactStore",
        "CoreJSONArtifactProfileReader",
        "CoreJSONArtifactStore",
        "AsyncArtifactStore",
        "CoreJSONArtifactBoundedMemberAttempt",
    )
    assert all(route(name) == ("symbol", protocol.__name__, name) for name in protocols)
    (consumer_event,) = [
        event
        for event in observed.events[(consumer.__name__, facade.__name__)]
        if "ArtifactStore" in event.requested_exports
    ]
    observed.capture.assert_import_binding(
        consumer_event, importer_attribute="CoreArtifactStore", provider_export="ArtifactStore"
    )

    failure = (
        r"decorated direct source binding is unresolved: "
        r"polisyos\.core\.artifacts\.protocol\.ArtifactStore"
    )
    with monkeypatch.context() as mutation:
        mutation.delattr(protocol.ArtifactReader, "has")
        with pytest.raises(ledger.ConfidenceLedgerError, match=failure):
            route("ArtifactStore")
    assert route("ArtifactStore") == ("symbol", protocol.__name__, "ArtifactStore")

    replacement = SourceFileLoader(protocol.__name__, protocol.__file__)
    with monkeypatch.context() as mutation:
        mutation.setattr(spec, "loader", replacement)
        with pytest.raises(ledger.ConfidenceLedgerError, match=failure):
            route("ArtifactStore")
    assert observed.capture.failure_reason == "retained_module_changed"


@pytest.mark.integration
def test_retained_callable_foundry_method_replacement(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject a changed package method even if all declared lazy targets are intact."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    execute = importlib.import_module("polisyos.foundry.execute")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None, sys.__dict__["_polisyos_loaded_host_v1"]["last_owner_diagnostic"]
    path = Path("src/polisyos/foundry/execute/__init__.py")
    tree = analysis.source_tree(root / path)
    assert observed.callable_facade_effect_view(execute.__name__, path, tree) is not None
    before = dict(vars(execute)["_LAZY_IMPORTS"])
    assert len(before) == 54
    assert before["recompute_single_actuation_rows"] == (
        "polisyos.foundry.execute.actuation",
        "recompute_single_actuation_rows",
    )
    original = vars(type(execute))["__call__"]

    def replacement(self: object, *args: object, **kwargs: object) -> None:
        return None

    substitute = types.FunctionType(replacement.__code__, original.__globals__, original.__name__)
    with monkeypatch.context() as mutation:
        mutation.setattr(type(execute), "__call__", substitute)
        assert vars(execute)["_LAZY_IMPORTS"] == before
        with pytest.raises(ledger.ConfidenceLedgerError, match="callable facade class or source"):
            observed.callable_facade_effect_view(execute.__name__, path, tree)
    assert vars(type(execute))["__call__"] is original


@pytest.mark.integration
def test_retained_foundry_root_resolver_preserves_cold_and_cached_bindings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check the installed class and private side cache without triggering lazy reads."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    name = "polisyos.foundry"
    facade = importlib.import_module(name)
    symbol = "SocialWeightProvenance"
    provider = "polisyos.foundry.welfare.social_weight_provenance"
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    namespace = observed.capture.retained_module_namespace(name)
    cache = namespace["_RESOLVED_EXPORTS"]
    target = ("symbol", provider, symbol)

    def resolve():
        return ledger._source_module_import_route_candidate(
            root,
            name,
            symbol,
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex(
                {}, {}, n5_recorded_optional_imports=observed, source_closure_candidate=True
            ),
            discovery_only=True,
        )

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        child = importlib.import_module(f"{name}.compile")
        relative = Path(facade.__file__).relative_to(root)
        tree = analysis.source_tree(root / relative)
        first = observed.facade_effect_view(name, relative, tree)
        assert first is not None and {"compile", "compile_program"} <= first.child_exports
        assert namespace["compile"] is namespace["compile_program"] is child
        with monkeypatch.context() as changed:
            changed.setitem(
                types.ModuleType.__getattribute__(facade, "__dict__"), "compile_program", object()
            )
            with pytest.raises(ledger.ConfidenceLedgerError, match="locked facade installation"):
                observed.facade_effect_view(name, relative, tree)
        closure = ((name, relative.as_posix()),)

        def project():
            return ledger._source_facade_runtime_projection(
                root, closure, n5_recorded_optional_imports=observed
            )

        with monkeypatch.context() as cold:
            cold.setitem(cache, symbol, None)
            cold.delitem(cache, symbol)
            assert symbol not in namespace
            selected = resolve()
            assert selected.route == target
            original_projection = project()
            assert symbol not in cache and symbol not in namespace
            assert facade.SocialWeightProvenance is vars(importlib.import_module(provider))[symbol]
            assert cache[symbol] is facade.SocialWeightProvenance
            assert resolve().route == target
            assert project() == original_projection
            with monkeypatch.context() as shadow:
                shadow.setitem(
                    types.ModuleType.__getattribute__(facade, "__dict__"), symbol, object()
                )
                changed_view = observed.facade_effect_view(name, relative, tree)
                assert changed_view is not None and not changed_view.same_raw_exports(first)
                with pytest.raises(ledger.ConfidenceLedgerError):
                    resolve()
            assert resolve().route == target
            with monkeypatch.context() as changed:
                changed.setitem(cache, symbol, object())
                with pytest.raises(ledger.ConfidenceLedgerError):
                    resolve()
            assert resolve().route == target
            with monkeypatch.context() as changed:
                changed.setitem(namespace["_LAZY_IMPORTS"], symbol, (provider, "Other"))
                with pytest.raises(ledger.ConfidenceLedgerError):
                    resolve()
            assert resolve().route == target
            with monkeypatch.context() as changed:
                changed.setitem(cache, "undeclared", object())
                with pytest.raises(ledger.ConfidenceLedgerError):
                    resolve()
            assert resolve().route == target
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.integration
def test_retained_callable_foundry_facade_maps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bind the real compile/execute maps, cache objects, and callable package classes."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")

    execute = importlib.import_module("polisyos.foundry.execute")
    compile_package = importlib.import_module("polisyos.foundry.compile")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None, sys.__dict__["_polisyos_loaded_host_v1"]["last_owner_diagnostic"]
    source_index = ledger._AuthorityImportClosureSourceIndex(
        {}, {}, n5_recorded_optional_imports=observed
    )
    facade_closure = (
        (compile_package.__name__, "src/polisyos/foundry/compile/__init__.py"),
        (execute.__name__, "src/polisyos/foundry/execute/__init__.py"),
    )

    def project() -> dict[str, Any]:
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            payload, _supplemental = ledger._source_facade_runtime_projection(
                root, facade_closure, n5_recorded_optional_imports=observed
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)
        return json.loads(payload)

    first = project()
    assert {
        row["module"]: len(row["maps"]["_LAZY_IMPORTS"]["$dict"])
        for row in first["facades"]
        if row.get("callable_installation_sha256")
    } == {compile_package.__name__: 9, execute.__name__: 54}
    compile_map = vars(compile_package)["_LAZY_IMPORTS"]
    assert set(compile_map) == set(compile_package.__all__)
    assert compile_map["resolve_method_output_input_bindings"] == (
        "polisyos.foundry.compile.method_dataflow",
        "resolve_method_output_input_bindings",
    )
    assert compile_map["load_selected_preflight_report"] == (
        "polisyos.foundry.compile.trinity_compiler",
        "load_selected_preflight_report",
    )
    for row in first["facades"]:
        entries = row["map_owners"]
        assert len(entries) == len(row["maps"]["_LAZY_IMPORTS"]["$dict"])
        assert {entry["source_owner_status"] for entry in entries} == {"recomputed"}, [
            entry["export"] for entry in entries if entry["source_owner_status"] != "recomputed"
        ]
    assert project() == first
    with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported source facade map"):
        ledger._source_facade_runtime_projection(root, facade_closure)
    with monkeypatch.context() as mutation:
        mutation.setitem(
            vars(execute)["_LAZY_IMPORTS"],
            "apply_state_delta",
            ("polisyos.foundry.execute.executor", "apply_state_delta"),
        )
        with pytest.raises(ledger.ConfidenceLedgerError, match="map differs from source"):
            project()
    assert project() == first

    routes = (
        (execute, "apply_state_delta", "polisyos.foundry.execute._internal.patching"),
        (execute, "admit_execution_source", "polisyos.foundry.execute.api"),
        (compile_package, "compile", "polisyos.foundry.compile.api"),
    )
    for facade, export, provider in routes:
        assert callable(facade)
        assert getattr(facade, export) is vars(importlib.import_module(provider))[export]
        if observed.capture.failed:
            session = sys.__dict__["_polisyos_loaded_host_v1"]
            selector = session.get("external_source_selector")
            refused = vars(selector).get("_refused", {}) if selector is not None else {}
            finder_types = [
                type.__getattribute__(type(finder), "__module__")
                for finder in sys.meta_path
                if not isinstance(finder, type)
            ]
            pytest.fail(
                f"capture failed while resolving {provider}.{export}: "
                f"{observed.capture.failure_reason}, "
                f"first recorded refused module/reason={next(iter(refused.items()), None)!r}, "
                f"refused module count={len(refused)}, finder modules={finder_types}"
            )
    selected_projection = project()
    assert {
        (row["facade"], row["export"], row["provider"]) for row in selected_projection["bindings"]
    } >= {(facade.__name__, export, provider) for facade, export, provider in routes}

    def resolve(facade: types.ModuleType, export: str) -> tuple[str, str, str | None] | None:
        candidate = ledger._source_module_import_route_candidate(
            root,
            facade.__name__,
            export,
            directory_entries={},
            source_index=source_index,
            discovery_only=True,
        )
        assert candidate.package_initializer_effect_unknown
        return candidate.route

    for facade, export, provider in routes:
        assert resolve(facade, export) == ("symbol", provider, export)

    with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported source facade map"):
        ledger._source_module_import_route_candidate(
            root,
            execute.__name__,
            "apply_state_delta",
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
            discovery_only=True,
        )

    child = importlib.import_module("polisyos.foundry.execute.api")
    assert execute.__getattr__("api") is child
    with pytest.raises(AttributeError, match="_absent_callable_facade_fixture"):
        execute.__getattr__("_absent_callable_facade_fixture")
    with pytest.raises(ledger.ConfidenceLedgerError, match="missing repository re-export binding"):
        resolve(execute, "api")

    export = "apply_state_delta"
    original = execute.apply_state_delta
    with monkeypatch.context() as mutation:
        alternate = importlib.import_module("polisyos.foundry.execute.executor")
        assert alternate.apply_state_delta is original
        mutation.setitem(vars(execute)["_LAZY_IMPORTS"], export, (alternate.__name__, export))
        assert execute.apply_state_delta is original
        with pytest.raises(ledger.ConfidenceLedgerError, match="map differs from source"):
            resolve(execute, export)
    for facade, export, provider in routes:
        original = getattr(facade, export)
        assert type(original) is types.FunctionType
        replacement = types.FunctionType(
            original.__code__,
            original.__globals__,
            original.__name__,
            original.__defaults__,
            original.__closure__,
        )
        with monkeypatch.context() as mutation:
            mutation.setattr(facade, export, replacement)
            with pytest.raises(
                ledger.ConfidenceLedgerError, match="callable facade cache is unqualified"
            ):
                project()
            with pytest.raises(
                ledger.ConfidenceLedgerError, match="callable facade cache is unqualified"
            ):
                resolve(facade, export)
        assert resolve(facade, export) == ("symbol", provider, export)

    root_facade = Path("src/polisyos/foundry/__init__.py")
    assert (
        observed.callable_facade_effect_view(
            "polisyos.foundry", root_facade, analysis.source_tree(root / root_facade)
        )
        is None
    )
    analysis.assert_sources_unchanged()

    with monkeypatch.context() as mutation:
        mutation.setattr(compile_package, "__class__", types.ModuleType)
        with pytest.raises(ledger.ConfidenceLedgerError, match="callable facade class or source"):
            project()
        with pytest.raises(ledger.ConfidenceLedgerError, match="callable facade class or source"):
            resolve(compile_package, "compile")
    assert observed.capture.failure_reason == "retained_module_changed"


_PROBE = r"""
import ast
import hashlib
import importlib
import importlib.util
import sys
import types
from importlib.machinery import SourceFileLoader
from pathlib import Path

product, root, profile = sys.argv[1:]
product, root = Path(product), Path(root)
fallback = profile in {"ordinary-fallback", "ordinary-fallback-exception"}
venv_site = Path(sys.prefix) / "lib/python3.14/site-packages"
sys.path[:0] = [str(root), str(product / "src"), str(venv_site)]
plain_import_profile = sys.meta_path[:]


def source_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ledger = source_module(
    "_fixture_ledger", product / "src/polisyos/runtime/quality/confidence_ledger.py"
)
host = source_module("_fixture_host", product / "tools/authority_bootstrap.py")
recorder = source_module("_fixture_recorder", product / "tools/loaded_execution_capture.py")
# The fixture exercises a distinct source root with ordinary Python importers.
# The product setup above registers compatibility finders for its own packages.
# The stock host test retains and qualifies those finders in the real profile.
sys.meta_path[:] = plain_import_profile
assert "tools" not in sys.modules

site = root / "site"
lock = (root / "uv.lock").read_bytes()
if profile == "atomic-bank":
    selector = host._LockedWheelSourceSelector(root, site, lock, wheel_directory=root)
else:
    wheel = next(root.glob("*.whl")).read_bytes()
    host._LockedWheelSourceSelector._archive_bytes = staticmethod(lambda url, size: wheel)
    selector = host._LockedWheelSourceSelector(root, site, lock)
consumer = "tools._e02_locked_consumer"
wrapper = "tools._e02_locked_wrapper"
facade = "e02_locked_provider"
terminal = facade + ".base"
first_party = tuple("tools._e02_first_party_" + name for name in ("optional", "forward", "base"))
first_party_consumer = "tools._e02_first_party_consumer"
direct = tuple("tools._e02_package_" + name for name in ("consumer", "forward", "reexport"))
sources = {}
exports = {
    wrapper: {"AVAILABLE", "Model"},
    **dict.fromkeys(first_party, {"selected"}),
    first_party_consumer: {"observed"},
}
for source in (root / "tools").rglob("*.py"):
    relative = source.relative_to(root).as_posix()
    name = host._module_name(relative)
    assert name is not None
    content = source.read_bytes()
    sources[name] = recorder.ExpectedSource(relative, hashlib.sha256(content).hexdigest())
    for provider, names in host._source_export_candidates(name, relative, content).items():
        exports.setdefault(provider, set()).update(names)
assert "SVC" in exports[wrapper]
if profile == "atomic-bank":
    exports.setdefault("tools._e02_atomic_wrapper", set()).add(facade)
capture = recorder.SourceExecutionCapture(
    root,
    sources,
    exports={name: bindings for name, bindings in exports.items() if name in sources},
    external_source_selector=selector.select,
)
capture.install()


def assert_first_party_route_refused(source_index):
    try:
        ledger._source_module_import_route_candidate(
            root, first_party[0], "selected", directory_entries={}, source_index=source_index,
            discovery_only=True,
        )
    except ledger.ConfidenceLedgerError as exc:
        assert exc.code == "canonical_loaded_runtime_mismatch", str(exc)
    else:
        raise AssertionError("unqualified first-party alias accepted")


def observe_first_party():
    modules = [importlib.import_module(name) for name in first_party]
    optional, forwarding, terminal_owner = modules
    actual = importlib.import_module(first_party_consumer)
    original = optional.selected
    assert original is forwarding.selected is terminal_owner.selected
    assert original() == 23
    assert actual.observed() == 23
    assert_first_party_route_refused(ledger._AuthorityImportClosureSourceIndex({}, {}))
    analysis = ledger._IntegrityAnalysisContext()
    binding = ledger._N5LockedOptionalImports(root, analysis, capture, lambda _: None)
    closure = ledger._resolve_authority_import_closure(
        root,
        first_party_consumer,
        include_tools=True,
        _n5_optional_imports=binding,
    )
    assert set(dict(closure)) == {"tools", first_party_consumer, *first_party}
    edges = binding.first_party_rows[(optional.__name__, "selected")]
    assert [edge[0] for edge in edges] == list(first_party[:2])
    assert [edge[3] for edge in edges] == list(first_party[1:])
    analysis.assert_sources_unchanged()
    without_edge = ledger._N5LockedOptionalImports(
        root, ledger._IntegrityAnalysisContext(), capture, lambda _: None
    )
    without_edge.events.pop((optional.__name__, forwarding.__name__))
    try:
        ledger._resolve_authority_import_closure(
            root,
            first_party_consumer,
            include_tools=True,
            _n5_optional_imports=without_edge,
        )
    except ledger.ConfidenceLedgerError as exc:
        assert exc.code == "canonical_loaded_runtime_mismatch", str(exc)
    else:
        raise AssertionError("N5 accepted an optional alias with its initializer event removed")
    assert not without_edge.first_party_rows
    source_index = ledger._AuthorityImportClosureSourceIndex(
        {}, {}, n5_recorded_optional_imports=binding,
    )
    if profile == "first-party-alias":
        replacement = types.FunctionType(original.__code__, vars(terminal_owner), original.__name__)
        for module in modules:
            module.selected = replacement
        assert optional.selected is forwarding.selected is terminal_owner.selected
    else:
        class LookalikeLoader(SourceFileLoader):
            pass
        optional.__spec__.loader = LookalikeLoader(optional.__name__, optional.__file__)
    assert optional.selected() == 23
    assert_first_party_route_refused(source_index)
    assert capture.failure_reason == (
        "retained_export_changed" if profile == "first-party-alias" else "retained_module_changed"
    ), capture.failure_reason


def observe_package_reexport():
    consumer, forward, package = (importlib.import_module(name) for name in direct)
    original = package.measure
    assert original is forward.selected is consumer.run
    assert consumer.observed() == 29

    def closure(binding=None):
        return ledger._resolve_authority_import_closure(
            root, consumer.__name__, include_tools=True, _n5_optional_imports=binding,
        )

    def assert_refused(binding):
        try:
            closure(binding)
        except ledger.ConfidenceLedgerError as exc:
            assert exc.code == "canonical_loaded_runtime_mismatch", str(exc)
            assert "package initializer namespace effect" in str(exc)
            return exc
        raise AssertionError("unqualified ordinary package reexport accepted")

    assert_refused(None)
    discovered = ledger._resolve_authority_import_closure(
        root, consumer.__name__, include_tools=True, _allow_unrecorded_optional_import_candidates=True,
    )
    analysis = ledger._IntegrityAnalysisContext()
    binding = ledger._N5LockedOptionalImports(root, analysis, capture, lambda _: None)
    assert closure(binding) == discovered
    assert set(dict(discovered)) == {"tools", *direct}
    edges = binding.first_party_direct_rows[(forward.__name__, "selected")]
    assert len(edges) == 1
    edge = edges[0]
    assert (edge[0], *edge[3:]) == (forward.__name__, package.__name__, "measure", "selected")
    analysis.assert_sources_unchanged()

    without_edge = ledger._N5LockedOptionalImports(root, analysis, capture, lambda _: None)
    without_edge.events.pop((forward.__name__, package.__name__))
    assert str(assert_refused(without_edge).__cause__) == "n5_optional_initializer_edge_not_established"
    assert not without_edge.first_party_direct_rows

    replacement = types.FunctionType(original.__code__, vars(package), original.__name__)
    package.measure = forward.selected = consumer.run = replacement
    assert consumer.observed() == 29
    assert_refused(binding)
    assert capture.failure_reason == "retained_export_changed", capture.failure_reason


if profile == "package-reexport":
    observe_package_reexport()
    raise SystemExit(0)
if profile.startswith("first-party-"):
    observe_first_party()
    raise SystemExit(0)


def selected_member(name):
    retained = selector._selected.get(name)
    if retained is None:
        return None
    completed = capture.completed(name)
    if selector.select(name, completed.origin, _retained_only=True) != retained[:2]:
        return None
    return (name, *retained, hashlib.sha256(lock).hexdigest())


def observe_module_aliases():
    module_name = "tools._e02_module_aliases"
    relative = Path("tools/_e02_module_aliases.py")
    sys.path.insert(0, str(site))
    actual = importlib.import_module(module_name)
    assert actual.family is sys.modules[facade] and actual.leaf is sys.modules[terminal]
    assert actual.family is not actual.leaf
    analysis = ledger._IntegrityAnalysisContext()
    binding = ledger._N5LockedOptionalImports(root, analysis, capture, selected_member)
    tree = analysis.source_tree(root / relative)
    plain, dotted = tree.body
    assert isinstance(plain, ast.Import) and isinstance(dotted, ast.Import)
    root_row = binding.reconcile_module_alias(module_name, relative, plain, plain.names[0])
    leaf_row = binding.reconcile_module_alias(module_name, relative, dotted, dotted.names[0])
    assert root_row["consumer_import"][3:] == (facade, "family")
    assert leaf_row["consumer_import"][3:] == (terminal, "leaf")
    assert root_row["returned_module"] == leaf_row["returned_module"] == facade
    assert root_row["locked_members"] == (selected_member(facade),)
    assert leaf_row["locked_members"] == (selected_member(terminal), selected_member(facade))
    analysis.assert_sources_unchanged()

    def refuse(observed, reason):
        try:
            observed.reconcile_module_alias(module_name, relative, dotted, dotted.names[0])
        except (ValueError, recorder.CaptureError) as exc:
            assert str(exc) == reason, exc
        else:
            raise AssertionError("an unproven locked module alias was admitted")

    without_edge = ledger._N5LockedOptionalImports(root, analysis, capture, selected_member)
    without_edge.events.pop((module_name, terminal))
    refuse(without_edge, "locked_module_alias_initializer_edge_not_established")
    without_member = ledger._N5LockedOptionalImports(
        root, analysis, capture, lambda name: None if name == terminal else selected_member(name)
    )
    refuse(without_member, "n5_optional_locked_python_member_not_established")


def observe_atomic_bank():
    owner = "tools._e02_atomic_wrapper"
    consumer_name = "tools._e02_atomic_consumer"
    relative = Path("tools/_e02_atomic_consumer.py")

    def closure(binding=None, *, discover=False):
        return ledger._resolve_authority_import_closure(
            root, consumer_name, include_tools=True, _n5_optional_imports=binding,
            _allow_unrecorded_optional_import_candidates=discover,
        )

    def fresh_binding(member=selected_member):
        return ledger._N5LockedOptionalImports(
            root, ledger._IntegrityAnalysisContext(), capture, member,
        )

    def refuse(binding, reason):
        try:
            closure(binding, discover=binding is not None)
        except ledger.ConfidenceLedgerError as exc:
            assert exc.code == "canonical_loaded_runtime_mismatch", exc
            assert str(exc.__cause__) == reason, exc.__cause__
        else:
            raise AssertionError("unqualified optional bank was admitted")

    declared = closure(discover=True)
    assert set(dict(declared)) == {"tools", consumer_name, owner}
    assert owner not in sys.modules and facade not in sys.modules
    sys.path.insert(0, str(site))
    consumer = importlib.import_module(consumer_name)
    assert consumer.observed() == 25
    refuse(None, "None")

    strict = fresh_binding()
    assert closure(strict) == declared
    # These sources each fit but cannot both remain in the recorded replay cache.
    cache_limit = max(
        (root / relative).stat().st_size,
        (root / "tools/_e02_atomic_wrapper.py").stat().st_size,
    )
    ledger._OWNER_CLOSURE_AST_CACHE_SOURCE_BYTES = cache_limit
    recorded = fresh_binding()
    parsed_sources = set()
    original_parse = ledger._AuthorityImportClosureSourceIndex.parse

    def observe_parse(index, content, *, filename):
        tree = original_parse(index, content, filename=filename)
        if index.n5_recorded_optional_imports is recorded:
            assert index.max_cached_source_bytes == cache_limit
            assert sum(map(len, index.parsed_by_content)) <= cache_limit
            parsed_sources.add(content)
        return tree

    ledger._AuthorityImportClosureSourceIndex.parse = observe_parse
    try:
        assert closure(recorded, discover=True) == declared
    finally:
        ledger._AuthorityImportClosureSourceIndex.parse = original_parse
    assert sum(map(len, parsed_sources)) > cache_limit
    assert recorded.rows == strict.rows
    ((owner_edge, group),) = (
        (edge, row) for edge, row in recorded.rows.items()
        if "locked_reset_optional_imports" in row
    )
    assert owner_edge[0] == owner and owner_edge[3:] == (facade, "<module>", facade)
    assert [row[:2] for row in group["locked_reset_optional_imports"]] == [
        (facade, "module"), ("Model", "class"), ("measure", "function"), ("SVC", "class"),
    ]
    assert group["locked_python_members"] == (selected_member(facade), selected_member(terminal))
    assert sum(row.get("predicate_provenance") == "independently_reconciled" for row in recorded.rows.values()) == 3
    assert [
        (row["source_import"][-1], row["scope"])
        for row in recorded.rows.values() if row.get("predicate_provenance") == "not_established"
    ] == [("SVC", "deferred")]
    tree = recorded.analysis.source_tree(root / relative)
    eager = tree.body[0]
    assert recorded.reset_optional_site_is_reconciled(
        consumer_name, relative, owner, eager, eager.names[0], ("module", "<module>"),
    )
    recorded.assert_reset_optional_banks_current()
    recorded.analysis.assert_sources_unchanged()

    missing_sibling = fresh_binding()
    missing_sibling.events.pop((owner, terminal))
    assert consumer.observed() == 25
    refuse(missing_sibling, "n5_optional_initializer_edge_not_established")
    assert not missing_sibling.rows
    missing_module = fresh_binding(lambda name: None if name == facade else selected_member(name))
    refuse(missing_module, "n5_optional_locked_python_member_not_established")
    assert not missing_module.rows

    function = consumer.measure
    code = function.__code__
    try:
        function.__code__ = code.replace()
        assert consumer.measure is function and consumer.observed() == 25
        refuse(fresh_binding(), "n5_optional_locked_symbol_source_not_established")
    finally:
        function.__code__ = code

    executed_code = []

    def observe(frame, event, _value):
        module = frame.f_globals.get("__name__")
        if event == "call" and module in {consumer_name, terminal}:
            executed_code.append((module, frame.f_code))

    sys.setprofile(observe)
    try:
        assert consumer.observed() == 25
    finally:
        sys.setprofile(None)
    assert [code.co_qualname for _module, code in executed_code] == [
        "observed", "Model.predict", "measure",
    ]

    original_resolve = ledger._resolve_authority_import_closure

    def fixture_resolve(*args, **settings):
        # The physical miniature uses the resolver's existing tools-root profile.
        settings.setdefault("include_tools", True)
        return original_resolve(*args, **settings)

    def fixture_capture(selected_root, analysis):
        assert selected_root == root
        return ledger._N5LockedOptionalImports(root, analysis, capture, selected_member)

    ledger._loaded_policy_engine_root = lambda: root
    ledger._n5_locked_optional_imports = fixture_capture
    ledger._resolve_authority_import_closure = fixture_resolve

    evidence = ledger.capture_execution_source_bindings((consumer_name,), tuple(executed_code))
    assert evidence["loaded_module_count"] == 1
    assert evidence["source_module_count"] == 3
    assert {row[1] for row in evidence["executed_code"]} == {"observed", "Model.predict", "measure"}
    evidence_rows = evidence["locked_optional_import_bindings"]
    assert sum(row.get("predicate_provenance") == "independently_reconciled" for row in evidence_rows) == 3
    assert [
        row["scope"] for row in evidence_rows if row.get("predicate_provenance") == "not_established"
    ] == ["deferred"]

    original_read_slots = ledger._execution_loaded_slot_bindings

    def read_slots_then_execute_local(*args, **settings):
        loaded = original_read_slots(*args, **settings)
        assert consumer.deferred() == 29
        return loaded

    ledger._execution_loaded_slot_bindings = read_slots_then_execute_local
    try:
        ledger.capture_execution_source_bindings((consumer_name,), tuple(executed_code))
    except ledger.ConfidenceLedgerError as exc:
        assert exc.code == "canonical_loaded_runtime_mismatch", exc
        assert exc.detail == "reset optional bank is not current", exc
        assert str(exc.__cause__) == "n5_reset_optional_local_binding_not_established", exc
    else:
        raise AssertionError("N5 returned a source-only row after its local import executed")
    finally:
        ledger._execution_loaded_slot_bindings = original_read_slots
    assert consumer.observed() == 25
    refuse(fresh_binding(), "n5_reset_optional_local_binding_not_established")


if profile == "module-alias":
    observe_module_aliases()
    raise SystemExit(0)
if profile == "atomic-bank":
    observe_atomic_bank()
    raise SystemExit(0)

candidate_closure = ledger._resolve_authority_import_closure(
    root,
    consumer,
    include_tools=True,
    _allow_unrecorded_optional_import_candidates=True,
)
assert set(dict(candidate_closure)) == {"tools", consumer, wrapper}
assert consumer not in sys.modules
assert wrapper not in sys.modules
if not fallback:
    sys.path.insert(0, str(site))
actual = importlib.import_module(consumer)
assert actual.observed() == (-17 if fallback else 17)

try:
    ledger._resolve_authority_import_closure(root, consumer, include_tools=True)
except ledger.ConfidenceLedgerError as exc:
    assert exc.code == "canonical_loaded_runtime_mismatch", str(exc)
else:
    raise AssertionError("the strict closure consumed the N5-specific route")


def observe(member, *, remove_initializer_event=False):
    analysis = ledger._IntegrityAnalysisContext()
    binding = ledger._N5LockedOptionalImports(root, analysis, capture, member)
    if remove_initializer_event:
        binding.events.pop((consumer, wrapper), None)
    closure = ledger._resolve_authority_import_closure(
        root, consumer, include_tools=True, _n5_optional_imports=binding,
    )
    analysis.assert_sources_unchanged()
    assert set(dict(closure)) == {"tools", consumer, wrapper}
    assert set(dict(closure)) == set(dict(candidate_closure))
    return [row for _, row in sorted(binding.rows.items())]

def assert_refused(member, failure, *, remove_initializer_event=False):
    try:
        observe(member, remove_initializer_event=remove_initializer_event)
    except ledger.ConfidenceLedgerError as exc:
        assert exc.code == "canonical_loaded_runtime_mismatch", str(exc)
        assert str(exc.__cause__) == failure, str(exc.__cause__)
    else:
        raise AssertionError("unqualified optional import was accepted")


if fallback:
    assert_refused(selected_member, "n5_optional_wrapper_success_not_established")
else:
    rows = observe(selected_member)
    assert [row["consumer_import"][-2:] for row in rows] == [
        ("AVAILABLE", "AVAILABLE"), ("Model", "Selected")
    ]
    assert [row[0] for row in rows[0]["locked_class_imports"]] == ["Model", "SVC"]
    local, edges, members = rows[1]["locked_class_imports"][0]
    assert local == "Model"
    assert [(edge[0], edge[3:]) for edge in edges] == [
        (wrapper, (facade, "Model", "Model")), (facade, (terminal, "Model", "Model"))
    ]
    assert [row[0] for row in members] == [facade, terminal]
    assert all(row[3] == "sha256:" + hashlib.sha256(wheel).hexdigest() for row in members)
    assert_refused(
        selected_member,
        "n5_optional_initializer_edge_not_established",
        remove_initializer_event=True,
    )
    if profile == "unconsumed-alias":
        wrapper_module = importlib.import_module(wrapper)
        provider_module = importlib.import_module(facade)
        assert "SVC" not in vars(actual)
        assert capture.completed_binding(wrapper, "SVC") is vars(provider_module)["SVC"]

        class ReplacementSVC:
            pass

        wrapper_module.SVC = ReplacementSVC
        try:
            capture.completed_binding(wrapper, "SVC")
        except recorder.CaptureError as exc:
            assert str(exc) == "retained_export_changed", str(exc)
        else:
            raise AssertionError("unconsumed optional alias replacement was not retained")
        raise SystemExit(0)
    assert_refused(
        lambda name: None if name == terminal else selected_member(name),
        "n5_optional_locked_python_member_not_established",
    )

    class Model:
        def predict(self): return 17
    Model.__module__ = terminal
    for name in (terminal, facade, wrapper):
        sys.modules[name].Model = Model
    actual.Selected = Model
    assert actual.observed() == 17  # Same name, object agreement and number still prove nothing.
    assert_refused(selected_member, "retained_export_changed")
"""


_OBSERVABILITY_PROBE = r"""
import importlib
import importlib.util
import hashlib
import sys
from pathlib import Path

product, scratch, profile = sys.argv[1:]
product, scratch = Path(product), Path(scratch)
site = Path(sys.prefix) / "lib/python3.14/site-packages"
sys.path[:0] = [str(scratch), str(product / "src"), str(site)]
plain_import_profile = sys.meta_path[:]

fixture = scratch / "tools"
fixture.mkdir(parents=True)
(fixture / "__init__.py").write_text("", encoding="utf-8")
(fixture / "_e02_observability.py").write_text(
    "try:\n"
    "    from ._e02_metrics import get_metrics\n"
    "except ModuleNotFoundError:\n"
    "    class _NoopMetric:\n"
    "        def add(self, value, attrs=None): return None\n"
    "    class MetricsRegistry:\n"
    "        def __getattr__(self, name): return _NoopMetric()\n"
    "    _METRICS = MetricsRegistry()\n"
    "    def get_metrics(): return _METRICS\n",
    encoding="utf-8",
)
(fixture / "_e02_metrics.py").write_text(
    "from ._e02_metrics_parts import get_metrics\n", encoding="utf-8"
)
(fixture / "_e02_metrics_parts.py").write_text(
    "class Registry:\n    def record(self): return 1\n"
    "_REGISTRY = Registry()\n"
    "def get_metrics(): return _REGISTRY\n",
    encoding="utf-8",
)

class MissingOptionalModule:
    def __init__(self, prefixes):
        self.prefixes = prefixes
    def find_spec(self, fullname, path=None, target=None):
        if fullname in self.prefixes:
            raise ModuleNotFoundError("forced optional-dependency absence", name=fullname)
        return None

blocker = MissingOptionalModule(
    ["polisyos.core.observability.decorators"] if profile == "fallback" else []
)
if profile == "fallback":
    sys.meta_path.insert(0, blocker)

def source_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module

ledger = source_module(
    "_fixture_ledger", product / "src/polisyos/runtime/quality/confidence_ledger.py"
)
if profile == "fallback":
    sys.meta_path.remove(blocker)
module_name = "polisyos.core.observability"
fixture_name = "tools._e02_observability"
assert fixture_name not in sys.modules
cold_closure = ledger._resolve_authority_import_closure(
    scratch, fixture_name, include_tools=True
)
assert fixture_name not in sys.modules
assert set(dict(cold_closure)) == {
    "tools",
    fixture_name,
    "tools._e02_metrics",
    "tools._e02_metrics_parts",
}, cold_closure
try:
    strict_candidate = ledger._source_module_import_route_candidate(
        scratch,
        fixture_name,
        "get_metrics",
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
        discovery_only=True,
    )
except ledger.ConfidenceLedgerError as exc:
    assert exc.code == "canonical_loaded_runtime_mismatch", str(exc)
else:
    assert strict_candidate.route is None, strict_candidate
fixture_candidate = ledger._source_module_import_route_candidate(
    scratch,
    fixture_name,
    "get_metrics",
    directory_entries={},
    source_index=ledger._AuthorityImportClosureSourceIndex(
        {}, {}, source_closure_candidate=True
    ),
    discovery_only=True,
)
assert fixture_name not in sys.modules
assert fixture_candidate.route == (
    "symbol", "tools._e02_metrics_parts", "get_metrics"
), fixture_candidate
assert fixture_candidate.package_initializer_effect_unknown is False

recorder = source_module(
    "_fixture_recorder", product / "tools/loaded_execution_capture.py"
)
fallback_provider_path = scratch / "tools/_e02_metrics_parts.py"
fallback_provider_source = fallback_provider_path.read_bytes()
if profile == "fallback":
    fallback_provider_path.unlink()
fixture_source_pairs = [
    ("tools", "tools/__init__.py"),
    (fixture_name, "tools/_e02_observability.py"),
    ("tools._e02_metrics", "tools/_e02_metrics.py"),
]
if profile == "provider":
    fixture_source_pairs.append(
        ("tools._e02_metrics_parts", "tools/_e02_metrics_parts.py")
    )
fixture_sources = {
    name: recorder.ExpectedSource(
        relative,
        hashlib.sha256((scratch / relative).read_bytes()).hexdigest(),
    )
    for name, relative in fixture_source_pairs
}
capture = recorder.SourceExecutionCapture(
    scratch,
    fixture_sources,
    exports={
        fixture_name: {"get_metrics"},
        "tools._e02_metrics": {"get_metrics"},
        **(
            {"tools._e02_metrics_parts": {"get_metrics"}}
            if profile == "provider"
            else {}
        ),
    },
)
sys.meta_path[:] = plain_import_profile
capture.install()
fixture_observability = importlib.import_module(fixture_name)
fixture_recorded = None
if profile == "provider":
    fixture_analysis = ledger._IntegrityAnalysisContext()
    fixture_recorded = ledger._N5LockedOptionalImports(
        scratch, fixture_analysis, capture, lambda _: None
    )
if profile == "fallback":
    assert fixture_observability.get_metrics.__module__ == fixture_name
    fixture_observability.get_metrics().unavailable.add(1)
    fixture_expected = ("symbol", fixture_name, "get_metrics")
else:
    fixture_provider = importlib.import_module("tools._e02_metrics_parts")
    assert fixture_observability.get_metrics is fixture_provider.get_metrics
    assert fixture_observability.get_metrics().record() == 1
    fixture_expected = ("symbol", fixture_provider.__name__, "get_metrics")
fixture_execution = capture.completed(fixture_name)
capture.assert_retained(frozenset({fixture_name}))
assert type(fixture_execution.loader) is recorder._CAPTURED_LOADER_TYPE
assert fixture_execution.module is fixture_observability
assert fixture_execution.relative_path == "tools/_e02_observability.py"
original_retained_host_capture = ledger._retained_n5_host_capture

class RetainedCapture:
    def __init__(self, retained_capture):
        self.capture = retained_capture

ledger._retained_n5_host_capture = lambda: (RetainedCapture(capture), {})
try:
    assert ledger._source_optional_repository_origin_matches(
        scratch,
        fixture_observability,
        fixture_name,
        Path("tools/_e02_observability.py"),
        ledger._IntegrityAnalysisContext(),
        ledger._AuthorityImportClosureSourceIndex({}, {}),
    )
    if profile == "fallback":
        fallback_provider_path.write_bytes(fallback_provider_source)
    fixture_runtime_candidate = ledger._source_module_import_route_candidate(
        scratch,
        fixture_name,
        "get_metrics",
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex(
            {}, {}, n5_recorded_optional_imports=fixture_recorded
        ),
    )
    if profile == "provider":
        fixture_host_candidate = ledger._source_module_import_route_candidate(
            scratch,
            fixture_name,
            "get_metrics",
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
        )
finally:
    ledger._retained_n5_host_capture = original_retained_host_capture
assert fixture_runtime_candidate.route == fixture_expected, fixture_runtime_candidate
if profile == "provider":
    assert fixture_host_candidate.route == fixture_expected, fixture_host_candidate
    assert capture.completed_binding(fixture_name, "get_metrics") is fixture_observability.get_metrics
else:
    fallback_recorder = ledger._N5LockedOptionalImports(
        scratch, ledger._IntegrityAnalysisContext(), capture, lambda _: None
    )
    try:
        fallback_n5_candidate = ledger._source_module_import_route_candidate(
            scratch,
            fixture_name,
            "get_metrics",
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex(
                {}, {}, n5_recorded_optional_imports=fallback_recorder
            ),
            discovery_only=True,
        )
    except ledger.ConfidenceLedgerError as exc:
        assert exc.code == "canonical_loaded_runtime_mismatch", str(exc)
    else:
        assert fallback_n5_candidate.route is None, fallback_n5_candidate
    assert not fallback_recorder.first_party_rows

source_index = ledger._AuthorityImportClosureSourceIndex({}, {})
source_candidate = ledger._source_module_import_route_candidate(
    product,
    module_name,
    "get_metrics",
    directory_entries={},
    source_index=ledger._AuthorityImportClosureSourceIndex(
        {}, {}, source_closure_candidate=True
    ),
    discovery_only=True,
)
assert source_candidate.route == (
    "symbol", "polisyos.core.observability.metrics_parts", "get_metrics"
), source_candidate
assert source_candidate.package_initializer_effect_unknown is True

observability = importlib.import_module(module_name)

if profile == "fallback":
    selected = observability.get_metrics
    assert selected.__module__ == module_name
    registry = selected()
    assert registry is vars(observability)["_METRICS"]
    registry.unavailable_counter.add(1)
    expected = ("symbol", module_name, "get_metrics")
else:
    provider = importlib.import_module("polisyos.core.observability.metrics_parts")
    selected = provider.get_metrics
    assert observability.get_metrics is selected
    registry = selected()
    assert type(registry) is provider.MetricsRegistry
    registry.record_runtime_api_request(
        route="/source-binding-probe", method="GET", status="200", duration_seconds=0.0
    )
    expected = ("symbol", provider.__name__, "get_metrics")

runtime_candidate = ledger._source_module_import_route_candidate(
    product,
    module_name,
    "get_metrics",
    directory_entries={},
    source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
)
assert runtime_candidate.route == expected, runtime_candidate
assert runtime_candidate.package_initializer_effect_unknown is True

def replacement():
    return selected()

observability.get_metrics = replacement
try:
    ledger._source_module_import_route_candidate(
        product,
        module_name,
        "get_metrics",
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
    )
except ledger.ConfidenceLedgerError as exc:
    assert exc.code == "canonical_loaded_runtime_mismatch", str(exc)
else:
    raise AssertionError("replacement observability binding was accepted")
"""


@pytest.mark.parametrize(
    "unmodeled",
    [
        "escaped = _native",
        "lookup = getattr(_native, 'str')",
        "namespace = vars(_native)",
        "_native.str = replacement",
        "def use(_native): return _native.str",
        "def use():\n    import fake as _native\n    return _native.str",
    ],
)
def test_builtin_module_alias_source_reads_reject_other_bindings(unmodeled: str) -> None:
    tree = ast.parse("import builtins as _native\n" + unmodeled)
    assert (
        ledger._source_explicit_module_alias_reads(
            tree, "_native", "polisyos.example", provider_name="builtins"
        )
        is None
    )


@pytest.mark.parametrize(
    "unmodeled",
    [
        "value = _clock.time",
        "value = _clock.time(1)",
        "value = _clock.sleep(0)",
        "value = _clock.monotonic()",
        "value = getattr(_clock, 'time')()",
    ],
)
def test_native_clock_source_reads_are_zero_argument_selected_members(unmodeled: str) -> None:
    import_clock = "import time as _clock\n"
    module = "polisyos.example"
    expected = ast.parse(import_clock + "start = _clock.perf_counter()\nnow = _clock.time()\n")
    assert ledger._source_explicit_module_alias_reads(
        expected, "_clock", module, provider_name="time"
    ) == (("perf_counter", "time"), False)
    assert (
        ledger._source_explicit_module_alias_reads(
            ast.parse(import_clock + unmodeled), "_clock", module, provider_name="time"
        )
        is None
    )


@pytest.mark.integration
def test_retained_native_clock_aliases_bind_registry_and_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read real registry audit time and qualify the exact native clock imports."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    registry = importlib.import_module("polisyos.foundry.methods.selection.registry")
    dispatch = importlib.import_module("polisyos.foundry.methods.backends.dispatch")
    chain = importlib.import_module("polisyos.foundry.methods.backends.chain_executor")
    protocol = importlib.import_module("polisyos.foundry.methods.backends.protocol")
    clock = sys.modules["time"]
    assert registry._time is dispatch._time is chain._time is clock

    audit = registry.RegistryAuditLog()
    before = clock.time()
    audit.record("register_lazy", "fixture.method@1.0.0", backend="numpy")
    after = clock.time()
    [event] = audit.get_history("fixture.method@1.0.0")
    assert type(event.timestamp) is float
    assert min(before, after) <= event.timestamp <= max(before, after)

    expected = protocol.MethodResult(
        output="timing-probe",
        timing=protocol.MethodTiming(wall_time_ms=0),
        reproducibility=protocol.ReproducibilityInfo(
            backend=dispatch.ComputeBackend.NUMPY,
            determinism_tier=protocol.DeterminismTier.LIBRARY_DETERMINISTIC,
        ),
    )

    def operation() -> Any:
        return expected

    assert dispatch._observe_foundry_method_dispatch(operation)() is expected

    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    capture = observed.capture

    def alias_row(module: types.ModuleType) -> dict[str, object]:
        relative = Path(module.__file__).relative_to(root)
        tree = analysis.source_tree(root / relative)
        [(kind, declaration, alias)] = ledger._module_scope_direct_binding_sites(tree, "_time")
        assert kind == "import" and isinstance(declaration, ast.Import) and alias is not None
        assert observed.retains_repository_source(module, module.__name__, relative)
        return observed.reconcile_module_alias(module.__name__, relative, declaration, alias)

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        for module, members in (
            (registry, ("time",)),
            (dispatch, ("perf_counter", "time")),
            (chain, ("perf_counter",)),
        ):
            name = module.__name__
            [edge] = [
                item
                for item in observed.events[(name, "time")]
                if item.caller_code is capture.completed(name).code
            ]
            capture._check_import_event_anchor(edge)
            assert edge.provider is edge.returned is clock
            row = alias_row(module)
            assert row["returned_module"] == "time" and row["native_members"] == members
            assert row["consumer_import"] == (
                name,
                edge.caller_line,
                capture.completed(name).source_sha256,
                "time",
                "_time",
            )

        closure = ((registry.__name__, Path(registry.__file__).relative_to(root).as_posix()),)
        projection, _ = ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=observed
        )
        rows = json.loads(projection)
        assert "locked_module_aliases" not in rows and "stdlib_source_module_aliases" not in rows
        [registry_row] = rows["builtin_module_aliases"]
        assert registry_row["returned_module"] == "time"
        assert registry_row["consumer_import"][3:] == ["time", "_time"]
        assert registry_row["native_members"] == ["time"]

        with monkeypatch.context() as mutation:
            mutation.delitem(observed.events, (registry.__name__, "time"))
            with pytest.raises(
                ValueError, match="locked_module_alias_initializer_edge_not_established"
            ):
                alias_row(registry)
        with monkeypatch.context() as mutation:
            mutation.setattr(clock, "perf_counter", clock.monotonic)
            with pytest.raises(ValueError, match="native_builtin_alias_member_not_established"):
                alias_row(dispatch)
            assert alias_row(registry)["native_members"] == ("time",)
        foreign = types.ModuleType("time")
        foreign.__spec__ = clock.__spec__
        foreign.__loader__ = clock.__loader__
        foreign.time = clock.time
        with monkeypatch.context() as mutation:
            mutation.setattr(registry, "_time", foreign)
            with pytest.raises(ValueError, match="retained_explicit_module_alias_not_established"):
                alias_row(registry)
        with monkeypatch.context() as mutation:
            mutation.setitem(sys.modules, "time", foreign)
            with pytest.raises(ValueError, match="retained_explicit_module_alias_not_established"):
                alias_row(registry)
        assert alias_row(registry)["native_members"] == ("time",)
        assert alias_row(dispatch)["native_members"] == ("perf_counter", "time")
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.integration
def test_retained_builtin_aliases_bind_actual_core_and_ir_consumers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read actual CAS bytes and bind the native alias routes to retained imports."""

    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()

    core = importlib.import_module("polisyos.core.artifacts")
    ir = importlib.import_module("polisyos.ir.artifacts")
    adapter = importlib.import_module("polisyos.core.artifacts.ir_adapter")
    contracts = importlib.import_module("polisyos.ir.artifacts.contracts")
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None, sys.__dict__["_polisyos_loaded_host_v1"]["last_owner_diagnostic"]
    native = sys.modules["builtins"]
    assert native is adapter._builtins is contracts._builtins is ledger._builtins

    store = core.FileSystemCAS(tmp_path / "cas")
    writer = store.put_bytes(
        b"retained Core and IR alias evidence",
        core.PutOptions(kind="test.retained_builtin", media_type="application/octet-stream"),
    )
    bridged = core.ensure_ir_artifact_store(store)
    assert type(bridged) is adapter.CoreToIRArtifactStoreAdapter
    assert ir.ArtifactID is contracts.ArtifactID
    assert bridged.get_bytes(ir.ArtifactID.model_validate(writer.artifact_id.root)) == (
        b"retained Core and IR alias evidence"
    )

    def project(*modules: types.ModuleType) -> dict[str, Any]:
        closure = tuple(
            (module.__name__, Path(module.__file__).relative_to(root).as_posix())
            for module in modules
        )
        projected, supplemental = ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=observed
        )
        assert supplemental == (
            ("polisyos.ir.model_layer.canon", "src/polisyos/ir/model_layer/canon.py"),
        )
        return json.loads(projected)

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        rows = project(adapter, contracts)
        assert "locked_module_aliases" not in rows
        builtin_rows = {row["consumer_import"][0]: row for row in rows["builtin_module_aliases"]}
        assert builtin_rows.keys() == {adapter.__name__, contracts.__name__}
        for consumer, names in ((adapter, {"str"}), (contracts, {"str", "len"})):
            row = builtin_rows[consumer.__name__]
            assert row["returned_module"] == "builtins"
            assert row["consumer_import"][3:] == ["builtins", "_builtins"]
            assert set(row["native_members"]) == names
            assert row["namespace_identity_read"] is False and "locked_members" not in row

        ledger_path = Path(ledger.__file__)
        tree = analysis.source_tree(ledger_path)
        [(kind, statement, alias)] = ledger._module_scope_direct_binding_sites(tree, "_builtins")
        assert kind == "import" and isinstance(statement, ast.Import) and alias is not None
        verifier_row = observed.reconcile_module_alias(
            ledger.__name__, ledger_path.relative_to(root), statement, alias
        )
        assert verifier_row["namespace_identity_read"] is True
        assert set(verifier_row["native_members"]) == {
            "ImportError",
            "ModuleNotFoundError",
            "__build_class__",
            "__import__",
            "dict",
            "frozenset",
            "list",
            "set",
            "sorted",
            "str",
            "tuple",
        }

        refusal = r"locked module alias binding is unresolved: .*ir_adapter\._builtins"
        with monkeypatch.context() as mutation:
            mutation.delitem(observed.events, (adapter.__name__, "builtins"))
            assert adapter._builtins is native
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal) as missing:
                project(adapter)
            assert (
                str(missing.value.__cause__)
                == "locked_module_alias_initializer_edge_not_established"
            )

        foreign = types.ModuleType(native.__name__)
        foreign.__spec__ = native.__spec__
        foreign.__loader__ = native.__loader__
        foreign.str = native.str
        foreign.len = native.len
        with monkeypatch.context() as mutation:
            mutation.setattr(adapter, "_builtins", foreign)
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                project(adapter)
        with monkeypatch.context() as mutation:
            mutation.setitem(sys.modules, "builtins", foreign)
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                project(adapter)

        matches = ledger._source_native_builtin_alias_member_matches
        assert matches(native, "len", native.len, observed.capture._import_hook)
        assert matches(native, "sorted", native.sorted, observed.capture._import_hook)
        assert not matches(native, "sorted", native.max, observed.capture._import_hook)
        assert not matches(native, "len", native.max, observed.capture._import_hook)
        assert not matches(native, "str", native.bytes, observed.capture._import_hook)
        assert not matches(native, "eval", native.eval, observed.capture._import_hook)
        assert project(adapter, contracts) == rows
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.parametrize(
    ("provider", "use"),
    [
        ("dataclasses", "selected.dataclass(object)"),
        ("dataclasses", "selected.Field()"),
        ("dataclasses", "selected.replace(foreign, value=1)"),
        ("inspect", "selected.Signature()"),
        ("inspect", "selected.Parameter.__new__"),
        ("inspect", "foreign = selected"),
        ("subprocess", "selected.run([])"),
    ],
)
def test_stdlib_source_alias_member_uses_require_the_modeled_facets(
    provider: str, use: str
) -> None:
    """A class or namespace use needs the corresponding source witness."""

    tree = ast.parse(f"import {provider} as selected\n{use}")
    assert (
        ledger._source_explicit_module_alias_reads(
            tree, "selected", "polisyos.example", provider_name=provider
        )
        is None
    )


@pytest.mark.integration
def test_retained_stdlib_source_aliases_bind_actual_ledger_and_common(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconcile the actual stdlib choices, their selected use, and withdrawal."""

    import asyncio

    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    dataclasses_provider, inspect_provider = sys.modules["dataclasses"], sys.modules["inspect"]
    common = importlib.import_module("polisyos.common.async_tools")
    assert common._inspect is inspect_provider

    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None, sys.__dict__["_polisyos_loaded_host_v1"]["last_owner_diagnostic"]

    def reconcile(module: types.ModuleType, name: str) -> dict[str, object]:
        path = Path(module.__file__)
        tree = analysis.source_tree(path)
        [(kind, statement, alias)] = ledger._module_scope_direct_binding_sites(tree, name)
        assert kind == "import" and isinstance(statement, ast.Import) and alias is not None
        return observed.reconcile_module_alias(
            module.__name__, path.relative_to(root), statement, alias
        )

    def project(module: types.ModuleType) -> list[dict[str, Any]]:
        path = Path(module.__file__).relative_to(root).as_posix()
        payload, _ = ledger._source_facade_runtime_projection(
            root, ((module.__name__, path),), n5_recorded_optional_imports=observed
        )
        return json.loads(payload)["stdlib_source_module_aliases"]

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        assert all(name not in observed.capture._completed for name in ("dataclasses", "inspect"))
        ledger_rows = {row["returned_module"]: row for row in project(ledger)}
        [common_row] = project(common)
        assert tuple(sorted(ledger_rows)) == ("dataclasses", "inspect")
        assert ledger_rows["dataclasses"]["selected_members"] == [
            "Field",
            "MISSING",
            "_DataclassParams",
            "_EMPTY_METADATA",
            "_FIELD",
            "dataclass",
            "field",
            "fields",
            "is_dataclass",
            "replace",
        ]
        assert ledger_rows["inspect"]["selected_members"] == [
            "CO_COROUTINE",
            "CO_GENERATOR",
            "CO_VARARGS",
            "CO_VARKEYWORDS",
            "Parameter",
            "Signature",
        ]
        assert common_row["selected_members"] == [
            "CORO_CREATED",
            "getcoroutinestate",
            "iscoroutine",
        ]
        assert ledger_rows["dataclasses"]["namespace_identity_read"] is True
        for row in (*ledger_rows.values(), common_row):
            name = row["returned_module"]
            assert row["provider_relative_path"] == f"{name}.py"
            assert (
                row["provider_source_sha256"]
                == "sha256:"
                + hashlib.sha256(Path(sys.modules[name].__file__).read_bytes()).hexdigest()
            )
            assert row["backend_assumption"] == "supported_python_runtime_provider"
            assert row["provider_execution_history"] == "not_established"
            assert row["identity_only_export"] is False
        assert common_row["consumer_import"][0] == common.__name__
        assert common_row["consumer_import"][3:] == ["inspect", "_inspect"]

        index = ledger._AuthorityImportClosureSourceIndex({}, {})
        assert dataclasses_provider.is_dataclass(index)
        fields = {field.name: field for field in dataclasses_provider.fields(index)}
        assert type(fields["content_by_tree"]) is dataclasses_provider.Field
        assert fields["content_by_tree"].default is dataclasses_provider.MISSING
        replaced = dataclasses_provider.replace(index, max_cached_source_bytes=64)
        assert type(replaced) is type(index) and replaced.max_cached_source_bytes == 64

        class Backpressure:
            def submit(self, *_args: object) -> None:
                raise common.SharedExecutorBackpressureError(
                    queue_depth=1, queue_capacity=1, capacity=1
                )

        async def subject() -> int:
            return 21

        async def verify_common_refusal() -> None:
            coroutine = subject()
            with pytest.raises(common.SharedExecutorBackpressureError):
                common.run_coro_sync(coroutine)
            assert coroutine.cr_frame is None

        with monkeypatch.context() as mutation:
            mutation.setattr(common, "_get_shared_executor", Backpressure)
            asyncio.run(verify_common_refusal())

        with monkeypatch.context() as mutation:
            mutation.delitem(observed.events, (common.__name__, "inspect"))
            assert common._inspect is inspect_provider
            with pytest.raises(
                ledger.ConfidenceLedgerError, match=r"stdlib source.*async_tools\._inspect"
            ) as missing:
                project(common)
            assert (
                str(missing.value.__cause__)
                == "locked_module_alias_initializer_edge_not_established"
            )

        foreign = types.ModuleType("inspect")
        vars(foreign).update(vars(inspect_provider))
        with monkeypatch.context() as mutation:
            mutation.setattr(common, "_inspect", foreign)
            mutation.setitem(sys.modules, "inspect", foreign)
            with pytest.raises(ValueError, match="retained_explicit_module_alias_not_established"):
                reconcile(common, "_inspect")

        with monkeypatch.context() as mutation:
            mutation.setattr(
                inspect_provider.__spec__, "origin", str(root / "tools" / "authority_bootstrap.py")
            )
            with pytest.raises(ValueError, match="stdlib_source_alias_origin_not_established"):
                reconcile(common, "_inspect")

        invoked: list[str] = []

        def different_replace(*_args: object, **_kwargs: object) -> None:
            invoked.append("replace")

        different_replace.__module__ = "dataclasses"
        different_replace.__qualname__ = "replace"
        with monkeypatch.context() as mutation:
            mutation.setattr(dataclasses_provider, "replace", different_replace)
            with pytest.raises(
                ValueError, match="stdlib_source_alias_callable_not_established:replace"
            ):
                reconcile(ledger, "_dataclasses")
            assert not invoked

        with monkeypatch.context() as mutation:
            mutation.setattr(dataclasses_provider, "MISSING", type(dataclasses_provider.MISSING)())
            with pytest.raises(
                ValueError, match="stdlib_source_alias_callable_not_established:field"
            ):
                reconcile(ledger, "_dataclasses")

        class SubstitutedQualifiedName(str):
            def __eq__(self, _other: object) -> bool:
                raise AssertionError("function metadata comparison must stay passive")

        with monkeypatch.context() as mutation:
            mutation.setattr(
                inspect_provider.getcoroutinestate,
                "__qualname__",
                SubstitutedQualifiedName("getcoroutinestate"),
            )
            with pytest.raises(
                ValueError, match="stdlib_source_alias_callable_not_established:getcoroutinestate"
            ):
                reconcile(common, "_inspect")

        original_missing = dataclasses_provider.MISSING
        different_missing = type(original_missing)()
        held_field = dataclasses_provider.field
        with monkeypatch.context() as mutation:
            mutation.setattr(dataclasses_provider, "MISSING", different_missing)
            mutation.setattr(
                held_field,
                "__kwdefaults__",
                {
                    name: different_missing if value is original_missing else value
                    for name, value in held_field.__kwdefaults__.items()
                },
            )
            with pytest.raises(
                ValueError, match="stdlib_dataclasses_alias_missing_identity_not_established"
            ):
                reconcile(ledger, "_dataclasses")

        class SubstitutedMetadata(dict):
            def __len__(self) -> int:
                raise AssertionError("mapping proxy comparison must stay passive")

        with monkeypatch.context() as mutation:
            mutation.setattr(
                dataclasses_provider,
                "_EMPTY_METADATA",
                types.MappingProxyType(SubstitutedMetadata()),
            )
            with pytest.raises(
                ValueError, match="stdlib_dataclasses_alias_field_metadata_not_established"
            ):
                reconcile(ledger, "_dataclasses")

        with monkeypatch.context() as mutation:
            field_marker = dataclasses_provider._FIELD
            mutation.setattr(dataclasses_provider, "_FIELD", type(field_marker)(field_marker.name))
            with pytest.raises(
                ValueError, match="stdlib_dataclasses_alias_field_identity_not_established"
            ):
                reconcile(ledger, "_dataclasses")

        params_type = dataclasses_provider._DataclassParams
        detached_params = type(
            params_type.__name__,
            (object,),
            {
                "__module__": params_type.__module__,
                "__qualname__": params_type.__qualname__,
                "__slots__": params_type.__slots__,
                "__init__": params_type.__init__,
            },
        )
        with monkeypatch.context() as mutation:
            mutation.setattr(dataclasses_provider, "_DataclassParams", detached_params)
            with pytest.raises(
                ValueError, match="stdlib_dataclasses_alias_params_identity_not_established"
            ):
                reconcile(ledger, "_dataclasses")

        for flag, other in (
            ("CO_GENERATOR", "CO_COROUTINE"),
            ("CO_VARARGS", "CO_VARKEYWORDS"),
            ("CO_VARKEYWORDS", "CO_VARARGS"),
        ):
            with monkeypatch.context() as mutation:
                mutation.setattr(inspect_provider, flag, getattr(inspect_provider, other))
                with pytest.raises(
                    ValueError, match=f"stdlib_inspect_alias_flag_not_established:{flag}"
                ):
                    reconcile(ledger, "_inspect")

        parameter = inspect_provider.Parameter
        with monkeypatch.context() as mutation:
            mutation.setattr(parameter, "_kind", vars(parameter)["_default"])
            with pytest.raises(
                ValueError, match="stdlib_source_alias_class_storage_not_established:Parameter"
            ):
                reconcile(ledger, "_inspect")

        with monkeypatch.context() as mutation:
            mutation.setattr(parameter, "POSITIONAL_ONLY", parameter.KEYWORD_ONLY)
            with pytest.raises(
                ValueError, match="stdlib_inspect_alias_kind_member_not_established:POSITIONAL_ONLY"
            ):
                reconcile(ledger, "_inspect")
        with monkeypatch.context() as mutation:
            mutation.setattr(parameter, "kind", property(lambda _unused: None))
            with pytest.raises(
                ValueError, match=r"stdlib_source_alias_callable_not_established:Parameter\.kind"
            ):
                reconcile(ledger, "_inspect")

        assert project(common) == [common_row]
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.integration
def test_retained_dataclasses_alias_checks_identity_only_compatibility_export(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reopen the actual id_engine public compatibility module alias."""

    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    owner = importlib.import_module("polisyos.foundry.methods.catalog.causal.id_engine")
    assert owner.dataclasses is sys.modules["dataclasses"]
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    path = Path(owner.__file__)
    [(kind, source, alias)] = ledger._module_scope_direct_binding_sites(
        analysis.source_tree(path), "dataclasses"
    )
    assert kind == "import" and isinstance(source, ast.Import) and alias is not None

    def reconcile() -> dict[str, object]:
        return observed.reconcile_module_alias(
            owner.__name__, path.relative_to(root), source, alias
        )

    row = reconcile()
    assert row["selected_members"] == ()
    assert row["namespace_identity_read"] is False
    assert row["identity_only_export"] is True
    assert row["consumer_import"][-2:] == ("dataclasses", "dataclasses")
    with monkeypatch.context() as mutation:
        mutation.setattr(
            owner, "__all__", [name for name in owner.__all__ if name != "dataclasses"]
        )
        with pytest.raises(ValueError, match="stdlib_source_alias_export_unmodeled"):
            reconcile()
    assert reconcile() == row


@pytest.mark.parametrize(
    ("importer", "body", "accepted"),
    [
        (
            "polisyos.core.discovery.base",
            "def format_traceback():\n    return traceback_lib.format_exc()",
            True,
        ),
        (
            "polisyos.core.discovery.base",
            "def format_traceback():\n    return traceback_lib.format_exc(chain=False)",
            False,
        ),
        (
            "polisyos.core.discovery.base",
            "def format_traceback():\n    return traceback_lib.format_tb(None)",
            False,
        ),
        (
            "polisyos.core.discovery.base",
            "def policy_predicate():\n    return traceback_lib.format_exc()",
            False,
        ),
        (
            "polisyos.other",
            "def format_traceback():\n    return traceback_lib.format_exc()",
            False,
        ),
    ],
)
def test_traceback_alias_selects_only_the_zero_argument_discovery_return(
    importer: str, body: str, accepted: bool
) -> None:
    """Traceback use outside the discovery diagnostic stays unmodeled."""

    tree = ast.parse(f"import traceback as traceback_lib\n{body}")
    reads = ledger._source_explicit_module_alias_reads(
        tree, "traceback_lib", importer, provider_name="traceback"
    )
    assert reads == ((("format_exc",), False) if accepted else None)


@pytest.mark.integration
def test_retained_traceback_alias_preserves_discovery_failure_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check the live error path while keeping detailed rendering non-authoritative."""

    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    discovery = importlib.import_module("polisyos.core.discovery.base")
    components = importlib.import_module("polisyos.core.components.discovery")
    provider = sys.modules["traceback"]
    assert discovery.traceback_lib is provider
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    relative = Path(discovery.__file__).relative_to(root).as_posix()

    def project() -> dict[str, Any]:
        payload, _ = ledger._source_facade_runtime_projection(
            root, ((discovery.__name__, relative),), n5_recorded_optional_imports=observed
        )
        [row] = json.loads(payload)["stdlib_source_module_aliases"]
        return row

    detail = iter(("first caught diagnostic", "second caught diagnostic"))
    later_sources = []

    def failing_loader() -> object:
        try:
            raise LookupError(next(detail))
        except LookupError as exc:
            raise RuntimeError("same discovery failure") from exc

    def later_loader() -> tuple[()]:
        later_sources.append(True)
        return ()

    def discover() -> Any:
        return components.discover_components(
            groups=(),
            include_dev_scan=False,
            builtin_loaders=[("n11:broken", failing_loader), ("n11:later", later_loader)],
        )

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        witness = project()
        assert witness["consumer_import"][0] == discovery.__name__
        assert witness["consumer_import"][3:] == ["traceback", "traceback_lib"]
        assert witness["selected_members"] == ["format_exc"]
        assert witness["consumer_entrypoint"] == "format_traceback"
        assert witness["provider_relative_path"] == "traceback.py"
        assert (
            witness["provider_source_sha256"]
            == "sha256:" + hashlib.sha256(Path(provider.__file__).read_bytes()).hexdigest()
        )
        assert witness["selected_use"] == "discovery_error_diagnostic"
        assert witness["downstream_rendered_text_provenance"] == "not_established"

        first, second = discover(), discover()
        assert later_sources == [True, True]
        for expected, report in (
            ("first caught diagnostic", first),
            ("second caught diagnostic", second),
        ):
            [error] = report.errors
            assert (error.source, error.item, error.error_type, error.message) == (
                "builtin_loader",
                "n11:broken",
                "RuntimeError",
                "same discovery failure",
            )
            assert f"LookupError: {expected}" in error.details["traceback"]
            assert "the direct cause" in error.details["traceback"]
            assert "RuntimeError: same discovery failure" in error.details["traceback"]
            assert report.sources_processed == 2 and report.success is False
            assert report.manifest is not None and report.manifest.is_bound is False
            predicates = {
                row.predicate: row.classification for row in report.manifest.predicate_provenance
            }
            assert predicates["discovered_component_membership"] == "not_established"
        assert first.errors[0].details["traceback"] != second.errors[0].details["traceback"]
        assert first.manifest.manifest_id == second.manifest.manifest_id
        assert first.manifest.unbound_inputs == second.manifest.unbound_inputs
        assert (
            "discovery_error:builtin_loader:n11:broken:RuntimeError"
            in first.manifest.unbound_inputs
        )

        refusal = (
            r"stdlib source module alias binding is unresolved: .*discovery\.base\.traceback_lib"
        )
        with monkeypatch.context() as mutation:
            mutation.delitem(observed.events, (discovery.__name__, "traceback"))
            assert discovery.traceback_lib is provider
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal) as missing:
                project()
            assert (
                str(missing.value.__cause__)
                == "locked_module_alias_initializer_edge_not_established"
            )

        with monkeypatch.context() as mutation:
            mutation.setattr(discovery, "format_traceback", lambda: "foreign caller")
            assert discovery.traceback_lib is provider
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal) as changed:
                project()
            assert (
                str(changed.value.__cause__)
                == "stdlib_traceback_alias_consumer_binding_not_established"
            )

        entered = []

        def foreign_formatter(*_args: object, **_kwargs: object) -> list[str]:
            entered.append(True)
            return ["substituted formatter"]

        outer = provider.format_exc
        foreign_formatter.__module__ = "traceback"
        foreign_formatter.__qualname__ = "format_exception"
        with monkeypatch.context() as mutation:
            mutation.setattr(provider, "format_exception", foreign_formatter)
            assert provider.format_exc is outer and discovery.traceback_lib is provider
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal) as changed:
                project()
            assert (
                str(changed.value.__cause__)
                == "stdlib_source_alias_callable_not_established:format_exception"
            )
            assert not entered
        assert project() == witness
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.integration
def test_retained_core_async_reader_uses_the_common_profile_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bind actual async reads and the active refusal type to one Common import."""

    import asyncio

    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    core = importlib.import_module("polisyos.core.artifacts")
    reader = importlib.import_module("polisyos.core.artifacts.canonical_profile")
    owner = importlib.import_module("polisyos.common.canonical_profile")
    canon = importlib.import_module("polisyos.core.canon")
    refusal = owner.CanonicalProfileRefusalError
    assert reader.CanonicalProfileRefusalError is refusal
    assert core.aload_core_json_artifact is reader.aload_core_json_artifact
    assert refusal.__module__ == owner.__name__ and issubclass(refusal, ValueError)

    store = core.FileSystemCAS(tmp_path / "cas")
    spec = canon.CanonSpec(forbid_floats=False, exclude_none=False)
    ref = store.put_bytes(
        canon.to_canonical_bytes({"value": 11}, spec),
        core.PutOptions(
            kind="test.retained_async_profile",
            media_type="application/json",
            canon=core.CanonInfo.from_spec(spec),
        ),
    )
    adapter = core.AsyncArtifactStoreAdapter(store, timeout_seconds=5.0)
    assert asyncio.run(core.aload_core_json_artifact(adapter, ref)) == {"value": 11}

    raw_selectors: list[tuple[object, str | None]] = []

    class MalformedProfile:
        async def get_raw_manifest_bytes(
            self, selector: object, *, manifest_profile_sha256: str | None = None
        ) -> bytes:
            raw_selectors.append((selector, manifest_profile_sha256))
            return b'{"canon":{}}'

        async def get_manifest(self, _selector: object) -> None:
            raise AssertionError("malformed raw profiles must not reach the typed manifest read")

        async def get_bytes(self, _selector: object) -> None:
            raise AssertionError("malformed raw profiles must not reach the payload read")

    with pytest.raises(refusal, match="canon_profile_incomplete") as rejected:
        asyncio.run(core.aload_core_json_artifact(MalformedProfile(), ref))
    assert type(rejected.value) is refusal and rejected.value.code == "canon_profile_incomplete"
    assert raw_selectors == [(ref, ref.manifest_profile_sha256)]

    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix())
        for module in (owner, reader)
    )
    for (name, relative), module in zip(closure, (owner, reader), strict=True):
        assert observed.retains_repository_source(module, name, Path(relative))

    tree = analysis.source_tree(Path(reader.__file__))
    [(kind, statement, alias)] = ledger._module_scope_direct_binding_sites(tree, refusal.__name__)
    assert kind == "import_from" and isinstance(statement, ast.ImportFrom) and alias is not None

    def reconcile() -> tuple[object, ...]:
        return observed._initializer_edge(
            reader.__name__,
            owner.__name__,
            statement,
            alias,
            expected_export=refusal,
            exact_fromlist=True,
        )

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        projection, _supplemental = ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=observed
        )
        assert any(
            row["provider"] == owner.__name__ and row["attribute"] == refusal.__name__
            for row in json.loads(projection)["bindings"]
        )
        edge = reconcile()
        assert edge[3:] == (owner.__name__, refusal.__name__, refusal.__name__)
        importer = observed.capture.completed(reader.__name__)
        key = (reader.__name__, owner.__name__)
        assert [
            event.caller_code is importer.code
            for event in observed.events[key]
            if refusal.__name__ in event.requested_exports
        ] == [True]
        with monkeypatch.context() as mutation:
            mutation.delitem(observed.events, key)
            assert reader.CanonicalProfileRefusalError is refusal
            with pytest.raises(ValueError, match="n5_optional_initializer_edge_not_established"):
                reconcile()
        assert reconcile() == edge
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.integration
def test_retained_environment_subprocess_exports_hold_only_the_module_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep real environment compatibility exports and qualify their original edges."""

    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    names = (
        "environment",
        "environment_parts",
        "_env_capture",
        "_env_comparison",
        "_env_models",
        "_env_utils",
    )
    modules = tuple(importlib.import_module(f"polisyos.core.artifacts.{name}") for name in names)
    wrapper, parts, _, _, _, utilities = modules
    provider = sys.modules["subprocess"]
    assert wrapper.subprocess is parts.subprocess is utilities.subprocess is provider
    assert wrapper.__all__ == parts.__all__ and "subprocess" in wrapper.__all__
    assert all(getattr(wrapper, name) is getattr(parts, name) for name in wrapper.__all__)
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix()) for module in modules
    )
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None

    def project() -> dict[str, dict[str, Any]]:
        payload, _ = ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=observed
        )
        return {
            row["consumer_import"][0]: row
            for row in json.loads(payload)["stdlib_source_module_aliases"]
            if row["returned_module"] == "subprocess"
        }

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        rows = project()
        assert rows.keys() == {wrapper.__name__, parts.__name__}
        for row in rows.values():
            assert row["identity_only_export"] is True
            assert row["selected_members"] == [] and row["namespace_identity_read"] is False
            assert row["consumer_import"][3:] == ["subprocess", "subprocess"]
            assert row["provider_relative_path"] == "subprocess.py"
            assert (
                row["provider_source_sha256"]
                == "sha256:" + hashlib.sha256(Path(provider.__file__).read_bytes()).hexdigest()
            )
            assert row["provider_execution_history"] == "not_established"

        calls: list[tuple[list[str], dict[str, object]]] = []

        def patched_run(command: list[str], **kwargs: object) -> Any:
            calls.append((command, kwargs))
            return provider.CompletedProcess(command, returncode=0, stdout="  held result  ")

        with monkeypatch.context() as mutation:
            mutation.setattr(wrapper.subprocess, "run", patched_run)
            assert utilities.safe_run(["capture_probe"], timeout=0.5) == "held result"
            [(arguments, options)] = calls
            assert arguments == ["capture_probe"]
            assert options["timeout"] == 0.5 and options["check"] is False
            # The compatibility receipt binds the module, even when a caller
            # substitutes a command runner via that same supported namespace.
            assert project() == rows

        for importer in (wrapper, parts):
            label = rf"stdlib source module alias binding is unresolved: {importer.__name__}\.subprocess"
            with monkeypatch.context() as mutation:
                mutation.delitem(observed.events, (importer.__name__, "subprocess"))
                assert importer.subprocess is provider
                with pytest.raises(ledger.ConfidenceLedgerError, match=label) as missing:
                    project()
                assert (
                    str(missing.value.__cause__)
                    == "locked_module_alias_initializer_edge_not_established"
                )

        foreign = types.ModuleType("subprocess")
        vars(foreign).update(vars(provider))
        with monkeypatch.context() as mutation:
            mutation.setattr(wrapper, "subprocess", foreign)
            with pytest.raises(
                ledger.ConfidenceLedgerError,
                match=r"stdlib source module alias binding is unresolved: .*environment\.subprocess",
            ) as changed:
                project()
            assert str(changed.value.__cause__) == "retained_explicit_module_alias_not_established"
        assert project() == rows
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.integration
def test_retained_core_ir_selected_writers_use_the_protocol_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify the two selected writer routes and their single held Protocol owner."""

    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    core = importlib.import_module("polisyos.core.artifacts")
    adapter_module = importlib.import_module("polisyos.core.artifacts.ir_adapter")
    protocol = importlib.import_module("polisyos.core.artifacts.protocol")
    canon = importlib.import_module("polisyos.ir.model_layer.canon")
    cas_root = tmp_path / "cas"
    writer = core.ensure_ir_artifact_store(core.FileSystemCAS(cas_root))
    adapter_type = adapter_module.CoreToIRArtifactStoreAdapter
    assert type(writer) is adapter_type
    assert core.ensure_ir_artifact_store(writer) is writer

    spec = canon.CanonSpec()
    options = core.PutOptions(
        kind="test.retained_ir_selected_write",
        media_type="application/json",
        canon=core.CanonInfo.from_spec(spec),
    )
    json_ref = writer.put_json({"value": 31}, options, spec, return_selected_profile=True)
    raw = canon.to_canonical_bytes({"value": 32}, spec)
    bytes_ref = writer.put_bytes(raw, options, return_selected_profile=True)
    fresh = core.FileSystemCAS(cas_root)
    for ref, content in ((json_ref, b'{"value":31}'), (bytes_ref, b'{"value":32}')):
        assert type(ref) is core.ArtifactRef and ref.manifest_profile_sha256 is not None
        assert fresh.get_bytes(ref) == content
        assert core.artifact_manifest_profile_sha256(fresh.get_manifest(ref)) == (
            ref.manifest_profile_sha256
        )

    attempted: list[bytes] = []

    class UnsupportedWriter:
        def put_bytes(self, data: bytes, _options: object) -> None:
            attempted.append(data)

    unsupported = adapter_type(UnsupportedWriter())
    with pytest.raises(
        NotImplementedError, match="artifact_store_return_selected_profile_unsupported"
    ):
        unsupported.put_json({"value": 33}, options, spec, return_selected_profile=True)
    with pytest.raises(
        NotImplementedError, match="artifact_store_return_selected_profile_unsupported"
    ):
        unsupported.put_bytes(raw, options, return_selected_profile=True)
    assert attempted == []

    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix())
        for module in (adapter_module, protocol)
    )
    wanted = {
        "CoreArtifactStore": "ArtifactStore",
        "_require_return_selected_profile_writer": "_require_return_selected_profile_writer",
        "_validate_return_selected_profile": "_validate_return_selected_profile",
    }
    tree = analysis.source_tree(Path(adapter_module.__file__))
    owner_key = (adapter_module.__name__, protocol.__name__)

    def edge_for(local: str) -> tuple[object, ...]:
        [(kind, statement, alias)] = ledger._module_scope_direct_binding_sites(tree, local)
        assert kind == "import_from" and isinstance(statement, ast.ImportFrom) and alias is not None
        expected = getattr(protocol, wanted[local])
        assert getattr(adapter_module, local) is expected
        return observed._initializer_edge(
            *owner_key, statement, alias, expected_export=expected, exact_fromlist=True
        )

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        projection, _supplemental = ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=observed
        )
        rows = json.loads(projection)["bindings"]
        assert set(wanted.values()) <= {
            row.get("attribute") for row in rows if row["provider"] == protocol.__name__
        }
        before = {local: edge_for(local) for local in wanted}
        for local, symbol in wanted.items():
            assert before[local][3:] == (protocol.__name__, symbol, local)
        initializer = observed.capture.completed(adapter_module.__name__).code
        selected = [
            event
            for event in observed.events[owner_key]
            if set(event.requested_exports).intersection(wanted.values())
        ]
        assert selected and all(event.caller_code is initializer for event in selected)
        with monkeypatch.context() as mutation:
            mutation.delitem(observed.events, owner_key)
            with pytest.raises(ValueError, match="n5_optional_initializer_edge_not_established"):
                edge_for("_require_return_selected_profile_writer")
        assert {local: edge_for(local) for local in wanted} == before
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.integration
def test_retained_namespace_selected_writers_use_the_protocol_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the namespaced wrapper selected writes on the same held Protocol helper."""

    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    core = importlib.import_module("polisyos.core.artifacts")
    canon = importlib.import_module("polisyos.core.canon")
    security = importlib.import_module("polisyos.core.security")
    namespace = importlib.import_module("polisyos.core.security.namespace")
    protocol = importlib.import_module("polisyos.core.artifacts.protocol")
    assert security.NamespacedArtifactStore is namespace.NamespacedArtifactStore
    cas_root = tmp_path / "namespace-cas"
    writer = security.NamespacedArtifactStore(
        core.FileSystemCAS(cas_root), tenant_id="tenant", cell_id="cell"
    )
    assert writer._ns("artifact") == "tenant:cell:artifact"
    spec = canon.CanonSpec()
    tenant_context = core.ArtifactTenantContextInfo(tenant_id="tenant", cell_id="cell")
    options = core.PutOptions(
        kind="test.retained_namespace_write",
        media_type="application/json",
        canon=core.CanonInfo.from_spec(spec),
        tenant_context=tenant_context,
    )
    json_ref = writer.put_json({"value": 41}, options, spec, return_selected_profile=True)
    data = canon.to_canonical_bytes({"value": 42}, spec)
    bytes_ref = writer.put_bytes(data, options, return_selected_profile=True)
    fresh = core.FileSystemCAS(cas_root)
    for ref, content in ((json_ref, b'{"value":41}'), (bytes_ref, b'{"value":42}')):
        manifest = fresh.get_manifest(ref)
        assert ref.manifest_profile_sha256 == core.artifact_manifest_profile_sha256(manifest)
        assert manifest.tenant_context == tenant_context
        assert fresh.get_bytes(ref) == content

    attempted: list[str] = []

    class UnsupportedWriter:
        def put_json(self, _value: object, _options: object, _spec: object) -> None:
            attempted.append("json")

        def put_bytes(self, _data: bytes, _options: object) -> None:
            attempted.append("bytes")

    unsupported = security.NamespacedArtifactStore(UnsupportedWriter(), tenant_id="tenant")
    with pytest.raises(canon.CanonViolation, match="canonical_writer_profile_unavailable"):
        unsupported.put_json(
            {"value": 43}, options, canon.CanonSpec(version="0.3.0"), return_selected_profile=True
        )
    with pytest.raises(
        NotImplementedError, match="artifact_store_return_selected_profile_unsupported"
    ):
        unsupported.put_json({"value": 43}, options, spec, return_selected_profile=True)
    with pytest.raises(
        NotImplementedError, match="artifact_store_return_selected_profile_unsupported"
    ):
        unsupported.put_bytes(data, options, return_selected_profile=True)
    assert attempted == []

    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix())
        for module in (namespace, protocol)
    )
    symbol = "_require_return_selected_profile_writer"
    tree = analysis.source_tree(Path(namespace.__file__))
    [(kind, statement, alias)] = ledger._module_scope_direct_binding_sites(tree, symbol)
    assert kind == "import_from" and isinstance(statement, ast.ImportFrom) and alias is not None
    helper = protocol._require_return_selected_profile_writer
    assert namespace._require_return_selected_profile_writer is helper
    owner_key = (namespace.__name__, protocol.__name__)

    def reconcile() -> tuple[object, ...]:
        return observed._initializer_edge(
            *owner_key, statement, alias, expected_export=helper, exact_fromlist=True
        )

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        projection, _supplemental = ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=observed
        )
        assert any(
            row["provider"] == protocol.__name__ and row.get("attribute") == symbol
            for row in json.loads(projection)["bindings"]
        )
        actual = reconcile()
        assert actual[3:] == (protocol.__name__, symbol, symbol)
        [record] = [
            event for event in observed.events[owner_key] if symbol in event.requested_exports
        ]
        assert record.caller_code is observed.capture.completed(namespace.__name__).code
        with monkeypatch.context() as mutation:
            mutation.delitem(observed.events, owner_key)
            with pytest.raises(ValueError, match="n5_optional_initializer_edge_not_established"):
                reconcile()
        assert reconcile() == actual
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)
