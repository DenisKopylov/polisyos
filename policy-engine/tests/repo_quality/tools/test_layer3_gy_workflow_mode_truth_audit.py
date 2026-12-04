from __future__ import annotations

import builtins
import hashlib
import importlib
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest


def _audit_module():
    return importlib.import_module(
        "tools.quality.validation.check_layer3_gy_workflow_mode_truth_audit"
    )


def _workflow_import_stubs() -> dict[str, ModuleType]:
    entries = (
        (
            "polisyos.scientist.orchestration.workflows.policy_design",
            "policy_design_workflow_spec",
            "policy_design",
        ),
        (
            "polisyos.scientist.orchestration.workflows.causal_full",
            "causal_full_workflow_spec",
            "causal_full",
        ),
        (
            "polisyos.scientist.orchestration.workflows.policy_verified",
            "policy_verified_workflow_spec",
            "policy_verified",
        ),
    )
    modules: dict[str, ModuleType] = {}
    for module_name, function_name, alias in entries:
        module = ModuleType(module_name)

        def build_spec(*, _alias: str = alias) -> SimpleNamespace:
            return SimpleNamespace(nodes=[SimpleNamespace(alias=_alias, node_id=f"{_alias}-node")])

        setattr(module, function_name, build_spec)
        modules[module_name] = module
    return modules


def _install_workflow_import_stubs(
    monkeypatch: pytest.MonkeyPatch,
    modules: dict[str, ModuleType],
) -> None:
    packages = (
        "polisyos",
        "polisyos.scientist",
        "polisyos.scientist.orchestration",
        "polisyos.scientist.orchestration.workflows",
    )
    parents: dict[str, ModuleType] = {}
    for package_name in packages:
        package = ModuleType(package_name)
        package.__path__ = []
        parents[package_name] = package
        monkeypatch.setitem(sys.modules, package_name, package)
        if "." in package_name:
            parent_name, child_name = package_name.rsplit(".", 1)
            setattr(parents[parent_name], child_name, package)
    for module_name, module in modules.items():
        monkeypatch.setitem(sys.modules, module_name, module)
        parent_name, child_name = module_name.rsplit(".", 1)
        setattr(parents[parent_name], child_name, module)


def test_live_specs_tolerates_only_direct_loguru_absence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audit = _audit_module()
    monkeypatch.setattr(audit.sys, "path", list(audit.sys.path))
    modules = _workflow_import_stubs()
    _install_workflow_import_stubs(monkeypatch, modules)
    original_import = builtins.__import__

    def missing_loguru(name: str, *args: object, **kwargs: object) -> object:
        if name == "loguru":
            raise ModuleNotFoundError("No module named 'loguru'", name="loguru")
        if name in modules:
            return modules[name]
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing_loguru)
    assert set(audit._live_specs()) == {"policy_design", "causal_full", "policy_verified"}


def test_live_specs_propagates_transitive_loguru_import_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audit = _audit_module()
    monkeypatch.setattr(audit.sys, "path", list(audit.sys.path))
    original_import = builtins.__import__

    def missing_dependency(name: str, *args: object, **kwargs: object) -> object:
        if name == "loguru":
            raise ModuleNotFoundError("No module named 'logger_backend'", name="logger_backend")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing_dependency)
    with pytest.raises(ModuleNotFoundError) as captured:
        audit._live_specs()
    assert captured.value.name == "logger_backend"


def test_live_spec_loading_propagates_logger_setup_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audit = _audit_module()
    monkeypatch.setattr(audit.sys, "path", list(audit.sys.path))
    loguru = ModuleType("loguru")

    def fail_remove() -> None:
        raise RuntimeError("logger sink removal failed")

    loguru.logger = SimpleNamespace(remove=fail_remove)
    monkeypatch.setitem(sys.modules, "loguru", loguru)

    with pytest.raises(RuntimeError, match="logger sink removal failed"):
        audit._live_specs()


@pytest.fixture
def current_builders(monkeypatch: pytest.MonkeyPatch):
    from polisyos.core.components import ComponentId
    from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec

    def causal_full() -> WorkflowSpec:
        return WorkflowSpec(
            workflow_id="causal_full",
            nodes=[
                NodeInvocation(alias="input", node_id=ComponentId("fixture.input@1.0.0")),
                NodeInvocation(
                    alias="refresh_governance",
                    node_id=ComponentId("fixture.governance@1.0.0"),
                    depends_on=["input"],
                ),
                NodeInvocation(
                    alias="packet",
                    node_id=ComponentId("fixture.packet@1.0.0"),
                    depends_on=["refresh_governance"],
                ),
            ],
        )

    def policy_design() -> WorkflowSpec:
        return WorkflowSpec(workflow_id="policy_design")

    def policy_verified() -> WorkflowSpec:
        return WorkflowSpec(workflow_id="policy_verified")

    monkeypatch.setattr(
        _audit_module(),
        "_live_builders",
        lambda: {
            "causal_full": causal_full,
            "policy_design": policy_design,
            "policy_verified": policy_verified,
        },
        raising=False,
    )


@pytest.mark.usefixtures("current_builders")
def test_current_projection_rejects_rehashed_edge_change_and_preserves_archive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    audit = _audit_module()
    archive = audit.ART.read_bytes()
    output = tmp_path / "workflow-modes.v1.json"

    assert audit.main(["--write-current", str(output)]) == 0
    written = json.loads(capsys.readouterr().out)
    assert written["status"] == "pass"
    projection_bytes = output.read_bytes()
    projection = json.loads(projection_bytes)
    assert projection["historical_audit_sha256"] == "sha256:" + hashlib.sha256(archive).hexdigest()
    assert not {"execution_census_real_panel", "selection_truth"} & projection.keys()
    assert "runtime_dispatch_and_execution" in projection["unresolved_by_construction"]

    assert audit.main(["--check-current", str(output)]) == 0
    checked = json.loads(capsys.readouterr().out)
    actual_paths = {entry["path"] for entry in checked["read_measurement"]["inputs"]}
    assert str(output) in actual_paths
    assert (
        "architecture/policy_design_case/layer3_gy_task0_audit/layer3_gy_workflow_mode_truth_audit.json"
        in actual_paths
    )

    assert audit.main(["--write-current", str(output)]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "UNRUN"
    assert output.read_bytes() == projection_bytes
    assert audit.ART.read_bytes() == archive

    packet = projection["workflow_specs"]["causal_full"]["nodes"][-1]
    packet["depends_on"] = ["input"]
    del projection["digest"]
    projection["digest"] = (
        "sha256:" + hashlib.sha256(json.dumps(projection, sort_keys=True).encode()).hexdigest()
    )
    output.write_text(json.dumps(projection), encoding="utf-8")

    assert audit.main(["--check-current", str(output)]) == 1
    rejected = json.loads(capsys.readouterr().out)
    assert rejected["read_measurement"]["complete_verdict"] is True
    assert rejected["violations"] == [
        {"code": "current_workflow_projection_drift", "detail": "workflow_specs"}
    ]


@pytest.mark.usefixtures("current_builders")
def test_current_projection_reports_unreadable_input_and_bounds_selection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    audit = _audit_module()
    archive = tmp_path / "historical.json"
    other = tmp_path / "outside-selector.json"
    other.write_text(audit.ART.read_text(encoding="utf-8"), encoding="utf-8")
    output = tmp_path / "workflow-modes.v1.json"

    assert audit.main(["--artifact", str(archive), "--write-current", str(output)]) == 2
    unreadable = json.loads(capsys.readouterr().out)
    assert unreadable["status"] == "UNRUN"
    assert unreadable["read_measurement"]["complete_verdict"] is False
    assert unreadable["read_measurement"]["inputs"] == [
        {
            "path": str(archive),
            "operation": "read_bytes",
            "status": "unreadable",
            "error": "FileNotFoundError",
        }
    ]
    assert "runtime_dispatch_and_execution" in unreadable["unresolved_by_construction"]
    assert not output.exists()

    archive.write_bytes(other.read_bytes())
    assert audit.main(["--artifact", str(archive), "--write-current", str(output)]) == 0
    written = json.loads(capsys.readouterr().out)
    assert str(other) not in {read["path"] for read in written["read_measurement"]["inputs"]}
    assert "runtime_dispatch_and_execution" in written["unresolved_by_construction"]

    archive.write_bytes(archive.read_bytes() + b"\n")
    assert audit.main(["--artifact", str(archive), "--check-current", str(output)]) == 1
    rejected = json.loads(capsys.readouterr().out)
    assert rejected["violations"] == [
        {"code": "current_workflow_projection_drift", "detail": "historical_audit_sha256"}
    ]
