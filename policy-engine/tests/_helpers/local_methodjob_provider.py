"""Separate-process calculator and account journal for local MethodJob tests."""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

from polisyos.core.artifacts import FileSystemCAS
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.scientist.compute.job_spec import JobKey, JobSpec
from polisyos.scientist.compute.runner import run_job
from polisyos.scientist.methods.autotune.methodjob_provider import (
    LocalMethodJobProvider,
    LocalMethodJobProviderProfile,
    MethodJobProviderCall,
    MethodJobProviderCharge,
    SignedMethodJobProviderCharge,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

_WAIT_SECONDS = 90


def _write_json(path: Path, payload: dict[str, object]) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
    with temporary.open("x", encoding="utf-8") as handle:
        json.dump(payload, handle, allow_nan=False)
    os.replace(temporary, path)


def wait_for_local_provider(
    predicate: Callable[[], bool], *, what: str, timeout_s: float = _WAIT_SECONDS
) -> None:
    """Wait for a bounded fixture handshake using real filesystem/process state."""
    until = time.monotonic() + timeout_s
    while not predicate():
        if time.monotonic() >= until:
            raise TimeoutError(f"local MethodJob fixture did not reach {what}")
        time.sleep(0.025)


@dataclass(frozen=True)
class FixtureMethodJobProvider:
    """Connect the worker to a separate calculator via local requests and read-only receipts."""

    root: Path
    profile: LocalMethodJobProviderProfile
    credential: str = "test-key-1"
    connector: str = "local-calculator"
    receipt_view: Literal["exact", "missing", "changed", "changed_digest"] = "exact"
    # The provider can retain the charge after its readback window ends.
    receipt_retention_ns: int | None = None

    def port(self) -> LocalMethodJobProvider:
        """Select the owned transport and receipt verifier for the configured runtime."""
        return LocalMethodJobProvider(self.profile, self.execute, self.receipt_for)

    def execute(
        self, call: MethodJobProviderCall, spec: JobSpec, state: Mapping[str, object]
    ) -> SignedMethodJobProviderCharge:
        """Send a physical operation request and wait for that delivery's acknowledgement."""
        delivery = uuid.uuid4().hex
        _write_json(
            self.root / "requests" / f"{delivery}.json",
            {
                "call": call.model_dump(mode="json"),
                "spec": spec.model_dump(mode="json"),
                "state": dict(state),
                "credential": self.credential,
                "connector": self.connector,
            },
        )
        ack = self.root / "replies" / f"{delivery}.json"
        wait_for_local_provider(ack.is_file, what="provider acknowledgement")
        reply = json.loads(ack.read_text(encoding="utf-8"))
        if "error" in reply:
            raise RuntimeError(reply["error"])
        return SignedMethodJobProviderCharge.model_validate_json(json.dumps(reply["receipt"]))

    def receipt_for(self, call: MethodJobProviderCall) -> SignedMethodJobProviderCharge | None:
        """Reopen provider-owned accounting without sending a new compute operation."""
        if self.receipt_view == "missing":
            return None
        with closing(
            sqlite3.connect(f"{(self.root / 'account.sqlite3').as_uri()}?mode=ro", uri=True)
        ) as conn:
            selected = conn.execute(
                "SELECT receipt, issued_ns FROM charges WHERE account_id = ? AND event_id = ?",
                (self.profile.account_id, call.event_id),
            ).fetchone()
        if selected is None:
            return None
        if (
            self.receipt_retention_ns is not None
            and time.time_ns() >= selected[1] + self.receipt_retention_ns
        ):
            return None
        receipt = SignedMethodJobProviderCharge.model_validate_json(selected[0])
        if self.receipt_view in {"changed", "changed_digest"}:
            field = "attempt" if self.receipt_view == "changed" else "digest"
            return SignedMethodJobProviderCharge.model_validate_json(
                (self.root / f"wrong-{field}-receipt.json").read_bytes()
            )
        return receipt


def serve_fixture_compute_account(
    *,
    root: Path,
    cas_root: Path,
    tenant_id: str,
    cell_id: str,
    profile: LocalMethodJobProviderProfile,
    key: Ed25519PrivateKey,
    account_limit: Decimal,
    hold_first_ack: bool,
    expected_charge: Decimal | None = None,
    credentials: frozenset[str] = frozenset({"test-key-1", "test-key-2"}),
    initial_delivery_count: int = 1,
) -> None:
    """Own physical work, exact account cap, and signed journal commits in one process."""
    (root / "requests").mkdir()
    (root / "replies").mkdir()
    database = root / "account.sqlite3"

    def scoped_store(path: Path) -> FileSystemCAS:
        return FileSystemCAS(path, tenant_id=tenant_id, cell_id=cell_id, ownership_enforced=True)

    with closing(sqlite3.connect(database)) as conn:
        conn.execute("PRAGMA synchronous=FULL")
        conn.executescript(
            """
            CREATE TABLE account (id TEXT PRIMARY KEY, limit_usd TEXT NOT NULL);
            CREATE TABLE charges (
                account_id TEXT NOT NULL, event_id TEXT NOT NULL,
                amount_usd TEXT NOT NULL, receipt TEXT NOT NULL, issued_ns INTEGER NOT NULL,
                PRIMARY KEY(account_id, event_id)
            );
            CREATE TABLE executions (
                account_id TEXT NOT NULL, event_id TEXT NOT NULL, started_ns INTEGER NOT NULL,
                PRIMARY KEY(account_id, event_id)
            );
            CREATE TABLE deliveries (
                delivery TEXT PRIMARY KEY, credential TEXT NOT NULL, connector TEXT NOT NULL,
                event_id TEXT NOT NULL, outcome TEXT NOT NULL
            );
            """
        )
        conn.execute("INSERT INTO account VALUES (?, ?)", (profile.account_id, str(account_limit)))
        conn.commit()
        (root / "ready").touch()
        initial_deliveries_seen = False
        while not (root / "stop").exists():
            pending = sorted((root / "requests").glob("*.json"))
            if not initial_deliveries_seen and len(pending) < initial_delivery_count:
                time.sleep(0.025)
                continue
            initial_deliveries_seen = True
            for file in pending:
                with conn:
                    if conn.execute(
                        "SELECT 1 FROM deliveries WHERE delivery = ?", (file.stem,)
                    ).fetchone():
                        continue
                    row = json.loads(file.read_text(encoding="utf-8"))
                    call = MethodJobProviderCall.model_validate_json(json.dumps(row["call"]))
                    spec = JobSpec.model_validate(row["spec"])
                    charged = conn.execute(
                        "SELECT receipt FROM charges WHERE account_id = ? AND event_id = ?",
                        (profile.account_id, call.event_id),
                    ).fetchone()
                    if (
                        call.profile_sha256 != profile.sha256
                        or call.method_job_key != JobKey.from_spec(spec).value
                        or row["credential"] not in credentials
                        or (expected_charge is not None and call.charge_usd != expected_charge)
                    ):
                        reply = {"error": "provider_request_not_admitted"}
                        outcome = "refused"
                    elif charged is not None:
                        previous = SignedMethodJobProviderCharge.model_validate_json(charged[0])
                        if previous.charge.call == call:
                            reply = {"receipt": previous.model_dump(mode="json")}
                            outcome = "replay"
                        else:
                            reply = {"error": "provider_request_conflict"}
                            outcome = "refused"
                    elif (
                        sum(
                            (
                                Decimal(item[0])
                                for item in conn.execute(
                                    "SELECT amount_usd FROM charges WHERE account_id = ?",
                                    (profile.account_id,),
                                )
                            ),
                            Decimal(0),
                        )
                        + call.charge_usd
                        > account_limit
                    ):
                        reply = {"error": "provider_account_limit"}
                        outcome = "budget_refused"
                    else:
                        conn.execute(
                            "INSERT INTO executions VALUES (?, ?, ?)",
                            (profile.account_id, call.event_id, time.monotonic_ns()),
                        )
                        actual = run_job(
                            spec,
                            cas_root=cas_root,
                            method_state=row["state"],
                            store_factory=scoped_store,
                            capture_dispatch_binding=True,
                        )
                        assert not actual.issues
                        assert actual.method_result_ref is not None
                        assert actual.method_evidence_ref is not None
                        charge = MethodJobProviderCharge(
                            call=call,
                            transaction_id=uuid.uuid4().hex,
                            method_result_ref=SelectedArtifactRef.model_validate(
                                actual.method_result_ref.model_dump(mode="python"), strict=True
                            ),
                            method_evidence_ref=SelectedArtifactRef.model_validate(
                                actual.method_evidence_ref.model_dump(mode="python"), strict=True
                            ),
                            warnings=tuple(actual.warnings),
                        )
                        signed = SignedMethodJobProviderCharge(
                            charge=charge, signature=key.sign(charge.signature_payload()).hex()
                        )
                        conn.execute(
                            "INSERT INTO charges VALUES (?, ?, ?, ?, ?)",
                            (
                                profile.account_id,
                                call.event_id,
                                str(call.charge_usd),
                                signed.model_dump_json(),
                                time.time_ns(),
                            ),
                        )
                        reply = {"receipt": signed.model_dump(mode="json")}
                        outcome = "charged"
                    conn.execute(
                        "INSERT INTO deliveries VALUES (?, ?, ?, ?, ?)",
                        (file.stem, row["credential"], row["connector"], call.event_id, outcome),
                    )
                if hold_first_ack and outcome == "charged":
                    hold_first_ack = False
                    digest = charge.call.request_digest
                    other_digest = ("0" if digest[0] != "0" else "1") + digest[1:]
                    for field, change in (
                        ("attempt", {"control_job_attempt": charge.call.control_job_attempt + 1}),
                        ("digest", {"request_digest": other_digest}),
                    ):
                        altered = charge.model_copy(
                            update={"call": charge.call.model_copy(update=change)}
                        )
                        substitute = SignedMethodJobProviderCharge(
                            charge=altered,
                            signature=key.sign(altered.signature_payload()).hex(),
                        )
                        _write_json(
                            root / f"wrong-{field}-receipt.json", substitute.model_dump(mode="json")
                        )
                    _write_json(root / "committed-before-ack.json", {"event_id": call.event_id})
                    continue
                _write_json(root / "replies" / file.name, reply)
            time.sleep(0.025)
