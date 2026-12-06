"""Version and select candidate interpretations of an original policy question."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core import artifacts, canon
from polisyos.core.artifacts import ArtifactRef
from polisyos.core.security import tenant_scope
from polisyos.runtime.quality.design_problem import (
    DESIGN_PROBLEM_CURRENT_SCHEMA_VERSION,
    AuthorityProfile,
    CandidateLeverSpace,
    DesignObjective,
    DesignProblem,
    DesignProblemAuthorityError,
    DesignStakeholder,
    EvidenceAcquisitionNeeds,
    EvidenceNeed,
    JurisdictionTimeSemantics,
    NLProvenance,
    OutcomeOfInterest,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore

FRAMING_CONTEXT_KEY = "policy_problem_framing"
CAPACITY_CANDIDATE_CONTEXT_KEY = "policy_capacity_candidate"
FRAMING_SOURCE_SURFACE = "runtime.control.nl_problem_framing"
FRAMING_REVISION_KIND = "runtime.quality.problem_framing_revision"
FRAMING_SELECTION_KIND = "runtime.quality.problem_framing_selection"
_RULE_VERSION = "polisyos.problem_framing.explicit_scope.v1"
_REVISION_SCHEMA = "polisyos.problem_framing.revision.v1"
_SELECTION_SCHEMA = "polisyos.problem_framing.selection.v1"
_PRODUCER = artifacts.ProducerInfo(
    component="polisyos.runtime.quality.problem_framing", version="1"
)
_CANON = canon.CanonSpec()
_ID = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,127}$")]
_IDENTITY = Annotated[str, Field(min_length=1, max_length=256)]
_QUESTION = Annotated[str, Field(min_length=1, max_length=10_000, pattern=r"\S")]
_DESCRIPTION = Annotated[str, Field(min_length=1, max_length=2000, pattern=r"\S")]
_LANGUAGE = Annotated[str, Field(pattern=r"^[a-z]{2,8}(?:-[a-zA-Z0-9]{1,8}){0,3}$")]
_HASH = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
_CapacityParameter = Annotated[Decimal, Field(allow_inf_nan=False, max_digits=15)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FramingUnknown(_Model):
    """Name an unresolved question and the work that could resolve it."""

    unknown_id: _ID
    question: _DESCRIPTION
    next_work: _DESCRIPTION


class FramingEvidenceLead(_Model):
    """Carry a discovery clue with no status upgrade from its label or presence."""

    kind: Literal["url", "source_family", "search_no_hits"]
    detail: _DESCRIPTION
    status: Literal["candidate_unverified"] = "candidate_unverified"


class FramingPopulation(_Model):
    """Pin population membership separately from a translated display name."""

    population_id: _ID
    population_ref: _IDENTITY | None = None
    name: _DESCRIPTION
    eligibility: _DESCRIPTION


class CapacityFramingProfile(_Model):
    """Declare the bounded model assumptions selected with a capacity frame."""

    model_artifact_id: _HASH
    world_scope: _DESCRIPTION
    known_at: AwareDatetime
    protected_minimum: _CapacityParameter
    evidence: dict[_ID, _CapacityParameter]
    outcome_path: tuple[tuple[int, _ID, _ID], ...] = Field(min_length=1)


class ProblemFramingDraft(_Model):
    """One candidate interpretation authored against a literal question span."""

    frame_id: _ID
    source_excerpt: _DESCRIPTION
    problem_statement: _DESCRIPTION
    domain: _ID
    objectives: tuple[DesignObjective, ...] = Field(min_length=1, max_length=20)
    target_population: tuple[FramingPopulation, ...] = Field(min_length=1, max_length=20)
    jurisdiction_time: JurisdictionTimeSemantics
    outcome: OutcomeOfInterest
    measurement_version: _DESCRIPTION
    candidate_lever_space: CandidateLeverSpace
    evidence_needs: tuple[EvidenceNeed, ...] = Field(min_length=1, max_length=20)
    unknowns: tuple[FramingUnknown, ...] = Field(min_length=1, max_length=20)
    evidence_leads: tuple[FramingEvidenceLead, ...] = Field(default=(), max_length=30)
    admission_state: Literal["candidate_unverified"] = "candidate_unverified"
    capacity_parameters: dict[_ID, _CapacityParameter] | None = Field(
        default=None, min_length=1, max_length=24, exclude_if=lambda value: value is None
    )
    capacity_profile: CapacityFramingProfile | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _candidate_basis(self) -> Self:
        if (self.capacity_parameters is None) != (self.capacity_profile is None):
            raise ValueError("pdc_framing_capacity_profile_incomplete")
        if any(need.status != "required" or need.artifact_ref for need in self.evidence_needs):
            raise ValueError("pdc_framing_evidence_needs_are_candidate_only")
        for ids in (
            [row.objective_id for row in self.objectives],
            [row.population_id for row in self.target_population],
            [row.need_id for row in self.evidence_needs],
            [row.unknown_id for row in self.unknowns],
            [row.lever_id for row in self.candidate_lever_space.candidate_levers],
        ):
            if len(ids) != len(set(ids)):
                raise ValueError("pdc_framing_scope_id_duplicated")
        return self

    def scope_ref(self) -> str:
        """Hash the scoped instructions independently of the intake's literal wording."""
        scope = {
            "rule_version": _RULE_VERSION,
            "domain": self.domain,
            "problem_statement": self.problem_statement,
            "objectives": sorted(
                (o.objective_id, o.metric_id, o.direction, o.description) for o in self.objectives
            ),
            "population": sorted(
                (p.population_id, p.population_ref or p.population_id, p.eligibility)
                for p in self.target_population
            ),
            "jurisdiction_time": self.jurisdiction_time.model_dump(mode="json"),
            "outcome": self.outcome.model_dump(mode="json"),
            "measurement_version": self.measurement_version,
            "operator_kinds": sorted(set(self.candidate_lever_space.allowed_operator_kinds)),
            "levers": sorted(
                (lever.lever_id, lever.operator_kind, lever.instrument, lever.target_slot)
                for lever in self.candidate_lever_space.candidate_levers
            ),
            "evidence": sorted(
                (need.need_id, need.required_for, need.question) for need in self.evidence_needs
            ),
        }
        if self.capacity_parameters is not None and self.capacity_profile is not None:
            scope["capacity_parameters"] = {
                name: str(value.normalize()) for name, value in self.capacity_parameters.items()
            }
            scope["capacity_profile"] = self.capacity_profile.model_dump(mode="json")
        return canon.content_hash(canon.to_canonical_bytes(scope), prefix=True)


class ProblemFramingSubmission(_Model):
    """Submit competing working interpretations of a free policy question."""

    question: _QUESTION
    language: _LANGUAGE
    frames: tuple[ProblemFramingDraft, ...] = Field(min_length=2, max_length=8)
    previous_revision_ref: ArtifactRef | None = None

    @model_validator(mode="after")
    def _bind_question(self) -> Self:
        if len({frame.frame_id for frame in self.frames}) != len(self.frames):
            raise ValueError("pdc_framing_duplicate_frame_id")
        if len({frame.scope_ref() for frame in self.frames}) != len(self.frames):
            raise ValueError("pdc_framing_duplicate_scope")
        if any(frame.source_excerpt not in self.question for frame in self.frames):
            raise ValueError("pdc_framing_excerpt_not_in_question")
        return self


class ProblemFramingRevision(_Model):
    """Retain original words, candidate frames, author and the exact predecessor."""

    schema_version: Literal["polisyos.problem_framing.revision.v1"] = _REVISION_SCHEMA
    rule_version: Literal["polisyos.problem_framing.explicit_scope.v1"] = _RULE_VERSION
    tenant_id: _IDENTITY
    cell_id: _IDENTITY
    actor_subject: _IDENTITY
    created_at: AwareDatetime
    revision_number: int = Field(ge=1)
    change: Literal["initial", "same_scope", "changed_scope"]
    original_question: _QUESTION
    original_language: _LANGUAGE
    submission: ProblemFramingSubmission


class ProblemFramingReadback(_Model):
    """Provide exact selection coordinates with the readable candidate revision."""

    revision_ref: ArtifactRef
    revision: ProblemFramingRevision
    frame_scope_refs: dict[_ID, _HASH]


class FramingAssumption(_Model):
    """An explicit temporary assumption tied to a known open question."""

    unknown_id: _ID
    text: _DESCRIPTION


class ProblemFramingSelectionRequest(_Model):
    """Select a known revision and exact candidate scope during ordinary NL launch."""

    revision_ref: ArtifactRef
    frame_id: _ID
    frame_scope_ref: _HASH
    assumptions: tuple[FramingAssumption, ...] = Field(default=(), max_length=20)


class _ProblemFramingSelection(_Model):
    """Record the authenticated local planning selection for one admitted run."""

    schema_version: Literal["polisyos.problem_framing.selection.v1"] = _SELECTION_SCHEMA
    rule_version: Literal["polisyos.problem_framing.explicit_scope.v1"] = _RULE_VERSION
    authority_purpose: Literal["conditional_n4_planning_only"] = "conditional_n4_planning_only"
    selection: ProblemFramingSelectionRequest
    tenant_id: _IDENTITY
    cell_id: _IDENTITY
    actor_subject: _IDENTITY
    job_id: _IDENTITY
    run_id: _IDENTITY


def problem_framing_selection_ref(problem: DesignProblem) -> ArtifactRef | None:
    """Return the framing selection locator carried by the ordinary problem owner."""
    if problem.nl_provenance.source_surface != FRAMING_SOURCE_SURFACE:
        return None
    binding = problem.nl_provenance.source_context.get(FRAMING_CONTEXT_KEY)
    if not isinstance(binding, dict) or "selection_ref" not in binding:
        raise DesignProblemAuthorityError("pdc_framing_selection_reference_missing")
    return ArtifactRef.model_validate(binding["selection_ref"])


class ProblemFramingRepository:
    """Read/write candidate PDC framing through the tenant-owned artifact store."""

    def __init__(self, store: ArtifactStore) -> None:
        self._store = store

    def submit(
        self,
        submission: ProblemFramingSubmission,
        *,
        tenant_id: str,
        cell_id: str,
        actor_subject: str,
    ) -> ProblemFramingReadback:
        """Reconcile the previous revision and persist the new candidate question."""
        previous_ref = submission.previous_revision_ref
        previous = (
            self.read(previous_ref, tenant_id=tenant_id, cell_id=cell_id)
            if previous_ref is not None
            else None
        )
        if previous is None:
            change = "initial"
            number = 1
            original_question = submission.question
            original_language = submission.language
        else:
            old = previous.revision
            if old.actor_subject != actor_subject:
                raise DesignProblemAuthorityError("pdc_framing_revision_actor_mismatch")
            new_scopes = {frame.scope_ref() for frame in submission.frames}
            change = (
                "same_scope"
                if new_scopes == set(previous.frame_scope_refs.values())
                else "changed_scope"
            )
            number = old.revision_number + 1
            original_question = old.original_question
            original_language = old.original_language
        revision = ProblemFramingRevision(
            tenant_id=tenant_id,
            cell_id=cell_id,
            actor_subject=actor_subject,
            created_at=datetime.now(UTC),
            revision_number=number,
            change=change,
            original_question=original_question,
            original_language=original_language,
            submission=submission,
        )
        ref = self._put(
            revision, FRAMING_REVISION_KIND, _REVISION_SCHEMA, previous_ref, "previous_revision"
        )
        return self.read(ref, tenant_id=tenant_id, cell_id=cell_id)

    def read(
        self, revision_ref: ArtifactRef, *, tenant_id: str, cell_id: str
    ) -> ProblemFramingReadback:
        """Replay an exact revision through its typed tenant and lineage boundary."""
        revision = self._read(
            revision_ref,
            ProblemFramingRevision,
            FRAMING_REVISION_KIND,
            _REVISION_SCHEMA,
            tenant_id,
            cell_id,
        )
        return ProblemFramingReadback(
            revision_ref=revision_ref,
            revision=revision,
            frame_scope_refs={
                frame.frame_id: frame.scope_ref() for frame in revision.submission.frames
            },
        )

    def resolve_for_n4(
        self,
        selection: ProblemFramingSelectionRequest,
        *,
        question: str,
        tenant_id: str,
        cell_id: str,
        actor_subject: str,
        job_id: str,
        run_id: str,
    ) -> DesignProblem:
        """Reopen the typed revision and emit the exact conditional N4 request."""
        receipt = _ProblemFramingSelection(
            selection=selection,
            tenant_id=tenant_id,
            cell_id=cell_id,
            actor_subject=actor_subject,
            job_id=job_id,
            run_id=run_id,
        )
        revision, _ = self._resolve_draft(receipt)
        if revision.submission.question != question:
            raise DesignProblemAuthorityError(
                "pdc_framing_question_changed",
                "Open a revision for the changed question and make a new selection.",
            )
        receipt_ref = self._put(
            receipt, FRAMING_SELECTION_KIND, _SELECTION_SCHEMA, selection.revision_ref, "revision"
        )
        return self.read_selected_problem(
            receipt_ref, tenant_id=tenant_id, cell_id=cell_id, job_id=job_id, run_id=run_id
        )

    def read_selected_problem(
        self, selection_ref: ArtifactRef, *, tenant_id: str, cell_id: str, job_id: str, run_id: str
    ) -> DesignProblem:
        """Rebuild the selected N4 input from both persisted artifacts."""
        receipt = self._read(
            selection_ref,
            _ProblemFramingSelection,
            FRAMING_SELECTION_KIND,
            _SELECTION_SCHEMA,
            tenant_id,
            cell_id,
        )
        if (receipt.job_id, receipt.run_id) != (job_id, run_id):
            raise DesignProblemAuthorityError("pdc_framing_selection_run_scope_mismatch")
        revision, frame = self._resolve_draft(receipt)
        selection = receipt.selection
        return DesignProblem(
            schema_version=DESIGN_PROBLEM_CURRENT_SCHEMA_VERSION,
            design_problem_id=frame.frame_id,
            problem_statement=frame.problem_statement,
            domain=frame.domain,
            nl_provenance=NLProvenance(
                raw_request=revision.submission.question,
                source_surface=FRAMING_SOURCE_SURFACE,
                source_context={
                    "tenant_id": tenant_id,
                    "cell_id": cell_id,
                    "job_id": job_id,
                    "run_id": run_id,
                    FRAMING_CONTEXT_KEY: {
                        "authority_purpose": receipt.authority_purpose,
                        "rule_version": revision.rule_version,
                        "selection_ref": selection_ref.model_dump(mode="json"),
                        "revision_ref": selection.revision_ref.model_dump(mode="json"),
                        "revision_number": revision.revision_number,
                        "frame_scope_ref": selection.frame_scope_ref,
                        "original_question": revision.original_question,
                        "original_language": revision.original_language,
                        "language": revision.submission.language,
                        "source_excerpt": frame.source_excerpt,
                        "measurement_version": frame.measurement_version,
                        "target_population": [
                            population.model_dump(mode="json")
                            for population in frame.target_population
                        ],
                        "unknowns": [unknown.model_dump(mode="json") for unknown in frame.unknowns],
                        "assumptions": [
                            assumption.model_dump(mode="json")
                            for assumption in selection.assumptions
                        ],
                        "evidence_leads": [
                            lead.model_dump(mode="json") for lead in frame.evidence_leads
                        ],
                    },
                },
            ),
            authority_profile=AuthorityProfile(
                requester_authority="authenticated_candidate_frame_author",
                requested_authority_level="research",
                mandate="conditional local planning",
            ),
            jurisdiction_time=frame.jurisdiction_time,
            objectives=list(frame.objectives),
            stakeholders=[
                DesignStakeholder(stakeholder_id=p.population_id, name=p.name)
                for p in frame.target_population
            ],
            outcome_of_interest=frame.outcome,
            candidate_lever_space=frame.candidate_lever_space,
            evidence_acquisition_needs=EvidenceAcquisitionNeeds(needs=list(frame.evidence_needs)),
        )

    def _resolve_draft(
        self, receipt: _ProblemFramingSelection
    ) -> tuple[ProblemFramingRevision, ProblemFramingDraft]:
        selection = receipt.selection
        selected = self.read(
            selection.revision_ref, tenant_id=receipt.tenant_id, cell_id=receipt.cell_id
        )
        revision = selected.revision
        if revision.actor_subject != receipt.actor_subject:
            raise DesignProblemAuthorityError("pdc_framing_selection_actor_mismatch")
        if selected.frame_scope_refs.get(selection.frame_id) != selection.frame_scope_ref:
            raise DesignProblemAuthorityError(
                "pdc_framing_scope_changed",
                "Review the goals, population and jurisdiction in this revision before selection.",
            )
        frame = next(
            frame for frame in revision.submission.frames if frame.frame_id == selection.frame_id
        )
        unknown_ids = {unknown.unknown_id for unknown in frame.unknowns}
        assumption_ids = [assumption.unknown_id for assumption in selection.assumptions]
        if len(assumption_ids) != len(set(assumption_ids)) or set(assumption_ids) - unknown_ids:
            raise DesignProblemAuthorityError(
                "pdc_framing_assumption_unbound", "Tie each assumption to a distinct open question."
            )
        return revision, frame

    def _put(
        self,
        record: ProblemFramingRevision | _ProblemFramingSelection,
        kind: str,
        schema: str,
        parent_ref: ArtifactRef | None,
        parent_role: str,
    ) -> ArtifactRef:
        tenant = artifacts.ArtifactTenantContextInfo(
            tenant_id=record.tenant_id, cell_id=record.cell_id
        )
        parents = (
            [artifacts.input_ref_from_artifact_ref(parent_ref, role=parent_role)]
            if parent_ref is not None
            else []
        )
        with tenant_scope(None, tenant_id=record.tenant_id, cell_id=record.cell_id):
            return self._store.put_json(
                record.model_dump(mode="json"),
                artifacts.ArtifactWriteOptions(
                    kind=kind,
                    media_type="application/json",
                    schema=artifacts.SchemaInfo(name=schema, version="1"),
                    producer=_PRODUCER,
                    inputs=parents,
                    tenant_context=tenant,
                ),
                canon_spec=_CANON,
                return_selected_profile=True,
            )

    def _read[RecordT: (ProblemFramingRevision, _ProblemFramingSelection)](
        self,
        ref: ArtifactRef,
        model: type[RecordT],
        kind: str,
        schema: str,
        tenant_id: str,
        cell_id: str,
    ) -> RecordT:
        if (
            ref.kind != kind
            or ref.media_type != "application/json"
            or not ref.manifest_profile_sha256
        ):
            raise DesignProblemAuthorityError("pdc_framing_exact_revision_required")
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            manifest, _ = artifacts.read_core_manifest_profile(self._store, ref)
            if (
                manifest.artifact_schema != artifacts.SchemaInfo(name=schema, version="1")
                or manifest.producer != _PRODUCER
                or manifest.tenant_context
                != artifacts.ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id)
                or manifest.canon != artifacts.CanonInfo.from_spec(_CANON)
            ):
                raise DesignProblemAuthorityError("pdc_framing_owner_profile_mismatch")
            record = model.model_validate(artifacts.load_core_json_artifact(self._store, ref))
        if (record.tenant_id, record.cell_id) != (tenant_id, cell_id):
            raise DesignProblemAuthorityError("pdc_framing_tenant_scope_mismatch")
        if isinstance(record, ProblemFramingRevision):
            predecessor = record.submission.previous_revision_ref
            role = "previous_revision"
        else:
            predecessor = record.selection.revision_ref
            role = "revision"
        expected = (
            [artifacts.input_ref_from_artifact_ref(predecessor, role=role)]
            if predecessor is not None
            else []
        )
        if list(manifest.inputs or ()) != expected:
            raise DesignProblemAuthorityError("pdc_framing_lineage_mismatch")
        return record
