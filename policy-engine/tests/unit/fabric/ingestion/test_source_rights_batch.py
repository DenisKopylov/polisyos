"""One source-rights transaction covers every source in a composed read."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import polisyos.fabric.ingestion.source_rights as source_rights_module
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseRevocation,
    SourceAccessRefusal,
    SourceUseRevocation,
)
from tests.unit.fabric.ingestion.test_source_rights import _grant, _issue, _journal, _material


def test_multi_source_admission_holds_all_grants_and_rechecks_every_request(tmp_path: Path) -> None:
    holder, recipient, scope, key, _, _ = _material()
    rights = _journal(tmp_path / "rights.sqlite3", holder, key)
    first = _grant(
        grant_id="first", holder=holder, recipient=recipient, effects=("read", "release")
    )
    second = _grant(
        grant_id="second", holder=holder, recipient=recipient, effects=("read", "release")
    )
    _issue(rights, first, key)
    second_hash = _issue(rights, second, key)
    revocation = SourceUseRevocation(
        grant_id=second.grant_id,
        grant_event_sha256=second_hash,
        holder=holder,
        rights_revision=2,
        reason="holder_withdrew_second_source",
        issued_at=datetime.now(UTC),
    )
    signed = SignedSourceUseRevocation(
        revocation=revocation, signature=key.sign(revocation.signature_payload()).hex()
    )
    started, finished = threading.Event(), threading.Event()
    errors: list[BaseException] = []

    def revoke_second() -> None:
        started.set()
        try:
            rights.revoke(signed)
        except BaseException as error:
            errors.append(error)
        finally:
            finished.set()

    thread = threading.Thread(target=revoke_second)
    with rights.admit_many(scope, (first, second), ("read", "release")) as heads:
        assert tuple(head.grant.grant_id for head in heads) == ("first", "second")
        thread.start()
        assert started.wait(2)
        assert not finished.wait(0.1)
    thread.join(timeout=5)
    assert finished.is_set() and not thread.is_alive() and not errors
    with pytest.raises(SourceAccessRefusal, match="source_grant_revoked"):
        with rights.admit_many(scope, (first, second), ("read", "release")):
            pytest.fail("a revoked source cannot be partly admitted")
    with rights.admit_many(scope, (first,), ("read", "release")) as heads:
        assert heads[0].grant.grant_id == "first"
    wrong = first.model_copy(update={"audience": "another-audience"})
    with pytest.raises(SourceAccessRefusal, match="source_grant_request_mismatch"):
        with rights.admit_many(scope, (first, wrong), ("read", "release")):
            pytest.fail("each exact request must match its own grant")


def test_multi_source_admission_refuses_expiry_during_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    holder, recipient, scope, key, _, _ = _material()
    rights = _journal(tmp_path / "rights.sqlite3", holder, key)
    grant = _grant(grant_id="expires", holder=holder, recipient=recipient, effects=("read",))
    _issue(rights, grant, key)

    class ControlledDatetime(datetime):
        current = datetime.now(UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(source_rights_module, "datetime", ControlledDatetime)
    with pytest.raises(SourceAccessRefusal, match="source_grant_expired"):
        with rights.admit_many(scope, (grant,), ("read",)):
            ControlledDatetime.current = grant.expires_at + timedelta(seconds=1)


def test_single_source_admission_rechecks_expiry_and_allows_current_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    holder, recipient, scope, key, _, _ = _material()
    rights = _journal(tmp_path / "rights.sqlite3", holder, key)
    grant = _grant(grant_id="single-expires", holder=holder, recipient=recipient, effects=("read",))
    _issue(rights, grant, key)

    class ControlledDatetime(datetime):
        current = datetime.now(UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(source_rights_module, "datetime", ControlledDatetime)
    with rights.admit(scope, grant, ("read",)) as head:
        assert head.status == "current"

    with pytest.raises(SourceAccessRefusal, match="source_grant_expired"):
        with rights.admit(scope, grant, ("read",)):
            ControlledDatetime.current = grant.expires_at + timedelta(seconds=1)


def test_multi_source_admission_rechecks_mixed_grants_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    holder, recipient, scope, key, _, _ = _material()
    rights = _journal(tmp_path / "rights.sqlite3", holder, key)
    first = _grant(grant_id="long-lived", holder=holder, recipient=recipient, effects=("read",))
    current = datetime.now(UTC)
    second = _grant(
        grant_id="short-lived", holder=holder, recipient=recipient, effects=("read",)
    ).model_copy(update={"expires_at": current + timedelta(seconds=30)})
    _issue(rights, first, key)
    _issue(rights, second, key)

    class ControlledDatetime(datetime):
        current = datetime.now(UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(source_rights_module, "datetime", ControlledDatetime)
    audit = tmp_path / "rights.access.jsonl"
    with pytest.raises(SourceAccessRefusal, match="source_grant_expired"):
        with rights.admit_many(scope, (second, first), ("read",)):
            ControlledDatetime.current = second.expires_at + timedelta(seconds=1)

    denied = json.loads(audit.read_text().splitlines()[-1])
    assert denied["denied_reason"] == "source_grant_expired"
    assert denied["metadata"]["grant_id"] == second.grant_id
    assert rights.current_head(first.grant_id).status == "current"

    missing = second.model_copy(update={"grant_id": "never-issued"})
    with pytest.raises(SourceAccessRefusal, match="source_grant_unknown"):
        with rights.admit_many(scope, (first, missing), ("read",)):
            pytest.fail("missing grant entered the effect")
    denied = json.loads(audit.read_text().splitlines()[-1])
    assert denied["table"] == "unverified_source"
    assert denied["metadata"]["grant_id"] is None
    assert denied["metadata"]["grant_event_sha256"] is None
