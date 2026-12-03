"""Independently reconcile native calculator executions against one local account."""

from __future__ import annotations

import hashlib
import multiprocessing
import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from polisyos.core.artifacts import FileSystemCAS
from polisyos.scientist.compute.job_spec import JobKey
from polisyos.scientist.methods.autotune.methodjob_provider import (
    LocalMethodJobProviderProfile,
    MethodJobProviderCall,
)
from tests._helpers.local_methodjob_provider import (
    FixtureMethodJobProvider,
    serve_fixture_compute_account,
    wait_for_local_provider,
)
from tests.integration.runtime.http.test_nl_paid_methodjob_cost_report import (
    _method_inputs,
    _S05LocalScoreMethod,
)

if TYPE_CHECKING:
    from pathlib import Path

_TENANT = "local-account-tenant"
_CELL = "local-account-cell"
_CHARGE = Decimal("0.125")


def _run_account(
    root: Path, cas_root: Path, profile: LocalMethodJobProviderProfile, signer_bytes: bytes
) -> None:
    from polisyos.foundry.methods import MethodRegistry

    MethodRegistry.get_instance().register(_S05LocalScoreMethod, override=True)
    serve_fixture_compute_account(
        root=root,
        cas_root=cas_root,
        tenant_id=_TENANT,
        cell_id=_CELL,
        profile=profile,
        key=Ed25519PrivateKey.from_private_bytes(signer_bytes),
        account_limit=2 * _CHARGE,
        hold_first_ack=False,
    )


def test_local_calculator_reconciles_physical_calls_and_shared_cap(tmp_path: Path) -> None:
    """An extra execution costs money, while exact replay and cap refusal do not."""
    cas_root = tmp_path / "cas"
    account_root = tmp_path / "provider"
    account_root.mkdir()
    cas = FileSystemCAS(cas_root, tenant_id=_TENANT, cell_id=_CELL, ownership_enforced=True)
    prepared, _ = _method_inputs(cas, tenant_id=_TENANT, cell_id=_CELL)
    spec = prepared["spec"]
    state = prepared["method_state"]
    key = Ed25519PrivateKey.generate()
    profile = LocalMethodJobProviderProfile(
        provider_id="local-fenced-calculator",
        account_id="local-shared-account",
        verification_key=key.public_key().public_bytes_raw().hex(),
    )

    def call(ordinal: int) -> MethodJobProviderCall:
        event_id = f"local-account-operation:{ordinal}"
        return MethodJobProviderCall(
            profile_sha256=profile.sha256,
            event_id=event_id,
            request_digest=hashlib.sha256(event_id.encode()).hexdigest(),
            method_job_key=JobKey.from_spec(spec).value,
            control_job_attempt=1,
            charge_usd=_CHARGE,
        )

    owner = FixtureMethodJobProvider(account_root, profile)
    rotated = FixtureMethodJobProvider(
        account_root, profile, credential="test-key-2", connector="alternate-local-calculator"
    )
    worker = multiprocessing.get_context("spawn").Process(
        target=_run_account, args=(account_root, cas_root, profile, key.private_bytes_raw())
    )
    worker.start()
    try:
        wait_for_local_provider((account_root / "ready").is_file, what="shared account ready")
        first = owner.execute(call(1), spec, state)
        first.require_verified(profile, call(1))
        assert rotated.receipt_for(call(1)) == first
        with ThreadPoolExecutor(max_workers=2) as deliveries:
            replay = deliveries.submit(rotated.execute, call(1), spec, state)
            fresh = deliveries.submit(rotated.execute, call(2), spec, state)
            assert replay.result() == first
            second = fresh.result()
        second.require_verified(profile, call(2))
        assert first.charge.transaction_id != second.charge.transaction_id
        with pytest.raises(RuntimeError, match="provider_account_limit"):
            rotated.execute(call(3), spec, state)
        assert owner.receipt_for(call(3)) is None
    finally:
        (account_root / "stop").touch()
        worker.join(timeout=8)
        if worker.is_alive():
            worker.kill()
            worker.join(timeout=8)
    assert worker.exitcode == 0

    ledger = account_root / "account.sqlite3"
    with closing(sqlite3.connect(f"{ledger.as_uri()}?mode=ro", uri=True)) as reader:
        executions = reader.execute("SELECT account_id, event_id FROM executions").fetchall()
        charges = reader.execute("SELECT account_id, amount_usd FROM charges").fetchall()
        attempts = reader.execute(
            "SELECT credential, connector, outcome FROM deliveries"
        ).fetchall()
    assert sorted(executions) == [(profile.account_id, call(i).event_id) for i in (1, 2)]
    assert charges == [(profile.account_id, str(_CHARGE))] * 2
    assert Counter(attempt[2] for attempt in attempts) == {
        "charged": 2,
        "replay": 1,
        "budget_refused": 1,
    }
    assert ("test-key-2", "alternate-local-calculator", "budget_refused") in attempts
