"""Exercise exact institution evidence, source coverage, and replay through the CLI."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from _helpers.candidate_mechanism_registry import district_funding_action, district_funding_policy
from _helpers.institutional_event_intake import (
    EVENT_FIXTURE_START,
    InstitutionalIntakeFixture,
)
from pydantic import BaseModel

from polisyos.core.artifacts import (
    FileSystemCAS,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.fabric.docs import DocSourceSpec, DocumentTransport, persist_http_document
from polisyos.runtime.quality.institutional_event_intake import (
    InstitutionalCorrection,
    InstitutionalEventIntakeRead,
    InstitutionalEventScope,
    InstitutionalEvidenceEvent,
    InstitutionalExecution,
    InstitutionalHarmSignal,
    InstitutionalIntent,
    InstitutionalOutcome,
    InstitutionalWithdrawal,
    execute_institutional_event_intake,
    persist_institutional_evidence_event,
    read_institutional_event_intake,
)

if TYPE_CHECKING:
    from datetime import datetime

    from polisyos.core.artifacts import ArtifactRef
    from polisyos.runtime.quality.institutional_event_intake import InstitutionalEventTrust

ROOT = Path(__file__).resolve().parents[3]


def _scope(store: FileSystemCAS) -> InstitutionalEventScope:
    policy = district_funding_policy(
        "district_deployment_v1", district_funding_action("serve_residents")
    )
    ref = store.put_json(
        policy.model_dump(mode="json"),
        PutOptions(
            kind="ir.policy_spec",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.PolicySpec", version="1.0"),
        ),
        return_selected_profile=True,
    )
    return InstitutionalEventScope(
        tenant_id="test-local",
        cell_id="test-north",
        case_id="district-access",
        policy_ref=ref,
        action_id="serve_residents",
        jurisdiction="TEST",
        territory="north",
        population="residents",
        purpose="institutional-evidence",
        recipient="district-reviewer",
    )


def _time(hours: int) -> datetime:
    return EVENT_FIXTURE_START + timedelta(hours=hours)


def _transport_only(store: FileSystemCAS, evidence_dir: Path) -> ArtifactRef:
    content = b"Delivery status: accepted by institutional transfer endpoint."
    endpoint = "https://test-institution.invalid/delivery/44"
    source = DocSourceSpec(
        canonical_url=endpoint,
        license="controlled-test-use",
        retrieved_at=_time(6),
        source_type="private_institutional_receipt",
        title="Transport acceptance only",
    )
    result = persist_http_document(
        cas=store,
        fact_log_root=evidence_dir / "fabric-transport-ledger",
        source=source,
        mime="text/plain",
        raw_bytes=content,
        transport=DocumentTransport(
            requested_url=endpoint,
            final_url=endpoint,
            redirect_chain=(),
            status_code=200,
            content_type="text/plain",
            retrieved_at=_time(6),
            byte_size=len(content),
            max_bytes=4096,
        ),
        attempt="control_delivery_44",
    )
    return result.representation_ref


def _cli(
    evidence_dir: Path,
    stem: str,
    option: str,
    payload: BaseModel,
    trust: InstitutionalEventTrust,
) -> InstitutionalEventIntakeRead:
    selected = evidence_dir / f"{stem}-input.json"
    selected.write_text(payload.model_dump_json(indent=2) + "\n")
    trust_path = evidence_dir / f"{stem}-trust.json"
    trust_path.write_text(trust.model_dump_json(indent=2) + "\n")
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{ROOT / 'src'}:{ROOT}"
    process = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            "review-institutional-events",
            option,
            str(selected),
            "--trust",
            str(trust_path),
            "--cas-root",
            str(evidence_dir / "cas"),
        ],
        check=False,
        capture_output=True,
        env=env,
        cwd=ROOT,
        timeout=180,
    )
    (evidence_dir / f"{stem}-stdout.json").write_bytes(process.stdout)
    (evidence_dir / f"{stem}-stderr.log").write_bytes(process.stderr)
    assert process.returncode == 0, process.stderr.decode()
    return InstitutionalEventIntakeRead.model_validate_json(process.stdout)


def _outcomes(result: InstitutionalEventIntakeRead) -> list[tuple[str, Decimal, int]]:
    return [
        (record.event.source_id, record.fact.value, record.fact.denominator)
        for record in result.active_events
        if isinstance(record.fact, InstitutionalOutcome)
    ]


def test_repeated_intake_reuses_the_same_cas_result(tmp_path: Path) -> None:
    """Replaying the same signed source cut preserves one result and one event."""
    store = FileSystemCAS(tmp_path / "cas")
    source = InstitutionalIntakeFixture(store, _scope(store))
    issuer = source.add_source("city-authority", permissions=("intent",))
    event_ref = issuer.record(InstitutionalIntent(intent_code="publish-service"), received_at=_time(1))
    issuer.seal(_time(8))
    request = source.request(_time(8))
    trust = source.trust()

    first_ref = execute_institutional_event_intake(store, request, trust=trust)
    repeated_ref = execute_institutional_event_intake(store, request, trust=trust)
    first = read_institutional_event_intake(store, first_ref, trust=trust)
    repeated = read_institutional_event_intake(store, repeated_ref, trust=trust)

    assert (repeated_ref.artifact_id, repeated_ref.manifest_profile_sha256) == (
        first_ref.artifact_id,
        first_ref.manifest_profile_sha256,
    )
    assert repeated == first
    assert [row.event_ref for row in repeated.events] == [event_ref]
    assert [row.event_ref for row in repeated.active_events] == [event_ref]


def test_verified_harm_signal_is_admitted_and_unsigned_signal_stays_warning_only(
    tmp_path: Path,
) -> None:
    """A signed signal is evidence; unsigned signal content remains a scoped warning."""
    store = FileSystemCAS(tmp_path / "cas")
    scope = _scope(store)
    source = InstitutionalIntakeFixture(store, scope)
    verified = source.add_source(
        "health-authority",
        permissions=("harm_signal",),
        harm_review_owner_id="district-safety-reviewer",
    )
    verified_ref = verified.record(
        InstitutionalHarmSignal(
            signal_id="signal-17",
            severity="serious",
            concern_code="adverse-event-cluster",
            response_owner_id="district-safety-reviewer",
            review_by=_time(6),
        ),
        received_at=_time(1),
    )
    unverified = source.add_source("unverified-reporter", permissions=("harm_signal",))
    unverified_body = InstitutionalEvidenceEvent(
        source_id=unverified.source_id,
        issuer_id=unverified.issuer.identity,
        sequence=1,
        scope=scope,
        appointment_ref=unverified.appointment_ref,
        issued_at=_time(2),
        received_at=_time(2),
        effective_at=_time(2),
        fact=InstitutionalHarmSignal(
            signal_id="unverified-claim-9",
            severity="critical",
            concern_code="urgent-injury-report",
            response_owner_id="unverified-owner",
            review_by=_time(5),
        ),
    )
    unsigned_ref = persist_institutional_evidence_event(store, unverified_body)
    unverified.stage(unsigned_ref, _time(2))
    misassigned = source.add_source("misassigned-reporter", permissions=("harm_signal",))
    misassigned_ref = misassigned.record(
        InstitutionalHarmSignal(
            signal_id="wrong-owner-signal",
            severity="serious",
            concern_code="unassigned-review-owner",
            response_owner_id="attacker-selected-owner",
            review_by=_time(6),
        ),
        received_at=_time(3),
    )
    for emitter in (verified, unverified, misassigned):
        emitter.seal(_time(8))

    result_ref = execute_institutional_event_intake(
        store, source.request(_time(8)), trust=source.trust()
    )
    result = read_institutional_event_intake(store, result_ref, trust=source.trust())

    admitted = [row for row in result.active_events if isinstance(row.fact, InstitutionalHarmSignal)]
    assert [row.event_ref for row in admitted] == [verified_ref]
    assert admitted[0].event.scope.policy_ref == scope.policy_ref
    unsigned_refusal = next(row for row in result.refused if row.event_ref == unsigned_ref)
    assert unsigned_refusal.reason == "institutional_event_signature_unverified"
    assert unsigned_refusal.received_at == _time(2)
    assert unsigned_refusal.candidate_kind == "unverified_harm_signal"
    assert unsigned_refusal.declared_response_owner_id == "unverified-owner"
    assert unsigned_refusal.declared_review_by == _time(5)
    owner_refusal = next(row for row in result.refused if row.event_ref == misassigned_ref)
    assert owner_refusal.reason == "institutional_harm_response_owner_unestablished"
    assert owner_refusal.declared_response_owner_id == "attacker-selected-owner"
    assert owner_refusal.candidate_kind == "unverified_harm_signal"
    assert result.transition_status == "limited"


def test_v1_event_replay_keeps_legacy_outcome_historical_and_unversioned(tmp_path: Path) -> None:
    """The new event schema reads old CAS content without inventing its metric version."""
    store = FileSystemCAS(tmp_path / "cas")
    source = InstitutionalIntakeFixture(store, _scope(store))
    emitter = source.add_source("legacy-city", permissions=("act", "execution", "outcome"))
    act_ref = emitter.record(emitter.act(_time(1)), received_at=_time(1))
    execution_ref = emitter.record(
        InstitutionalExecution(operation_code="serve-counter", units=2, act_ref=act_ref),
        received_at=_time(2),
    )
    legacy_event = InstitutionalEvidenceEvent(
        source_id=emitter.source_id,
        issuer_id=emitter.issuer.identity,
        sequence=3,
        scope=emitter.scope,
        appointment_ref=emitter.appointment_ref,
        issued_at=_time(4),
        received_at=_time(4),
        effective_at=_time(4),
        fact=InstitutionalOutcome(
            metric_id="served-residents",
            value=Decimal("1"),
            unit="people",
            denominator=2,
            measured_at=_time(3),
            execution_ref=execution_ref,
        ),
    )
    legacy_ref = store.put_json(
        legacy_event.model_dump(mode="json", exclude_none=True),
        PutOptions(
            kind="runtime.quality.institutional_evidence_event",
            media_type="application/json",
            schema=SchemaInfo(name="runtime.quality.institutional_evidence_event", version="1.0"),
            producer=ProducerInfo(
                component="polisyos.runtime.quality.institutional_event_intake", version="1.0"
            ),
            inputs=[
                input_ref_from_artifact_ref(emitter.scope.policy_ref, role="policy_revision"),
                input_ref_from_artifact_ref(emitter.appointment_ref, role="appointment"),
                input_ref_from_artifact_ref(execution_ref, role="observed_execution"),
            ],
        ),
        return_selected_profile=True,
    )
    legacy_ref = emitter.issuer.sign(store, legacy_ref)
    emitter.stage(legacy_ref, _time(4))
    emitter.seal(_time(8))
    trust = source.trust()
    request = source.request(_time(8))

    result_ref = execute_institutional_event_intake(store, request, trust=trust)
    result = read_institutional_event_intake(store, result_ref, trust=trust)
    outcome = next(row.fact for row in result.active_events if row.event_ref == legacy_ref)

    assert isinstance(outcome, InstitutionalOutcome)
    assert outcome.definition_version is None
    assert read_institutional_event_intake(store, result_ref, trust=trust) == result


def test_two_issuers_scope_execution_and_replay_late_outcome(tmp_path: Path) -> None:
    """Independent finite records distinguish actual execution from carrier and claims."""
    store = FileSystemCAS(tmp_path / "cas")
    source = InstitutionalIntakeFixture(store, _scope(store))
    city = source.add_source(
        "city-authority", permissions=("intent", "act", "execution", "withdrawal")
    )
    city.record(InstitutionalIntent(intent_code="provide-service"), received_at=_time(1))
    act = city.record(
        city.act(_time(2), norm_id="local-ordinance", provision_id="permit.stage"),
        received_at=_time(2),
    )
    actual = city.record(
        InstitutionalExecution(operation_code="serve-counter", units=12, act_ref=act),
        received_at=_time(3),
    )
    city.seal(_time(8), window_id="city-first-observation")

    single = _cli(tmp_path, "city-only", "--request", source.request(_time(8)), source.trust())
    assert [entry.fact.kind for entry in single.active_events] == ["intent", "act", "execution"]
    assert _outcomes(single) == []
    assert [(entry.source_id, entry.cursor_sequence) for entry in single.coverage] == [
        ("city-authority", 3)
    ]

    survey = source.add_source("independent-survey", permissions=("outcome", "correction"))
    first_measurement = InstitutionalOutcome(
        metric_id="served-residents",
        definition_version="served-residents-v1",
        value=Decimal("9.0"),
        unit="people",
        denominator=12,
        measured_at=_time(4),
        execution_ref=actual,
    )
    outcome = survey.record(first_measurement, received_at=_time(5))
    survey.seal(_time(8), window_id="survey-first-observation")
    first_trust = source.trust()
    first_request = source.request(_time(8))
    first = _cli(tmp_path, "first", "--request", first_request, first_trust)
    assert first.transition_status == "reconciled"
    assert _outcomes(first) == [("independent-survey", Decimal("9"), 12)]

    corrected = survey.record(
        InstitutionalCorrection(
            target_event_ref=outcome,
            replacement=first_measurement.model_copy(update={"value": Decimal("7.0")}),
            reason="late-deduplication",
        ),
        received_at=_time(28),
        effective_at=_time(5),
    )
    city.record(
        InstitutionalWithdrawal(target_event_ref=act, reason="authorised-revocation"),
        received_at=_time(29),
        effective_at=_time(33),
    )
    city.seal(_time(36), window_id="city-revocation")
    survey.seal(_time(36), window_id="survey-late-correction")
    new_trust = source.trust()
    current = _cli(tmp_path, "current", "--request", source.request(_time(36)), new_trust)
    reopened = _cli(tmp_path, "current-fresh", "--read", current.result_ref, new_trust)
    assert reopened == current
    assert (tmp_path / "current-fresh-stdout.json").read_bytes() == (
        tmp_path / "current-stdout.json"
    ).read_bytes()
    assert current.transition_status == "reconciled" and current.refused == ()
    assert _outcomes(current) == [("independent-survey", Decimal("7"), 12)]
    assert (
        next(item for item in current.active_events if item.fact.kind == "outcome").event_ref
        == corrected
    )
    assert [item.event.fact.kind for item in current.events] == [
        "intent",
        "act",
        "execution",
        "outcome",
        "correction",
        "withdrawal",
    ]
    assert "act" not in [item.fact.kind for item in current.active_events]
    assert "execution" in [item.fact.kind for item in current.active_events]
    assert [
        (row.source_id, row.cursor_sequence, tuple(window.expected for window in row.windows))
        for row in current.coverage
    ] == [
        ("city-authority", 4, (3, 1)),
        ("independent-survey", 2, (1, 1)),
    ]

    historical = _cli(tmp_path, "historical-fresh", "--read", first.result_ref, new_trust)
    assert historical == first
    assert (tmp_path / "historical-fresh-stdout.json").read_bytes() == (
        tmp_path / "first-stdout.json"
    ).read_bytes()
    with pytest.raises(ValueError, match="institutional_source_cut_not_selected_as_known"):
        execute_institutional_event_intake(
            store, first_request.model_copy(update={"known_at": _time(36)}), trust=new_trust
        )

    limited = _cli(
        tmp_path,
        "missing-window",
        "--request",
        source.request(_time(36), omitted_sequences={"independent-survey": frozenset({2})}),
        new_trust,
    )
    assert limited.transition_status == "limited"
    assert limited.coverage[0].status == "complete_for_selected_cut"
    second = limited.coverage[1]
    assert second.cursor_sequence == 1 and second.status == "limited"
    assert [
        (row.window_id, row.expected, row.received, row.missing_sequences) for row in second.windows
    ] == [
        ("survey-first-observation", 1, 1, ()),
        ("survey-late-correction", 1, 0, (2,)),
    ]
    assert _outcomes(limited) == [("independent-survey", Decimal("9"), 12)]

    (tmp_path / "independent-cursor-oracle.json").write_text(
        json.dumps(
            {
                "city_windows": {"city-first-observation": [1, 2, 3], "city-revocation": [4]},
                "survey_windows": {"survey-first-observation": [1], "survey-late-correction": [2]},
                "historical_outcome": 9,
                "late_corrected_outcome": 7,
                "omitted_source": "independent-survey",
                "omitted_window": "survey-late-correction",
                "verified_cursor_when_omitted": 1,
            },
            indent=2,
        )
        + "\n"
    )


def test_transport_and_valid_signature_without_competence_do_not_establish_execution(
    tmp_path: Path,
) -> None:
    """Keep delivered bytes and denied semantic facts visible in a fresh reader."""
    store = FileSystemCAS(tmp_path / "cas")
    source = InstitutionalIntakeFixture(store, _scope(store))
    city = source.add_source("city-authority", permissions=("act", "execution"))
    survey = source.add_source("independent-survey", permissions=("outcome",))
    act = city.record(city.act(_time(2)), received_at=_time(2))
    transport = city.issuer.sign(store, _transport_only(store, tmp_path))
    city.stage(transport, _time(6))
    survey.record(
        InstitutionalExecution(operation_code="serve-counter", units=12, act_ref=act),
        received_at=_time(7),
    )
    for emitter in (city, survey):
        emitter.seal(_time(8))
    trust = source.trust()
    out = _cli(tmp_path, "same-success-markers", "--request", source.request(_time(8)), trust)
    assert [row.fact.kind for row in out.active_events] == ["act"]
    assert out.transition_status == "limited"
    assert [(item.source_id, item.sequence, item.reason) for item in out.refused] == [
        ("city-authority", 2, "institutional_event_owner_schema_mismatch"),
        ("independent-survey", 1, "institutional_event_competence_unestablished"),
    ]
    assert [(item.cursor_sequence, item.windows[0].received) for item in out.coverage] == [
        (1, 2),
        (0, 1),
    ]
    assert read_institutional_event_intake(store, out.result_ref, trust=trust) == out
    manifest = store.get_manifest(out.result_ref)
    altered = store.put_json(
        load_core_json_artifact(store, out.result_ref),
        PutOptions(
            kind=out.result_ref.kind,
            media_type="application/json",
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            inputs=list(manifest.inputs)[:-1],
        ),
        return_selected_profile=True,
    )
    assert altered.artifact_id == out.result_ref.artifact_id
    assert altered.manifest_profile_sha256 != out.result_ref.manifest_profile_sha256
    with pytest.raises(ValueError, match="institutional_event_manifest_lineage_mismatch"):
        read_institutional_event_intake(store, altered, trust=trust)
