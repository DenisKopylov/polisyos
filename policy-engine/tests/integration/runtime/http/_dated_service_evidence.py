"""Produce candidate evidence from retained synthetic service events by edition."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.common.serialization import decode_json_object
from polisyos.core.llm import ContextBudgetLimit, ContextBudgetOption, ContextDecisionUnit

_SOURCE = Path(__file__).parent / "fixtures" / "dated_service_events.json"
_Digest = Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]
_Day = Annotated[int, Field(ge=0)]


class _FixtureContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class _DateFacts(_FixtureContract):
    service_day: _Day | None
    recorded_day: _Day
    proof_status: Literal["verified", "proof_required"]

    @model_validator(mode="after")
    def _chronology(self) -> Self:
        if self.service_day is not None and self.recorded_day < self.service_day:
            raise ValueError("service_event_recorded_before_service")
        if self.proof_status == "verified" and self.service_day is None:
            raise ValueError("service_event_verified_without_date")
        return self


class _DatePatch(_DateFacts):
    event_id: str


class _ServiceEvent(_DatePatch):
    case_id: str
    arm: str
    synthetic_recipient_id: str


class _Option(_FixtureContract):
    option_id: str
    cost: str
    recipient_ids: tuple[str, ...]


class _Edition(_FixtureContract):
    case_edition: str
    source_variant: str
    patches: tuple[_DatePatch, ...]


class _Case(_FixtureContract):
    case_id: str
    outcome_unit: ContextDecisionUnit
    cost_unit: ContextDecisionUnit
    denominator: int = Field(gt=0)
    target: int = Field(ge=0)
    access_question: str
    base_event_rows_sha256: _Digest
    base_date: _DateFacts
    options: tuple[_Option, ...] = Field(min_length=1)
    budgets: tuple[ContextBudgetLimit, ...] = Field(min_length=1)
    editions: tuple[_Edition, ...] = Field(min_length=1)


class _Fixture(_FixtureContract):
    schema_version: Literal["policyos.test.dated_service_events.v1"]
    scope: Literal["synthetic_candidate_only"]
    retained_source_sha256: _Digest
    retained_builder_sha256: _Digest
    window_days: _Day
    readout_day: _Day
    cases: tuple[_Case, ...] = Field(min_length=1)


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _digest(value: str) -> str:
    return "sha256:" + sha256(value.encode()).hexdigest()


def _read_fixture() -> _Fixture:
    exact_bytes = _SOURCE.read_bytes()
    decode_json_object(exact_bytes, source=_SOURCE.name, kind="dated service fixture")
    return _Fixture.model_validate_json(exact_bytes)


def _base_events(case: _Case) -> tuple[_ServiceEvent, ...]:
    rows = {
        option.option_id: [
            _ServiceEvent(
                event_id=f"{case.case_id}:{option.option_id}:{recipient_id}",
                case_id=case.case_id,
                arm=option.option_id,
                synthetic_recipient_id=recipient_id,
                **case.base_date.model_dump(),
            )
            for recipient_id in option.recipient_ids
        ]
        for option in case.options
    }
    if len(rows) != len(case.options) or _events_digest(rows) != case.base_event_rows_sha256:
        raise ValueError("service_event_retained_basis_mismatch")
    return tuple(event for arm in rows.values() for event in arm)


def _events_digest(rows: dict[str, list[_ServiceEvent]]) -> str:
    return _digest(
        _json(
            {
                arm: [event.model_dump(mode="json") for event in events]
                for arm, events in rows.items()
            }
        )
    )


def _apply_edition(
    events: tuple[_ServiceEvent, ...], edition: _Edition
) -> tuple[_ServiceEvent, ...]:
    patches = {patch.event_id: patch for patch in edition.patches}
    if len(patches) != len(edition.patches) or patches.keys() - {
        event.event_id for event in events
    }:
        raise ValueError("service_event_edition_patch_scope_mismatch")
    return tuple(
        event.model_copy(update=patches[event.event_id].model_dump())
        if event.event_id in patches
        else event
        for event in events
    )


def _measure(
    case: _Case, events: tuple[_ServiceEvent, ...], *, window_day: int, readout_day: int
) -> tuple[dict[str, Counter[str]], str]:
    rows: dict[str, list[_ServiceEvent]] = {option.option_id: [] for option in case.options}
    stats: dict[str, Counter[str]] = {arm: Counter() for arm in rows}
    seen_events: set[str] = set()
    seen_recipients: set[tuple[str, str]] = set()
    for event in events:
        if event.case_id != case.case_id or event.arm not in rows:
            raise ValueError("service_event_case_or_arm_mismatch")
        recipient = (event.arm, event.synthetic_recipient_id)
        if event.event_id in seen_events or recipient in seen_recipients:
            raise ValueError("service_event_duplicate_completion")
        if event.event_id != f"{event.case_id}:{event.arm}:{event.synthetic_recipient_id}":
            raise ValueError("service_event_identity_mismatch")
        seen_events.add(event.event_id)
        seen_recipients.add(recipient)
        rows[event.arm].append(event)
        if event.recorded_day > readout_day:
            disposition = "recorded_after_readout"
        elif event.proof_status != "verified" or event.service_day is None:
            disposition = "proof_required"
        elif event.service_day > window_day:
            disposition = "verified_after_window"
        else:
            disposition = "verified_within_window"
        stats[event.arm][disposition] += 1
    return stats, _events_digest(rows)


@dataclass(frozen=True, slots=True)
class DatedServiceEvidence:
    """Complete finite table and exact provenance note for a local candidate."""

    case: _Case
    table: str
    note: str


def produce_dated_service_evidence(case_id: str, case_edition: str) -> DatedServiceEvidence:
    """Reconstruct covered service rows and emit only the synthetic aggregates."""
    fixture = _read_fixture()
    matches = [case for case in fixture.cases if case.case_id == case_id]
    if len(matches) != 1:
        raise ValueError("service_event_case_missing_or_duplicated")
    (case,) = matches
    editions = [edition for edition in case.editions if edition.case_edition == case_edition]
    if len(editions) != 1:
        raise ValueError("service_event_edition_missing_or_duplicated")
    (edition,) = editions
    events = _apply_edition(_base_events(case), edition)
    stats, edition_digest = _measure(
        case, events, window_day=fixture.window_days, readout_day=fixture.readout_day
    )
    options = [
        ContextBudgetOption(
            option_id=option.option_id,
            reach=stats[option.option_id]["verified_within_window"],
            cost=option.cost,
        ).model_dump(mode="json")
        for option in case.options
    ]
    table = _json(
        {
            "schema_version": "policyos.context_budget_evidence.v1",
            "case_id": case.case_id,
            "case_edition": edition.case_edition,
            "outcome_unit": case.outcome_unit,
            "cost_unit": case.cost_unit,
            "denominator": case.denominator,
            "target": case.target,
            "options": options,
            "budgets": [budget.model_dump(mode="json") for budget in case.budgets],
        }
    )
    note = _json(
        {
            "schema_version": "policyos.test.dated_service_measurement.v1",
            "scope": fixture.scope,
            "case_id": case.case_id,
            "case_edition": edition.case_edition,
            "source_variant": edition.source_variant,
            "retained_source_sha256": fixture.retained_source_sha256,
            "retained_builder_sha256": fixture.retained_builder_sha256,
            "base_event_rows_sha256": case.base_event_rows_sha256,
            "edition_event_rows_sha256": edition_digest,
            "table_quote_sha256": _digest(table),
            "service_window_through_day": fixture.window_days,
            "record_available_through_day": fixture.readout_day,
            "completion_disposition_by_option": stats,
            "denominator_basis": "declared_synthetic_population",
            "access": {"question": case.access_question, "status": "not_established"},
            "institutional_approval": "not_established",
        }
    )
    return DatedServiceEvidence(case=case, table=table, note=note)
