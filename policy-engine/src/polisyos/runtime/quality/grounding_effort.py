"""Measure grounded-operation coverage for a selected native grounding run."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from time import thread_time_ns
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, model_validator

from polisyos.pdc import gy_content_hash
from polisyos.runtime.quality.grounding_admission import (
    GROUNDING_ADMISSION_SCHEMA_VERSION,
    GroundingAdmissionCertificate,
    GroundingAdmissionEngine,
)
from polisyos.runtime.quality.grounding_bind import (
    GROUNDING_BIND_SCHEMA_VERSION,
    GroundingBindGate,
    GroundingDecisionCertificate,
    recompute_grounding_relation_content_hash,
)
from polisyos.runtime.quality.grounding_relation import (
    GROUNDING_RELATION_SCHEMA_VERSION,
    GroundingRelationCertificate,
    GroundingRelationEngine,
)
from polisyos.runtime.quality.grounding_risk import (
    GroundingAdmissionSnapshot,
    GroundingRunBudget,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from polisyos.runtime.quality.credal_reference import CredalReference

_Digest = Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]

GROUNDING_EFFORT_ROSTER_KIND = "quality.t1.grounding_roster"
GROUNDING_EFFORT_CENSUS_KIND = "quality.t1.grounding_census"
GROUNDING_EFFORT_ATTEMPT_KIND = "quality.t1.grounding_effort"
GROUNDING_EFFORT_OWNER = "grounding_effort"


class _GroundingEffortModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class GroundingEffortOperation(_GroundingEffortModel):
    """The exact candidate payload submitted to the ordinary CG1 owner."""

    proposal_id: str = Field(min_length=1, max_length=256)
    proposal: dict[str, JsonValue]

    @model_validator(mode="after")
    def _check_proposal_identity(self) -> Self:
        if self.proposal.get("proposal_id") != self.proposal_id:
            raise ValueError("grounding_effort_proposal_identity_mismatch")
        raw = self.proposal.get("raw_text")
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("grounding_effort_proposal_text_missing")
        return self


class GroundingEffortRoster(_GroundingEffortModel):
    """Prefrozen complete population for the single selected case and run."""

    schema_version: Literal["policyos.runtime.grounding_effort_roster.v1"] = (
        "policyos.runtime.grounding_effort_roster.v1"
    )
    run_id: str = Field(min_length=1, max_length=180)
    case_ref: _Digest
    source_ref: _Digest
    reference_hash: _Digest
    reference_profile: str = Field(min_length=1, max_length=128)
    frozen_at: AwareDatetime
    operations: tuple[GroundingEffortOperation, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_unique_operations(self) -> Self:
        if len({row.proposal_id for row in self.operations}) != len(self.operations):
            raise ValueError("grounding_effort_roster_duplicate")
        return self

    @property
    def scope_ref(self) -> str:
        """Return the exact frozen run, reference and operation roster digest."""
        return gy_content_hash(self.model_dump(mode="json"))


class GroundingEffortCensus(_GroundingEffortModel):
    """A canonical CG2 owner's complete observed run-level admission chain."""

    schema_version: Literal["policyos.runtime.grounding_effort_census.v1"] = (
        "policyos.runtime.grounding_effort_census.v1"
    )
    scope_ref: _Digest
    at: AwareDatetime
    phase: Literal["before", "after"]
    snapshot: GroundingAdmissionSnapshot


class _GroundingEffortTerminal(_GroundingEffortModel):
    effort_ns: int = Field(gt=0, strict=True)
    cg1: GroundingRelationCertificate
    cg2: GroundingDecisionCertificate
    cg3: GroundingAdmissionCertificate


class GroundingEffortAttempt(_GroundingEffortModel):
    """Measured native gate terminals on every operation of a selected roster."""

    schema_version: Literal["policyos.runtime.grounding_effort_attempt.v1"] = (
        "policyos.runtime.grounding_effort_attempt.v1"
    )
    scope_ref: _Digest
    unit: Literal["thread_cpu_nanoseconds"] = "thread_cpu_nanoseconds"
    started_at: AwareDatetime
    finished_at: AwareDatetime
    terminals: tuple[_GroundingEffortTerminal, ...] = Field(min_length=1)


@dataclass(frozen=True)
class GroundingEffortReading:
    """Recomputed descriptive expansion and observed grounding effort."""

    numerator: int
    effort_ns: int
    scope_ref: str
    window_start: datetime
    window_end: datetime


@dataclass(frozen=True)
class GroundingEffortHistory:
    """The pre-run roster, ordinary owner snapshots and measured gate history."""

    roster: GroundingEffortRoster
    before: GroundingEffortCensus
    after: GroundingEffortCensus
    attempt: GroundingEffortAttempt


def measure_grounding_effort(
    *,
    repo_root: Path,
    roster: GroundingEffortRoster,
    reference: CredalReference,
) -> GroundingEffortHistory:
    """Measure the ordinary CG1, CG2 and CG3 calls for the frozen local roster.

    CPU effort covers the calling thread inside the three gates. Opening the
    reference, building the roster and reading the admission census are outside
    the interval. This measurement never applies a CG3 shadow patch.
    """
    if reference.reference_hash != roster.reference_hash:
        raise ValueError("grounding_effort_reference_mismatch")
    budget = GroundingRunBudget.from_repo(repo_root, run_id=roster.run_id)
    relation = GroundingRelationEngine(reference)
    binding = GroundingBindGate(reference, run_budget=budget)
    admission = GroundingAdmissionEngine(reference)
    before = GroundingEffortCensus(
        scope_ref=roster.scope_ref,
        phase="before",
        snapshot=budget.read_admission_snapshot(),
        at=datetime.now(UTC),
    )
    if before.snapshot.status != "current":
        raise ValueError("grounding_effort_admission_census_unavailable")
    started_at = datetime.now(UTC)
    terminals = []
    for operation in roster.operations:
        started_ns = thread_time_ns()
        cg1 = relation.certificate_for(operation.proposal, proposal_id=operation.proposal_id)
        cg2 = binding.certificate_for(cg1)
        cg3 = admission.decide(cg2, cg1_certificate=cg1)
        effort_ns = thread_time_ns() - started_ns
        terminals.append(_GroundingEffortTerminal(effort_ns=effort_ns, cg1=cg1, cg2=cg2, cg3=cg3))
    finished_at = datetime.now(UTC)
    after = GroundingEffortCensus(
        scope_ref=roster.scope_ref,
        phase="after",
        snapshot=budget.read_admission_snapshot(),
        at=datetime.now(UTC),
    )
    attempt = GroundingEffortAttempt(
        scope_ref=roster.scope_ref,
        started_at=started_at,
        finished_at=finished_at,
        terminals=tuple(terminals),
    )
    return GroundingEffortHistory(roster=roster, before=before, after=after, attempt=attempt)


def _validate_terminal(
    row: _GroundingEffortTerminal,
    operation: GroundingEffortOperation,
    roster: GroundingEffortRoster,
) -> None:
    cg1, cg2, cg3 = row.cg1, row.cg2, row.cg3
    cg2_admission = cg2.run_admission
    if (
        cg1.schema_version != GROUNDING_RELATION_SCHEMA_VERSION
        or cg2.schema_version != GROUNDING_BIND_SCHEMA_VERSION
        or cg3.schema_version != GROUNDING_ADMISSION_SCHEMA_VERSION
        or cg1.proposal_id != operation.proposal_id
        or cg1.raw_text_hash != gy_content_hash(operation.proposal["raw_text"])
        or cg1.content_hash != recompute_grounding_relation_content_hash(cg1)
        or cg1.certificate_id != f"cg1_cert_{cg1.content_hash.removeprefix('sha256:')[:16]}"
        or cg2.cg1_certificate_id != cg1.certificate_id
        or cg2.cg1_content_hash != cg1.content_hash
        or cg2.cg1_expected_content_hash != cg1.content_hash
        or cg3.cg1_certificate_id != cg1.certificate_id
        or cg3.cg1_content_hash != cg1.content_hash
        or cg3.cg1_expected_content_hash != cg1.content_hash
        or cg3.cg2_certificate_id != cg2.certificate_id
        or cg3.cg2_content_hash != cg2.content_hash
        or cg3.cg2_expected_content_hash != cg2.content_hash
        or cg2.reference_hash != roster.reference_hash
        or cg3.reference_hash != roster.reference_hash
        or cg2.authority_scope != "production"
        or cg3.authority_scope != "production"
        or cg2.synthetic
        or cg3.synthetic
        or cg2_admission is None
        or cg2_admission.synthetic
        or cg2_admission.run_id != roster.run_id
        or cg2_admission.status not in {"candidate", "admitted"}
    ):
        raise ValueError("grounding_effort_terminal_scope_mismatch")


def recompute_grounding_effort(
    *,
    roster: Mapping[str, object],
    before: Mapping[str, object],
    after: Mapping[str, object],
    attempt: Mapping[str, object],
) -> GroundingEffortReading:
    """Reconcile non-expansion and effort from all exact selected native records.

    An actual change in admitted scope needs the certified expansion producer.
    This bounded reader cannot promote CG2 bookkeeping or a provisional CG3
    patch to a certified envelope delta.
    """
    selected = GroundingEffortRoster.model_validate(roster)
    prior = GroundingEffortCensus.model_validate(before)
    next_ = GroundingEffortCensus.model_validate(after)
    measured = GroundingEffortAttempt.model_validate(attempt)
    if (
        selected.scope_ref != prior.scope_ref
        or selected.scope_ref != next_.scope_ref
        or selected.scope_ref != measured.scope_ref
        or prior.phase != "before"
        or next_.phase != "after"
        or not selected.frozen_at
        <= prior.at
        <= measured.started_at
        < measured.finished_at
        <= next_.at
        or tuple(row.cg1.proposal_id for row in measured.terminals)
        != tuple(operation.proposal_id for operation in selected.operations)
    ):
        raise ValueError("grounding_effort_incomplete_or_mismatched_history")
    prior_bindings = prior.snapshot.bindings
    next_bindings = next_.snapshot.bindings
    if prior_bindings is None or next_bindings is None:
        raise ValueError("grounding_effort_admission_census_unavailable")
    for census, bindings in ((prior.snapshot, prior_bindings), (next_.snapshot, next_bindings)):
        if (
            census.status != "current"
            or census.reason != "complete_admission_chain_recomputed"
            or census.synthetic
            or census.run_id != selected.run_id
            or any(binding.reference_hash != selected.reference_hash for binding in bindings)
        ):
            raise ValueError("grounding_effort_admission_census_unavailable")
    for row, operation in zip(measured.terminals, selected.operations, strict=True):
        _validate_terminal(row, operation, selected)
        if (
            row.cg2.decision == "bind"
            or row.cg3.production_promotable
            or row.cg3.registry_patch is not None
        ):
            raise ValueError("grounding_effort_certified_delta_required")
    before_operations = {binding.bound_atom_id for binding in prior_bindings}
    after_operations = {binding.bound_atom_id for binding in next_bindings}
    if prior_bindings != next_bindings:
        raise ValueError("grounding_effort_certified_delta_required")
    return GroundingEffortReading(
        numerator=len(after_operations - before_operations),
        effort_ns=sum(row.effort_ns for row in measured.terminals),
        scope_ref=selected.scope_ref,
        window_start=measured.started_at,
        window_end=measured.finished_at,
    )
