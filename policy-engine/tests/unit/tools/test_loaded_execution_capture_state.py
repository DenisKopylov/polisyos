"""Focused controls for bounded initializer-time state retention."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_PRODUCT_ROOT = Path(__file__).resolve().parents[3]


def _run_state_probe(tmp_path: Path, program: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", program, str(_PRODUCT_ROOT), str(tmp_path)],
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )


def test_completed_state_binds_callable_slots_and_mutable_model_data(tmp_path: Path) -> None:
    result = _run_state_probe(
        tmp_path,
        r"""
import hashlib
import importlib
import pathlib
import sys

sys.path.insert(0, sys.argv[1] + "/tools")
from loaded_execution_capture import CaptureError, ExpectedSource, SourceExecutionCapture

root = pathlib.Path(sys.argv[2])
package = root / "capture_state_case"
package.mkdir()
sources = {
    "capture_state_case": ("capture_state_case/__init__.py", b""),
    "capture_state_case.provider": (
        "capture_state_case/provider.py",
        b"class NoCompare:\n"
        b"    def __eq__(self, other):\n"
        b"        raise AssertionError('application equality was invoked')\n"
        b"\n"
        b"class Descriptor:\n"
        b"    model_config = {'notes': ['class setting']}\n"
        b"    def __init__(self):\n"
        b"        self.notes = ['first', NoCompare()]\n"
        b"\n"
        b"def choose(value={'notes': ['default']}, *, options={'rows': ['kwdefault']}):\n"
        b"    return value, options\n"
        b"\n"
        b"class Worker:\n"
        b"    def run(self, fallback=None):\n"
        b"        return fallback\n"
        b"\n"
        b"def make_runner():\n"
        b"    state = {'items': ['captured']}\n"
        b"    def runner():\n"
        b"        return state\n"
        b"    return runner\n"
        b"\n"
        b"def calibrate(*, tolerance=0.05, phase=complex(-0.0, 1.25)):\n    return tolerance, phase\n"
        b"OBSERVATION_STREAM_TRANSPORT = Descriptor()\n"
        b"RUNNER = make_runner()\n",
    ),
    "capture_state_case.consumer": (
        "capture_state_case/consumer.py",
        b"from .provider import OBSERVATION_STREAM_TRANSPORT, RUNNER, Worker, choose\n"
        b"def replacement():\n    return 'different source slot'\n",
    ),
}
expected = {
    name: ExpectedSource(relative, hashlib.sha256(content).hexdigest())
    for name, (relative, content) in sources.items()
}
for relative, content in sources.values():
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
capture = SourceExecutionCapture(root, expected)
capture.install()
sys.path.insert(0, str(root))
consumer = importlib.import_module("capture_state_case.consumer")
provider = importlib.import_module("capture_state_case.provider")
required = frozenset(sources)
capture.assert_completed_state(required)

for name, replacement in (("tolerance", 0.051), ("phase", complex(0.0, 1.25))):
    defaults = provider.calibrate.__kwdefaults__
    original = defaults[name]
    defaults[name] = replacement
    try:
        capture.assert_completed_state(required)
    except CaptureError as exc:
        assert str(exc) == "completed_state_changed"
        assert exc.name == "capture_state_case.provider"
    else:
        raise AssertionError("changed numeric default was accepted")
    defaults[name] = original
    capture.assert_completed_state(required)

original = consumer.choose
consumer.choose = consumer.replacement
try:
    capture.assert_completed_state(required)
except CaptureError as exc:
    assert str(exc) == "completed_state_changed"
    assert exc.name == "capture_state_case.consumer"
else:
    raise AssertionError("sibling function substitution was accepted")
assert not capture.failed
consumer.choose = original
capture.assert_completed_state(required)

original_method = provider.Worker.run
provider.Worker.run = consumer.replacement
try:
    capture.assert_completed_state(required)
except CaptureError as exc:
    assert str(exc) == "completed_state_changed"
else:
    raise AssertionError("class method substitution was accepted")
assert not capture.failed
provider.Worker.run = original_method
capture.assert_completed_state(required)

default_rows = provider.choose.__defaults__[0]["notes"]
default_rows.append("changed")
try:
    capture.assert_completed_state(required)
except CaptureError as exc:
    assert str(exc) == "completed_state_changed"
else:
    raise AssertionError("mutable positional default was accepted")
assert not capture.failed
default_rows.pop()
capture.assert_completed_state(required)

keyword_rows = provider.choose.__kwdefaults__["options"]["rows"]
keyword_rows.append("changed")
try:
    capture.assert_completed_state(required)
except CaptureError as exc:
    assert str(exc) == "completed_state_changed"
else:
    raise AssertionError("mutable keyword default was accepted")
assert not capture.failed
keyword_rows.pop()
capture.assert_completed_state(required)

provider.RUNNER.__closure__[0].cell_contents["items"].append("changed")
try:
    capture.assert_completed_state(required)
except CaptureError as exc:
    assert str(exc) == "completed_state_changed"
else:
    raise AssertionError("mutable closure data was accepted")
assert not capture.failed
provider.RUNNER.__closure__[0].cell_contents["items"].pop()
capture.assert_completed_state(required)

provider.OBSERVATION_STREAM_TRANSPORT.notes.append("changed")
try:
    capture.assert_completed_state(required)
except CaptureError as exc:
    assert str(exc) == "completed_state_changed"
else:
    raise AssertionError("mutable model data was accepted")
assert not capture.failed
provider.OBSERVATION_STREAM_TRANSPORT.notes.pop()
provider.Descriptor.model_config["notes"].append("changed")
try:
    capture.assert_completed_state(required)
except CaptureError as exc:
    assert str(exc) == "completed_state_changed"
else:
    raise AssertionError("mutable class configuration was accepted")
assert not capture.failed
provider.Descriptor.model_config["notes"].pop()
capture.assert_completed_state(required)
""",
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_completed_state_does_not_evaluate_lazy_annotations(tmp_path: Path) -> None:
    result = _run_state_probe(
        tmp_path,
        r"""
import builtins
import hashlib
import importlib
import pathlib
import sys

sys.path.insert(0, sys.argv[1] + "/tools")
from loaded_execution_capture import ExpectedSource, SourceExecutionCapture

root = pathlib.Path(sys.argv[2])
package = root / "capture_annotation_case"
package.mkdir()
source = (
    b"def fail_annotation():\n"
    b"    raise AssertionError('lazy annotation was evaluated')\n"
    b"\n"
    b"def selected(value: fail_annotation()):\n"
    b"    return value\n"
)
path = package / "__init__.py"
path.write_bytes(source)
expected = {"capture_annotation_case": ExpectedSource(
    "capture_annotation_case/__init__.py", hashlib.sha256(source).hexdigest()
)}
capture = SourceExecutionCapture(root, expected)
capture.install()
sys.path.insert(0, str(root))
importlib.import_module("capture_annotation_case")
capture.assert_completed_state(frozenset({"capture_annotation_case"}))
""",
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_completed_state_accepts_source_bound_pep562_lazy_export(tmp_path: Path) -> None:
    result = _run_state_probe(
        tmp_path,
        r"""
import hashlib
import importlib
import pathlib
import sys

sys.path.insert(0, sys.argv[1] + "/tools")
from loaded_execution_capture import CaptureError, ExpectedSource, SourceExecutionCapture

root = pathlib.Path(sys.argv[2])
sources = {
    "capture_lazy_case": ("capture_lazy_case/__init__.py", b""),
    "capture_lazy_case.provider": (
        "capture_lazy_case/provider.py",
        b"def run():\n    return 'selected'\n"
        b"\n"
        b"def auxiliary():\n    return 'not exported by the facade'\n",
    ),
    "capture_lazy_case.facade": (
        "capture_lazy_case/facade.py",
        b"import importlib\n"
        b"_LAZY_IMPORTS = {'run': ('capture_lazy_case.provider', 'run')}\n"
        b"_PROVIDERS = {'auxiliary': 'capture_lazy_case.provider'}\n"
        b"def __getattr__(name):\n"
        b"    try:\n"
        b"        if name in _PROVIDERS:\n"
        b"            module_name, attribute = _PROVIDERS[name], name\n"
        b"        else:\n"
        b"            module_name, attribute = _LAZY_IMPORTS[name]\n"
        b"    except KeyError:\n"
        b"        raise AttributeError(name) from None\n"
        b"    value = getattr(importlib.import_module(module_name), attribute)\n"
        b"    globals()[name] = value\n"
        b"    return value\n",
    ),
    "capture_lazy_case.decoy": (
        "capture_lazy_case/decoy.py",
        b"import importlib\n"
        b"__all__ = ('run', 'auxiliary')\n"
        b"def __getattr__(name):\n"
        b"    if not __all__:\n        raise AttributeError(name)\n"
        b"    value = getattr(importlib.import_module('capture_lazy_case.provider'), name)\n"
        b"    globals()[name] = value\n"
        b"    return value\n",
    ),
    "capture_lazy_case.guarded": (
        "capture_lazy_case/guarded.py",
        b"import importlib\n"
        b"_PUBLIC = frozenset({'run', 'auxiliary'})\n"
        b"def __getattr__(name):\n"
        b"    if name not in _PUBLIC:\n        raise AttributeError(name)\n"
        b"    child = importlib.import_module('capture_lazy_case.facade')\n"
        b"    value = getattr(child, name)\n"
        b"    globals()[name] = value\n"
        b"    return value\n",
    ),
    "capture_lazy_case.public": (
        "capture_lazy_case/public.py",
        b"import importlib\n"
        b"__all__ = ('run', 'auxiliary')\n"
        b"def __getattr__(name):\n"
        b"    if name not in __all__:\n        raise AttributeError(name)\n"
        b"    value = getattr(importlib.import_module('capture_lazy_case.guarded'), name)\n"
        b"    globals()[name] = value\n"
        b"    return value\n",
    ),
    "capture_lazy_case.consumer": (
        "capture_lazy_case/consumer.py",
        b"from .public import run\n"
        b"def replacement():\n    return 'replacement'\n",
    ),
}
expected = {
    name: ExpectedSource(relative, hashlib.sha256(content).hexdigest())
    for name, (relative, content) in sources.items()
}
for relative, content in sources.values():
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
capture = SourceExecutionCapture(root, expected)
capture.install()
sys.path.insert(0, str(root))
consumer = importlib.import_module("capture_lazy_case.consumer")
facade = sys.modules["capture_lazy_case.facade"]
provider = sys.modules["capture_lazy_case.provider"]
decoy = importlib.import_module("capture_lazy_case.decoy")
required = frozenset(sources)
assert consumer.run is provider.run and facade.run is provider.run
assert facade.auxiliary is provider.auxiliary
public = sys.modules["capture_lazy_case.public"]
assert public.run is provider.run
capture.assert_completed_state(required)
outer = frozenset({"capture_lazy_case.public"})
def reject_outer():
    try:
        capture.assert_completed_state(outer)
    except CaptureError as exc:
        assert str(exc) == "completed_state_changed"
    else:
        raise AssertionError("unproven lazy chain was accepted")

capture.assert_completed_state(outer)
guarded = sys.modules["capture_lazy_case.guarded"]
original_guard = guarded._PUBLIC
guarded._PUBLIC = frozenset(list(original_guard))
reject_outer()  # Equal names in a different guard must not count as the original.
guarded._PUBLIC = original_guard
capture.assert_completed_state(outer)
facade.__getattr__.__defaults__ = ("run",)
reject_outer()  # Same getter and code, different retained call state.
facade.__getattr__.__defaults__ = None
provider.run.__defaults__ = ("wrong",)
reject_outer()
provider.run.__defaults__ = None
capture.assert_completed_state(outer)

public.auxiliary = provider.auxiliary
reject_outer()  # No prior import for this slot.
del public.auxiliary
exports = public.__all__
public.__all__ = tuple(list(exports))
reject_outer()
public.__all__ = exports
del facade.run
reject_outer()
assert "run" not in vars(facade)
facade.run = provider.run
public.run = provider.auxiliary
reject_outer()
public.run = provider.run
route = facade._LAZY_IMPORTS.pop("run")
reject_outer()
facade._LAZY_IMPORTS["run"] = route
capture.assert_completed_state(required)
facade._PROVIDERS["auxiliary"] = ("capture_lazy_case.provider", "auxiliary")
try:
    capture.assert_completed_state(required)
except CaptureError as exc:
    assert str(exc) == "completed_state_changed"
else:
    raise AssertionError("a changed route representation was accepted")
facade._PROVIDERS["auxiliary"] = "capture_lazy_case.provider"
capture.assert_completed_state(required)

facade.run = consumer.replacement
try:
    capture.assert_completed_state(required)
except CaptureError as exc:
    assert str(exc) == "completed_state_changed"
else:
    raise AssertionError("replaced lazy export was accepted")
assert not capture.failed
facade.run = provider.run
capture.assert_completed_state(required)

facade.unrelated = provider.auxiliary
try:
    capture.assert_completed_state(required)
except CaptureError as exc:
    assert str(exc) == "completed_state_changed"
else:
    raise AssertionError("unlisted first-party facade slot was accepted")
assert not capture.failed
del facade.unrelated
capture.assert_completed_state(required)
assert decoy.run is provider.run
try:
    capture.assert_completed_state(required)
except CaptureError as exc:
    assert str(exc) == "completed_state_changed"
else:
    raise AssertionError("incidental export names counted as an actual membership guard")
""",
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_initializer_only_import_distinguishes_cleanup_from_later_deletion(tmp_path: Path) -> None:
    """A discarded temporary is never accepted as a live retained alias."""

    result = _run_state_probe(
        tmp_path,
        r"""
import hashlib, importlib, pathlib, sys

sys.path.insert(0, sys.argv[1] + "/tools")
from loaded_execution_capture import CaptureError, ExpectedSource, SourceExecutionCapture

root = pathlib.Path(sys.argv[2])
files = {
    "temporary_provider": b"class Outcome: pass\n",
    "temporary_consumer": (
        b"from temporary_provider import Outcome as kept, Outcome as transient\n"
        b"Selected = transient\ndel transient\n"
    ),
}
sources = {}
for name, data in files.items():
    path = root / (name + ".py")
    path.write_bytes(data)
    sources[name] = ExpectedSource(path.name, hashlib.sha256(data).hexdigest())
capture = SourceExecutionCapture(root, sources, exports={"temporary_provider": {"Outcome"}})
capture.install()
sys.path.insert(0, str(root))
consumer = importlib.import_module("temporary_consumer")
event, = [entry for entry in capture.import_events()
          if entry.importer_name == "temporary_consumer" and entry.provider_name == "temporary_provider"]
assert consumer.Selected is consumer.kept
capture.assert_import_binding(event, importer_attribute="kept", provider_export="Outcome")
capture.assert_initializer_only_import(event, importer_attribute="transient", provider_export="Outcome")
consumer.transient = consumer.Selected
del consumer.kept
for alias in ("transient", "kept"):
    try:
        capture.assert_initializer_only_import(event, importer_attribute=alias, provider_export="Outcome")
    except CaptureError as error:
        assert str(error) == "initializer_only_import_changed"
    else:
        raise AssertionError("changed live alias was accepted as an initializer-only observation")
del consumer.transient
try:
    capture.assert_import_binding(event, importer_attribute="transient", provider_export="Outcome")
except CaptureError as error:
    assert str(error) == "import_event_binding_changed"
else:
    raise AssertionError("a temporary name counted as a live binding")
""",
    )
    assert result.returncode == 0, result.stdout + result.stderr
