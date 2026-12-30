"""Isolated early-host probes for the confidence ledger deployment identity."""

from __future__ import annotations

import json
import sys
from importlib import import_module
from pathlib import Path
from types import FunctionType, ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]


def pytest_addoption(parser: pytest.Parser) -> None:
    """Pass the restart root through the controlled test runner."""

    parser.addoption("--ledger-restart-root", type=Path)


def _assert_locked_local_host() -> None:
    """Require the real locked-wheel early launcher used by the outer probe."""

    host = sys.__dict__.get("_polisyos_loaded_host_v1")
    assert type(host) is dict
    assert host.get("native_capture_profile") == "locked_wheel_providers"
    selector = host.get("external_source_selector")
    assert selector is not None
    wheel_directory = getattr(selector, "_wheel_directory", None)
    read_limit_bytes = getattr(selector, "_read_limit_bytes", None)
    assert isinstance(wheel_directory, Path) and wheel_directory.is_dir()
    assert type(read_limit_bytes) is int and read_limit_bytes > 0


def _assert_observation_and_verification_identity(
    ledger: Any, config: pytest.Config, *, restart: bool
) -> None:
    """Check the public held observation and the exact declared source closure."""

    observation = ledger.capture_loaded_deployment_identity()
    assert type(observation) is ledger.LoadedDeploymentIdentityObservation
    assert observation.status == "established", ledger._IMPORT_TIME_DEPLOYMENT_IDENTITY_FAILURE
    assert observation.reason_code is None
    assert isinstance(observation.deployment_identity, str)

    closure = tuple(ledger._IMPORT_TIME_AUTHORITY_IMPORT_CLOSURE)
    resolved_closure = ledger._derived_authority_import_closure(REPO_ROOT)
    assert closure == resolved_closure
    manifest = json.loads(ledger._IMPORT_TIME_LOADED_CODE_MANIFEST)
    assert {name: row["relative_path"] for name, row in manifest.items()} == dict(closure)

    scope = ledger.ConfidenceRiskBudgetScope(
        scope_owner_ref="polisyos.runtime.quality.promotion_sequence",
        authority_purpose="n9_promotion",
        owner_scope_key="design-problem:import-order-verification",
        owner_projection_hash="sha256:" + "1" * 64,
        epoch_ref=None,
        model_ref=None,
        rule_ref="policyos.layer3.gy.n9.v1",
        schema_ref="policyos.runtime.design_problem.v1",
    )
    from polisyos.core.artifacts import FileSystemCAS

    tmp_path = config.getoption("--ledger-restart-root").resolve(strict=True)
    assert not tmp_path.is_relative_to(REPO_ROOT)
    session = ledger.ConfidenceLedgerSession._for_verification(
        REPO_ROOT,
        risk_scope=scope,
        artifact_store=FileSystemCAS(tmp_path / "cas"),
        state_root=tmp_path / "state",
    )
    assert session.authority_provenance == "verification"
    assert session.is_authority_session is False
    assert session.deployment_identity == observation.deployment_identity
    from tests.unit.runtime.quality.test_confidence_ledger import _prepare

    marker = tmp_path / "started.json"
    if not restart:
        assert not marker.exists()
        started = session.start_check(_prepare(session))
        assert started.execution_ordinal == 0 and started.spend.fraction > 0
        marker.write_text(started.model_dump_json(), encoding="utf-8")
    else:
        started = ledger.ConfidenceLedgerCheck.model_validate_json(marker.read_bytes())
        receipt = session.receipt()
        assert receipt.checks == (started,)
        assert receipt.head_event_id == started.event_id
        assert receipt.total_spend == started.spend
        assert receipt.scope_id == scope.scope_id
        assert _prepare(session) == started
        assert session.recover_started(started).outcome == "recovered_crash"
        assert session.receipt().total_spend == started.spend
        # An in-use substitution is gone by the final read. The attempted
        # operation must still refuse, with no additional spend or event.
        before = session.receipt()
        with pytest.MonkeyPatch.context() as changes:
            changes.setattr(ledger, "ArtifactStoreConfig", object())
            with pytest.raises(
                ledger.ConfidenceLedgerError, match="canonical_loaded_runtime_mismatch"
            ):
                _prepare(session, request_key="request://unit/changed")
        assert session.receipt() == before
        from polisyos.ir.artifacts import OBSERVATION_STREAM_TRANSPORT

        notes = OBSERVATION_STREAM_TRANSPORT.notes
        notes.append("temporary change")
        try:
            with pytest.raises(
                ledger.ConfidenceLedgerError, match="canonical_loaded_runtime_mismatch"
            ):
                session.receipt()
        finally:
            notes.pop()
        assert session.receipt() == before
    print(
        "DEPLOYMENT_IDENTITY_PROBE "
        + json.dumps(
            {
                "closure": [list(member) for member in closure],
                "deployment_identity": observation.deployment_identity,
            },
            sort_keys=True,
        )
    )


def test_confidence_ledger_imports_first(pytestconfig: pytest.Config) -> None:
    """Importing the ledger before its depth consumer yields the retained identity."""

    _assert_locked_local_host()
    from polisyos.runtime.quality import confidence_ledger as ledger

    depth_n = import_module(
        "tools.quality.validation.check_layer3_gy_depth_n_universality_contract"
    )
    assert depth_n.__name__.endswith("check_layer3_gy_depth_n_universality_contract")

    _assert_observation_and_verification_identity(ledger, pytestconfig, restart=False)


def test_depth_n_imports_first(pytestconfig: pytest.Config) -> None:
    """Importing the depth consumer first yields the same complete ledger identity."""

    _assert_locked_local_host()
    depth_n = import_module(
        "tools.quality.validation.check_layer3_gy_depth_n_universality_contract"
    )
    assert depth_n.__name__.endswith("check_layer3_gy_depth_n_universality_contract")

    from polisyos.runtime.quality import confidence_ledger as ledger

    _assert_observation_and_verification_identity(ledger, pytestconfig, restart=True)


@pytest.mark.parametrize("replacement", ["serializer", "package"])
def test_retained_serializer_replacement_is_refused(
    monkeypatch: pytest.MonkeyPatch, replacement: str
) -> None:
    """Run one replacement per host because a detected change can poison the capture."""
    _assert_locked_local_host()
    from polisyos.common import canonical_profile, serialization
    from polisyos.runtime.quality import confidence_ledger as ledger

    sys.modules["_polisyos_early_host"].handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    closure = []
    for module in (canonical_profile, serialization):
        assert module.__file__ is not None
        closure.append((module.__name__, Path(module.__file__).relative_to(root).as_posix()))

    def project() -> str:
        projection, _ = ledger._source_facade_runtime_projection(
            root, tuple(closure), n5_recorded_optional_imports=observed
        )
        return projection

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        assert any(
            row["facade"] == row["provider"] == serialization.__name__
            and row["attribute"] == "fast_json_dumps_bytes"
            and row["selected"] == "true"
            for row in json.loads(project())["bindings"]
        )
        with monkeypatch.context() as mutation:
            if replacement == "serializer":
                actual = serialization.fast_json_dumps_bytes
                other = FunctionType(
                    actual.__code__, actual.__globals__, argdefs=actual.__defaults__
                )
                other.__kwdefaults__ = actual.__kwdefaults__
                assert other({"value": 11}) == actual({"value": 11})
                mutation.setattr(serialization, "fast_json_dumps_bytes", other)
            else:
                other_module = ModuleType(serialization.__name__)
                vars(other_module).update(vars(serialization))
                mutation.setitem(sys.modules, serialization.__name__, other_module)
            with pytest.raises(
                ledger.ConfidenceLedgerError, match="canonical_loaded_runtime_mismatch"
            ):
                project()
        if replacement == "serializer":
            assert observed.capture.failure_reason == "retained_export_changed"
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)
