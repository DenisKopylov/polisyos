"""The early tooling launcher preserves source and candidate boundaries."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

_PRODUCT = Path(__file__).resolve().parents[3]


def test_protected_promotion_never_falls_back_to_a_candidate_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing capture or caller-supplied mode override cannot reach the writer."""
    from tools import authority_bootstrap as host

    def unexpected_import(name: str) -> None:
        pytest.fail(f"uncontrolled operation dispatched to {name}")

    monkeypatch.setattr(host.importlib, "import_module", unexpected_import)
    with pytest.raises(RuntimeError, match="protected_promotion_launch_profile_unavailable"):
        host._launch("protected-promotion", [])
    for reason in ("source_snapshot_unavailable", "source_checkout_unavailable"):
        assert host._invoke_entry("protected-promotion", [], candidate_reason=reason) == 1
    assert host._invoke_entry("protected-promotion", ["--store", "untrusted"]) == 1


@pytest.mark.parametrize("invalid", ["0", "-1", "401", "3.2", " 5", "True", "0007"])
def test_local_wheel_read_limit_rejects_invalid_options(tmp_path: Path, invalid: str) -> None:
    """An explicit aggregate must be bounded and apply only to a local directory."""
    from tools import authority_bootstrap as host

    with pytest.raises(SystemExit, match="local_wheel_read_limit_invalid"):
        host.main(["--wheel-dir", str(tmp_path), "--local-wheel-read-mib", invalid, "diagnose"])


def test_local_wheel_read_limit_reaches_launch_without_changing_the_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A larger local read allowance never changes the native provider profile."""
    from tools import authority_bootstrap as host

    calls = []
    monkeypatch.setattr(host, "_launch", lambda *a, **kw: calls.append((a, kw)) or 0)
    args = ["--local-wheel-read-mib", "400", "--wheel-dir", str(tmp_path)]
    assert host.main([*args, "test", "-q"]) == 0
    assert calls == [
        (
            ("test", ["-q"]),
            {
                "wheel_directory": tmp_path,
                "native_profile": "selected_modules",
                "local_read_mib": 400,
            },
        )
    ]
    with pytest.raises(SystemExit, match="authority_host_option_invalid"):
        host.main([*args, "--local-wheel-read-mib", "10", "diagnose"])
    with pytest.raises(SystemExit, match="local_wheel_read_limit_invalid"):
        host.main(["--local-wheel-read-mib", "400", "test"])
    with pytest.raises(ValueError, match="local_wheel_read_limit_invalid"):
        host._provider_read_limit(local=True, local_read_mib=True)
    assert len(calls) == 1
    assert host._provider_read_limit(local=False) == 128 * 1024 * 1024
    assert host._provider_read_limit(local=True) == 224 * 1024 * 1024
    with pytest.raises(ValueError, match="local_wheel_read_limit_invalid"):
        host._provider_read_limit(local=False, local_read_mib=400)
    with pytest.raises(ValueError, match="local_wheel_read_limit_invalid"):
        host._provider_read_limit(local=True, local_read_mib=401)


@pytest.mark.parametrize("native_first", [False, True])
def test_local_platform_wheel_is_measured_once_for_python_and_native(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_first: bool
) -> None:
    """Two roles share one verified snapshot, never the other's installed-file verdict."""
    import zipfile

    from tools import authority_bootstrap as host

    site = tmp_path / "site"
    info = site / "mixed-1.0.dist-info"
    info.mkdir(parents=True)
    wheel_path = tmp_path / "mixed-1.0-cp314-cp314-test.whl"
    files = {
        "mixed.py": b"example = 42\n",
        "native_part.so": b"extension file",
        f"{info.name}/METADATA": b"Metadata-Version: 2.1\nName: mixed\nVersion: 1.0\n",
        f"{info.name}/WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: false\nTag: cp314-cp314-test\n",
    }
    with zipfile.ZipFile(wheel_path, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
            (site / name).write_bytes(content)
    (info / "RECORD").write_text("mixed.py,,\nnative_part.so,,\n", encoding="utf-8")
    digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
    size = wheel_path.stat().st_size
    lock = (
        '[[package]]\nname = "mixed"\nversion = "1.0"\n'
        f'wheels = [{{url="https://fixtures.invalid/{wheel_path.name}", '
        f'hash="sha256:{digest}", size={size}}}]\n'
    ).encode()
    # The optional larger disk read allowance does not expand the archive cache.
    monkeypatch.setattr(host, "_MAX_LOCAL_PROVIDER_TOTAL_BYTES", size - 1)
    limited = host._LockedWheelSourceSelector(tmp_path, site, lock, wheel_directory=tmp_path)
    assert limited.select("mixed", str(site / "mixed.py")) is None
    assert limited.failure_for("mixed") == "provider_wheel_budget_unavailable"
    expanded = host._LockedWheelSourceSelector(
        tmp_path, site, lock, wheel_directory=tmp_path, local_read_mib=400
    )
    assert expanded.select("mixed", str(site / "mixed.py")) is not None
    assert expanded._remaining_bytes == 400 * 1024 * 1024 - size
    assert expanded._native_wheel_archives == {}
    assert expanded.select_native("native_part", str(site / "native_part.so")) is not None
    assert expanded._remaining_bytes == 400 * 1024 * 1024 - 2 * size
    assert expanded._native_wheel_archives == {}
    monkeypatch.setattr(host, "_MAX_LOCAL_PROVIDER_TOTAL_BYTES", size)
    reader = host._LockedWheelSourceSelector(tmp_path, site, lock, wheel_directory=tmp_path)
    roles = [
        (reader.select, "mixed", site / "mixed.py"),
        (reader.select_native, "native_part", site / "native_part.so"),
    ]
    if native_first:
        roles.reverse()
    (first, first_name, first_path), (second, second_name, second_path) = roles
    assert first(first_name, str(first_path)) is not None
    assert reader._remaining_bytes == 0
    wheel_path.unlink()
    assert second(second_name, str(second_path)) is not None
    assert reader._remaining_bytes == 0
    assert reader._selected[first_name][2] == reader._selected[second_name][2] == f"sha256:{digest}"
    second_path.write_bytes(b"different installed member")
    assert second(second_name, str(second_path), _retained_only=True) is None
    reason = (
        "provider_installed_source_mismatch"
        if native_first
        else "provider_installed_native_mismatch"
    )
    assert reader.failure_for(second_name) == reason
    assert first(first_name, str(first_path), _retained_only=True) is not None


@pytest.mark.parametrize("options", [[], ["--native-profile", "selected-modules"]])
def test_native_capture_profile_defaults_to_existing_selection(monkeypatch, options):
    from tools import authority_bootstrap as host

    calls = []
    monkeypatch.setattr(
        host, "_launch", lambda mode, args, **kw: calls.append((mode, args, kw)) or 0
    )
    assert host.main([*options, "test", "-q"]) == 0
    assert calls == [
        ("test", ["-q"], {"wheel_directory": None, "native_profile": "selected_modules"})
    ]


def test_native_capture_profile_opt_in_is_passed_explicitly(monkeypatch, tmp_path):
    from tools import authority_bootstrap as host

    calls = []
    monkeypatch.setattr(
        host, "_launch", lambda mode, args, **kw: calls.append((mode, args, kw)) or 0
    )
    assert (
        host.main(
            ["--native-profile", "locked-wheel-providers", "--wheel-dir", str(tmp_path), "diagnose"]
        )
        == 0
    )
    assert calls == [
        ("diagnose", [], {"wheel_directory": tmp_path, "native_profile": "locked_wheel_providers"})
    ]


@pytest.mark.parametrize(
    "options",
    [
        ["--native-profile", "all"],
        ["--native-profile", "locked-wheel-providers", "--native-profile", "selected-modules"],
    ],
)
def test_native_capture_profile_refuses_unknown_or_repeated_scope(options):
    from tools import authority_bootstrap as host

    with pytest.raises(SystemExit):
        host.main([*options, "diagnose"])


def test_source_candidates_follow_relative_imports_and_module_aliases() -> None:
    from tools.authority_bootstrap import _source_export_candidates

    candidates = _source_export_candidates(
        "example.consumer",
        "src/example/consumer.py",
        b"from .provider import Item as Alias\nimport example.other as other\nother.answer()\n",
    )
    assert "Item" in candidates["example.provider"]
    assert "answer" in candidates["example.other"]


def test_source_candidates_hold_only_module_level_relative_import_arms() -> None:
    from tools.authority_bootstrap import _source_export_candidates

    name = "polisyos.core.observability"
    relative = "src/polisyos/core/observability/__init__.py"
    retained = _source_export_candidates(name, relative, (_PRODUCT / relative).read_bytes())
    assert {"traced", "traced_method", "get_tracer"} <= retained[name]
    code = b"""
if TYPE_CHECKING:
    from .types import spec
else:
    try:
        from .service import read as selected
    except ImportError:
        pass
def caller():
    try:
        from .service import read as local
    except ImportError:
        pass
try:
    from .service import other
    callback()
except ImportError:
    pass
"""
    assert _source_export_candidates(name, relative, code)[name] == {"selected"}


def test_source_candidates_retain_guard_and_first_party_imports_only_at_module_scope() -> None:
    from tools.authority_bootstrap import _source_export_candidates

    name = "polisyos.example.consumer"
    code = b"""
if TYPE_CHECKING:
    from .spec import declared_only
if available:
    from .provider import first as selected
    from polisyos.other import second
if extra:
    from outside import third
def caller():
    if local:
        from .provider import first as deferred
"""
    retained = _source_export_candidates(name, "src/polisyos/example/consumer.py", code)
    assert retained[name] == {"available", "selected", "second"}


def test_source_candidates_hold_unique_top_level_external_module_aliases() -> None:
    from tools.authority_bootstrap import _source_export_candidates

    module = "polisyos.example.consumer"
    candidates = _source_export_candidates(
        module,
        "src/polisyos/example/consumer.py",
        b"import equinox as eqx\n"
        b"import jax.numpy as jnp\n"
        b"import polisyos.runtime as internal\n"
        b"import first as duplicate\n"
        b"import second as duplicate\n"
        b"if configured:\n"
        b"    import third as conditional\n"
        b"def run():\n"
        b"    import fourth as deferred\n"
        b"    return eqx.filter, jnp.asarray\n",
    )
    assert candidates[module] == {"eqx", "jnp"}
    assert candidates["equinox"] == {"filter"}
    assert candidates["jax.numpy"] == {"asarray"}


def test_source_candidates_hold_only_the_finite_local_generic_parameter() -> None:
    from tools.authority_bootstrap import _source_export_candidates

    module = "polisyos.example.generic"
    candidates = _source_export_candidates(
        module,
        "src/polisyos/example/generic.py",
        b"""
from typing import Generic as Base, TypeVar as Parameter
P = Parameter("P")
Q = Parameter("Q", int, str)
R = Parameter("R")
R = object()
S = Parameter("S")
Unselected = Parameter("Unselected")
class Exact(Base[P]): pass
class Constrained(Base[Q]): pass
class Ambiguous(Base[R]): pass
class Multiple(Base[S], Other): pass
""",
    )
    assert candidates[module] == {"P"}
    assert candidates["typing"] == {"Generic", "TypeVar"}

    artifact = "polisyos.foundry.agent_sim.artifact"
    relative = "src/polisyos/foundry/agent_sim/artifact.py"
    assert _source_export_candidates(artifact, relative, (_PRODUCT / relative).read_bytes())[
        artifact
    ] == {"P"}


def test_source_candidates_hold_hashable_bound_legacy_generic_parameters() -> None:
    from tools.authority_bootstrap import _source_export_candidates

    module = "polisyos.example.hashable_generic"
    source = b"""
from collections.abc import Hashable as KeyBound, Mapping as MapBound
from elsewhere import Hashable as ForeignBound
from typing import Any as Top, Generic as Base, TypeVar as Parameter

K = Parameter("K", bound=KeyBound)
T = Parameter("T")
Foreign = Parameter("Foreign", bound=ForeignBound)
Mapped = Parameter("Mapped", bound=MapBound[str, Top])
Constrained = Parameter("Constrained", int, str)
Repeated = Parameter("Repeated")
R = Parameter("R", bound=KeyBound)
PlainError = Parameter("PlainError")
Ambiguous = Parameter("Ambiguous", bound=KeyBound)
Ambiguous = Parameter("Ambiguous", bound=KeyBound)

class Selected(Base[K, T]): pass
class ForeignOwner(Base[Foreign]): pass
class MappingOwner(Base[Mapped]): pass
class ConstrainedOwner(Base[Constrained]): pass
class RepeatedOwner(Base[Repeated, Repeated]): pass
class AmbiguousOwner(Base[Ambiguous]): pass
class LateOwner(Base[After]): pass
class SelectedError(RuntimeError, Base[R]): pass
class UnboundedError(RuntimeError, Base[PlainError]): pass
After = Parameter("After", bound=KeyBound)
"""
    candidates = _source_export_candidates(
        module,
        "src/polisyos/example/hashable_generic.py",
        source,
    )
    assert candidates[module] == {"K", "T", "R"}

    ambiguous_import = _source_export_candidates(
        module,
        "src/polisyos/example/ambiguous_hashable_generic.py",
        b"""
from collections.abc import Hashable as KeyBound
from elsewhere import Hashable as KeyBound
from typing import Generic as Base, TypeVar as Parameter
K = Parameter("K", bound=KeyBound)
class AmbiguousBound(Base[K]): pass
""",
    )
    assert module not in ambiguous_import

    reassigned_bound = _source_export_candidates(
        module,
        "src/polisyos/example/reassigned_hashable_generic.py",
        b"""
from collections.abc import Hashable as KeyBound
from typing import Generic as Base, TypeVar as Parameter
KeyBound = object()
K = Parameter("K", bound=KeyBound)
class ReassignedBound(Base[K]): pass
""",
    )
    assert module not in reassigned_bound

    registry = "polisyos.core.registry.generic"
    relative = "src/polisyos/core/registry/generic.py"
    selected = _source_export_candidates(registry, relative, (_PRODUCT / relative).read_bytes())
    assert selected[registry] == {"K", "T", "IndexKey", "Indexer"}
    base = "polisyos.common.migrations.base"
    module_path = "src/polisyos/common/migrations/base.py"
    held = _source_export_candidates(base, module_path, (_PRODUCT / module_path).read_bytes())
    assert "MigrationFn" in held[base] and "MigrationDecorator" not in held[base]
    unused = (_PRODUCT / relative).read_bytes().replace(b"Indexer = Callable", b"Indexer = Other")
    assert _source_export_candidates(registry, relative, unused)[registry] == {"K", "T"}


def test_source_candidates_hold_canonical_protocol_parameters_from_the_existing_owner() -> None:
    from tools.authority_bootstrap import _source_export_candidates

    module = "polisyos.foundry.methods.base"
    relative = "src/polisyos/foundry/methods/base.py"
    retained = _source_export_candidates(module, relative, (_PRODUCT / relative).read_bytes())
    assert {"StateT", "ParamsT"} <= retained[module]

    module = "polisyos.example.protocol"
    relative = "src/polisyos/example/protocol.py"
    source = b"""
from collections.abc import Mapping as Bound
from typing import Any as Top, Protocol as Contract, TypeVar as Parameter
from elsewhere import Mapping as ForeignBound, Protocol as ForeignContract

State = Parameter("State")
Params = Parameter("Params", bound=Bound[str, Top], contravariant=True)
Foreign = Parameter("Foreign", bound=ForeignBound[str, Top])
BadArg = Parameter("BadArg", bound=Bound[bytes, Top])
Constrained = Parameter("Constrained", str, bytes)
Repeated = Parameter("Repeated")
Undeclared = Parameter("Undeclared")

class Valid(Contract[State, Params]): pass
class ForeignOrigin(ForeignContract[Undeclared]): pass
class WrongOwner(Contract[Foreign]): pass
class WrongArgument(Contract[BadArg]): pass
class WithConstraints(Contract[Constrained]): pass
class Duplicate(Contract[Repeated, Repeated]): pass
"""
    retained = _source_export_candidates(module, relative, source)
    assert retained[module] == {"State", "Params"}
    shadowed = source.replace(b"class Valid", b"Contract = ForeignContract\nclass Valid", 1)
    assert module not in _source_export_candidates(module, relative, shadowed)


def test_source_candidates_hold_named_dataclass_factories_from_their_owner() -> None:
    from tools.authority_bootstrap import _source_export_candidates

    module = "polisyos.example.dataclass_owner"
    candidates = _source_export_candidates(
        module,
        "src/polisyos/example/dataclass_owner.py",
        b"""
from dataclasses import dataclass as record, field as default_field, field as shadowed
from elsewhere import field as foreign_field
from elsewhere import field as shadowed

def selected(): return None
def unreferenced(): return None
def used_elsewhere(): return None
def nonzero(value=1): return value
def ambiguous(): return None
def ambiguous(): return None
def foreign(): return None

@record(frozen=True)
class Plan:
    entries: tuple[str, ...] = ()

@record
class Owner:
    plan: Plan = default_field(default_factory=Plan)
    exact: object = default_field(default_factory=selected)
    foreign: object = foreign_field(default_factory=foreign)
    shadowed: object = shadowed(default_factory=foreign)
    inline: object = default_field(default_factory=lambda: None)
    unsupported_arity: object = default_field(default_factory=nonzero)
    ambiguous: object = default_field(default_factory=ambiguous)

class Undecorated:
    omitted: object = default_field(default_factory=used_elsewhere)
""",
    )
    assert candidates[module] == {"selected", "Plan"}

    audit = "polisyos.core.audit.models"
    relative = "src/polisyos/core/audit/models.py"
    assert _source_export_candidates(audit, relative, (_PRODUCT / relative).read_bytes())[
        audit
    ] == {
        "utc_now",
        "_new_package_integrity",
        "_new_cas_integrity",
        "_new_signature_verification",
        "_new_provenance_validation",
        "_new_dependency_completeness",
        "_new_slsa_verification",
    }


def test_source_candidates_retain_literal_lazy_package_provider_symbols() -> None:
    from tools.authority_bootstrap import _source_export_candidates

    candidates = _source_export_candidates(
        "example.facade",
        "src/example/facade/__init__.py",
        b"""
route: dict[str, tuple[str, str]] = {
    "alias": ("example.leaf", "real_export"),
    "computed": ("example.leaf", local_symbol),
    "relative": (".leaf", "relative_export"),
    "foreign": ("another.leaf", "foreign_export"),
}
""",
    )
    assert candidates == {"example.leaf": {"real_export"}}


@pytest.mark.parametrize(
    ("package", "class_name"),
    [("compile", "_CallableCompileModule"), ("execute", "_CallableExecuteModule")],
)
def test_source_candidates_nominate_actual_callable_facade_protocol(
    package: str, class_name: str
) -> None:
    from tools.authority_bootstrap import _source_export_candidates

    module = f"polisyos.foundry.{package}"
    relative = f"src/polisyos/foundry/{package}/__init__.py"
    candidates = _source_export_candidates(module, relative, (_PRODUCT / relative).read_bytes())
    assert {"__getattr__", "_LAZY_IMPORTS", class_name} <= candidates[module]
    if package == "compile":
        assert "parent" in candidates[module]
        source = (_PRODUCT / relative).read_bytes()
        wrong_parent = source.replace(
            b'sys.modules.get("polisyos.foundry")', b'sys.modules.get("polisyos.other")'
        )
        assert "parent" not in _source_export_candidates(module, relative, wrong_parent)[module]


@pytest.mark.parametrize("effect", ["missing_install", "duplicate_install", "opaque_map"])
def test_source_candidates_do_not_nominate_unqualified_callable_facade_slots(effect: str) -> None:
    from tools.authority_bootstrap import _source_export_candidates

    rows = '"alias": ("example.leaf", "real_export")'
    if effect == "opaque_map":
        rows += ', "dynamic": ("example.leaf", computed_name)'
    source = f"""
import sys
import types
route = {{{rows}}}
def __getattr__(name):
    return route[name]
class CallableFacade(types.ModuleType):
    def __call__(self):
        return __getattr__("alias")
"""
    if effect != "missing_install":
        install = "sys.modules[__name__].__class__ = CallableFacade\n"
        source += install * (2 if effect == "duplicate_install" else 1)
    candidates = _source_export_candidates(
        "example.facade", "src/example/facade/__init__.py", source.encode()
    )
    assert "example.facade" not in candidates
    assert candidates["example.leaf"] == {"real_export"}


def test_source_candidates_nominate_inline_immutable_lazy_map_and_provider() -> None:
    from tools.authority_bootstrap import _source_export_candidates

    candidates = _source_export_candidates(
        "example.facade",
        "src/example/facade/__init__.py",
        b"""
from types import MappingProxyType as freeze
route = freeze({"alias": ("example.leaf", "real_export")})
unrelated = freeze({"other": ("example.leaf", "other")})
def __getattr__(name):
    if name in route:
        return route[name]
    raise AttributeError(name)
""",
    )
    assert candidates["example.facade"] == {"route", "__getattr__"}
    assert candidates["example.leaf"] == {"real_export"}


def test_inline_immutable_map_candidate_retains_actual_initializer_binding(tmp_path: Path) -> None:
    program = r"""
import hashlib
import importlib
import pathlib
import sys
from types import MappingProxyType
sys.path.insert(0, sys.argv[1])
from tools.authority_bootstrap import _source_export_candidates
from tools.loaded_execution_capture import CaptureError, ExpectedSource, SourceExecutionCapture
root = pathlib.Path(sys.argv[2]).resolve()
package = root / 'proxy_witness'
package.mkdir()
source = b'''from types import MappingProxyType\n_EXPORTS = MappingProxyType({"item": ("proxy_witness.leaf", "item")})\ndef __getattr__(name):\n    if name in _EXPORTS:\n        return _EXPORTS[name]\n    raise AttributeError(name)\n'''
(package / '__init__.py').write_bytes(source)
candidates = _source_export_candidates('proxy_witness', 'src/proxy_witness/__init__.py', source)
assert '_EXPORTS' in candidates['proxy_witness']
assert '__getattr__' in candidates['proxy_witness']
expected = {'proxy_witness': ExpectedSource('proxy_witness/__init__.py', hashlib.sha256(source).hexdigest())}
capture = SourceExecutionCapture(root, expected, exports={'proxy_witness': candidates['proxy_witness']})
capture.install()
sys.path.insert(0, str(root))
facade = importlib.import_module('proxy_witness')
held = capture.completed_binding('proxy_witness', '_EXPORTS')
assert held is facade._EXPORTS
backing = dict(held)
facade._EXPORTS = MappingProxyType(backing)
assert facade._EXPORTS == held and facade._EXPORTS is not held
try:
    capture.completed_binding('proxy_witness', '_EXPORTS')
except CaptureError as exc:
    assert str(exc) == 'retained_export_changed'
else:
    raise AssertionError('same-content proxy graft accepted')
"""
    result = subprocess.run(  # noqa: S603 - fixed local interpreter and source probe
        [sys.executable, "-I", "-S", "-B", "-c", program, str(_PRODUCT), str(tmp_path)],
        capture_output=True,
        check=False,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_bootstrap_retains_private_owner_finalizer_and_endpoint_callbacks() -> None:
    """Both source-qualified lifecycle callbacks are selected before owner import."""
    from tools.authority_bootstrap import _OWNER_CAPTURE_EXPORTS

    assert (
        frozenset(
            {
                "_observe_unsealed_host_capture",
                "_seal_loaded_execution_capture",
                "_check_loaded_execution_observation_currentness",
            }
        )
        == _OWNER_CAPTURE_EXPORTS
    )


def test_retained_recorder_surface_refuses_a_substituted_method() -> None:
    """Only descriptors from the exact compiled recorder are retained."""
    program = r"""
import pathlib
import sys
import types
root = pathlib.Path(sys.argv[1])
sys.path.insert(0, str(root))
from tools import authority_bootstrap as host
path = root / 'tools/loaded_execution_capture.py'
module = types.ModuleType('_test_retained_recorder')
module.__file__ = str(path)
sys.modules[module.__name__] = module
code = compile(path.read_bytes(), str(path), 'exec', dont_inherit=True)
exec(code, module.__dict__)
recorder_type, descriptors, globals_, functions, classes = host._retained_recorder_surface(module, code)
assert recorder_type is module.SourceExecutionCapture
assert any(name == 'diagnostic' for name, value in descriptors)
assert any(name == '_passive_lookup' for name, value in globals_)
assert any(row[0] is module._passive_lookup for row in functions)
assert any(row[0] is module.SourceCaptureDiagnostic for row in classes)
called = []
def forged(self):
    called.append(True)
module.SourceExecutionCapture.diagnostic = forged
try:
    host._retained_recorder_surface(module, code)
except RuntimeError as exc:
    assert str(exc) == 'recorder_descriptor_not_source_owned'
else:
    raise AssertionError('substituted recorder method was retained')
assert called == []
"""
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", program, str(_PRODUCT)],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_host_handoff_refuses_changed_recorder_before_calling_it() -> None:
    """The host checks retained recorder state before the first recorder call."""
    program = r"""
import os
import pathlib
import sys
import types
root = pathlib.Path(sys.argv[1])
sys.path.insert(0, str(root))
from tools import authority_bootstrap as host
path = root / 'tools/loaded_execution_capture.py'
code = compile(path.read_bytes(), str(path), 'exec', dont_inherit=True)
owner = types.ModuleType('polisyos.runtime.quality.confidence_ledger')
sys.modules[owner.__name__] = owner
for variant in ('instance', 'method_code', 'helper_code', 'class_method'):
    recorder = types.ModuleType('_recorder_' + variant)
    recorder.__file__ = str(path)
    sys.modules[recorder.__name__] = recorder
    exec(code, recorder.__dict__)
    capture = object.__new__(recorder.SourceExecutionCapture)
    surface = host._retained_recorder_surface(recorder, code)
    session = {'phase': 'collecting', 'pid': os.getpid(), 'parent_pid': os.getppid(),
               'recorder': recorder, 'recorder_code': code, 'recorder_surface': surface,
               'capture': capture, 'last_owner_diagnostic': None}
    host._HOST_SESSION = session
    sys.__dict__[host._HOST_SLOT] = session
    assert host._recorder_surface_unchanged(session)
    called = []
    if variant == 'instance':
        capture.__dict__['completed_binding'] = lambda *args: called.append(True)
    elif variant == 'method_code':
        recorder.SourceExecutionCapture.completed.__code__ = recorder.SourceExecutionCapture._fail.__code__
    elif variant == 'helper_code':
        def forged(mapping, key):
            raise AssertionError('helper executed')
        recorder._passive_lookup.__code__ = forged.__code__
    else:
        def forged_init(self, *args, **kwargs):
            raise AssertionError('class constructor executed')
        recorder.SourceCaptureDiagnostic.__init__ = forged_init
    host.handoff_if_ready()
    assert session['phase'] == 'failed', variant
    assert session['last_owner_diagnostic']['failure'] == 'host_recorder_surface_changed', variant
    assert called == [], variant
class FakeCapture:
    @property
    def __dict__(self):
        raise AssertionError('candidate descriptor executed')
fake_session = {'recorder': recorder, 'recorder_code': code, 'recorder_surface': (FakeCapture, (), (), (), ()), 'capture': FakeCapture()}
assert not host._recorder_surface_unchanged(fake_session)
"""
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", program, str(_PRODUCT)],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_host_accepts_installed_recorder_through_normal_diagnostic() -> None:
    """A normal diagnostic leaves the installed recorder's bindings intact."""
    program = r"""
import hashlib
import pathlib
import sys
import types
root = pathlib.Path(sys.argv[1])
sys.path.insert(0, str(root))
from tools import authority_bootstrap as host
path = root / 'tools/loaded_execution_capture.py'
recorder = types.ModuleType('_installed_recorder')
recorder.__file__ = str(path)
sys.modules[recorder.__name__] = recorder
code = compile(path.read_bytes(), str(path), 'exec', dont_inherit=True)
exec(code, recorder.__dict__)
source = root / 'src/polisyos/__init__.py'
expected = recorder.ExpectedSource('src/polisyos/__init__.py', hashlib.sha256(source.read_bytes()).hexdigest())
capture = recorder.SourceExecutionCapture(root, {'polisyos': expected})
capture.install()
surface = host._retained_recorder_surface(recorder, code)
session = {'recorder': recorder, 'recorder_code': code, 'recorder_surface': surface, 'capture': capture}
assert host._recorder_surface_unchanged(session)
assert capture.diagnostic().status == 'not_established'
assert host._recorder_surface_unchanged(session)
"""
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", program, str(_PRODUCT)],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_capture_close_does_not_clear_a_prior_owner_failure(monkeypatch) -> None:
    """Hook cleanup cannot turn a sticky owner failure into a closed success."""
    from tools import authority_bootstrap as host

    class Capture:
        failed = False

        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    capture = Capture()
    session = {"capture": capture, "phase": "failed"}
    monkeypatch.setattr(host, "_recorder_surface_unchanged", lambda _: True)

    host._close_host_capture(session)

    assert capture.closed
    assert session["phase"] == "failed"


def test_isolated_candidate_fallback_finds_checkout_sources(tmp_path: Path) -> None:
    """A refused source snapshot still permits candidate CLI imports."""
    tools = tmp_path / "tools"
    runner = tools / "ops_runners"
    package = tmp_path / "src/polisyos"
    runner.mkdir(parents=True)
    package.mkdir(parents=True)
    (tools / "__init__.py").write_text("", encoding="utf-8")
    (runner / "__init__.py").write_text("", encoding="utf-8")
    (package / "__init__.py").write_text("value = 'candidate'\n", encoding="utf-8")
    (runner / "runtime_cli.py").write_text(
        "from polisyos import value\ndef main(argv):\n    print(value, *argv)\n    return 0\n",
        encoding="utf-8",
    )
    script = """
import pathlib
import sys
product = sys.argv[1]
sys.path.insert(0, product)
from tools import authority_bootstrap as host
host._PRODUCT = pathlib.Path(sys.argv[2])
sys.path.remove(product)
sys.modules.pop('tools.authority_bootstrap', None)
sys.modules.pop('tools', None)
if sys.argv[3] == 'without_paths':
    host.Path.is_dir = lambda self: False
raise SystemExit(host.runtime_main(['ok']))
"""

    def run(mode: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c", script, str(_PRODUCT), str(tmp_path), mode],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )

    result = run("normal")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "candidate ok"
    removal = run("without_paths")
    print(f"fallback removal exit: {removal.returncode}")
    print(removal.stdout, end="")
    print(removal.stderr, end="")
    assert removal.returncode != 0
    assert "No module named 'tools'" in removal.stderr


def test_candidate_test_and_diagnose_modes_are_available_without_a_source_snapshot(
    tmp_path: Path,
) -> None:
    """Both advertised modes retain candidate behavior when source selection fails."""
    script = """
import pathlib
import sys
product = sys.argv[1]
root = pathlib.Path(sys.argv[2])
mode = sys.argv[3]
control = sys.argv[4]
sys.path.insert(0, product)
from tools import authority_bootstrap as host
host._PRODUCT = root
host._REPOSITORY = root
sys.path.remove(product)
if control == 'legacy_dispatch':
    original = host._invoke_entry
    def incomplete_dispatch(mode, args, **kwargs):
        if mode not in host._ENTRY_TARGETS:
            raise RuntimeError('host_target_unsupported')
        return original(mode, args, **kwargs)
    host._invoke_entry = incomplete_dispatch
elif control == 'borrowed_session':
    host._HOST_SESSION = {'profile': {'authority': True},
                          'last_owner_diagnostic': {'status': 'established'}}
if mode == 'test':
    args = ['-o', 'addopts=', '-p', 'no:cacheprovider', '-q',
            '--basetemp=' + str(root / 'nested-pytest'), str(root / 'test_candidate_smoke.py')]
else:
    args = []
raise SystemExit(host._launch(mode, args))
"""

    def run(root: Path, mode: str, control: str = "normal") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                "-B",
                "-c",
                script,
                str(_PRODUCT),
                str(root),
                mode,
                control,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )

    for case in ("missing_checkout", "snapshot_error"):
        root = tmp_path / case
        root.mkdir()
        (root / "test_candidate_smoke.py").write_text(
            "def test_candidate():\n    assert True\n", encoding="utf-8"
        )
        if case == "snapshot_error":
            (root / "src/polisyos").mkdir(parents=True)
            (root / ".venv/bin").mkdir(parents=True)
            (root / ".venv/bin/python").write_text("", encoding="utf-8")
            (root / "uv.lock").write_text("", encoding="utf-8")
        test_run = run(root, "test")
        assert test_run.returncode == 0, test_run.stdout + test_run.stderr
        assert "1 passed" in test_run.stdout
        diagnostic = run(root, "diagnose")
        assert diagnostic.returncode == 0, diagnostic.stderr
        report = json.loads(diagnostic.stdout)
        assert report["profile"]["authority"] is False
        assert report["owner"]["status"] == "not_established"
        assert report["owner"]["failure"] == (
            "source_checkout_unavailable"
            if case == "missing_checkout"
            else "source_snapshot_unavailable"
        )

    removal = run(tmp_path / "missing_checkout", "diagnose", "legacy_dispatch")
    print(f"candidate dispatcher removal exit: {removal.returncode}")
    print(removal.stdout, end="")
    print(removal.stderr, end="")
    assert removal.returncode != 0
    assert "host_target_unsupported" in removal.stderr
    borrowed = run(tmp_path / "snapshot_error", "diagnose", "borrowed_session")
    assert borrowed.returncode == 0, borrowed.stderr
    borrowed_report = json.loads(borrowed.stdout)
    assert borrowed_report["profile"]["authority"] is False
    assert borrowed_report["owner"]["status"] == "not_established"
    assert borrowed_report["owner"]["failure"] == "source_snapshot_unavailable"


@pytest.mark.parametrize(
    ("startup", "profile", "with_depot", "issue"),
    [
        (
            ["-I", "-S", "-B"],
            "selected-modules",
            True,
            "promotion_contract_replay_requires_locked_wheel_profile",
        ),
        (
            ["-I", "-S", "-B"],
            "locked-wheel-providers",
            False,
            "promotion_contract_replay_requires_locked_wheel_profile",
        ),
        (
            ["-I", "-S"],
            "locked-wheel-providers",
            True,
            "promotion_contract_replay_parent_startup_invalid",
        ),
        (["-I", "-S", "-B"], "locked-wheel-providers", True, "source_checkout_unavailable"),
    ],
)
def test_n9_source_replay_launch_refuses_incomplete_source_context(
    tmp_path: Path, startup: list[str], profile: str, with_depot: bool, issue: str
) -> None:
    host = tmp_path / "tools/authority_bootstrap.py"
    host.parent.mkdir()
    host.write_bytes((_PRODUCT / "tools/authority_bootstrap.py").read_bytes())
    depot = tmp_path / "depot"
    depot.mkdir()
    fts_directory = tmp_path / "fts"
    extension = fts_directory / "test-platform" / "test-version" / "fts.duckdb_extension"
    extension.parent.mkdir(parents=True)
    extension.write_bytes(b"synthetic extension marker")
    wheel_args = ["--wheel-dir", str(depot)] if with_depot else []
    result = subprocess.run(
        [
            sys.executable,
            *startup,
            str(host),
            "--native-profile",
            profile,
            *wheel_args,
            "promotion-contract-replay",
            "--fts-directory",
            str(fts_directory),
            "--output-format",
            "json",
        ],
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2, result.stderr
    report = json.loads(result.stdout)
    assert report["status"] == "unrun"
    assert report["verdict"] == "UNRUN"
    assert report["issues"] == [{"code": issue}]


def test_n9_source_replay_forwards_arguments_to_the_fixed_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from tools import authority_bootstrap as host

    calls = []

    def load_owner(name: str) -> SimpleNamespace:
        assert name == "tools.quality.validation.check_layer3_gy_promotion_contract"
        return SimpleNamespace(source_replay_check_main=lambda argv: calls.append(argv) or 17)

    monkeypatch.setattr(host, "importlib", SimpleNamespace(import_module=load_owner))
    arguments = ["--output-format", "json"]
    assert host._invoke_entry("promotion-contract-replay", arguments) == 17
    assert calls == [arguments]


def test_n9_source_snapshot_binds_only_the_selected_registry_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Bind selected inputs and explain a refused launch without granting authority."""
    from tools import authority_bootstrap as host

    product = tmp_path / "policy-engine"
    registry = Path("architecture/production_quality/confidence_ledger.toml")
    inputs = (
        "tools/authority",
        "tools/authority_bootstrap.py",
        "tools/loaded_execution_capture.py",
        "pyproject.toml",
        "uv.lock",
        registry,
    )
    for relative in inputs:
        target = product / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((_PRODUCT / relative).read_bytes())
    for args in (
        ["init", "--quiet"],
        ["add", "policy-engine"],
        ["commit", "-qm", "source snapshot"],
    ):
        subprocess.run(
            [
                "/usr/bin/git",
                "-C",
                str(tmp_path),
                "-c",
                "user.name=Snapshot test",
                "-c",
                "user.email=snapshot-test@example.invalid",
                "-c",
                "core.hooksPath=/dev/null",
                *args,
            ],
            check=True,
            capture_output=True,
            timeout=10,
        )
    monkeypatch.setattr(host, "_REPOSITORY", tmp_path)
    monkeypatch.setattr(host, "_PRODUCT", product)
    ordinary = host._selected_snapshot()[3]
    selected = host._selected_snapshot(include_n9_registry=True)[3]
    assert "n9_registry_sha256" not in ordinary
    expected = hashlib.sha256((product / registry).read_bytes()).hexdigest()
    assert selected == {**ordinary, "n9_registry_sha256": expected}

    with (product / registry).open("ab") as changed:
        changed.write(b"\n# Local registry edit\n")
    assert host._selected_snapshot()[3] == ordinary
    with pytest.raises(RuntimeError, match="selected_host_input_mismatch:architecture/"):
        host._selected_snapshot(include_n9_registry=True)

    # Exercise the ordinary command, where the lock file is selected and the
    # edited N9 registry is outside the snapshot scope.
    (product / "src/polisyos").mkdir(parents=True)
    (product / ".venv/bin").mkdir(parents=True)
    (product / ".venv/bin/python").touch()
    monkeypatch.setattr(sys, "path", sys.path.copy())
    with (product / "uv.lock").open("ab") as changed:
        changed.write(b"\n# Local lock edit\n")

    assert host._launch("diagnose", []) == 0
    refused = capsys.readouterr()
    assert json.loads(refused.out) == {
        "profile": {"authority": False},
        "owner": {"status": "not_established", "failure": "source_snapshot_unavailable"},
    }
    assert "selected_host_input_mismatch:uv.lock" in refused.err
    assert str(registry) not in refused.err

    def unexpected_snapshot_failure(**_kwargs: object) -> None:
        raise RuntimeError("opaque secondary diagnostic")

    monkeypatch.setattr(host, "_selected_snapshot", unexpected_snapshot_failure)
    assert host._launch("diagnose", []) == 0
    opaque = capsys.readouterr()
    assert opaque.out == refused.out
    assert "RuntimeError" in opaque.err and "opaque secondary diagnostic" not in opaque.err
