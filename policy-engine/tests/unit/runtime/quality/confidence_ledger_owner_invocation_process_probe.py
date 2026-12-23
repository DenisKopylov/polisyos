"""Fresh-process probes for confidence-ledger crash and lock behavior."""

from __future__ import annotations

import fcntl
import json
import os
import sys
import time
from pathlib import Path

import pytest

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.pdc import PromotionObligationClass
from polisyos.runtime.quality import confidence_ledger as ledger_module
from polisyos.runtime.quality.confidence_ledger import (
    ConfidenceLedgerCheck,
    ConfidenceLedgerError,
    OwnerCertificateEvidence,
)

REPO_ROOT = Path(__file__).resolve().parents[4]


def pytest_addoption(parser: pytest.Parser) -> None:
    """Pass the isolated state root and synchronization paths to the worker."""

    parser.addoption(
        "--confidence-ledger-worker-action",
        choices=("start-cas", "owner", "contender", "erase", "lock"),
    )
    parser.addoption("--confidence-ledger-worker-root", type=Path)
    parser.addoption("--confidence-ledger-worker-sync-root", type=Path)


def _assert_locked_local_host() -> None:
    """Require the same independently bootstrapped profile as the outer probe."""

    host = sys.__dict__.get("_polisyos_loaded_host_v1")
    assert type(host) is dict
    assert host.get("native_capture_profile") == "locked_wheel_providers"
    selector = host.get("external_source_selector")
    assert selector is not None
    wheel_directory = getattr(selector, "_wheel_directory", None)
    read_limit_bytes = getattr(selector, "_read_limit_bytes", None)
    assert isinstance(wheel_directory, Path) and wheel_directory.is_dir()
    assert type(read_limit_bytes) is int and read_limit_bytes > 0
    assert read_limit_bytes % (1024 * 1024) == 0


def _worker_inputs(config: pytest.Config) -> tuple[str, Path, Path]:
    """Validate a fresh worker's explicit case paths and mode."""

    action = config.getoption("--confidence-ledger-worker-action")
    root = config.getoption("--confidence-ledger-worker-root")
    sync_root = config.getoption("--confidence-ledger-worker-sync-root")
    assert action in {"start-cas", "owner", "contender", "erase", "lock"}
    assert isinstance(root, Path) and root.is_absolute()
    assert isinstance(sync_root, Path) and sync_root.is_absolute()
    assert not root.resolve().is_relative_to(REPO_ROOT)
    assert not sync_root.resolve().is_relative_to(REPO_ROOT)
    assert root.name == "ledger" and sync_root.name == "sync"
    assert root.resolve().parent == sync_root.resolve().parent
    assert sync_root.is_dir()
    assert (sync_root / ".test-owned-case").read_text(encoding="utf-8") == (
        "confidence-ledger-process-probe.v1"
    )
    return action, root, sync_root


def _wait_for_release(sync_root: Path) -> None:
    """Hold an authentic CAS or owner call until its parent observes it."""

    release_path = sync_root / "release"
    deadline = time.monotonic() + 270.0
    while not release_path.exists():
        if time.monotonic() >= deadline:
            raise RuntimeError("confidence_ledger_worker_release_timeout")
        time.sleep(0.01)


def test_confidence_ledger_owner_invocation_worker(pytestconfig: pytest.Config) -> None:
    """Run one bounded check in an independently bootstrapped process."""

    _assert_locked_local_host()
    action, root, sync_root = _worker_inputs(pytestconfig)
    from tests.unit.runtime.quality.test_confidence_ledger import (
        _claim,
        _deterministic_evidence,
        _deterministic_verification,
        _prepare,
        _scope,
        _SessionFactory,
    )

    if action == "lock":
        session = _SessionFactory(root)()
        with session._exclusive_lock():
            (sync_root / "lock-held").write_text("held", encoding="utf-8")
            _wait_for_release(sync_root)
        return

    if action == "erase":
        from polisyos.core.artifacts import ArtifactID

        child = _SessionFactory(root)(
            scope=_scope(owner_scope_key="design-problem:cross-process-target")
        )
        child.execute_check(_prepare(child))
        receipt = child.receipt()
        assert receipt.checks[0].outcome == "not_supported"
        for artifact_ref in (
            ledger_module._cas_json_artifact_ref(child._scope_anchor_payload()),
            receipt.ledger_root_ref,
        ):
            blob, manifest = child._artifact_store._paths(ArtifactID.model_validate(artifact_ref))
            blob.unlink()
            manifest.unlink()
        child._head_path.unlink()
        child._scope_tombstone_path.unlink()
        return

    if action == "start-cas":
        event_kind = ledger_module._IMPORT_TIME_LEDGER_ARTIFACT_CONTRACTS["event"].kind

        class _PauseAfterStartedEventCAS(FileSystemCAS):
            """Pause after the real CAS write, before the ledger commits its WAL row."""

            def put_json(
                self,
                obj: object,
                opts: PutOptions,
                canon_spec: CanonSpec | None = None,
                *,
                return_selected_profile: bool = False,
            ) -> ArtifactRef:
                ref = super().put_json(
                    obj,
                    opts,
                    canon_spec=canon_spec,
                    return_selected_profile=return_selected_profile,
                )
                if (
                    opts.kind == event_kind
                    and isinstance(obj, dict)
                    and obj.get("event_type") == "started"
                ):
                    (sync_root / "paused-after-start-cas").write_text(
                        str(ref.artifact_id), encoding="utf-8"
                    )
                    _wait_for_release(sync_root)
                return ref

        session = ledger_module.ConfidenceLedgerSession._for_verification(
            REPO_ROOT,
            risk_scope=_scope(),
            artifact_store=_PauseAfterStartedEventCAS(root / "cas"),
            state_root=root / "state",
        )
        session.start_check(_prepare(session))
        raise AssertionError("controller did not stop the worker after the started-event CAS")

    if action == "contender":
        started = ConfidenceLedgerCheck.model_validate_json(
            (sync_root / "started.json").read_bytes()
        )
        assert started.execution_id is not None
        session = _SessionFactory(root)()
        lock_path = session._owner_invocation_lock_path(started.execution_id)
        lock_fd = os.open(lock_path, os.O_RDWR)
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                raise AssertionError("owner invocation lock was not held by the first worker")
        finally:
            os.close(lock_fd)
        (sync_root / "contender-attempting").write_text("held", encoding="utf-8")
        try:
            completed = session.execute_check(started)
        except ConfidenceLedgerError as exc:
            if exc.code != "duplicate_execution_conflict":
                raise
            result = {"kind": "duplicate_execution_conflict"}
        else:
            assert completed.outcome == "supported"
            result = {"kind": "returned", "check": completed.model_dump(mode="json")}
        (sync_root / "contender-result.json").write_text(
            json.dumps(result, sort_keys=True), encoding="utf-8"
        )
        return

    calls_path = sync_root / "owner-calls.log"
    entered_path = sync_root / "owner-entered"
    started_path = sync_root / "started.json"

    def resolver(check: ConfidenceLedgerCheck) -> OwnerCertificateEvidence:
        with calls_path.open("a", encoding="utf-8") as calls:
            calls.write("called\n")
            calls.flush()
        entered_path.write_text(check.execution_id or "missing", encoding="utf-8")
        _wait_for_release(sync_root)
        return _deterministic_evidence(check.claim_execution_binding_hash)

    claimant = _SessionFactory(root)(
        resolver=resolver,
        verifier=_deterministic_verification,
    )
    started = claimant.start_check(
        _prepare(
            claimant,
            obligation_class=PromotionObligationClass.DATA,
            instrument_id="deterministic_owner_proof",
            certificate_ref="certificate://deterministic/1",
            certificate_class="owner_data_gap",
            claim=_claim(role="refusal", polarity="confident_wrong_refusal"),
        )
    )
    started_path.write_text(started.model_dump_json(), encoding="utf-8")
    completed = claimant.execute_check(started)
    assert completed.outcome == "supported", {
        "outcome": completed.outcome,
        "refusal_code": completed.refusal_code,
        "proof_detail": completed.proof_detail,
    }
    assert calls_path.read_text(encoding="utf-8").splitlines() == ["called"]
    (sync_root / "owner-result.json").write_text(completed.model_dump_json(), encoding="utf-8")
