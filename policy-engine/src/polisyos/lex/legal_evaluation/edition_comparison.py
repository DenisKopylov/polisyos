"""Compare exact legal editions and competing readings on declared local cases.

Lex owns the expression evaluation and NormPack impact report. The independent
corpus inventory owns coverage. A candidate calculation carries neither
authority to interpret law nor permission to act.
"""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Annotated, ClassVar, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    model_validator,
)

from polisyos.core.artifacts import (
    ArtifactRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import ComplianceIssue, IssueSeverity
from polisyos.core.governance import (
    ExpressionSecurityError,
    LegalPass,
    PassContext,
    SafeExpressionEvaluator,
    ValidationProfile,
)
from polisyos.ir import NormPack
from polisyos.lex.knowledge.multilingual_assurance import (
    ActionProfile,
    SourceRenditionAssurance,
    changed_actions,
    read_source_rendition_assurance,
    run_source_rendition_assurance,
)
from polisyos.lex.legal_evaluation.impact_diff import (
    NormImpactAnalyzer,
    load_norm_impact_report,
)
from polisyos.lex.normpack.applicability import applies_to_context
from polisyos.lex.normpack.diff import diff_norm_packs

if TYPE_CHECKING:
    from polisyos.core.artifacts import FileSystemCAS, InputRef
    from polisyos.ir import NormRule
    from polisyos.lex.knowledge.multilingual_assurance import SourceRendition
    from polisyos.lex.legal_evaluation.impact_diff import NormImpactReport
    from polisyos.lex.normpack.corpus_review import LegalCorpusTrust

_KIND = "lex.legal_edition_comparison"
_SCHEMA = "polisyos.lex.LegalEditionComparison"
_PRODUCER = ProducerInfo(component=__name__, version="1.0")
_RULE = "lex.edition_comparison.expr_ast.v1"
_BACKEND = "expr_ast"
_CASE_KEYS = {"date_iso", "action_id", "group_id", "norm_pack"}
_ISSUE_WITHOUT_VERDICT = {
    "EVAL_ERROR",
    "NO_EXPRESSIONS",
    "SECURITY_VIOLATION",
    "UNEXPECTED_ERROR",
    "WHEN_EVAL_ERROR",
}
_SOURCE_CONTENT_REPLAYED = {"verified", "unresolved_dependency"}
_Label = Annotated[str, Field(min_length=1, max_length=200, pattern=r"\S")]
_Fact = StrictBool | StrictInt | StrictStr
_Disposition = Literal["candidate_compliant", "candidate_blocked", "conditional"]


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class LegalEditionCase(_Contract):
    """One fact pattern tied to its exact subject, action, and policy date."""

    case_id: _Label
    date: date
    action_id: _Label
    group_id: _Label
    facts: dict[_Label, _Fact]

    @model_validator(mode="after")
    def _bound_context(self) -> LegalEditionCase:
        if self.facts.keys() & _CASE_KEYS:
            raise ValueError("legal_case_facts_shadow_selected_context")
        return self


class LegalEditionBranch(_Contract):
    """One interpretation expressed as two exact selected native NormPacks."""

    branch_id: _Label
    baseline_pack_ref: ArtifactRef
    proposed_pack_ref: ArtifactRef


class LegalEditionComparisonRequest(_Contract):
    """Compare a finite set of cases against independently inventoried sources."""

    corpus_ref: ArtifactRef
    branches: tuple[LegalEditionBranch, ...] = Field(min_length=1, max_length=24)
    cases: tuple[LegalEditionCase, ...] = Field(min_length=1, max_length=256)

    @model_validator(mode="after")
    def _unique_inputs(self) -> LegalEditionComparisonRequest:
        if len({branch.branch_id for branch in self.branches}) != len(self.branches):
            raise ValueError("legal_edition_duplicate_interpretation")
        if len({case.case_id for case in self.cases}) != len(self.cases):
            raise ValueError("legal_edition_duplicate_case")
        if len(self.branches) * len(self.cases) > 1024:
            raise ValueError("legal_edition_evaluation_limit")
        return self


class LegalCaseEvaluation(_Contract):
    """Calculated disposition of the supplied expression-profile rules."""

    status: _Disposition
    applicable_norm_ids: tuple[str, ...]
    skipped_norm_ids: tuple[str, ...]
    findings: tuple[ComplianceIssue, ...]
    limitations: tuple[str, ...]


class LegalEditionBinding(_Contract):
    """Content-addressed citation connecting a rule to a selected corpus rendition."""

    norm_id: str
    requirement_id: str
    act_id: str
    version_id: str
    provision_id: str
    language: str
    effective_from: date
    effective_until: date | None
    text_sha256: str
    source_ref: ArtifactRef
    relation_ref: ArtifactRef


class LegalEditionComparisonRow(_Contract):
    """Native outcomes and scope for one case under one interpretation."""

    branch_id: str
    case_id: str
    date: date
    group_id: str
    action_id: str
    baseline_pack_ref: ArtifactRef
    proposed_pack_ref: ArtifactRef
    edition_change_date: date
    effective_edition: Literal["baseline", "proposed"]
    baseline: LegalCaseEvaluation
    proposed: LegalCaseEvaluation
    candidate_disposition: _Disposition
    changed_action_sets: tuple[str, ...]
    baseline_bindings: tuple[LegalEditionBinding, ...]
    proposed_bindings: tuple[LegalEditionBinding, ...]
    open_source_requirements: tuple[str, ...]
    source_coverage: Literal["complete_candidate", "limited"]
    impact_report_ref: ArtifactRef


class _Record(_Contract):
    ARTIFACT_KIND: ClassVar[str] = _KIND
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = _SCHEMA
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    schema_version: Literal["1.0"] = "1.0"
    rule_version: Literal["lex.edition_comparison.expr_ast.v1"] = _RULE
    request: LegalEditionComparisonRequest
    assurance_ref: ArtifactRef
    rows: tuple[LegalEditionComparisonRow, ...]
    compared_count: int
    changed_count: int
    changed_case_ids: tuple[str, ...]
    authority_purpose: Literal["finite_candidate_interpretation"] = (
        "finite_candidate_interpretation"
    )
    may_not_use_for: tuple[str, ...] = (
        "verified_current_permission",
        "institutional_competence",
        "legal_equivalence",
        "outside_tested_denominator",
        "publication_authority",
    )


class LegalEditionComparisonRead(_Record):
    """Fresh readback of the enacted alternative and its exact source renditions."""

    comparison_ref: ArtifactRef
    assurance: SourceRenditionAssurance


def _context(case: LegalEditionCase) -> dict[str, _Fact]:
    return {
        **case.facts,
        "date_iso": case.date.isoformat(),
        "action_id": case.action_id,
        "group_id": case.group_id,
    }


def _requires_unmodeled_scope(norm: NormRule) -> bool:
    scope = norm.applicability
    return bool(
        scope.jurisdiction.all_of
        or scope.jurisdiction.none_of
        or scope.conditions
        or scope.exceptions
        or any(
            selector.any_of or selector.all_of or selector.none_of
            for entity in (scope.subject, scope.object)
            for selector in (entity.actors, entity.concepts)
        )
    )


def _selected_rules(
    pack: NormPack, case: LegalEditionCase
) -> tuple[list[NormRule], tuple[str, ...], tuple[str, ...]]:
    active = []
    skipped = []
    limitations = []
    evaluator = SafeExpressionEvaluator(_context(case))
    for rule in pack.norms:
        if _requires_unmodeled_scope(rule) or _BACKEND not in rule.backend_refs:
            limitations.append(f"{rule.norm_id}:unsupported_rule_scope")
            continue
        try:
            applies = applies_to_context(
                applicability=rule.applicability,
                jurisdiction_norm=pack.jurisdiction,
                as_of_iso=case.date.isoformat(),
            )
        except (TypeError, ValueError):
            limitations.append(f"{rule.norm_id}:temporal_scope_unresolved")
            continue
        if not applies:
            skipped.append(rule.norm_id)
            continue
        metadata = rule.backend_metadata
        when = metadata.get("when")
        if when is not None:
            try:
                condition = _boolean_expression(evaluator, when)
            except (ArithmeticError, TypeError, ValueError, ExpressionSecurityError):
                limitations.append(f"{rule.norm_id}:condition_unresolved")
                continue
            if not condition:
                skipped.append(rule.norm_id)
                continue
        expressions = tuple(metadata[name] for name in ("must", "must_not") if name in metadata)
        if not expressions:
            limitations.append(f"{rule.norm_id}:expression_missing")
            continue
        try:
            for expression in expressions:
                _boolean_expression(evaluator, expression)
        except (ArithmeticError, TypeError, ValueError, ExpressionSecurityError):
            limitations.append(f"{rule.norm_id}:expression_unresolved")
            continue
        active.append(rule)
    return active, tuple(skipped), tuple(limitations)


def _boolean_expression(evaluator: SafeExpressionEvaluator, expression: object) -> bool:
    if not isinstance(expression, str):
        raise TypeError("Expected an expression string.")
    result = evaluator.evaluate(expression)
    if not isinstance(result, bool):
        raise TypeError("Expected a boolean expression result.")
    return result


def evaluate_legal_edition_case(pack: NormPack, case: LegalEditionCase) -> LegalCaseEvaluation:
    """Evaluate one candidate case with the configured native LegalPass."""
    active, skipped, absent = _selected_rules(pack, case)
    state = {**_context(case), "norm_pack": pack.model_copy(update={"norms": active})}
    findings = tuple(
        LegalPass(backend=_BACKEND, enabled=True).validate(
            PassContext(
                ir=None,
                state=state,
                registry_bundle=None,
                profile=ValidationProfile.strict(),
                run_id=case.case_id,
            )
        )
    )
    open_issues = tuple(
        f"{':'.join(str(part) for part in issue.path)}:{issue.code}"
        for issue in findings
        if issue.code in _ISSUE_WITHOUT_VERDICT
    )
    limitations = (*absent, *open_issues)
    if not pack.norms:
        limitations = (*limitations, "empty_norm_pack")
    blocked = any(
        issue.severity == IssueSeverity.BLOCKER and issue.code not in _ISSUE_WITHOUT_VERDICT
        for issue in findings
    )
    return LegalCaseEvaluation(
        status="candidate_blocked"
        if blocked
        else "conditional"
        if limitations
        else "candidate_compliant",
        applicable_norm_ids=tuple(rule.norm_id for rule in active),
        skipped_norm_ids=skipped,
        findings=findings,
        limitations=limitations,
    )


def _selected_pack(cas: FileSystemCAS, ref: ArtifactRef) -> NormPack:
    if (
        ref.manifest_profile_sha256 is None
        or ref.kind != "lex.norm_pack"
        or ref.media_type != "application/json"
    ):
        raise ValueError("legal_edition_exact_norm_pack_required")
    manifest = cas.get_manifest(ref)
    if (
        manifest.artifact_schema != SchemaInfo(name="polisyos.ir.NormPack", version="1.0")
        or not cas.verify(ref).ok
    ):
        raise ValueError("legal_edition_norm_pack_unverified")
    pack = NormPack.model_validate(load_core_json_artifact(cas, ref))
    if len({norm.norm_id for norm in pack.norms}) != len(pack.norms):
        raise ValueError("legal_edition_norm_pack_duplicate_norm")
    return pack


def _bindings(
    pack: NormPack, renditions: tuple[SourceRendition, ...]
) -> tuple[tuple[LegalEditionBinding, ...], tuple[tuple[str, str], ...]]:
    bound: list[LegalEditionBinding] = []
    missing: set[tuple[str, str]] = set()
    for norm in pack.norms:
        if not norm.provision_refs:
            missing.add((norm.norm_id, "missing_provision"))
        for provision in norm.provision_refs:
            if not provision.citations:
                missing.add((norm.norm_id, f"{provision.provision_id}:missing_citation"))
            for citation in provision.citations:
                candidates = {
                    (member.requirement_id, artifact_ref_identity_key(member.relation_ref)): member
                    for member in renditions
                    if member.disposition in _SOURCE_CONTENT_REPLAYED
                    and member.jurisdiction == pack.jurisdiction
                    and member.act_id == citation.doc.doc_id
                    and member.version_id == citation.doc.doc_version_id
                    and member.provision_id == provision.provision_id
                    and member.quote_sha256 == citation.text_hash
                    and (citation.quote_hash is None or member.quote_sha256 == citation.quote_hash)
                    and (citation.locator is None or member.locator == citation.locator)
                    and member.source_ref is not None
                    and member.relation_ref is not None
                    and str(member.relation_ref.artifact_id) == citation.evidence_ref
                    and (
                        citation.doc.doc_version_ref is None
                        or str(member.source_ref.artifact_id) == citation.doc.doc_version_ref
                    )
                }
                if len(candidates) != 1 or citation.text_hash is None:
                    missing.add((norm.norm_id, f"{provision.provision_id}:unbound_citation"))
                    continue
                (member,) = candidates.values()
                bound.append(
                    LegalEditionBinding.model_validate(
                        {
                            "norm_id": norm.norm_id,
                            "requirement_id": member.requirement_id,
                            "act_id": member.act_id,
                            "version_id": member.version_id,
                            "provision_id": member.provision_id,
                            "language": member.language,
                            "effective_from": member.effective_from,
                            "effective_until": member.effective_until,
                            "text_sha256": citation.text_hash,
                            "source_ref": member.source_ref,
                            "relation_ref": member.relation_ref,
                        }
                    )
                )
    return tuple(bound), tuple(sorted(missing))


def _action_profile(case: LegalEditionCase, result: LegalCaseEvaluation) -> ActionProfile:
    return ActionProfile(
        allowed=(case.action_id,) if result.status == "candidate_compliant" else (),
        required=(),
        forbidden=(case.action_id,) if result.status == "candidate_blocked" else (),
    )


def _evaluation_report(
    cas: FileSystemCAS,
    baseline: NormPack,
    proposed: NormPack,
    case: LegalEditionCase,
    selected_ref: ArtifactRef | None,
) -> ArtifactRef:
    def semantics(report: NormImpactReport) -> dict[str, object]:
        return report.model_dump(
            mode="json",
            exclude={
                "schema_version",
                "norm_diff_ref",
                "norm_diff_artifact_ref",
                "cas_artifact_id",
                "cas_artifact_ref",
            },
        )

    # The same native LegalPass supplies both the marked scope and the report.
    before = baseline.model_copy(update={"norms": _selected_rules(baseline, case)[0]})
    after = proposed.model_copy(update={"norms": _selected_rules(proposed, case)[0]})
    analyzer = NormImpactAnalyzer(
        cas, passes=("legal",), legal_backend=_BACKEND, report_schema_version="1.1"
    )
    expected = analyzer.analyze(before, after, context=_context(case), persist=selected_ref is None)
    if selected_ref is not None:
        selected = load_norm_impact_report(cas, selected_ref)
        if (
            selected.diff_binding != "exact_selected"
            or selected.diff != diff_norm_packs(before, after)
            or semantics(selected.report) != semantics(expected)
        ):
            raise ValueError("legal_edition_native_report_replay_mismatch")
        return selected_ref
    if expected.cas_artifact_ref is None:
        raise ValueError("legal_edition_native_report_missing")
    return expected.cas_artifact_ref


def _case_source_scope(
    case: LegalEditionCase,
    assurance: SourceRenditionAssurance,
    current_bindings: list[LegalEditionBinding],
) -> tuple[set[str], dict[str, SourceRendition]]:
    period = next(
        (window for window in assurance.windows if window.start <= case.date < window.end), None
    )
    if period is None:
        return {"case_outside_inventoried_window"}, {}
    if case.action_id not in period.required_by_action:
        return {"action_outside_inventoried_scope"}, {}
    required = set(period.required_by_action[case.action_id])
    selected = {
        member.requirement_id: member
        for member in assurance.renditions
        if member.segment_start == period.start and member.requirement_id in required
    }
    represented = {
        (binding.requirement_id, artifact_ref_identity_key(binding.relation_ref))
        for binding in current_bindings
    }
    verified = {
        member.requirement_id
        for member in selected.values()
        if member.disposition == "verified"
        and member.relation_ref is not None
        and (member.requirement_id, artifact_ref_identity_key(member.relation_ref)) in represented
    }
    return required - verified, selected


def _record(
    cas: FileSystemCAS,
    request: LegalEditionComparisonRequest,
    assurance_ref: ArtifactRef,
    assurance: SourceRenditionAssurance,
    existing: dict[tuple[str, str], ArtifactRef] | None = None,
) -> _Record:
    rows: list[LegalEditionComparisonRow] = []
    refs = {
        artifact_ref_identity_key(ref): ref
        for branch in request.branches
        for ref in (branch.baseline_pack_ref, branch.proposed_pack_ref)
    }
    packs = {key: _selected_pack(cas, ref) for key, ref in refs.items()}
    resolved = {ref: _bindings(pack, assurance.renditions) for ref, pack in packs.items()}
    branch_keys = {}
    for branch in request.branches:
        old_key = artifact_ref_identity_key(branch.baseline_pack_ref)
        new_key = artifact_ref_identity_key(branch.proposed_pack_ref)
        baseline, proposed = packs[old_key], packs[new_key]
        if (
            baseline.jurisdiction != assurance.jurisdiction
            or proposed.jurisdiction != assurance.jurisdiction
            or not baseline.effective_date
            or not proposed.effective_date
        ):
            raise ValueError("legal_edition_packs_not_comparable")
        effective = date.fromisoformat(proposed.effective_date)
        if effective < date.fromisoformat(baseline.effective_date):
            raise ValueError("legal_edition_proposed_before_baseline")
        branch_keys[branch.branch_id] = old_key, new_key, effective
    for case in request.cases:
        source_scope, selected_sources = _case_source_scope(
            case,
            assurance,
            [
                binding
                for old_key, new_key, effective in branch_keys.values()
                for binding in resolved[new_key if case.date >= effective else old_key][0]
            ],
        )
        for branch in request.branches:
            old_key, new_key, effective = branch_keys[branch.branch_id]
            baseline, proposed = packs[old_key], packs[new_key]
            old_bindings, old_missing = resolved[old_key]
            new_bindings, new_missing = resolved[new_key]
            after = case.date >= effective
            selected = proposed if after else baseline
            old = evaluate_legal_edition_case(baseline, case)
            new = evaluate_legal_edition_case(selected, case) if after else old
            held = source_scope | {
                f"{norm}:{reason}"
                for norm, reason in old_missing
                if norm in old.applicable_norm_ids
            }
            old_date = date.fromisoformat(str(baseline.effective_date))
            if max((item.effective_from for item in old_bindings), default=None) != old_date:
                held.add("baseline_edition_date_unbound")
            selected_bindings = new_bindings if after else old_bindings
            held.update(
                item.requirement_id
                for item in selected_bindings
                if item.norm_id in new.applicable_norm_ids
                and item.requirement_id in selected_sources
                and item.relation_ref
                not in selected_sources[item.requirement_id].expected_relation_refs
            )
            observed_activation = max((item.effective_from for item in new_bindings), default=None)
            if after:
                held.update(
                    f"{norm}:{reason}"
                    for norm, reason in new_missing
                    if norm in new.applicable_norm_ids
                )
            if observed_activation != effective and (
                after or (observed_activation is not None and case.date >= observed_activation)
            ):
                held.add("proposed_edition_date_unbound")
            key = branch.branch_id, case.case_id
            impact = _evaluation_report(
                cas, baseline, selected, case, existing[key] if existing is not None else None
            )
            rows.append(
                LegalEditionComparisonRow(
                    branch_id=branch.branch_id,
                    case_id=case.case_id,
                    date=case.date,
                    group_id=case.group_id,
                    action_id=case.action_id,
                    baseline_pack_ref=branch.baseline_pack_ref,
                    proposed_pack_ref=branch.proposed_pack_ref,
                    edition_change_date=effective,
                    effective_edition="proposed" if after else "baseline",
                    baseline=old,
                    proposed=new,
                    candidate_disposition="conditional" if held else new.status,
                    changed_action_sets=changed_actions(
                        _action_profile(case, old), _action_profile(case, new)
                    ),
                    baseline_bindings=old_bindings,
                    proposed_bindings=new_bindings,
                    open_source_requirements=tuple(sorted(held)),
                    source_coverage="limited" if held else "complete_candidate",
                    impact_report_ref=impact,
                )
            )
    changed = [row for row in rows if row.changed_action_sets]
    return _Record(
        request=request,
        assurance_ref=assurance_ref,
        rows=tuple(rows),
        compared_count=len(rows),
        changed_count=len(changed),
        changed_case_ids=tuple(sorted({row.case_id for row in changed})),
    )


def _inputs(record: _Record) -> list[InputRef]:
    refs = [
        (record.request.corpus_ref, "legal_corpus_review"),
        (record.assurance_ref, "source_rendition_assurance"),
        *(
            (ref, role)
            for branch in record.request.branches
            for ref, role in (
                (branch.baseline_pack_ref, "baseline_norm_pack"),
                (branch.proposed_pack_ref, "proposed_norm_pack"),
            )
        ),
        *((row.impact_report_ref, "case_impact_report") for row in record.rows),
    ]
    unique = {(role, artifact_ref_identity_key(ref)): (ref, role) for ref, role in refs}
    return [input_ref_from_artifact_ref(ref, role=role) for ref, role in unique.values()]


def compare_legal_editions(
    cas: FileSystemCAS, request: LegalEditionComparisonRequest, *, trust: LegalCorpusTrust
) -> ArtifactRef:
    """Evaluate a selected legal comparison and persist its exact native proof chain."""
    request = LegalEditionComparisonRequest.model_validate(request)
    ref = run_source_rendition_assurance(cas, request.corpus_ref, trust=trust)
    assurance = read_source_rendition_assurance(cas, ref, trust=trust)
    record = _record(cas, request, ref, assurance)
    return cas.put_json(
        record.model_dump(mode="json"),
        PutOptions(
            kind=_KIND,
            media_type="application/json",
            schema=SchemaInfo(name=_SCHEMA, version="1.0"),
            producer=_PRODUCER,
            inputs=_inputs(record),
        ),
        return_selected_profile=True,
    )


def read_legal_edition_comparison(
    cas: FileSystemCAS, ref: ArtifactRef, *, trust: LegalCorpusTrust
) -> LegalEditionComparisonRead:
    """Reconcile the original source, case denominator, and each selected Lex report."""
    if ref.manifest_profile_sha256 is None:
        raise ValueError("legal_edition_exact_comparison_required")
    record = validate_core_model_json_artifact(_Record, cas, ref)
    manifest = cas.get_manifest(ref)
    if manifest.producer != _PRODUCER or list(manifest.inputs) != _inputs(record):
        raise ValueError("legal_edition_report_lineage_changed")
    assurance = read_source_rendition_assurance(cas, record.assurance_ref, trust=trust)
    if assurance.corpus_ref != record.request.corpus_ref:
        raise ValueError("legal_edition_wrong_source_assurance")
    selected = {(row.branch_id, row.case_id): row.impact_report_ref for row in record.rows}
    expected = {
        (branch.branch_id, case.case_id)
        for branch in record.request.branches
        for case in record.request.cases
    }
    if len(selected) != len(record.rows) or selected.keys() != expected:
        raise ValueError("legal_edition_case_denominator_changed")
    fresh = _record(cas, record.request, record.assurance_ref, assurance, existing=selected)
    if record.model_dump(mode="json") != fresh.model_dump(mode="json"):
        raise ValueError("legal_edition_case_results_changed")
    return LegalEditionComparisonRead(**fresh.model_dump(), comparison_ref=ref, assurance=assurance)
