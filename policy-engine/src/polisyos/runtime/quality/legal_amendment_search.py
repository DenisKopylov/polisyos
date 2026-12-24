"""Compare source-bound project and legislative repairs on a fixed legal edition."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from graphlib import CycleError, TopologicalSorter
from itertools import combinations
from time import perf_counter_ns
from typing import TYPE_CHECKING, Annotated, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec, content_hash, to_canonical_bytes
from polisyos.core.contracts import CompileRequest, ComplianceIssue, SimulationResultRef
from polisyos.core.registry import load_registry_bundle_content
from polisyos.foundry.compile import compile as compile_foundry
from polisyos.foundry.execute import admit_execution_source, get_state_path, load_state_snapshot
from polisyos.foundry.execute import execute as execute_foundry
from polisyos.ir import NormPack, NormRule
from polisyos.ir.governance import ORDERED_POLICY_SPEC_SCHEMA_VERSION
from polisyos.ir.trinity import (
    TrinityBundle,
    load_trinity_bundle_artifact,
    persist_trinity_bundle_artifact,
)
from polisyos.lex import (
    LegalEditionCase,
    MutationIntent,
    NormPackMutator,
    evaluate_legal_edition_case,
    read_legal_edition_comparison,
)
from polisyos.scientist.policy_design import (
    PolicyCandidateSchema,
    load_policy_candidate_schema,
    persist_policy_candidate_schema,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from polisyos.core.artifacts import FileSystemCAS, InputRef
    from polisyos.core.contracts import FoundryExecutionInputBasis
    from polisyos.ir.governance import PolicySpec
    from polisyos.lex import LegalCorpusTrust, LegalEditionComparisonRead

_KIND = "runtime.quality.legal_amendment_search"
_LEGACY_PRODUCER = ProducerInfo(component=__name__, version="1.0")
_LEGACY_SCHEMA = SchemaInfo(name="polisyos.runtime.quality.LegalAmendmentSearch", version="1.0")
_PREVIOUS_PRODUCER = ProducerInfo(component=__name__, version="1.1")
_PREVIOUS_SCHEMA = SchemaInfo(name="polisyos.runtime.quality.LegalAmendmentSearch", version="1.1")
_PRODUCER = ProducerInfo(component=__name__, version="1.2")
_SCHEMA = SchemaInfo(name="polisyos.runtime.quality.LegalAmendmentSearch", version="1.2")
_CANON = CanonSpec(forbid_floats=False)
_MENU_RULE_VERSION = "legal_amendment_menu.symbolic_v2"
_MAX_PROJECT_MENU_SIZE = 5
_MAX_AMENDMENT_MENU_SIZE = 5
_Id = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,79}$")]
_Hash = Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]
_Load = Annotated[int, Field(ge=0, le=10000)]
_Fact = bool | int | str
_Path = Literal["current_design", "project_edit", "legal_amendment", "mixed"]
_Status = Literal["candidate_eligible", "candidate_blocked", "conditional"]
_CaseStatus = Literal["candidate_compliant", "candidate_blocked", "conditional"]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class ProjectActionEdit(_Record):
    """Change one bound intervention and its explicitly projected legal facts."""

    intervention_id: _Id
    prior_param_values: dict[_Id, Decimal]
    next_param_values: dict[_Id, Decimal]
    prior_legal_facts: dict[_Id, _Fact]
    next_legal_facts: dict[_Id, _Fact]

    @model_validator(mode="after")
    def validate_change(self) -> ProjectActionEdit:
        if (
            self.prior_param_values.keys() != self.next_param_values.keys()
            or self.prior_legal_facts.keys() != self.next_legal_facts.keys()
            or (
                self.prior_param_values == self.next_param_values
                and self.prior_legal_facts == self.next_legal_facts
            )
        ):
            raise ValueError("legal_project_edit_exact_change_required")
        return self


class LegalProjectEdit(_Record):
    """One candidate revision of the project under its original statutory basis."""

    edit_id: _Id
    interventions: tuple[ProjectActionEdit, ...] = Field(min_length=1, max_length=24)
    institutional_load: _Load

    @model_validator(mode="after")
    def validate_subjects(self) -> LegalProjectEdit:
        if len({row.intervention_id for row in self.interventions}) != len(self.interventions):
            raise ValueError("legal_project_edit_interventions_not_distinct")
        return self


class LegalNormAmendment(_Record):
    """A proposed replacement on an exact rule digest and earliest decision date."""

    amendment_id: _Id
    prior_rule_sha256: _Hash
    replacement: NormRule
    proposed_effective_date: date
    institutional_load: _Load
    competent_owner: _Id
    requires_amendment_ids: tuple[_Id, ...] = ()
    excludes_amendment_ids: tuple[_Id, ...] = ()
    initiator_authority_ref: ArtifactRef | None = None

    @model_validator(mode="after")
    def validate_dependencies(self) -> LegalNormAmendment:
        required = set(self.requires_amendment_ids)
        excluded = set(self.excludes_amendment_ids)
        if (
            len(required) != len(self.requires_amendment_ids)
            or len(excluded) != len(self.excludes_amendment_ids)
            or self.amendment_id in required | excluded
            or required.intersection(excluded)
        ):
            raise ValueError("legal_amendment_dependency_ids_not_distinct")
        return self


class LegalSearchPriorities(_Record):
    """Explicit integer tradeoff weights and quantum for the measured outcome."""

    outcome_state_path: str = Field(min_length=1, max_length=150, pattern=r"^[a-z0-9_.]+$")
    outcome_unit: str = Field(min_length=1, max_length=48)
    outcome_quantum: Decimal = Field(gt=0)
    minimum_outcome: Decimal
    benefit_weight: _Load
    delay_day_weight: _Load
    independent_edit_weight: _Load
    institutional_load_weight: _Load


class LegalAmendmentSearchRequest(_Record):
    """Freeze the compared law, ordered execution, editable menu and search bounds."""

    edition_comparison_ref: ArtifactRef
    branch_id: _Id
    source_edition: Literal["baseline", "proposed"] = "baseline"
    base_execution_ref: SimulationResultRef
    start_date: date
    project_owner: _Id
    project_edits: tuple[LegalProjectEdit, ...] = Field(max_length=_MAX_PROJECT_MENU_SIZE)
    norm_amendments: tuple[LegalNormAmendment, ...] = Field(max_length=_MAX_AMENDMENT_MENU_SIZE)
    priorities: LegalSearchPriorities
    max_alternatives: int = Field(default=128, ge=1, le=192)
    solver_time_seconds: Decimal = Field(default=Decimal("2"), ge=Decimal("0.001"), le=30)

    @model_validator(mode="after")
    def validate_menu(self) -> LegalAmendmentSearchRequest:
        ids = [row.edit_id for row in self.project_edits] + [
            row.amendment_id for row in self.norm_amendments
        ]
        if len(set(ids)) != len(ids):
            raise ValueError("legal_amendment_menu_ids_not_distinct")
        amendment_ids = {row.amendment_id for row in self.norm_amendments}
        if any(
            not (set(row.requires_amendment_ids) | set(row.excludes_amendment_ids)) <= amendment_ids
            for row in self.norm_amendments
        ):
            raise ValueError("legal_amendment_dependency_target_unbound")
        if self.start_date >= date.max or any(
            not self.start_date < row.proposed_effective_date < date.max
            or (row.proposed_effective_date - self.start_date).days > 3660
            for row in self.norm_amendments
        ):
            raise ValueError("legal_amendment_effectivity_outside_selected_horizon")
        return self


class LegalClauseRevision(_Record):
    """Expose the exact rule, source provision quotes and proposed text."""

    amendment_id: str
    norm_id: str
    prior_rule_sha256: str
    provision_ids: tuple[str, ...]
    source_quotes: tuple[str, ...]
    previous_rule_text: str
    proposed_rule_text: str
    proposed_effective_date: date
    competent_owner: str
    requires_amendment_ids: tuple[str, ...] = ()
    excludes_amendment_ids: tuple[str, ...] = ()
    initiator_authority_ref: ArtifactRef | None = None
    initiator_authority_status: Literal[
        "not_supplied", "unverified_candidate_reference", "legacy_not_recorded"
    ] = "legacy_not_recorded"
    previous_expressions: dict[str, str]
    proposed_expressions: dict[str, str]
    previous_reference_provisions: tuple[str, ...]
    proposed_reference_provisions: tuple[str, ...]
    new_reference_provisions: tuple[str, ...]


class LegalAmendmentStage(_Record):
    """One recomputed date, checked action roster and physical design outcome."""

    date: date
    project_edit_id: str | None = None
    active_amendment_ids: tuple[str, ...]
    simulation_ref: SimulationResultRef
    program_graph_ref: ArtifactRef
    outcome: Decimal
    codes_by_case: dict[str, _CaseStatus]
    findings_by_case: dict[str, tuple[ComplianceIssue, ...]]
    norms_by_case: dict[str, tuple[str, ...]]
    references_by_norm: dict[str, tuple[str, ...]]
    reference_order_by_case: dict[str, tuple[str, ...]]
    limitations_by_case: dict[str, tuple[str, ...]]
    open_references: tuple[str, ...]
    model_status: _Status
    authority_basis: Literal["selected_rule_profile", "hypothetical_not_enacted"]


class LegalAmendmentAlternative(_Record):
    """A compared path with an exact stage order and an owned next action."""

    alternative_id: str
    path: _Path
    stages: tuple[LegalAmendmentStage, ...]
    amendments: tuple[LegalClauseRevision, ...]
    substantive_edits: int
    institutional_load: int
    delay_to_first_stage_days: int
    full_effect_date: date
    objective_points: int
    model_status: _Status
    next_owner: str
    next_action: Literal["review_revised_project", "review_amendment_proposal"]


class _Selection(_Record):
    method_fqn: str
    problem_sha256: str
    status: str
    selected_id: str | None = None
    objective_points: int | None = None


class _SearchRecord(_Record):
    request: LegalAmendmentSearchRequest
    executions: dict[str, SimulationResultRef]
    baseline: LegalAmendmentStage
    alternatives: tuple[LegalAmendmentAlternative, ...]
    optimization_receipt: _Selection | None = None
    # v1.1 recorded every candidate and unexamined ID. v1.2 stores only IDs
    # materialized within the budget and binds the exact denominator separately.
    search_menu_contract: Literal["bounded_symbolic_v2"] | None = None
    search_candidate_menu_ids: tuple[str, ...] | None = None
    search_candidate_menu_total: int | None = Field(default=None, ge=0)
    search_candidate_menu_digest: _Hash | None = None
    search_dependency_exclusion_counts: dict[str, int] | None = None
    search_dependency_exclusions: dict[str, tuple[str, ...]] | None = None
    search_considered_alternative_ids: tuple[str, ...] | None = None
    search_unexamined_alternative_ids: tuple[str, ...] | None = None
    search_unexamined_alternative_count: int | None = Field(default=None, ge=0)
    search_elapsed_ms: int | None = Field(default=None, ge=0)
    search_stop_reason: Literal["all_candidates_checked", "alternative_budget_exhausted"] | None = (
        None
    )
    authority_purpose: Literal["bounded_local_legal_design_comparison"] = (
        "bounded_local_legal_design_comparison"
    )
    authoritative_for: tuple[()] = ()
    may_not_use_for: tuple[
        Literal["enactment"],
        Literal["current_legal_permission"],
        Literal["institutional_action"],
        Literal["publication_authority"],
    ] = ("enactment", "current_legal_permission", "institutional_action", "publication_authority")
    outcome_scope: Literal["selected_foundry_step_and_response_model"] = (
        "selected_foundry_step_and_response_model"
    )

    @model_validator(mode="after")
    def validate_search_receipt(self) -> _SearchRecord:
        symbolic_values = (
            self.search_menu_contract,
            self.search_candidate_menu_total,
            self.search_candidate_menu_digest,
            self.search_dependency_exclusion_counts,
            self.search_unexamined_alternative_count,
        )
        if any(value is not None for value in symbolic_values):
            if any(value is None for value in symbolic_values):
                raise ValueError("legal_amendment_symbolic_menu_receipt_incomplete")
            candidate_ids = self.search_candidate_menu_ids or ()
            considered_ids = self.search_considered_alternative_ids or ()
            exclusion_counts = self.search_dependency_exclusion_counts or {}
            unexamined_count = self.search_unexamined_alternative_count
            expected_stop = (
                "all_candidates_checked"
                if unexamined_count == 0
                else "alternative_budget_exhausted"
            )
            if (
                self.search_menu_contract != "bounded_symbolic_v2"
                or self.search_candidate_menu_total is None
                or self.search_candidate_menu_digest is None
                or self.search_unexamined_alternative_ids is not None
                or self.search_dependency_exclusions is not None
                or self.search_candidate_menu_ids is None
                or self.search_considered_alternative_ids is None
                or self.search_elapsed_ms is None
                or unexamined_count is None
                or len(candidate_ids) != len(set(candidate_ids))
                or len(candidate_ids) > self.request.max_alternatives
                or candidate_ids != considered_ids
                or candidate_ids != tuple(row.alternative_id for row in self.alternatives)
                or len(candidate_ids) + unexamined_count != self.search_candidate_menu_total
                or any(type(count) is not int or count < 1 for count in exclusion_counts.values())
                or self.search_stop_reason != expected_stop
            ):
                raise ValueError("legal_amendment_symbolic_menu_denominator_mismatch")
            return self

        values = (
            self.search_candidate_menu_ids,
            self.search_dependency_exclusions,
            self.search_considered_alternative_ids,
            self.search_unexamined_alternative_ids,
            self.search_elapsed_ms,
            self.search_stop_reason,
        )
        if all(value is None for value in values):
            return self
        if any(value is None for value in values):
            raise ValueError("legal_amendment_search_receipt_incomplete")
        candidate_menu_ids = self.search_candidate_menu_ids or ()
        dependency_exclusions = self.search_dependency_exclusions or {}
        considered_ids = self.search_considered_alternative_ids or ()
        unexamined_ids = self.search_unexamined_alternative_ids or ()
        if (
            len(candidate_menu_ids) != len(set(candidate_menu_ids))
            or len(considered_ids) != len(set(considered_ids))
            or len(unexamined_ids) != len(set(unexamined_ids))
            or considered_ids != tuple(row.alternative_id for row in self.alternatives)
            or candidate_menu_ids != (*considered_ids, *unexamined_ids)
            or set(candidate_menu_ids).intersection(dependency_exclusions)
            or self.search_elapsed_ms is None
            or self.search_stop_reason
            != ("all_candidates_checked" if not unexamined_ids else "alternative_budget_exhausted")
        ):
            raise ValueError("legal_amendment_search_receipt_denominator_mismatch")
        return self


class LegalAmendmentSearchRead(_SearchRecord):
    """Return the demonstrated candidate paths, cutoff and authority limitation."""

    result_ref: ArtifactRef
    chosen_id: str | None = None
    unexamined_alternative_ids: tuple[str, ...]
    optimization_status: Literal[
        "proved_on_selected_menu", "best_found", "no_eligible_path", "incomplete_no_eligible_path"
    ]
    objective_upper_bound: int | None = None
    objective_bound_status: Literal[
        "selected_menu_optimum", "not_established", "legacy_unreconciled"
    ]
    transition_horizon_start: date
    transition_horizon_end: date
    candidate_menu_ids: tuple[str, ...] = Field(
        description="Materialized candidate IDs; the total and digest bind the full bounded menu."
    )
    candidate_menu_total: int | None = Field(
        default=None,
        ge=0,
        description="Exact candidate count, including candidates not materialized after cutoff.",
    )
    candidate_menu_digest: _Hash | None = None
    dependency_exclusions: dict[str, tuple[str, ...]] = Field(
        description="Named exclusions available from the legacy exhaustive receipt."
    )
    dependency_exclusion_counts: dict[str, int] = Field(
        default_factory=dict,
        description="Counts of dependency exclusion reasons in the full bounded menu.",
    )
    considered_alternative_ids: tuple[str, ...]
    unexamined_alternative_count: int | None = Field(
        default=None,
        ge=0,
        description="Exact number of candidates after the materialized budget prefix.",
    )
    unexamined_id_status: Literal["exact", "not_materialized", "legacy_unknown"] = Field(
        default="legacy_unknown",
        description=(
            "Whether unexamined IDs are listed, intentionally not materialized, or unknown."
        ),
    )
    search_budget: int = Field(ge=1, le=192)
    legacy_reconciliation_status: Literal["current", "legacy_authority_unverified"] = "current"


@dataclass(frozen=True)
class _Basis:
    pack_ref: ArtifactRef
    pack: NormPack
    bundle: TrinityBundle
    execution: FoundryExecutionInputBasis
    cases: tuple[LegalEditionCase, ...]
    source_limitations: dict[str, tuple[str, ...]]
    unbound_norms: tuple[str, ...]
    revisions: dict[str, LegalClauseRevision]


@dataclass(frozen=True)
class _Plan:
    key: str
    path: _Path
    project: LegalProjectEdit | None
    amendments: tuple[LegalNormAmendment, ...]


@dataclass(frozen=True)
class _PlanDescriptor:
    key: str
    path: _Path
    project_id: str | None
    amendment_ids: tuple[str, ...]
    excluded_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class _PlanWindow:
    checked: tuple[_Plan, ...]
    candidate_ids: tuple[str, ...]
    candidate_total: int
    candidate_menu_digest: str
    unexamined_count: int
    dependency_exclusion_counts: dict[str, int]


def _digest(value: object) -> str:
    return content_hash(to_canonical_bytes(value, _CANON), prefix=True)


def legal_amendment_rule_digest(rule: NormRule) -> str:
    """Compute the complete selected rule's before-image digest for an exact edit."""
    return _digest(rule.model_dump(mode="json"))


def _edge(ref: ArtifactRef, role: str) -> InputRef:
    if ref.manifest_profile_sha256 is None:
        raise ValueError("legal_amendment_exact_profile_required")
    return input_ref_from_artifact_ref(ref, role=role)


def _refs(rule: NormRule) -> tuple[str, ...]:
    value = rule.backend_metadata.get("reference_provision_ids", [])
    if not isinstance(value, list) or any(not isinstance(x, str) or not x for x in value):
        raise ValueError("legal_amendment_reference_profile_invalid")
    if len(value) != len(set(value)):
        raise ValueError("legal_amendment_reference_ids_not_distinct")
    return tuple(sorted(value))


def _expressions(rule: NormRule) -> dict[str, str]:
    return {
        key: value
        for key, value in rule.backend_metadata.items()
        if key in {"when", "must", "must_not"} and isinstance(value, str)
    }


def _comparison_source_limitations(
    comparison: LegalEditionComparisonRead,
    branch_id: str,
    source_edition: Literal["baseline", "proposed"],
) -> dict[str, tuple[str, ...]]:
    """Carry only limitations relevant to the selected edition into the search."""
    limitations: dict[str, tuple[str, ...]] = {}
    for row in comparison.rows:
        if row.branch_id != branch_id:
            continue
        reasons = (
            list(row.history_limitations)
            if source_edition == "baseline"
            else list(row.open_source_requirements)
        )
        if source_edition == "proposed" and row.effective_edition != "proposed":
            reasons.append("selected_proposal_not_effective_on_case_date")
        limitations[row.case_id] = tuple(dict.fromkeys(reasons))
    return limitations


def _basis(
    store: FileSystemCAS,
    request: LegalAmendmentSearchRequest,
    trust: LegalCorpusTrust,
    *,
    legacy_record: bool = False,
) -> _Basis:
    comparison = read_legal_edition_comparison(store, request.edition_comparison_ref, trust=trust)
    matches = [row for row in comparison.request.branches if row.branch_id == request.branch_id]
    if len(matches) != 1:
        raise ValueError("legal_amendment_branch_not_selected")
    branch = matches[0]
    pack_ref = (
        branch.baseline_pack_ref
        if request.source_edition == "baseline"
        else branch.proposed_pack_ref
    )
    _edge(pack_ref, "selected_legal_edition")
    pack = NormPack.model_validate(load_core_json_artifact(store, pack_ref))
    admitted = admit_execution_source(store, request.base_execution_ref)
    basis = admitted.basis
    if (
        basis is None
        or basis.effective_step != 0
        or basis.actuation_selection_ref is not None
        or basis.execution_mode != "single_step"
        or basis.parameter_overrides
    ):
        raise ValueError("legal_amendment_exact_ordered_execution_required")
    slots = load_registry_bundle_content(store, basis.runtime_registry_ref).slot_registry.slots
    matching_slots = [
        slot
        for slot in slots.values()
        if (slot.state_path or slot.slot_id) == request.priorities.outcome_state_path
    ]
    if (
        len(matching_slots) != 1
        or matching_slots[0].unit is None
        or matching_slots[0].unit.unit_id != request.priorities.outcome_unit
    ):
        raise ValueError("legal_amendment_outcome_unit_does_not_match_selected_slot")
    bundle = load_trinity_bundle_artifact(ensure_ir_artifact_store(store), basis.trinity_bundle_ref)
    if bundle.policy_spec.schema_version != ORDERED_POLICY_SPEC_SCHEMA_VERSION:
        raise ValueError("legal_amendment_requires_ordered_policy")
    active = {row.intervention_id for row in bundle.policy_spec.interventions if row.enabled}
    cases = tuple(case for case in comparison.request.cases if case.date >= request.start_date)
    last_case_date = max((case.date for case in cases), default=request.start_date)
    required_dates = {
        request.start_date,
        *(x.proposed_effective_date for x in request.norm_amendments),
        *(
            row.start
            for row in comparison.assurance.windows
            if request.start_date <= row.start <= last_case_date
        ),
    }
    rosters: dict[date, set[tuple[str, str]]] = {}
    for case in cases:
        rosters.setdefault(case.date, set()).add((case.action_id, case.group_id))
    start_roster = rosters.get(request.start_date, set())
    if (
        not active
        or {action for action, _ in start_roster} != active
        or not required_dates <= rosters.keys()
        or any(roster != start_roster for roster in rosters.values())
    ):
        raise ValueError("legal_amendment_exact_action_date_denominator_required")
    source_limitations = _comparison_source_limitations(
        comparison, branch.branch_id, request.source_edition
    )
    edition_row = next(row for row in comparison.rows if row.branch_id == branch.branch_id)
    bindings = (
        edition_row.baseline_bindings
        if request.source_edition == "baseline"
        else edition_row.proposed_bindings
    )
    quotes = {
        (artifact_ref_identity_key(row.relation_ref), row.quote_sha256): row.quote
        for row in comparison.assurance.renditions
        if row.relation_ref is not None
        and row.quote is not None
        and row.disposition in {"verified", "unresolved_dependency"}
    }
    source_quotes: dict[str, set[str]] = {}
    anchors = set()
    for binding in bindings:
        quote = quotes[(artifact_ref_identity_key(binding.relation_ref), binding.text_sha256)]
        source_quotes.setdefault(binding.norm_id, set()).add(quote)
        anchors.add(
            (
                binding.norm_id,
                binding.provision_id,
                binding.act_id,
                binding.version_id,
                str(binding.relation_ref.artifact_id),
                binding.text_sha256,
            )
        )
    unbound = tuple(
        rule.norm_id
        for rule in pack.norms
        if (
            not rule.provision_refs
            or any(
                not ref.citations
                or any(
                    (
                        rule.norm_id,
                        ref.provision_id,
                        citation.doc.doc_id,
                        citation.doc.doc_version_id,
                        citation.evidence_ref,
                        citation.text_hash,
                    )
                    not in anchors
                    for citation in ref.citations
                )
                for ref in rule.provision_refs
            )
        )
    )
    by_id = {row.norm_id: row for row in pack.norms}
    revisions = {}
    for item in request.norm_amendments:
        if item.initiator_authority_ref is not None:
            _edge(item.initiator_authority_ref, "candidate_initiator_authority_evidence")
        prior = by_id.get(item.replacement.norm_id)
        if (
            prior is None
            or legal_amendment_rule_digest(prior) != item.prior_rule_sha256
            or prior.norm_id in unbound
            or prior.provision_refs != item.replacement.provision_refs
            or prior.backend_metadata.get("competent_owner") != item.competent_owner
            or item.replacement.backend_metadata.get("competent_owner") != item.competent_owner
            or (
                _expressions(prior) == _expressions(item.replacement)
                and prior.applicability == item.replacement.applicability
                and _refs(prior) == _refs(item.replacement)
            )
        ):
            raise ValueError("legal_amendment_exact_rule_owner_or_change_not_established")
        revisions[item.amendment_id] = LegalClauseRevision(
            amendment_id=item.amendment_id,
            norm_id=prior.norm_id,
            prior_rule_sha256=item.prior_rule_sha256,
            provision_ids=tuple(ref.provision_id for ref in prior.provision_refs),
            source_quotes=tuple(sorted(source_quotes[prior.norm_id])),
            previous_rule_text=prior.description,
            proposed_rule_text=item.replacement.description,
            proposed_effective_date=item.proposed_effective_date,
            competent_owner=item.competent_owner,
            requires_amendment_ids=item.requires_amendment_ids,
            excludes_amendment_ids=item.excludes_amendment_ids,
            initiator_authority_ref=item.initiator_authority_ref,
            initiator_authority_status=(
                "legacy_not_recorded"
                if legacy_record
                else "unverified_candidate_reference"
                if item.initiator_authority_ref is not None
                else "not_supplied"
            ),
            previous_expressions=_expressions(prior),
            proposed_expressions=_expressions(item.replacement),
            previous_reference_provisions=_refs(prior),
            proposed_reference_provisions=_refs(item.replacement),
            new_reference_provisions=tuple(
                sorted(set(_refs(item.replacement)) - set(_refs(prior)))
            ),
        )
    return _Basis(pack_ref, pack, bundle, basis, cases, source_limitations, unbound, revisions)


def _plan_descriptors(request: LegalAmendmentSearchRequest) -> Iterator[_PlanDescriptor]:
    """Reconstruct the v1.1 exhaustive menu for historical readback only."""
    projects = sorted(request.project_edits, key=lambda row: row.edit_id)
    laws = sorted(request.norm_amendments, key=lambda row: row.amendment_id)
    for project in projects:
        yield _PlanDescriptor(f"project/{project.edit_id}", "project_edit", project.edit_id, ())
    for count in range(1, len(laws) + 1):
        for subset in combinations(laws, count):
            selected_ids = {row.amendment_id for row in subset}
            name = "+".join(row.amendment_id for row in subset)
            blocker_set = {
                f"required:{required_id}"
                for row in subset
                for required_id in row.requires_amendment_ids
                if required_id not in selected_ids
            }
            blocker_set.update(
                f"excluded:{excluded_id}"
                for row in subset
                for excluded_id in row.excludes_amendment_ids
                if excluded_id in selected_ids
            )
            if len({row.replacement.norm_id for row in subset}) != count:
                blocker_set.add("duplicate_replacement_norm")
            blockers = tuple(sorted(blocker_set))
            amendment_ids = tuple(row.amendment_id for row in subset)
            project_ids: tuple[str | None, ...] = (None, *(row.edit_id for row in projects))
            for project_id in project_ids:
                key = f"law/{name}" if project_id is None else f"mixed/{project_id}/{name}"
                path: _Path = "legal_amendment" if project_id is None else "mixed"
                yield _PlanDescriptor(key, path, project_id, amendment_ids, blockers)


def _dependency_exclusion_reasons(
    subset: tuple[LegalNormAmendment, ...],
) -> tuple[str, ...]:
    selected_ids = {row.amendment_id for row in subset}
    reasons = {
        f"required:{required_id}"
        for row in subset
        for required_id in row.requires_amendment_ids
        if required_id not in selected_ids
    }
    reasons.update(
        f"excluded:{excluded_id}"
        for row in subset
        for excluded_id in row.excludes_amendment_ids
        if excluded_id in selected_ids
    )
    if len({row.replacement.norm_id for row in subset}) != len(subset):
        reasons.add("duplicate_replacement_norm")
    return tuple(sorted(reasons))


def _symbolic_menu_summary(
    request: LegalAmendmentSearchRequest,
) -> tuple[int, str, dict[str, int]]:
    """Count the bounded menu without materializing unexamined alternative IDs.

    The request contract caps the law menu at five items, so this exact counter
    checks at most 31 nonempty subsets and never builds their alternative IDs.
    """
    projects = tuple(sorted(request.project_edits, key=lambda row: row.edit_id))
    laws = tuple(sorted(request.norm_amendments, key=lambda row: row.amendment_id))
    if len(laws) > _MAX_AMENDMENT_MENU_SIZE or len(projects) > _MAX_PROJECT_MENU_SIZE:
        raise ValueError("legal_amendment_menu_bound_exceeded")

    valid_law_subsets = 0
    exclusion_counts: dict[str, int] = {}
    for count in range(1, len(laws) + 1):
        for subset in combinations(laws, count):
            reasons = _dependency_exclusion_reasons(subset)
            if not reasons:
                valid_law_subsets += 1
                continue
            for reason in reasons:
                exclusion_counts[reason] = exclusion_counts.get(reason, 0) + len(projects) + 1

    candidate_total = len(projects) + valid_law_subsets * (len(projects) + 1)
    menu_identity = {
        "rule_version": _MENU_RULE_VERSION,
        "project_edit_ids": [row.edit_id for row in projects],
        "amendments": [
            {
                "amendment_id": row.amendment_id,
                "requires": sorted(row.requires_amendment_ids),
                "excludes": sorted(row.excludes_amendment_ids),
                "replacement_norm_id": row.replacement.norm_id,
            }
            for row in laws
        ],
        "candidate_total": candidate_total,
        "dependency_exclusion_counts": dict(sorted(exclusion_counts.items())),
    }
    return (
        candidate_total,
        content_hash(to_canonical_bytes(menu_identity, _CANON), prefix=True),
        exclusion_counts,
    )


def _materialized_plan_prefix(
    request: LegalAmendmentSearchRequest,
    *,
    limit: int,
) -> tuple[_Plan, ...]:
    """Construct only the deterministic prefix that the request budget can execute."""
    projects = tuple(sorted(request.project_edits, key=lambda row: row.edit_id))
    laws = tuple(sorted(request.norm_amendments, key=lambda row: row.amendment_id))
    checked: list[_Plan] = []
    for project in projects:
        checked.append(_Plan(f"project/{project.edit_id}", "project_edit", project, ()))
        if len(checked) >= limit:
            return tuple(checked)

    for count in range(1, len(laws) + 1):
        for subset in combinations(laws, count):
            if _dependency_exclusion_reasons(subset):
                continue
            amendment_ids = tuple(row.amendment_id for row in subset)
            selected_amendments = tuple(
                sorted(subset, key=lambda row: (row.proposed_effective_date, row.amendment_id))
            )
            for project in (None, *projects):
                if project is None:
                    key = f"law/{'+'.join(amendment_ids)}"
                    path: _Path = "legal_amendment"
                else:
                    key = f"mixed/{project.edit_id}/{'+'.join(amendment_ids)}"
                    path = "mixed"
                checked.append(_Plan(key, path, project, selected_amendments))
                if len(checked) >= limit:
                    return tuple(checked)
    return tuple(checked)


def _plans(request: LegalAmendmentSearchRequest, *, limit: int) -> _PlanWindow:
    """Count the full bounded menu and materialize only its budgeted prefix."""
    if type(limit) is not int or limit < 1:
        raise ValueError("legal_amendment_search_budget_invalid")
    candidate_total, menu_digest, exclusion_counts = _symbolic_menu_summary(request)
    checked = _materialized_plan_prefix(request, limit=limit)
    if len(checked) > candidate_total:
        raise ValueError("legal_amendment_symbolic_menu_count_underflow")
    candidate_ids = tuple(plan.key for plan in checked)
    return _PlanWindow(
        checked=checked,
        candidate_ids=candidate_ids,
        candidate_total=candidate_total,
        candidate_menu_digest=menu_digest,
        unexamined_count=candidate_total - len(checked),
        dependency_exclusion_counts=exclusion_counts,
    )


def _legacy_plan_window(
    request: LegalAmendmentSearchRequest,
    *,
    limit: int,
) -> tuple[tuple[_Plan, ...], tuple[str, ...], tuple[str, ...], dict[str, tuple[str, ...]]]:
    """Recreate the persisted v1.1 menu shape for compatible historical readback."""
    projects = {row.edit_id: row for row in request.project_edits}
    amendments = {row.amendment_id: row for row in request.norm_amendments}
    checked: list[_Plan] = []
    candidate_ids: list[str] = []
    exclusions: dict[str, tuple[str, ...]] = {}
    for descriptor in _plan_descriptors(request):
        if descriptor.excluded_reasons:
            exclusions[descriptor.key] = descriptor.excluded_reasons
            continue
        candidate_ids.append(descriptor.key)
        if len(checked) >= limit:
            continue
        project = projects.get(descriptor.project_id) if descriptor.project_id else None
        selected_amendments = tuple(
            sorted(
                (amendments[item] for item in descriptor.amendment_ids if item in amendments),
                key=lambda row: (row.proposed_effective_date, row.amendment_id),
            )
        )
        checked.append(_Plan(descriptor.key, descriptor.path, project, selected_amendments))
    return tuple(checked), tuple(candidate_ids), tuple(candidate_ids[len(checked) :]), exclusions


def _policy(base: PolicySpec, project: LegalProjectEdit) -> PolicySpec:
    affected = {row.intervention_id: row for row in project.interventions}
    selected = {row.intervention_id for row in base.interventions if row.enabled}
    if not affected.keys() <= selected:
        raise ValueError("legal_project_edit_intervention_not_selected")
    result = []
    for row in base.interventions:
        change = affected.get(row.intervention_id)
        if change is None:
            result.append(row)
            continue
        params = dict(row.params)
        for key, old in change.prior_param_values.items():
            try:
                bound = Decimal(str(params[key]))
            except (KeyError, InvalidOperation) as exc:
                raise ValueError(
                    "legal_project_edit_exact_parameter_before_image_mismatch"
                ) from exc
            if bound != old:
                raise ValueError("legal_project_edit_exact_parameter_before_image_mismatch")
        params.update({key: str(value) for key, value in change.next_param_values.items()})
        expectations = {
            **row.measurement_expectations,
            "legal_candidate_facts": change.next_legal_facts,
        }
        result.append(
            row.model_copy(update={"params": params, "measurement_expectations": expectations})
        )
    return type(base).model_validate({**base.model_dump(), "interventions": result})


def _project_bundle(basis: _Basis, project: LegalProjectEdit) -> TrinityBundle:
    return basis.bundle.model_copy(
        update={"policy_spec": _policy(basis.bundle.policy_spec, project)}
    )


def _execute_project(
    store: FileSystemCAS,
    request: LegalAmendmentSearchRequest,
    basis: _Basis,
    project: LegalProjectEdit,
) -> SimulationResultRef:
    source = basis.execution
    parent = load_policy_candidate_schema(store, source.candidate_ref)
    revised = _project_bundle(basis, project)
    candidate = persist_policy_candidate_schema(
        store,
        PolicyCandidateSchema.model_validate(
            {
                **parent.model_dump(),
                "candidate_id": project.edit_id,
                "trinity_bundle": revised,
            }
        ),
        inputs=[
            _edge(source.data_snapshot_ref, "world_model_data_snapshot"),
            _edge(source.runtime_registry_ref, "world_model_registry"),
            _edge(request.base_execution_ref, "amendment_predecessor_execution"),
        ],
        return_selected_profile=True,
    )
    trinity = persist_trinity_bundle_artifact(
        ensure_ir_artifact_store(store),
        revised,
        inputs=[_edge(candidate, "policy_candidate")],
    )
    compiled = compile_foundry(
        store,
        CompileRequest(
            input_kind="trinity",
            policy_ref=ArtifactRef.model_validate(trinity.model_dump()),
            registry_bundle_ref=source.runtime_registry_ref,
            return_selected_profile=True,
        ),
    )
    if not compiled.ok or compiled.exec_plan_ref is None:
        raise ValueError("legal_project_edited_program_not_compiled")
    native = source.request.model_copy(update={"exec_plan_ref": compiled.exec_plan_ref})
    result = execute_foundry(store, native)
    if not result.ok or result.simulation_result_ref is None:
        raise ValueError("legal_project_edited_program_not_executed")
    return result.simulation_result_ref


@dataclass(frozen=True)
class _Execution:
    ref: SimulationResultRef
    graph_ref: ArtifactRef
    outcome: Decimal


def _outcomes(
    store: FileSystemCAS,
    request: LegalAmendmentSearchRequest,
    basis: _Basis,
    executions: dict[str, SimulationResultRef],
) -> dict[str, _Execution]:
    base = basis.execution
    projects = {row.edit_id: row for row in request.project_edits}
    result = {}
    for key, ref in executions.items():
        admitted = admit_execution_source(store, ref)
        selected = admitted.basis
        if (
            selected is None
            or selected.effective_step != 0
            or selected.actuation_selection_ref is not None
            or selected.execution_mode != base.execution_mode
            or selected.request
            != base.request.model_copy(update={"exec_plan_ref": selected.exec_plan_ref})
            or artifact_ref_identity_key(selected.bound_state_snapshot_ref)
            != artifact_ref_identity_key(base.bound_state_snapshot_ref)
        ):
            raise ValueError("legal_amendment_native_execution_basis_mismatch")
        used = load_trinity_bundle_artifact(
            ensure_ir_artifact_store(store), selected.trinity_bundle_ref
        )
        expected = basis.bundle if key == "" else _project_bundle(basis, projects[key])
        if used.model_dump(mode="json") != expected.model_dump(mode="json"):
            raise ValueError("legal_amendment_native_execution_program_mismatch")
        snapshot = admitted.simulation_result.state_snapshot_ref
        if snapshot is None:
            raise ValueError("legal_amendment_native_outcome_missing")
        state = load_state_snapshot(store, snapshot_ref=snapshot)
        value = np.asarray(get_state_path(state, request.priorities.outcome_state_path))
        if (
            value.ndim > 1
            or value.dtype.kind not in "fiu"
            or not np.isfinite(value).all()
            or not value.size
        ):
            raise ValueError("legal_amendment_outcome_not_measurable_on_selected_state")
        outcome = sum((Decimal(str(x)) for x in value.reshape(-1).tolist()), Decimal(0))
        result[key] = _Execution(ref, selected.program_graph_ref, outcome)
    return result


def _evaluate_stage(
    request: LegalAmendmentSearchRequest,
    basis: _Basis,
    day: date,
    project: LegalProjectEdit | None,
    amendments: tuple[LegalNormAmendment, ...],
    executions: dict[str, _Execution],
    *,
    authority_review: bool = True,
) -> LegalAmendmentStage:
    pack = basis.pack
    if amendments:
        mutator = NormPackMutator(pack)
        for amendment in amendments:
            mutator.replace_norm(amendment.replacement.norm_id, amendment.replacement)
        pack = mutator.build(
            MutationIntent(
                scenario_label="candidate_legal_amendments",
                reason="Replay precise candidate edits on the selected legal edition",
            )
        )
    changes = {row.intervention_id: row for row in project.interventions} if project else {}
    cases = tuple(case for case in basis.cases if case.date == day)
    decisions = {}
    findings = {}
    applicable = {}
    limitations = {}
    orders = {}
    refs = {rule.norm_id: _refs(rule) for rule in pack.norms}
    norms_by_provision: dict[str, set[str]] = {}
    for rule in pack.norms:
        for ref in rule.provision_refs:
            norms_by_provision.setdefault(ref.provision_id, set()).add(rule.norm_id)
    open_refs = set()
    for raw in cases:
        change = changes.get(raw.action_id)
        case = raw
        if change is not None:
            if any(
                key not in raw.facts
                or type(raw.facts[key]) is not type(expected)
                or raw.facts[key] != expected
                for key, expected in change.prior_legal_facts.items()
            ):
                raise ValueError("legal_project_edit_exact_fact_before_image_mismatch")
            case = LegalEditionCase.model_validate(
                {
                    **raw.model_dump(),
                    "facts": {**raw.facts, **change.next_legal_facts},
                }
            )
        checked = evaluate_legal_edition_case(pack, case)
        decisions[case.case_id] = checked.status
        findings[case.case_id] = checked.findings
        applicable[case.case_id] = checked.applicable_norm_ids
        limitations[case.case_id] = (
            *basis.source_limitations[case.case_id],
            *checked.limitations,
            *(
                f"{amendment.amendment_id}:initiator_authority_reference_unverified"
                if amendment.initiator_authority_ref is not None
                else f"{amendment.amendment_id}:initiator_authority_reference_not_supplied"
                for amendment in amendments
                if authority_review
            ),
            *(
                f"{norm}:unbound_selected_source"
                for norm in checked.applicable_norm_ids
                if norm in basis.unbound_norms
            ),
        )
        graph: dict[str, tuple[str, ...]] = {}
        for norm_id in checked.applicable_norm_ids:
            dependencies = []
            for condition in refs[norm_id]:
                supported = norms_by_provision.get(condition, set()).intersection(
                    checked.applicable_norm_ids
                )
                if len(supported) != 1:
                    open_refs.add(f"{case.case_id}:{norm_id}:{condition}")
                else:
                    dependencies.extend(supported)
            graph[norm_id] = tuple(sorted(set(dependencies)))
        try:
            orders[case.case_id] = tuple(TopologicalSorter(graph).static_order())
        except CycleError:
            open_refs.add(f"{case.case_id}:cyclic_operative_references")
    key = project.edit_id if project else ""
    execution = executions[key]
    status: _Status = "candidate_eligible"
    if "candidate_blocked" in decisions.values():
        status = "candidate_blocked"
    elif (
        open_refs or any(limitations.values()) or set(decisions.values()) != {"candidate_compliant"}
    ):
        status = "conditional"
    return LegalAmendmentStage(
        date=day,
        project_edit_id=project.edit_id if project else None,
        active_amendment_ids=tuple(row.amendment_id for row in amendments),
        simulation_ref=execution.ref,
        program_graph_ref=execution.graph_ref,
        outcome=execution.outcome,
        codes_by_case=decisions,
        findings_by_case=findings,
        norms_by_case=applicable,
        references_by_norm=refs,
        reference_order_by_case=orders,
        limitations_by_case=limitations,
        open_references=tuple(sorted(open_refs)),
        model_status=status,
        authority_basis="hypothetical_not_enacted" if amendments else "selected_rule_profile",
    )


def _alternatives(
    request: LegalAmendmentSearchRequest,
    basis: _Basis,
    plans: tuple[_Plan, ...],
    executions: dict[str, _Execution],
    *,
    authority_review: bool = True,
) -> tuple[LegalAmendmentAlternative, ...]:
    prior = request.priorities
    roster_dates = sorted({case.date for case in basis.cases})
    output = []
    cache: dict[tuple[date, str, tuple[str, ...]], LegalAmendmentStage] = {}
    for plan in plans:
        full_effect = max(
            (row.proposed_effective_date for row in plan.amendments), default=request.start_date
        )
        starts = request.start_date if plan.project else full_effect
        dates = (day for day in roster_dates if day >= starts)
        stages = []
        for day in dates:
            active = tuple(item for item in plan.amendments if item.proposed_effective_date <= day)
            # Mixed plans keep the project bridge until the entire amendment set may apply.
            project = plan.project if not active or day < full_effect else None
            key = (day, project.edit_id if project else "", tuple(x.amendment_id for x in active))
            if key not in cache:
                cache[key] = _evaluate_stage(
                    request,
                    basis,
                    day,
                    project,
                    active,
                    executions,
                    authority_review=authority_review,
                )
            stages.append(cache[key])
        terminal = stages[-1]
        units = terminal.outcome / prior.outcome_quantum
        if units != units.to_integral_value():
            raise ValueError("legal_amendment_outcome_quantization_not_exact")
        edit_count = len(plan.amendments) + (len(plan.project.interventions) if plan.project else 0)
        load = sum(item.institutional_load for item in plan.amendments) + (
            plan.project.institutional_load if plan.project else 0
        )
        delay = (stages[0].date - request.start_date).days
        status: _Status = "candidate_eligible"
        if terminal.outcome < prior.minimum_outcome or any(
            stage.model_status == "candidate_blocked" for stage in stages
        ):
            status = "candidate_blocked"
        elif any(stage.model_status != "candidate_eligible" for stage in stages):
            status = "conditional"
        output.append(
            LegalAmendmentAlternative(
                alternative_id=plan.key,
                path=plan.path,
                stages=tuple(stages),
                amendments=tuple(basis.revisions[item.amendment_id] for item in plan.amendments),
                substantive_edits=edit_count,
                institutional_load=load,
                delay_to_first_stage_days=delay,
                full_effect_date=full_effect,
                objective_points=(
                    int(units) * prior.benefit_weight
                    - delay * prior.delay_day_weight
                    - edit_count * prior.independent_edit_weight
                    - load * prior.institutional_load_weight
                ),
                model_status=status,
                next_owner=(
                    request.project_owner if plan.project else plan.amendments[0].competent_owner
                ),
                next_action="review_revised_project"
                if plan.project
                else "review_amendment_proposal",
            )
        )
    return tuple(output)


_MIP = "optimization.integer.budget_milp@1.0.0"


def _eligible(alternatives: Iterable[LegalAmendmentAlternative]) -> list[LegalAmendmentAlternative]:
    return sorted(
        (row for row in alternatives if row.model_status == "candidate_eligible"),
        key=lambda row: (-row.objective_points, row.alternative_id),
    )


def _problem(alternatives: list[LegalAmendmentAlternative]) -> dict[str, object]:
    points = {row.alternative_id: row.objective_points for row in alternatives}
    # Subordinate deterministic tie-break. Deliberately stay within exact numerical MIP integers.
    scale = len(points)
    benefits = {key: points[key] * scale - rank for rank, key in enumerate(sorted(points))}
    if any(abs(value) > 2**30 for value in benefits.values()):
        raise ValueError("legal_amendment_declared_points_outside_exact_solver_range")
    return {
        "problem_id": "bounded_legal_amendment_choices",
        "items": [
            {"item_id": key, "cost": 0, "benefit": value} for key, value in sorted(benefits.items())
        ],
        "constraints": [
            {
                "constraint_id": "select_one",
                "coefficients": dict.fromkeys(benefits, 1),
                "bound": 1,
                "sense": "==",
            }
        ],
    }


def _solve(
    request: LegalAmendmentSearchRequest, alternatives: list[LegalAmendmentAlternative]
) -> _Selection | None:
    from polisyos.foundry.methods import resolve_selected_method
    from polisyos.foundry.methods.backends import MethodDispatcher

    if not alternatives:
        return None
    problem = _problem(alternatives)
    method = resolve_selected_method(_MIP)
    result = MethodDispatcher.get_instance().dispatch(
        method_class=method,
        signature=method.signature,
        state=problem,
        params={"time_limit_seconds": float(request.solver_time_seconds), "relative_gap": 0.0},
        seed=0,
    )
    output = result.output
    selected = tuple(key for key, value in output["variables"].items() if value == 1)
    winner = next((row for row in alternatives if selected == (row.alternative_id,)), None)
    if output["status"] in {"optimal", "feasible"} and winner is None:
        raise ValueError("legal_amendment_native_solver_selection_not_supported")
    # The finite enumeration is separate from solver optimization. A global label depends on both.
    if output["status"] == "optimal" and winner != alternatives[0]:
        raise ValueError("legal_amendment_native_solver_disagreed_with_complete_enumeration")
    return _Selection(
        method_fqn=_MIP,
        problem_sha256=_digest(problem),
        status=output["status"],
        selected_id=winner.alternative_id if winner else None,
        objective_points=winner.objective_points if winner else None,
    )


def _reconcile_proof(
    request: LegalAmendmentSearchRequest,
    proof: _Selection | None,
    eligible: list[LegalAmendmentAlternative],
    unexamined_count: int,
) -> bool:
    if proof is None:
        return False
    if (
        unexamined_count > 0
        or not eligible
        or proof.method_fqn != _MIP
        or proof.problem_sha256 != _digest(_problem(eligible))
    ):
        raise ValueError("legal_amendment_optimizer_receipt_mismatch")
    if proof.status in {"optimal", "feasible"}:
        selected = {row.alternative_id: row.objective_points for row in eligible}
        if (
            proof.selected_id not in selected
            or proof.objective_points != selected[proof.selected_id]
        ):
            raise ValueError("legal_amendment_optimizer_receipt_mismatch")
    elif proof.selected_id is not None or proof.objective_points is not None:
        raise ValueError("legal_amendment_optimizer_receipt_mismatch")
    if proof.status != "optimal":
        return False
    if proof.selected_id != eligible[0].alternative_id:
        raise ValueError("legal_amendment_optimizer_receipt_mismatch")
    # A new time-limited solve may fail to reproduce the historical optimum receipt.
    return proof == _solve(request, eligible)


def _inputs(record: _SearchRecord, pack_ref: ArtifactRef) -> list[InputRef]:
    return [
        _edge(record.request.edition_comparison_ref, "selected_lex_comparison"),
        _edge(pack_ref, "selected_legal_edition"),
        *[
            _edge(
                amendment.initiator_authority_ref,
                f"candidate_authority/{amendment.amendment_id}",
            )
            for amendment in sorted(
                record.request.norm_amendments, key=lambda row: row.amendment_id
            )
            if amendment.initiator_authority_ref is not None
        ],
        *[
            _edge(ref, f"foundry_execution/{key or 'base'}")
            for key, ref in sorted(record.executions.items())
        ],
    ]


def _limit_legacy_amendment_claims(
    alternatives: tuple[LegalAmendmentAlternative, ...],
) -> tuple[LegalAmendmentAlternative, ...]:
    """Keep old result bytes readable while projecting missing authority as a limitation."""
    limited = []
    for alternative in alternatives:
        if not alternative.amendments:
            limited.append(alternative)
            continue
        stages = []
        for stage in alternative.stages:
            limitations = {
                case_id: tuple(
                    dict.fromkeys(
                        (*reasons, "legacy_initiator_authority_not_independently_verified")
                    )
                )
                for case_id, reasons in stage.limitations_by_case.items()
            }
            stages.append(
                stage.model_copy(
                    update={
                        "limitations_by_case": limitations,
                        "model_status": (
                            "candidate_blocked"
                            if stage.model_status == "candidate_blocked"
                            else "conditional"
                        ),
                    }
                )
            )
        limited.append(
            alternative.model_copy(
                update={
                    "stages": tuple(stages),
                    "model_status": (
                        "candidate_blocked"
                        if alternative.model_status == "candidate_blocked"
                        else "conditional"
                    ),
                }
            )
        )
    return tuple(limited)


def execute_legal_amendment_search(
    store: FileSystemCAS,
    request: LegalAmendmentSearchRequest,
    *,
    trust: LegalCorpusTrust,
) -> ArtifactRef:
    """Recheck legal edit combinations with Lex and replay affected Foundry programs."""
    search_started = perf_counter_ns()
    basis = _basis(store, request, trust)
    plan_window = _plans(request, limit=request.max_alternatives)
    checked = plan_window.checked
    projects = {p.project.edit_id: p.project for p in checked if p.project}
    executions = {
        "": request.base_execution_ref,
        **{
            key: _execute_project(store, request, basis, project)
            for key, project in sorted(projects.items())
        },
    }
    measured = _outcomes(store, request, basis, executions)
    baseline = _evaluate_stage(request, basis, request.start_date, None, (), measured)
    paths = _alternatives(request, basis, checked, measured)
    proof = _solve(request, _eligible(paths)) if plan_window.unexamined_count == 0 else None
    record = _SearchRecord(
        request=request,
        executions=executions,
        baseline=baseline,
        alternatives=paths,
        optimization_receipt=proof,
        search_menu_contract="bounded_symbolic_v2",
        search_candidate_menu_ids=plan_window.candidate_ids,
        search_candidate_menu_total=plan_window.candidate_total,
        search_candidate_menu_digest=plan_window.candidate_menu_digest,
        search_dependency_exclusion_counts=plan_window.dependency_exclusion_counts,
        search_considered_alternative_ids=tuple(plan.key for plan in checked),
        search_unexamined_alternative_count=plan_window.unexamined_count,
        search_elapsed_ms=(perf_counter_ns() - search_started) // 1_000_000,
        search_stop_reason=(
            "all_candidates_checked"
            if plan_window.unexamined_count == 0
            else "alternative_budget_exhausted"
        ),
    )
    return store.put_json(
        record.model_dump(mode="json"),
        PutOptions(
            kind=_KIND,
            media_type="application/json",
            schema=_SCHEMA,
            producer=_PRODUCER,
            inputs=_inputs(record, basis.pack_ref),
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )


def read_legal_amendment_search(
    store: FileSystemCAS,
    ref: ArtifactRef,
    *,
    trust: LegalCorpusTrust,
) -> LegalAmendmentSearchRead:
    """Reconcile the input graph and evidence before projecting the bounded answer."""
    _edge(ref, "selected_amendment_comparison")
    manifest = store.get_manifest(ref)
    current = manifest.artifact_schema == _SCHEMA and manifest.producer == _PRODUCER
    previous = (
        manifest.artifact_schema == _PREVIOUS_SCHEMA and manifest.producer == _PREVIOUS_PRODUCER
    )
    legacy = manifest.artifact_schema == _LEGACY_SCHEMA and manifest.producer == _LEGACY_PRODUCER
    if ref.kind != _KIND or not (current or previous or legacy):
        raise ValueError("legal_amendment_result_owner_or_schema_refused")
    record = _SearchRecord.model_validate(load_core_json_artifact(store, ref))
    request = record.request
    basis = _basis(store, request, trust, legacy_record=legacy)
    if list(manifest.inputs) != _inputs(record, basis.pack_ref):
        raise ValueError("legal_amendment_result_input_lineage_refused")
    plan_window = _plans(request, limit=request.max_alternatives)
    checked = plan_window.checked
    keys = {"", *(p.project.edit_id for p in checked if p.project)}
    if set(record.executions) != keys or record.executions[""] != request.base_execution_ref:
        raise ValueError("legal_amendment_execution_denominator_changed")
    if legacy:
        if any(
            value is not None
            for value in (
                record.search_candidate_menu_ids,
                record.search_dependency_exclusions,
                record.search_considered_alternative_ids,
                record.search_unexamined_alternative_ids,
                record.search_elapsed_ms,
                record.search_stop_reason,
            )
        ):
            raise ValueError("legal_amendment_legacy_search_receipt_unexpected")
    elif previous:
        old_checked, old_candidate_ids, old_remaining_ids, old_exclusions = _legacy_plan_window(
            request, limit=request.max_alternatives
        )
        if (
            record.search_candidate_menu_ids != old_candidate_ids
            or record.search_dependency_exclusions != old_exclusions
            or record.search_considered_alternative_ids != tuple(plan.key for plan in old_checked)
            or record.search_unexamined_alternative_ids != old_remaining_ids
            or record.search_stop_reason
            != (
                "all_candidates_checked"
                if not old_remaining_ids
                else "alternative_budget_exhausted"
            )
        ):
            raise ValueError("legal_amendment_search_menu_denominator_changed")
    elif (
        record.search_menu_contract != "bounded_symbolic_v2"
        or record.search_candidate_menu_ids != plan_window.candidate_ids
        or record.search_candidate_menu_total != plan_window.candidate_total
        or record.search_candidate_menu_digest != plan_window.candidate_menu_digest
        or record.search_dependency_exclusion_counts != plan_window.dependency_exclusion_counts
        or record.search_considered_alternative_ids != tuple(plan.key for plan in checked)
        or record.search_unexamined_alternative_count != plan_window.unexamined_count
        or record.search_stop_reason
        != (
            "all_candidates_checked"
            if plan_window.unexamined_count == 0
            else "alternative_budget_exhausted"
        )
    ):
        raise ValueError("legal_amendment_search_menu_denominator_changed")
    measured = _outcomes(store, request, basis, record.executions)
    baseline = _evaluate_stage(request, basis, request.start_date, None, (), measured)
    paths = _alternatives(request, basis, checked, measured, authority_review=not legacy)
    replay = record.model_copy(update={"baseline": baseline, "alternatives": paths})
    if record.model_dump(mode="json") != replay.model_dump(mode="json"):
        raise ValueError("legal_amendment_recomputed_paths_changed")
    if legacy:
        paths = _limit_legacy_amendment_claims(paths)
    eligible = _eligible(paths)
    best = eligible[0] if eligible else None
    if previous:
        (
            _,
            previous_candidate_ids,
            previous_remaining_ids,
            previous_exclusions,
        ) = _legacy_plan_window(request, limit=request.max_alternatives)
        candidate_menu_ids = previous_candidate_ids
        dependency_exclusions = previous_exclusions
        unexamined_ids = previous_remaining_ids
        candidate_total: int | None = len(previous_candidate_ids)
        unexamined_count: int | None = len(previous_remaining_ids)
        unexamined_id_status = "exact"
        candidate_menu_digest: str | None = plan_window.candidate_menu_digest
        dependency_exclusion_counts = plan_window.dependency_exclusion_counts
    elif legacy:
        candidate_menu_ids = tuple(row.alternative_id for row in paths)
        dependency_exclusions = {}
        unexamined_ids = ()
        candidate_total = None
        unexamined_count = None
        unexamined_id_status = "legacy_unknown"
        candidate_menu_digest = None
        dependency_exclusion_counts = {}
    else:
        candidate_menu_ids = plan_window.candidate_ids
        dependency_exclusions = {}
        unexamined_ids = ()
        candidate_total = plan_window.candidate_total
        unexamined_count = plan_window.unexamined_count
        unexamined_id_status = "not_materialized" if plan_window.unexamined_count > 0 else "exact"
        candidate_menu_digest = plan_window.candidate_menu_digest
        dependency_exclusion_counts = plan_window.dependency_exclusion_counts
    proved = (
        _reconcile_proof(
            request,
            record.optimization_receipt,
            eligible,
            unexamined_count if unexamined_count is not None else 1,
        )
        if not legacy
        else False
    )
    status = (
        "proved_on_selected_menu"
        if proved
        else "best_found"
        if best
        else "incomplete_no_eligible_path"
        if unexamined_count is None or unexamined_count > 0
        else "no_eligible_path"
    )
    projection = record.model_dump()
    projection.update(
        {
            "result_ref": ref,
            "alternatives": paths,
            "chosen_id": best.alternative_id if best else None,
            "unexamined_alternative_ids": unexamined_ids,
            "unexamined_alternative_count": unexamined_count,
            "unexamined_id_status": unexamined_id_status,
            "optimization_status": status,
            "objective_upper_bound": best.objective_points if proved and best else None,
            "objective_bound_status": (
                "legacy_unreconciled"
                if legacy
                else "selected_menu_optimum"
                if proved
                else "not_established"
            ),
            "transition_horizon_start": request.start_date,
            "transition_horizon_end": max(
                (case.date for case in basis.cases), default=request.start_date
            ),
            "candidate_menu_ids": candidate_menu_ids,
            "candidate_menu_total": candidate_total,
            "candidate_menu_digest": candidate_menu_digest,
            "dependency_exclusions": dependency_exclusions,
            "dependency_exclusion_counts": dependency_exclusion_counts,
            "considered_alternative_ids": tuple(plan.key for plan in checked),
            "search_budget": request.max_alternatives,
            "search_elapsed_ms": record.search_elapsed_ms if not legacy else None,
            "search_stop_reason": record.search_stop_reason if not legacy else None,
            "legacy_reconciliation_status": (
                "legacy_authority_unverified" if legacy else "current"
            ),
        }
    )
    return LegalAmendmentSearchRead.model_validate(projection)
