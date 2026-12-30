from __future__ import annotations

import builtins
import json
import subprocess
import sys
from dataclasses import replace
from queue import SimpleQueue
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from polisyos.scientist.agent.code_verifier import (
    CodeVerificationSandbox,
    DraftVariableExtractor,
    SandboxConfig,
    VerificationCodeExtractor,
    VerificationStatus,
    _apply_resource_limits,
    _load_allowed_modules,
    _verification_worker,
)
from polisyos.scientist.agent.protocols import DraftResult, ProblemFrame


def _problem_frame() -> ProblemFrame:
    return ProblemFrame(
        frame_id="pf_verifier",
        domain="economic",
        problem_statement="Reduce poverty while preserving budget",
        constraints=("Budget <= 1000",),
    )


def _draft() -> DraftResult:
    return DraftResult(
        draft_id="draft_1",
        problem_frame_ref="pf_verifier",
        narrative="sample",
        interventions=[
            {"kind": "tax_subsidy", "params": {"rate": 0.6}, "cost": 700},
            {"kind": "income_tax", "params": {"rate": 0.5}, "cost": 500},
        ],
        rationale="r",
        confidence=0.7,
    )


def test_verification_code_extractor() -> None:
    raw = '{"findings":[],"confidence_adjustment":0.0,"verification_code":"assert 1 == 1"}'
    code = VerificationCodeExtractor.extract_from_llm_response(raw)
    assert code == "assert 1 == 1"


def test_verification_code_extractor_accepts_think_prefixed_json() -> None:
    raw = '<think>verification reasoning</think>{"verification_code":"assert 2 == 2"}'

    assert VerificationCodeExtractor.extract_from_llm_response(raw) == "assert 2 == 2"


def test_draft_variable_extractor() -> None:
    variables = DraftVariableExtractor.extract(_draft(), _problem_frame())
    assert variables["total_budget"] == 1000.0
    assert len(variables["intervention_rates"]) == 2


def test_code_verifier_passes_simple_assertion() -> None:
    sandbox = CodeVerificationSandbox()
    result = sandbox.execute(
        "assert sum(intervention_rates) <= 2.0",
        variables={"intervention_rates": [1, 1]},
    )
    assert result.status == VerificationStatus.PASSED
    assert result.passed


def test_code_verifier_reports_assertion_failure() -> None:
    sandbox = CodeVerificationSandbox()
    result = sandbox.execute(
        'assert sum(intervention_rates) <= 1.0, "Rates exceed 100%"',
        variables={"intervention_rates": [0.7, 0.6]},
    )
    assert result.status == VerificationStatus.FAILED
    assert not result.passed
    assert "Rates exceed 100%" in result.errors[0]
    findings = result.to_findings()
    assert findings
    assert findings[0]["category"] == "parameter_error"


def test_code_verifier_timeout_kills_process() -> None:
    sandbox = CodeVerificationSandbox(SandboxConfig(timeout_seconds=0.1, cpu_seconds_limit=1))
    result = sandbox.execute("while True:\n    pass")

    assert result.status == VerificationStatus.ERROR
    assert not result.passed
    assert "timeout" in result.errors[0].lower()


def test_load_allowed_modules_assertion_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_import = builtins.__import__

    def _import(name: str, *args, **kwargs):
        if name == "math":
            raise AssertionError("module import invariant failed")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _import)

    with pytest.raises(AssertionError, match="module import invariant failed"):
        _load_allowed_modules(("math",))


def test_apply_resource_limits_import_assertion_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_import = builtins.__import__

    def _import(name: str, *args, **kwargs):
        if name == "resource":
            raise AssertionError("resource import invariant failed")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _import)

    with pytest.raises(AssertionError, match="resource import invariant failed"):
        _apply_resource_limits(SandboxConfig())


def test_verification_worker_restrictedpython_import_assertion_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Queue:
        def put(self, _payload) -> None:
            raise AssertionError("queue should not be used on helper assertion")

    monkeypatch.setattr(
        "polisyos.scientist.agent.code_verifier._apply_resource_limits",
        lambda _config: None,
    )
    monkeypatch.setattr(
        "polisyos.scientist.agent.code_verifier._load_allowed_modules",
        lambda _modules: {},
    )
    original_import = builtins.__import__

    def _import(name: str, *args, **kwargs):
        if name == "RestrictedPython":
            raise AssertionError("restrictedpython import invariant failed")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _import)

    with pytest.raises(AssertionError, match="restrictedpython import invariant failed"):
        _verification_worker(
            "pass",
            {},
            SandboxConfig(use_restrictedpython_if_available=True).model_dump(mode="python"),
            _Queue(),
        )


def test_restricted_profile_runs_verifier_without_plain_compiler_fallback() -> None:
    """An installed optional compiler must run both successful and refused inputs."""
    pytest.importorskip("RestrictedPython", exc_type=ModuleNotFoundError)
    sandbox = CodeVerificationSandbox(
        SandboxConfig(use_restrictedpython_if_available=True, timeout_seconds=15)
    )
    result = sandbox.execute("assert sum(values) == 3", variables={"values": [1, 2]})
    assert result.status == VerificationStatus.PASSED, result.errors
    # Plain Python accepts this local name. The optional compiler explicitly forbids it.
    rejected = sandbox.execute("_subtotal = 3")
    assert rejected.status == VerificationStatus.ERROR
    assert "_subtotal" in rejected.errors[0]


@pytest.mark.parametrize(
    ("code", "expected"),
    [("assert 1 == 1", "passed"), ("assert False", "failed"), ("1 / 0", "error")],
)
def test_resource_limits_independent_in_worker(
    monkeypatch: pytest.MonkeyPatch, code: str, expected: str
) -> None:
    limits = {1: (-1, -1), 2: (1, 10)}

    def set_limit(key: int, value: tuple[int, int]) -> None:
        if key == 1:
            raise ValueError("unsupported address-space ceiling")
        limits[key] = value

    monkeypatch.setitem(
        sys.modules,
        "resource",
        SimpleNamespace(
            RLIMIT_AS=1,
            RLIMIT_CPU=2,
            RLIM_INFINITY=-1,
            setrlimit=set_limit,
            getrlimit=limits.__getitem__,
        ),
    )
    queue = SimpleQueue()
    _verification_worker(code, {}, SandboxConfig().model_dump(), queue)
    payload = queue.get_nowait()
    assert payload["status"] == expected
    assert payload["warnings"] == ["resource_limit_unavailable:RLIMIT_AS"]
    assert limits[2] == (1, 1)


def test_resource_limits_check_actual_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    resource = SimpleNamespace(
        RLIMIT_AS=1,
        RLIMIT_CPU=2,
        RLIM_INFINITY=-1,
        setrlimit=Mock(),
        getrlimit=Mock(return_value=(-1, -1)),
    )
    monkeypatch.setitem(sys.modules, "resource", resource)
    assert _apply_resource_limits(SandboxConfig()) == [
        "resource_limit_unavailable:RLIMIT_AS",
        "resource_limit_unavailable:RLIMIT_CPU",
    ]
    assert resource.setrlimit.call_count == 2


def test_resource_limits_unsupported_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "resource", None)
    assert _apply_resource_limits(SandboxConfig()) == ["resource_limits_unavailable"]


def test_verification_sees_last_intervention_and_constraint() -> None:
    frame = replace(_problem_frame(), constraints=(*("cap" for _ in range(50)), "Budget <= 8"))
    sandbox = CodeVerificationSandbox()
    for last, expected in ((8, VerificationStatus.PASSED), (9, VerificationStatus.FAILED)):
        draft = replace(
            _draft(),
            interventions=[{"cost": 0}] * 200 + [{"cost": last, "target": list(range(201))}],
        )
        values = DraftVariableExtractor.extract(draft, frame)
        result = sandbox.execute(
            "assert len(interventions) == intervention_count == 201\n"
            "assert len(constraints) == 51 and total_budget == 8\n"
            "assert targets[0][200] == 200\n"
            'assert sum(intervention_costs) <= total_budget, "over budget"',
            variables=values,
        )
        assert result.status == expected, result.errors
        if last > 8:
            assert result.errors == ["over budget"]
            assert result.to_findings()[0]["category"] == "budget_violation"


def test_verification_input_limit_accepts_exact_payload_or_refuses_whole() -> None:
    values = {"costs": {str(i): i for i in range(201)}, "label": "€"}
    size = len(json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode())
    code = 'assert costs["200"] == 200'
    refused = CodeVerificationSandbox(SandboxConfig(max_input_bytes=size - 1)).execute(
        code, variables=values
    )
    assert not refused.passed and refused.status == VerificationStatus.ERROR
    assert "verification_input_budget_exceeded" in refused.errors[0]
    accepted = CodeVerificationSandbox(SandboxConfig(max_input_bytes=size)).execute(
        code, variables=values
    )
    assert accepted.status == VerificationStatus.PASSED, accepted.errors


def test_worker_boot_does_not_import_planner_and_protocol_exports_resolve() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            """
import sys
import polisyos.scientist.agent.code_verifier
import polisyos.scientist.agent as agent
assert "polisyos.scientist.agent.protocols" not in sys.modules
from polisyos.scientist.agent import protocols
for name in agent.__all__:
    if hasattr(protocols, name):
        assert getattr(agent, name) is getattr(protocols, name), name
""",
        ],
        timeout=45,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
