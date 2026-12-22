"""Exercise N9 protected execution admission through the durable writer."""

from __future__ import annotations

import io
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from polisyos.core import artifacts
from polisyos.core.contracts.owned_attempt_anchor import SelectedArtifactRef
from polisyos.core.contracts.protected_promotion import (
    ProtectedPromotionRequest,
    ProtectedPromotionScope,
)
from polisyos.runtime.http.services import control_plane_store as control_plane_store_module
from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
from polisyos.runtime.quality import confidence_ledger as confidence_ledger_module
from polisyos.runtime.quality import promotion_permit as promotion_permit_module
from polisyos.runtime.quality import promotion_sequence as promotion_sequence_module
from polisyos.runtime.quality.promotion_permit import (
    N9ProtectedPromotionPermit,
    ProtectedPromotionHead,
    ProtectedPromotionRefusalError,
    _sign_n9_permit,
)
from tests._helpers.protected_promotion import appoint_sandbox_n9


def _make_sandbox(
    tmp_path: Path,
) -> tuple[
    ControlPlaneStore,
    artifacts.FileSystemCAS,
    Any,
    ProtectedPromotionRequest,
]:
    """Build one genuine appointed sandbox action and its selected source."""
    store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite3")
    cas = artifacts.FileSystemCAS(tmp_path / "cas")
    scope = ProtectedPromotionScope(
        tenant_id="admission-test",
        cell_id="isolated-cell",
        subject_id="policy-for-admission-test",
        purpose="sandbox_internal_policy_status_promotion",
    )
    raw_candidate = cas.put_json(
        {"candidate_id": "candidate-for-admission-test"},
        artifacts.ArtifactWriteOptions(
            kind="scientist.policy_candidate",
            media_type="application/json",
        ),
        return_selected_profile=True,
    )
    candidate = SelectedArtifactRef.model_validate(raw_candidate.model_dump())
    requester = "spiffe://polisyos.test/admission-test-requester"
    appointed = appoint_sandbox_n9(
        store=store,
        artifact_store=cas,
        scope=scope,
        candidate_ref=candidate,
        requester_identity=requester,
    )
    request = appointed.port.prepare(
        scope=scope,
        requester_identity=requester,
        attempt_id="protected-admission-test:1",
        candidate_ref=candidate,
    )
    assert request is not None
    return store, cas, appointed, request


def _internal_request(
    store: ControlPlaneStore,
    appointed: Any,
    request: ProtectedPromotionRequest,
) -> tuple[ProtectedPromotionHead, ProtectedPromotionRequest]:
    """Install an internal-purpose head using the appointed test signing key."""
    scope = request.scope.model_copy(update={"purpose": "internal_policy_status_promotion"})
    appointment = appointed.head.appointment.model_copy(update={"scope": scope})
    selected_source = SelectedArtifactRef.model_validate(
        {
            **request.selected_source_ref.model_dump(mode="python"),
            "kind": promotion_permit_module.CANONICAL_PROMOTION_SELECTION_KIND,
        }
    )
    head = store.install_protected_promotion_selection(
        appointment=appointment,
        selected_source_ref=selected_source,
        candidate_ref=request.candidate_ref,
        expected_generation=None,
    )
    internal_request = ProtectedPromotionRequest(
        scope=scope,
        requester_identity=request.requester_identity,
        attempt_id="protected-admission-test:internal",
        expected_predecessor_ref=None,
        candidate_ref=request.candidate_ref,
        selected_source_ref=selected_source,
    )
    return head, internal_request


def _signed_internal_permit(
    appointed: Any, head: ProtectedPromotionHead, request: ProtectedPromotionRequest
) -> N9ProtectedPromotionPermit:
    return _sign_n9_permit(
        request=request,
        head=head,
        signer=appointed.issuer._protected_promotion_signer,
        now=datetime.now(UTC),
    )


def test_internal_n9_issuer_requires_current_execution_before_signing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _cas, appointed, sandbox_request = _make_sandbox(tmp_path)
    head, request = _internal_request(store, appointed, sandbox_request)
    receipt = SimpleNamespace(
        owner_projection=SimpleNamespace(
            design_problem_binding=SimpleNamespace(design_problem_id=request.scope.subject_id),
            candidate_summary=SimpleNamespace(content_hash=str(request.candidate_ref.artifact_id)),
        ),
        consumer_promotable=True,
        promoted=True,
        promotion_lane="production",
        non_promotable_reason=None,
    )

    class _ReceiptModel:
        @classmethod
        def model_validate(cls, _payload: object) -> object:
            return receipt

    monkeypatch.setattr(promotion_sequence_module, "CanonicalPromotionReceipt", _ReceiptModel)
    monkeypatch.setattr(promotion_sequence_module, "read_promotion_selection", lambda *_args: {})
    monkeypatch.setattr(
        promotion_sequence_module,
        "validate_canonical_promotion_receipt",
        lambda *_args, **_kwargs: (),
    )
    calls = 0

    def refuse_currentness() -> None:
        nonlocal calls
        calls += 1
        raise confidence_ledger_module.ConfidenceLedgerError("protected_execution_not_current")

    monkeypatch.setattr(
        promotion_sequence_module, "_require_protected_execution_current", refuse_currentness
    )

    with pytest.raises(
        ProtectedPromotionRefusalError,
        match="confidence_ledger_refused:protected_execution_not_current",
    ):
        appointed.issuer.issue_protected_promotion_permit(request, head=head)

    assert calls == 1


def test_direct_internal_store_launch_is_refused_before_source_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, cas, appointed, sandbox_request = _make_sandbox(tmp_path)
    head, request = _internal_request(store, appointed, sandbox_request)
    permit = _signed_internal_permit(appointed, head, request)
    calls = 0

    def refuse_currentness() -> None:
        nonlocal calls
        calls += 1
        raise confidence_ledger_module.ConfidenceLedgerError("protected_execution_not_current")

    monkeypatch.setattr(
        confidence_ledger_module, "_require_protected_execution_current", refuse_currentness
    )

    with pytest.raises(
        ProtectedPromotionRefusalError,
        match="confidence_ledger_refused:protected_execution_not_current",
    ):
        store.commit_protected_promotion(request, permit=permit, source_store=cas)

    assert calls == 1
    assert store.get_protected_promotion_receipt(request) is None


def test_internal_execution_staleness_at_commit_rolls_back_effect_and_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, cas, appointed, sandbox_request = _make_sandbox(tmp_path)
    head, request = _internal_request(store, appointed, sandbox_request)
    permit = _signed_internal_permit(appointed, head, request)
    calls = 0

    def becomes_stale_at_commit() -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise confidence_ledger_module.ConfidenceLedgerError("protected_execution_not_current")

    monkeypatch.setattr(
        confidence_ledger_module,
        "_require_protected_execution_current",
        becomes_stale_at_commit,
    )
    monkeypatch.setattr(
        control_plane_store_module,
        "read_promotion_selection",
        lambda *_args: {"valid_for_transaction_seam": True},
    )

    with pytest.raises(
        ProtectedPromotionRefusalError,
        match="confidence_ledger_refused:protected_execution_not_current",
    ):
        store.commit_protected_promotion(request, permit=permit, source_store=cas)

    assert calls == 2
    assert store.get_protected_promotion_receipt(request) is None
    assert store.get_protected_promotion_head(request.scope).current_effect_ref is None


def test_sandbox_commit_and_historical_replay_do_not_require_protected_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store, _cas, appointed, request = _make_sandbox(tmp_path)
    calls = 0

    def refuse_if_called() -> None:
        nonlocal calls
        calls += 1
        raise confidence_ledger_module.ConfidenceLedgerError(
            "sandbox_must_not_require_protected_capture"
        )

    monkeypatch.setattr(
        confidence_ledger_module, "_require_protected_execution_current", refuse_if_called
    )
    monkeypatch.setattr(
        promotion_sequence_module, "_require_protected_execution_current", refuse_if_called
    )

    committed = appointed.port(request)
    replayed = appointed.port(request)

    assert committed.status == "committed", committed.reason
    assert replayed.status == "replayed", replayed.reason
    assert replayed.receipt == committed.receipt
    assert calls == 0


def test_controlled_executor_reports_capture_refusal_as_typed_nonzero_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store, _cas, appointed, sandbox_request = _make_sandbox(tmp_path)
    _head, request = _internal_request(store, appointed, sandbox_request)
    monkeypatch.setattr(
        sys,
        "stdin",
        io.TextIOWrapper(io.BytesIO(request.model_dump_json().encode("utf-8"))),
    )
    monkeypatch.setattr(
        confidence_ledger_module,
        "_require_protected_execution_current",
        lambda: (_ for _ in ()).throw(
            confidence_ledger_module.ConfidenceLedgerError("protected_execution_not_current")
        ),
    )

    exit_code = promotion_permit_module.controlled_promotion_main([])
    captured = capsys.readouterr()
    result = promotion_permit_module.ProtectedPromotionResult.model_validate_json(captured.out)

    assert exit_code != 0
    assert result.status == "blocked"
    assert result.reason == "confidence_ledger_refused:protected_execution_not_current"
    assert result.receipt is None


def test_controlled_executor_with_current_capture_does_not_invent_an_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store, _cas, appointed, sandbox_request = _make_sandbox(tmp_path)
    _head, request = _internal_request(store, appointed, sandbox_request)
    monkeypatch.setattr(
        sys,
        "stdin",
        io.TextIOWrapper(io.BytesIO(request.model_dump_json().encode("utf-8"))),
    )
    monkeypatch.setattr(
        confidence_ledger_module, "_require_protected_execution_current", lambda: None
    )

    exit_code = promotion_permit_module.controlled_promotion_main([])
    captured = capsys.readouterr()
    result = promotion_permit_module.ProtectedPromotionResult.model_validate_json(captured.out)

    assert exit_code == 0
    assert result.status == "blocked"
    assert result.reason == "protected_promotion_runtime_owner_not_established"
    assert result.receipt is None


def test_controlled_executor_rejects_malformed_request_without_a_result(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"not-json")))

    exit_code = promotion_permit_module.controlled_promotion_main([])
    captured = capsys.readouterr()

    assert exit_code != 0
    assert captured.out == ""
    assert "protected_promotion_request_invalid" in captured.err


def test_internal_runtime_dispatches_to_child_without_local_issuer_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _cas, appointed, sandbox_request = _make_sandbox(tmp_path)
    _head, request = _internal_request(store, appointed, sandbox_request)
    authority_tool = tmp_path / "tools/authority"
    wheel_directory = tmp_path / "local-wheels"
    monkeypatch.setattr(
        promotion_permit_module,
        "_controlled_authority_configuration",
        lambda: (authority_tool, wheel_directory, 400),
    )
    refusal = promotion_permit_module.ProtectedPromotionResult(
        status="blocked",
        reason="protected_promotion_runtime_owner_not_established",
    )
    calls: list[tuple[list[str], bytes, dict[str, object]]] = []

    class _ChildProcess:
        returncode = 0

        def __init__(self, command: list[str], options: dict[str, object]) -> None:
            self.command = command
            self.options = options

        def communicate(
            self, *, input: bytes | None = None, timeout: float | None = None
        ) -> tuple[bytes, bytes]:
            assert input is not None and timeout is not None
            calls.append((self.command, input, self.options))
            return refusal.model_dump_json().encode("utf-8"), b""

    def start_child(command: list[str], **options: object) -> _ChildProcess:
        return _ChildProcess(command, options)

    monkeypatch.setattr(promotion_permit_module.subprocess, "Popen", start_child)

    def reject_parent_issuer(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("internal promotion must not issue in the parent")

    monkeypatch.setattr(appointed.issuer, "issue_protected_promotion_permit", reject_parent_issuer)

    result = appointed.port(request)

    assert result == refusal
    assert len(calls) == 1
    command, raw_request, options = calls[0]
    assert command == [
        str(authority_tool),
        "--wheel-dir",
        str(wheel_directory),
        "--native-profile",
        "locked-wheel-providers",
        "--local-wheel-read-mib",
        "400",
        "protected-promotion",
    ]
    assert raw_request == request.model_dump_json().encode("utf-8")
    assert options["stdin"] is promotion_permit_module.subprocess.PIPE
    assert options["stderr"] is promotion_permit_module.subprocess.DEVNULL
    assert options["start_new_session"] is True
    assert "control.sqlite3" not in raw_request.decode("utf-8")


def test_internal_runtime_recovers_uncertain_child_commit_and_replays_exact_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, cas, appointed, sandbox_request = _make_sandbox(tmp_path)
    head, request = _internal_request(store, appointed, sandbox_request)
    monkeypatch.setattr(
        promotion_permit_module,
        "_controlled_authority_configuration",
        lambda: (tmp_path / "tools/authority", tmp_path / "local-wheels", 400),
    )
    monkeypatch.setattr(
        confidence_ledger_module, "_require_protected_execution_current", lambda: None
    )
    monkeypatch.setattr(
        control_plane_store_module,
        "read_promotion_selection",
        lambda *_args: {"valid_for_transaction_seam": True},
    )
    calls = 0

    class _UncertainChild:
        returncode = 78

        def communicate(
            self, *, input: bytes | None = None, timeout: float | None = None
        ) -> tuple[bytes, bytes]:
            nonlocal calls
            calls += 1
            assert input == request.model_dump_json().encode("utf-8")
            assert timeout is not None
            permit = _signed_internal_permit(appointed, head, request)
            committed = store.commit_protected_promotion(request, permit=permit, source_store=cas)
            assert committed.status == "committed"
            return b"partial output after commit", b""

    monkeypatch.setattr(
        promotion_permit_module.subprocess,
        "Popen",
        lambda *_args, **_kwargs: _UncertainChild(),
    )

    def reject_parent_issuer(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("internal promotion must not issue in the parent")

    monkeypatch.setattr(appointed.issuer, "issue_protected_promotion_permit", reject_parent_issuer)

    first = appointed.port(request)
    retry = appointed.port(request)

    assert first.status == "replayed"
    assert first.receipt is not None and first.receipt.request == request
    assert retry.status == "replayed"
    assert retry.receipt == first.receipt
    assert calls == 1


def test_internal_runtime_rejects_child_success_without_exact_store_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _cas, appointed, sandbox_request = _make_sandbox(tmp_path)
    _head, request = _internal_request(store, appointed, sandbox_request)
    sandbox_receipt = appointed.port(sandbox_request).receipt
    assert sandbox_receipt is not None
    reported_success = promotion_permit_module.ProtectedPromotionResult(
        status="committed",
        reason="protected_promotion_committed",
        receipt=sandbox_receipt,
    )
    monkeypatch.setattr(
        promotion_permit_module,
        "_controlled_authority_configuration",
        lambda: (tmp_path / "tools/authority", tmp_path / "local-wheels", 400),
    )

    class _ChildProcess:
        returncode = 0

        def communicate(
            self, *, input: bytes | None = None, timeout: float | None = None
        ) -> tuple[bytes, bytes]:
            assert input == request.model_dump_json().encode("utf-8")
            assert timeout is not None
            return reported_success.model_dump_json().encode("utf-8"), b""

    monkeypatch.setattr(
        promotion_permit_module.subprocess,
        "Popen",
        lambda *_args, **_kwargs: _ChildProcess(),
    )

    result = appointed.port(request)

    assert result.status == "blocked"
    assert result.reason == "protected_promotion_child_receipt_not_confirmed"
    assert result.receipt is None


def test_internal_runtime_reaps_child_after_communication_oserror_before_receipt_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, cas, appointed, sandbox_request = _make_sandbox(tmp_path)
    head, request = _internal_request(store, appointed, sandbox_request)
    monkeypatch.setattr(
        promotion_permit_module,
        "_controlled_authority_configuration",
        lambda: (tmp_path / "tools/authority", tmp_path / "local-wheels", 400),
    )
    monkeypatch.setattr(
        confidence_ledger_module, "_require_protected_execution_current", lambda: None
    )
    monkeypatch.setattr(
        control_plane_store_module,
        "read_promotion_selection",
        lambda *_args: {"valid_for_transaction_seam": True},
    )
    events: list[str] = []
    kill_signals: list[int] = []

    class _BrokenPipeChild:
        pid = 43210
        returncode: int | None = None
        reaped = False

        def communicate(
            self, *, input: bytes | None = None, timeout: float | None = None
        ) -> tuple[bytes, bytes]:
            assert input == request.model_dump_json().encode("utf-8")
            assert timeout is not None
            permit = _signed_internal_permit(appointed, head, request)
            committed = store.commit_protected_promotion(request, permit=permit, source_store=cas)
            assert committed.status == "committed"
            raise BrokenPipeError("authority child closed its response pipe")

        def wait(self, *, timeout: float | None = None) -> int:
            assert timeout is not None
            self.reaped = True
            self.returncode = 78
            events.append("reaped")
            return self.returncode

    process = _BrokenPipeChild()
    monkeypatch.setattr(
        promotion_permit_module.subprocess,
        "Popen",
        lambda *_args, **_kwargs: process,
    )
    monkeypatch.setattr(
        promotion_permit_module.os,
        "killpg",
        lambda _pid, signum: (events.append("stopped"), kill_signals.append(signum)),
    )
    original_get_receipt = appointed.port.get_receipt

    def observe_receipt(request_to_check: ProtectedPromotionRequest):
        events.append("receipt_read")
        return original_get_receipt(request_to_check)

    monkeypatch.setattr(appointed.port, "get_receipt", observe_receipt)

    result = appointed.port(request)

    assert process.reaped is True
    assert kill_signals == [promotion_permit_module.signal.SIGTERM]
    assert events == ["receipt_read", "stopped", "reaped", "receipt_read"]
    assert result.status == "replayed"
    assert result.receipt is not None and result.receipt.request == request


def test_internal_request_too_large_for_fixed_stdin_is_rejected_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _cas, appointed, sandbox_request = _make_sandbox(tmp_path)
    _head, request = _internal_request(store, appointed, sandbox_request)
    monkeypatch.setattr(
        ProtectedPromotionRequest,
        "model_dump_json",
        lambda _self: "x" * (promotion_permit_module._CONTROLLED_PROMOTION_MAX_REQUEST_BYTES + 1),
    )
    configuration_calls = 0
    process_launches = 0

    def no_configuration() -> tuple[Path, Path, int]:
        nonlocal configuration_calls
        configuration_calls += 1
        raise AssertionError("oversized input must be rejected before host setup")

    def no_launch(*_args: object, **_kwargs: object) -> None:
        nonlocal process_launches
        process_launches += 1
        raise AssertionError("oversized input must be rejected before launch")

    monkeypatch.setattr(
        promotion_permit_module, "_controlled_authority_configuration", no_configuration
    )
    monkeypatch.setattr(promotion_permit_module.subprocess, "Popen", no_launch)

    result = appointed.port(request)

    assert result.status == "blocked"
    assert result.reason == "protected_promotion_request_size_invalid"
    assert configuration_calls == 0
    assert process_launches == 0
