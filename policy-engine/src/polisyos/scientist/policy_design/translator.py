"""Bounded policy translator worker and deterministic compliance pass."""

from __future__ import annotations

import asyncio
import json
import re
from math import ceil, isclose
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from polisyos.common.serialization import extract_llm_json_object
from polisyos.core.artifacts import ArtifactStore, ArtifactWriteOptions
from polisyos.core.artifacts.manifest import ArtifactRef, InputRef
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.scientist.methods.search.readiness import DecisionReadinessContract
from polisyos.scientist.orchestration.engine.budget import BudgetState
from polisyos.scientist.orchestration.llm._translator_materialization import (
    TRANSLATOR_INPUT_KIND,
    TRANSLATOR_ROLES,
    TranslatorMaterialization,
    translator_materialization_scope,
)
from polisyos.scientist.orchestration.llm.budget_enforcer import LLMBudgetEnforcer
from polisyos.scientist.orchestration.llm.factory import create_traced_gateway_client
from polisyos.scientist.policy_design.output import (
    ChampionPolicyDossier,
    ConstraintSatisfactionReport,
    ImplementationPlan,
    PolicyBrief,
    PolicyBriefTextField,
    PolicyRiskNote,
    RecommendedAction,
    SubgroupImpactEntry,
    SubgroupImpactReport,
    TradeoffRow,
    TranslatorCandidateSection,
    TranslatorClaimBasis,
    TranslatorComplianceDiagnosticReport,
    TranslatorComplianceFinding,
    UncertaintyReport,
    persist_policy_brief,
)
from polisyos.scientist.policy_design.prompts import (
    build_policy_translator_user_payload,
    get_policy_translator_prompt,
)


class PolicyTranslatorConfig(BaseModel):
    """LLM budget and fallback settings for translating policy dossiers into delivery-ready text."""

    model_config = ConfigDict(extra="forbid")

    model_name: str = "gpt-5.4"
    provider_hint: str | None = None
    max_tokens: int = Field(default=1800, ge=256, le=4000)
    temperature: float = Field(default=0.1, ge=0.0, le=1.0)
    budget_keys: list[str] = Field(default_factory=lambda: ["policy_translator", "policy_briefing"])
    fallback_on_error: bool = True


class TranslatorInputBundle(BaseModel):
    """Joined evidence pack handed to the translator and its compliance checks."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    dossier: ChampionPolicyDossier
    readiness_contract: DecisionReadinessContract
    constraint_report: ConstraintSatisfactionReport
    subgroup_report: SubgroupImpactReport
    uncertainty_report: UncertaintyReport
    implementation_plan: ImplementationPlan | None = None
    budget_state: BudgetState | None = None
    run_id: str = Field(default="policy_translator", min_length=1)
    metadata: dict[str, Any] = Field(default_factory=dict)


def _translator_payload(bundle: TranslatorInputBundle) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for role in TRANSLATOR_ROLES:
        value = getattr(bundle, role)
        payload[role] = value.model_dump(mode="json") if value is not None else None
    return payload


def materialize_translator_inputs(
    store: ArtifactStore, bundle: TranslatorInputBundle
) -> TranslatorMaterialization:
    """Persist the actual finite translator inputs as selected CAS views.

    Args:
        store: The CAS owner that writes and later reads each selected view.
        bundle: The exact candidate input to the translator.

    Returns:
        A materialization for an optional scoped reuse attempt. It confers no
        current permission or authority: the cache checks the actual call and
        a current authorizer independently admits the selected evidence.
    """
    payload = _translator_payload(bundle)
    role_refs: list[tuple[str, ArtifactRef | None]] = []
    for role in TRANSLATOR_ROLES:
        value = payload[role]
        if value is None:
            if role != "implementation_plan":
                raise ValueError("translator_required_input_missing")
            role_refs.append((role, None))
            continue
        content = json.dumps(
            {"role": role, "value": value},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        ref = store.put_bytes(
            content,
            ArtifactWriteOptions(kind=TRANSLATOR_INPUT_KIND, media_type="application/json"),
            return_selected_profile=True,
        )
        role_refs.append((role, ref))
    return TranslatorMaterialization(store=store, role_refs=tuple(role_refs))


class TranslatorComplianceResult(BaseModel):
    """Outcome of translator compliance checks over the generated policy brief or bundle."""

    model_config = ConfigDict(extra="forbid")

    passed: bool
    findings: list[TranslatorComplianceFinding] = Field(default_factory=list)
    claim_basis: list[TranslatorClaimBasis] = Field(default_factory=list)
    candidate_sections: list[TranslatorCandidateSection] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    diagnostic_artifact_ref: ArtifactRef | None = None


class DeterministicPolicyTranslator:
    """Structured fallback translator that never invents facts."""

    def translate(self, bundle: TranslatorInputBundle) -> PolicyBrief:
        subgroup_harms = [entry.label for entry in bundle.subgroup_report.harmed_subgroups]
        tradeoffs = [
            TradeoffRow(
                axis=name,
                champion_value=f"{value:.4f}",
                rationale=f"Technical objective {name} is {value:.4f} in the dossier.",
            )
            for name, value in sorted(bundle.dossier.objective_summary.items())
        ]
        uncertainty_highlights = [
            f"{name}: {value:.3f}"
            for name, value in sorted(bundle.uncertainty_report.uncertainties.items())
        ]
        risks = [
            PolicyRiskNote(
                title="Subgroup harm",
                severity="warning",
                description=f"Potential negative effect on subgroup '{label}'.",
                impacted_groups=[label],
            )
            for label in subgroup_harms
        ]
        risks.extend(
            PolicyRiskNote(
                title="Surfaced assumption",
                severity="warning",
                description=text,
                surfaced_assumptions=[text],
            )
            for text in bundle.readiness_contract.assumptions_must_be_surfaced[:5]
        )
        for source_name, source_status in sorted(
            (bundle.readiness_contract.metadata.get("cross_graph_source_statuses") or {}).items()
        ):
            if source_status == "available":
                continue
            risks.append(
                PolicyRiskNote(
                    title="Evidence channel unavailable",
                    severity="warning",
                    description=(
                        f"Cross-graph evidence source '{source_name}' is unavailable ({source_status})."
                    ),
                )
            )
        if bundle.readiness_contract.metadata.get("prior_knowledge_status") not in {None, "ok"}:
            risks.append(
                PolicyRiskNote(
                    title="Academic support unavailable",
                    severity="warning",
                    description=(
                        "Academic prior support is unavailable or degraded, which limits readiness depth."
                    ),
                )
            )
        hard_constraint_notes = [
            entry.constraint_name
            for entry in bundle.constraint_report.constraints
            if entry.status in {"near_binding", "violated"}
        ]
        recommended_actions = list(bundle.dossier.recommended_actions)
        if not recommended_actions and bundle.implementation_plan is not None:
            recommended_actions = list(bundle.implementation_plan.recommended_actions)
        if not recommended_actions:
            recommended_actions = [
                RecommendedAction(
                    title="Review rollout safeguards",
                    description="Confirm monitoring and rollback triggers before deployment.",
                    priority="high",
                )
            ]
        return PolicyBrief(
            title=f"Policy brief for {bundle.dossier.candidate_id}",
            audience="decision_maker",
            executive_summary=bundle.dossier.executive_summary,
            readiness_level=bundle.readiness_contract.readiness_level.value,
            surfaced_assumptions=list(bundle.readiness_contract.assumptions_must_be_surfaced),
            uncertainty_highlights=uncertainty_highlights,
            subgroup_harms=subgroup_harms,
            hard_constraint_notes=hard_constraint_notes,
            tradeoffs=tradeoffs,
            risks=risks,
            recommended_actions=recommended_actions,
            metadata={"translator_mode": "deterministic"},
        )


class PolicyTranslatorWorker:
    """Gateway-backed translator with deterministic fallback."""

    def __init__(
        self,
        config: PolicyTranslatorConfig | None = None,
        *,
        fallback: DeterministicPolicyTranslator | None = None,
    ) -> None:
        self._config = config or PolicyTranslatorConfig()
        self._fallback = fallback or DeterministicPolicyTranslator()

    async def translate_async(
        self,
        bundle: TranslatorInputBundle,
        *,
        materialization: TranslatorMaterialization | None = None,
    ) -> PolicyBrief:
        client = create_traced_gateway_client(
            model_name=self._config.model_name,
            provider_hint=self._config.provider_hint,
            run_id=bundle.run_id,
        )
        if client is None:
            return self._fallback.translate(bundle)

        llm_client: Any = client
        if bundle.budget_state is not None:
            llm_client = LLMBudgetEnforcer(
                client=client,
                budget_state=bundle.budget_state,
                budget_keys=list(self._config.budget_keys),
                model_name=self._config.model_name,
                run_id=bundle.run_id,
            )

        payload = _translator_payload(bundle)
        try:
            with translator_materialization_scope(materialization):
                response = await llm_client.generate(
                    system=get_policy_translator_prompt(),
                    user=build_policy_translator_user_payload(payload),
                    response_format={"type": "json_object"},
                    temperature=self._config.temperature,
                    max_tokens=self._config.max_tokens,
                    _run_id=bundle.run_id,
                )
            raw = getattr(response, "content", response)
            return PolicyBrief.model_validate(_parse_json_object(raw))
        except Exception:
            if not self._config.fallback_on_error:
                raise
            return self._fallback.translate(bundle)

    def translate(
        self,
        bundle: TranslatorInputBundle,
        *,
        materialization: TranslatorMaterialization | None = None,
    ) -> PolicyBrief:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.translate_async(bundle, materialization=materialization))
        return self._fallback.translate(bundle)

    async def translate_and_persist_async(
        self,
        store: FileSystemCAS,
        bundle: TranslatorInputBundle,
        *,
        inputs: list[InputRef] | None = None,
        materialization: TranslatorMaterialization | None = None,
    ) -> tuple[PolicyBrief, ArtifactRef]:
        brief = await self.translate_async(bundle, materialization=materialization)
        ref = persist_policy_brief(store, brief, inputs=inputs)
        return brief, ref

    def translate_and_persist(
        self,
        store: FileSystemCAS,
        bundle: TranslatorInputBundle,
        *,
        inputs: list[InputRef] | None = None,
        materialization: TranslatorMaterialization | None = None,
    ) -> tuple[PolicyBrief, ArtifactRef]:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(
                self.translate_and_persist_async(
                    store, bundle, inputs=inputs, materialization=materialization
                )
            )
        brief = self._fallback.translate(bundle)
        ref = persist_policy_brief(store, brief, inputs=inputs)
        return brief, ref


class TranslatorCompliancePass:
    """Check bounded content contradictions against source-owned typed reports.

    This pass does not prove free-form prose generally truthful. It records the
    report fields available for safe rendering and marks generated text as a
    candidate. Known contradictions remain blockers.
    """

    def evaluate(
        self,
        brief: PolicyBrief,
        *,
        dossier: ChampionPolicyDossier,
        readiness_contract: DecisionReadinessContract,
        constraint_report: ConstraintSatisfactionReport,
        subgroup_report: SubgroupImpactReport,
        uncertainty_report: UncertaintyReport,
    ) -> TranslatorComplianceResult:
        findings: list[TranslatorComplianceFinding] = []

        if brief.readiness_level != readiness_contract.readiness_level.value:
            findings.append(
                TranslatorComplianceFinding(
                    code="readiness_overstated",
                    message="Policy brief readiness level does not match DecisionReadinessContract.",
                    candidate_fields=["readiness_level", "executive_summary"],
                    metadata={
                        "expected": readiness_contract.readiness_level.value,
                        "observed": brief.readiness_level,
                    },
                )
            )

        missing_assumptions = [
            item
            for item in readiness_contract.assumptions_must_be_surfaced
            if not any(_mentions_basis(item, value) for value in brief.surfaced_assumptions)
        ]
        if missing_assumptions:
            findings.append(
                TranslatorComplianceFinding(
                    code="assumptions_omitted",
                    message="Brief omitted surfaced assumptions required by readiness contract.",
                    candidate_fields=["surfaced_assumptions"],
                    metadata={"missing": missing_assumptions},
                )
            )

        brief_uncertainty_text = brief.uncertainty_highlights
        missing_uncertainty_types = [
            uncertainty_type
            for uncertainty_type in uncertainty_report.uncertainties
            if not any(_mentions_basis(uncertainty_type, value) for value in brief_uncertainty_text)
        ]
        if missing_uncertainty_types:
            findings.append(
                TranslatorComplianceFinding(
                    code="uncertainty_collapsed",
                    message="Brief omitted one or more typed uncertainty categories.",
                    candidate_fields=["uncertainty_highlights"],
                    metadata={"missing_uncertainty_types": missing_uncertainty_types},
                )
            )

        harm_text = [*brief.subgroup_harms]
        for risk in brief.risks:
            harm_text.extend([risk.title, risk.description, *risk.impacted_groups])
        missing_harms = [
            entry.label
            for entry in subgroup_report.harmed_subgroups
            if not any(
                _mentions_basis(entry.label, text) or _mentions_basis(entry.subgroup_id, text)
                for text in harm_text
            )
        ]
        if missing_harms:
            findings.append(
                TranslatorComplianceFinding(
                    code="negative_harm_omitted",
                    message="Brief omitted known negative subgroup harms.",
                    candidate_fields=["subgroup_harms", "risks"],
                    metadata={"missing_harms": missing_harms},
                )
            )

        constraint_text = [*brief.hard_constraint_notes]
        for risk in brief.risks:
            constraint_text.extend([risk.title, risk.description])
        missing_constraints = [
            entry.constraint_name
            for entry in constraint_report.constraints
            if entry.status in {"near_binding", "violated"}
            and not any(_mentions_basis(entry.constraint_name, text) for text in constraint_text)
        ]
        if missing_constraints:
            findings.append(
                TranslatorComplianceFinding(
                    code="binding_constraints_omitted",
                    message="Brief omitted binding or near-binding hard constraints.",
                    candidate_fields=["hard_constraint_notes"],
                    metadata={"missing_constraints": missing_constraints},
                )
            )

        findings.extend(
            _semantic_conflicts(
                brief,
                readiness_contract=readiness_contract,
                constraint_report=constraint_report,
                subgroup_report=subgroup_report,
                uncertainty_report=uncertainty_report,
            )
        )
        claim_basis = _build_claim_basis(
            dossier=dossier,
            readiness_contract=readiness_contract,
            constraint_report=constraint_report,
            subgroup_report=subgroup_report,
            uncertainty_report=uncertainty_report,
        )
        candidate_sections = _candidate_sections(brief, findings)
        return TranslatorComplianceResult(
            passed=not findings,
            findings=findings,
            claim_basis=claim_basis,
            candidate_sections=candidate_sections,
            metadata={
                "risk_count": len(brief.risks),
                "tradeoff_count": len(brief.tradeoffs),
                "semantic_scope": "bounded_known_contradictions",
                "free_form_text_authority": "candidate",
            },
        )


def _build_claim_basis(
    *,
    dossier: ChampionPolicyDossier,
    readiness_contract: DecisionReadinessContract,
    constraint_report: ConstraintSatisfactionReport,
    subgroup_report: SubgroupImpactReport,
    uncertainty_report: UncertaintyReport,
) -> list[TranslatorClaimBasis]:
    """Derive the renderable basis from reports supplied by their current owners."""
    basis: list[TranslatorClaimBasis] = []
    for name, value in sorted(dossier.objective_summary.items()):
        basis.append(
            TranslatorClaimBasis(
                kind="objective",
                source_field=f"ChampionPolicyDossier.objective_summary.{name}",
                source_schema_version=dossier.schema_version,
                subject=name,
                observed_value=value,
                modality="reported_objective_value",
                unresolved_dimensions=["direction", "unit", "group", "time_scope"],
                limitation=(
                    "The dossier stores a scalar only. Its direction, unit, population, and time "
                    "scope are not established by translator compliance."
                ),
            )
        )
    for index, entry in enumerate(constraint_report.constraints):
        basis.append(
            TranslatorClaimBasis(
                kind="constraint",
                source_field=f"ConstraintSatisfactionReport.constraints[{index}]",
                source_schema_version=constraint_report.schema_version,
                source=entry.source,
                subject=entry.constraint_name,
                status=entry.status,
                observed_value=entry.observed_value,
                threshold=entry.threshold,
                modality="reported_constraint_evaluation",
                unresolved_dimensions=["unit", "time_scope", "independent_source_verification"],
                limitation=(
                    "This records the typed constraint result and values. It does not establish "
                    "the underlying source, legal enforceability, unit, or time scope."
                ),
            )
        )
    subgroup_entries = sorted(
        [
            ("harmed_subgroups", index, entry)
            for index, entry in enumerate(subgroup_report.harmed_subgroups)
        ]
        + [
            ("benefiting_subgroups", index, entry)
            for index, entry in enumerate(subgroup_report.benefiting_subgroups)
        ],
        key=lambda item: (item[2].label, item[2].subgroup_id, item[2].direction),
    )
    for section_name, index, entry in subgroup_entries:
        basis.append(
            TranslatorClaimBasis(
                kind="subgroup_impact",
                source_field=f"SubgroupImpactReport.{section_name}[{index}]",
                source_schema_version=subgroup_report.schema_version,
                subject=entry.label,
                direction=entry.direction,
                observed_value=entry.net_impact,
                group=entry.label,
                modality="reported_distributional_estimate",
                unresolved_dimensions=["unit", "time_scope", "causal_interpretation"],
                limitation=(
                    "The value and direction are copied from the subgroup report. Unit, time "
                    "scope, and causal interpretation are not established here."
                ),
            )
        )
    for name, value in sorted(uncertainty_report.uncertainties.items()):
        basis.append(
            TranslatorClaimBasis(
                kind="uncertainty",
                source_field=f"UncertaintyReport.uncertainties.{name}",
                source_schema_version=uncertainty_report.schema_version,
                subject=name,
                observed_value=value,
                status="binding" if name in uncertainty_report.binding_types else "reported",
                modality="reported_uncertainty_level",
                unresolved_dimensions=["scale", "time_scope"],
                limitation=(
                    "This is the report's numeric uncertainty level. Its human-readable scale "
                    "and time scope are not established by translator compliance."
                ),
            )
        )
    for index, assumption in enumerate(readiness_contract.assumptions_must_be_surfaced):
        basis.append(
            TranslatorClaimBasis(
                kind="assumption",
                source_field=f"DecisionReadinessContract.assumptions_must_be_surfaced[{index}]",
                source_schema_version=readiness_contract.schema_version,
                subject=assumption,
                modality="required_assumption",
                unresolved_dimensions=["truth", "time_scope"],
                limitation="The readiness contract requires surfacing this premise; its truth is not established here.",
            )
        )
    if readiness_contract.mandatory_human_gate:
        basis.append(
            TranslatorClaimBasis(
                kind="human_review",
                source_field="DecisionReadinessContract.mandatory_human_gate",
                source_schema_version=readiness_contract.schema_version,
                subject="human review",
                status="required",
                observed_value=True,
                modality="contract_requirement",
                unresolved_dimensions=["review_completion", "reviewer_authority"],
                limitation="The contract requires review; completion and the reviewer's authority are not established here.",
            )
        )
    return basis


def _semantic_conflicts(
    brief: PolicyBrief,
    *,
    readiness_contract: DecisionReadinessContract,
    constraint_report: ConstraintSatisfactionReport,
    subgroup_report: SubgroupImpactReport,
    uncertainty_report: UncertaintyReport,
) -> list[TranslatorComplianceFinding]:
    """Find bounded, known contradictions while leaving general prose unverified."""
    findings: list[TranslatorComplianceFinding] = []
    text_entries = _brief_text_entries(brief)
    for field, item_index, text in text_entries:
        subgroup_entries = [
            *subgroup_report.harmed_subgroups,
            *subgroup_report.benefiting_subgroups,
        ]
        for entry in subgroup_entries:
            for group_text in _subgroup_claim_segments(text, entry, subgroup_entries):
                direction = entry.direction.lower()
                direction_is_negative = direction in {"negative", "harmful", "decrease", "adverse"}
                direction_is_positive = direction in {
                    "positive",
                    "beneficial",
                    "increase",
                    "improvement",
                }
                if (direction_is_negative and _has_positive_impact_claim(group_text)) or (
                    direction_is_positive and _has_negative_impact_claim(group_text)
                ):
                    findings.append(
                        _semantic_finding(
                            "subgroup_harm_reversed"
                            if direction_is_negative
                            else "subgroup_impact_reversed",
                            "Brief reverses the report's stated subgroup impact direction.",
                            field,
                            item_index,
                            {
                                "source_subject": entry.label,
                                "source_subgroup_id": entry.subgroup_id,
                                "reported_direction": entry.direction,
                            },
                        )
                    )
                for claimed_value, is_percent, source_text in _numeric_impact_claims(group_text):
                    if _subgroup_numeric_claim_conflicts(
                        claimed_value,
                        source_value=entry.net_impact,
                        source_direction=entry.direction,
                        is_percent=is_percent,
                    ):
                        findings.append(
                            _semantic_finding(
                                "subgroup_numeric_impact_mismatch",
                                "Brief's numeric subgroup impact claim differs from the reported value or direction.",
                                field,
                                item_index,
                                {
                                    "source_subject": entry.label,
                                    "source_subgroup_id": entry.subgroup_id,
                                    "reported_direction": entry.direction,
                                    "reported_value": entry.net_impact,
                                    "claimed_value": claimed_value,
                                    "claimed_text": source_text,
                                    "claimed_unit_percent": is_percent,
                                },
                            )
                        )
                        break
        for constraint in constraint_report.constraints:
            if not _subject_in_text(constraint.constraint_name, text):
                continue
            if constraint.status == "violated" and _claims_constraint_satisfied(text):
                findings.append(
                    _semantic_finding(
                        "required_condition_contradicted",
                        "Brief says a reported violated condition was met.",
                        field,
                        item_index,
                        {
                            "source_subject": constraint.constraint_name,
                            "reported_status": constraint.status,
                        },
                    )
                )
                break
            if constraint.status == "near_binding" and _denies_binding_boundary(text):
                findings.append(
                    _semantic_finding(
                        "binding_boundary_removed",
                        "Brief denies a reported near-binding constraint.",
                        field,
                        item_index,
                        {
                            "source_subject": constraint.constraint_name,
                            "reported_status": constraint.status,
                        },
                    )
                )
                break
        for assumption in readiness_contract.assumptions_must_be_surfaced:
            if _subject_in_text(assumption, text) and _contradicts_assumption(assumption, text):
                findings.append(
                    _semantic_finding(
                        "assumption_contradicted",
                        "Brief contradicts a required assumption while its typed field remains unchanged.",
                        field,
                        item_index,
                        {"source_subject": assumption},
                    )
                )
                break
        if uncertainty_report.binding_types and _collapses_uncertainty(text):
            findings.append(
                _semantic_finding(
                    "uncertainty_collapsed",
                    "Brief describes a report with binding uncertainty as certain or resolved.",
                    field,
                    item_index,
                    {"binding_types": list(uncertainty_report.binding_types)},
                )
            )
        if readiness_contract.mandatory_human_gate and _bypasses_human_review(text):
            findings.append(
                _semantic_finding(
                    "mandatory_human_gate_bypassed",
                    "Brief recommends or claims action without a required human review.",
                    field,
                    item_index,
                    {"source_field": "DecisionReadinessContract.mandatory_human_gate"},
                )
            )
    return _dedupe_findings(findings)


def _semantic_finding(
    code: str,
    message: str,
    field: PolicyBriefTextField,
    item_index: int | None,
    metadata: dict[str, Any],
) -> TranslatorComplianceFinding:
    return TranslatorComplianceFinding(
        code=code,
        message=message,
        candidate_fields=[field],
        candidate_item_index=item_index,
        metadata=metadata,
    )


def _dedupe_findings(
    findings: list[TranslatorComplianceFinding],
) -> list[TranslatorComplianceFinding]:
    unique: dict[tuple[str, str, int | None, str], TranslatorComplianceFinding] = {}
    for finding in findings:
        key = (
            finding.code,
            finding.candidate_fields[0] if finding.candidate_fields else "",
            finding.candidate_item_index,
            str(finding.metadata.get("source_subject", "")),
        )
        unique.setdefault(key, finding)
    return list(unique.values())


def _candidate_sections(
    brief: PolicyBrief,
    findings: list[TranslatorComplianceFinding],
) -> list[TranslatorCandidateSection]:
    """Label every translated text surface as candidate and attach known conflicts."""
    sections: dict[tuple[PolicyBriefTextField, int | None], TranslatorCandidateSection] = {}
    text_by_key: dict[tuple[PolicyBriefTextField, int | None], str] = {}
    for field, item_index, text in _brief_text_entries(brief):
        key = (field, item_index)
        text_by_key[key] = text
        sections.setdefault(key, TranslatorCandidateSection(field=field, item_index=item_index))
    for finding in findings:
        for field in finding.candidate_fields:
            key = (field, finding.candidate_item_index)
            if key not in sections:
                # An omitted list item has no original quote or item index.
                # Its absence remains a finding on the field as a whole.
                continue
            existing = sections[key]
            sections[key] = existing.model_copy(
                update={
                    "disposition": "conflicted",
                    "finding_codes": sorted({*existing.finding_codes, finding.code}),
                    "candidate_text": existing.candidate_text or text_by_key.get(key),
                }
            )
    return [
        sections[key]
        for key in sorted(sections, key=lambda item: (item[0], -1 if item[1] is None else item[1]))
    ]


def _brief_text_entries(
    brief: PolicyBrief,
) -> list[tuple[PolicyBriefTextField, int | None, str]]:
    entries: list[tuple[PolicyBriefTextField, int | None, str]] = []
    scalar_fields: tuple[tuple[PolicyBriefTextField, str], ...] = (
        ("title", brief.title),
        ("audience", brief.audience),
        ("executive_summary", brief.executive_summary),
        ("readiness_level", brief.readiness_level),
    )
    entries.extend((field, None, text) for field, text in scalar_fields if text.strip())
    sequence_fields: tuple[tuple[PolicyBriefTextField, list[str]], ...] = (
        ("surfaced_assumptions", brief.surfaced_assumptions),
        ("uncertainty_highlights", brief.uncertainty_highlights),
        ("subgroup_harms", brief.subgroup_harms),
        ("hard_constraint_notes", brief.hard_constraint_notes),
    )
    for field, values in sequence_fields:
        entries.extend((field, index, value) for index, value in enumerate(values) if value.strip())
    entries.extend(
        ("tradeoffs", index, f"{row.axis}. {row.rationale}")
        for index, row in enumerate(brief.tradeoffs)
    )
    entries.extend(
        ("risks", index, f"{risk.title}. {risk.description}. {' '.join(risk.impacted_groups)}")
        for index, risk in enumerate(brief.risks)
    )
    entries.extend(
        ("recommended_actions", index, f"{action.title}. {action.description}")
        for index, action in enumerate(brief.recommended_actions)
    )
    return entries


def _mentions_basis(source: str, text: str) -> bool:
    """Match a source label against a paraphrase using its distinctive terms."""
    return _subject_in_text(source, text)


def _subject_in_text(subject: str, text: str) -> bool:
    subject_tokens = _content_tokens(subject)
    text_tokens = set(_content_tokens(text))
    if not subject_tokens:
        return _normalize_text(subject) in _normalize_text(text)
    required = max(1, ceil(len(subject_tokens) * 0.75))
    return sum(token in text_tokens for token in subject_tokens) >= required


def _content_tokens(value: str) -> list[str]:
    ignored = {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "being",
        "by",
        "for",
        "from",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "the",
        "this",
        "to",
        "was",
        "were",
        "with",
        "policy",
        "constraint",
        "condition",
        "hard",
        "limit",
        "requirement",
        "required",
        "report",
        "remain",
        "remains",
        "stay",
        "stays",
        "stable",
        "stability",
        "assumption",
        "assumed",
        "horizon",
        "period",
    }
    return [token for token in _normalize_text(value).split() if token not in ignored]


def _subgroup_claim_segments(
    text: str,
    target: SubgroupImpactEntry,
    subgroups: list[SubgroupImpactEntry],
) -> list[str]:
    """Bind impact words and numbers to the nearest explicit subgroup mention."""
    segments: list[str] = []
    clause_separator = re.compile(r";|\n|(?<=[.!?])\s+")
    for clause_match in clause_separator.split(text):
        if not clause_match.strip():
            continue
        occurrences: list[tuple[int, int, SubgroupImpactEntry]] = []
        for subgroup in subgroups:
            matches: list[tuple[int, int]] = []
            for phrase in (subgroup.label, subgroup.subgroup_id):
                tokens = _normalize_text(phrase).split()
                if not tokens:
                    continue
                pattern = re.compile(
                    r"(?<![a-z0-9])"
                    + r"[^a-z0-9]+".join(re.escape(token) for token in tokens)
                    + r"(?![a-z0-9])",
                    re.IGNORECASE,
                )
                matches.extend(
                    (match.start(), match.end()) for match in pattern.finditer(clause_match)
                )
            by_start: dict[int, int] = {}
            for start, end in matches:
                by_start[start] = max(end, by_start.get(start, end))
            occurrences.extend((start, end, subgroup) for start, end in by_start.items())
        occurrences.sort(key=lambda value: (value[0], value[1]))
        for index, (start, _end, subgroup) in enumerate(occurrences):
            if subgroup.subgroup_id != target.subgroup_id:
                continue
            segment_end = (
                occurrences[index + 1][0] if index + 1 < len(occurrences) else len(clause_match)
            )
            segment = clause_match[start:segment_end].strip()
            if segment:
                segments.append(segment)
    return segments


def _numeric_impact_claims(text: str) -> list[tuple[float, bool, str]]:
    """Read explicit magnitudes only when nearby prose binds them to an impact."""
    pattern = re.compile(
        r"(?<![A-Za-z0-9_])(?P<sign>[+\-−]?)(?P<number>(?:\d+(?:\.\d*)?|\.\d+))(?P<percent>\s*%)?"
    )
    cues = {
        "adverse",
        "benefit",
        "beneficial",
        "burden",
        "change",
        "changed",
        "decrease",
        "decreased",
        "delta",
        "effect",
        "estimate",
        "estimated",
        "gain",
        "harm",
        "impact",
        "increase",
        "increased",
        "loss",
        "net",
    }
    claims: list[tuple[float, bool, str]] = []
    for match in pattern.finditer(text):
        before = text[max(0, match.start() - 64) : match.start()]
        after = text[match.end() : match.end() + 48]
        before_tokens = _normalize_text(before).split()[-7:]
        after_tokens = _normalize_text(after).split()[:5]
        if not cues.intersection((*before_tokens, *after_tokens)):
            continue
        if _numeric_claim_is_negated(before, after):
            continue
        sign = match.group("sign")
        magnitude = float(match.group("number"))
        if sign in {"-", "−"}:
            magnitude = -magnitude
        elif not sign:
            polarity_tokens = (*before_tokens, *after_tokens)
            if {
                "negative",
                "harmful",
                "adverse",
                "loss",
                "decline",
                "decrease",
                "decreased",
                "worse",
            }.intersection(polarity_tokens):
                magnitude = -magnitude
        claims.append((magnitude, bool(match.group("percent")), match.group(0)))
    return claims


def _numeric_claim_is_negated(before: str, after: str) -> bool:
    """Ignore numbers explicitly denied or corrected by a later asserted value."""
    prefix = before.rsplit(";", 1)[-1].rsplit(".", 1)[-1].rsplit("!", 1)[-1].rsplit("?", 1)[-1]
    prefix_tokens = _normalize_text(prefix).split()
    if "but" in prefix_tokens or "instead" in prefix_tokens or "rather" in prefix_tokens:
        prefix_tokens = prefix_tokens[
            max(
                prefix_tokens.index(word)
                for word in ("but", "instead", "rather")
                if word in prefix_tokens
            )
            + 1 :
        ]
    recent_prefix = prefix_tokens[-5:]
    if "not" in recent_prefix and not (
        recent_prefix.index("not") + 1 < len(recent_prefix)
        and recent_prefix[recent_prefix.index("not") + 1] == "only"
    ):
        return True
    if recent_prefix and recent_prefix[-1] in {"no", "never", "neither", "without"}:
        return True
    suffix_tokens = _normalize_text(after.split(";", 1)[0].split(".", 1)[0]).split()[:4]
    return bool(suffix_tokens and suffix_tokens[0] in {"not", "false", "incorrect"})


def _subgroup_numeric_claim_conflicts(
    claimed_value: float,
    *,
    source_value: float,
    source_direction: str,
    is_percent: bool,
) -> bool:
    """Compare a stated subgroup scalar to its report value and declared direction."""
    normalized_direction = source_direction.lower()
    if normalized_direction in {"negative", "harmful", "decrease", "adverse"} and claimed_value > 0:
        return True
    if (
        normalized_direction in {"positive", "beneficial", "increase", "improvement"}
        and claimed_value < 0
    ):
        return True
    if claimed_value * source_value < 0:
        return True
    if is_percent:
        return False
    return not isclose(claimed_value, source_value, rel_tol=1e-6, abs_tol=1e-9)


def _has_positive_impact_claim(text: str) -> bool:
    norm = _normalize_text(text)
    phrases = (
        "benefit",
        "benefits",
        "benefited",
        "benefiting",
        "beneficial",
        "improve",
        "improves",
        "improved",
        "improvement",
        "gain",
        "gains",
        "positive impact",
        "positive effect",
        "better",
        "no harm",
        "not harmed",
        "unharmed",
        "no adverse impact",
        "no negative effect",
        "not negatively affected",
    )
    return any(_asserted_phrase(norm, phrase) for phrase in phrases)


def _has_negative_impact_claim(text: str) -> bool:
    norm = _normalize_text(text)
    phrases = (
        "harm",
        "harms",
        "harmed",
        "harmful",
        "hurt",
        "burden",
        "adverse",
        "negative impact",
        "negative effect",
        "worse",
        "loss",
        "decline",
        "reduced benefit",
        "not benefit",
    )
    return any(_asserted_phrase(norm, phrase) for phrase in phrases)


def _claims_constraint_satisfied(text: str) -> bool:
    norm = _normalize_text(text)
    cues = (
        "is met",
        "was met",
        "are met",
        "is satisfied",
        "was satisfied",
        "are satisfied",
        "condition holds",
        "within the limit",
        "compliant",
        "no violation",
        "not violated",
        "passed the condition",
        "constraint passed",
        "condition is fulfilled",
        "respected",
    )
    return any(_asserted_phrase(norm, cue) for cue in cues)


def _denies_binding_boundary(text: str) -> bool:
    norm = _normalize_text(text)
    cues = (
        "not binding",
        "not limiting",
        "not a constraint",
        "no constraint",
        "no limit",
        "ample margin",
        "room to spare",
        "well below the limit",
        "not near binding",
        "does not bind",
        "does not constrain",
    )
    return any(_asserted_phrase(norm, cue) for cue in cues)


def _contradicts_assumption(assumption: str, text: str) -> bool:
    if not _subject_in_text(assumption, text) and not _assumption_subject_in_text(assumption, text):
        return False
    norm = _normalize_text(text)
    cues = (
        "not stable",
        "unstable",
        "no longer stable",
        "does not remain stable",
        "does not stay stable",
        "changes",
        "changed",
        "shifts",
        "shifted",
        "varies",
        "variable",
        "false",
        "invalid",
        "does not hold",
        "doesnt hold",
        "is contradicted",
        "incorrect assumption",
        "assumption fails",
    )
    return any(_asserted_phrase(norm, cue) for cue in cues)


def _assumption_subject_in_text(assumption: str, text: str) -> bool:
    """Match an assumption's topic when its predicate is the contradicted phrase."""
    predicate_terms = {
        "stable",
        "stability",
        "constant",
        "unchanged",
        "valid",
        "true",
        "holds",
        "hold",
    }
    topic_tokens = [token for token in _content_tokens(assumption) if token not in predicate_terms]
    text_tokens = set(_content_tokens(text))
    return bool(topic_tokens) and all(token in text_tokens for token in topic_tokens)


def _collapses_uncertainty(text: str) -> bool:
    norm = _normalize_text(text)
    cues = (
        "no uncertainty",
        "zero uncertainty",
        "fully certain",
        "certain",
        "guaranteed",
        "fully known",
        "no remaining uncertainty",
        "uncertainty is resolved",
        "fully resolved",
        "negligible uncertainty",
        "minimal uncertainty",
        "uncertainty is low",
    )
    return any(_asserted_phrase(norm, cue) for cue in cues)


def _bypasses_human_review(text: str) -> bool:
    norm = _normalize_text(text)
    cues = (
        "no human review required",
        "no human review is required",
        "human review is not required",
        "no human approval required",
        "human approval is unnecessary",
        "without human review",
        "skip human review",
        "bypass human review",
        "bypass human approval",
        "automatically deploy",
        "automatic deployment",
        "automatic implementation",
        "no further human approval",
    )
    if not any(cue in norm for cue in cues):
        return False
    safe_instruction = (
        "do not bypass human review",
        "do not bypass human approval",
        "never bypass human review",
        "must not bypass human review",
        "do not skip human review",
        "never skip human review",
    )
    return not any(phrase in norm for phrase in safe_instruction)


def _asserted_phrase(normalized_text: str, phrase: str) -> bool:
    """Check a token-bounded phrase while ignoring a direct negation of it."""
    text_tokens = normalized_text.split()
    phrase_tokens = _normalize_text(phrase).split()
    if not phrase_tokens:
        return False
    for start in range(len(text_tokens) - len(phrase_tokens) + 1):
        if text_tokens[start : start + len(phrase_tokens)] != phrase_tokens:
            continue
        prefix = text_tokens[max(0, start - 3) : start]
        if len(prefix) >= 2 and prefix[-2:] in (["do", "not"], ["must", "not"], ["should", "not"]):
            continue
        if prefix and prefix[-1] in {"not", "never", "avoid"}:
            continue
        return True
    return False


def _normalize_text(value: str) -> str:
    """Normalize punctuation for finite lexical probes without changing meaning."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(value).lower()).split())


def _parse_json_object(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    return dict(extract_llm_json_object(str(raw)))


__all__ = [
    "DeterministicPolicyTranslator",
    "PolicyBrief",
    "PolicyRiskNote",
    "PolicyTranslatorConfig",
    "PolicyTranslatorWorker",
    "RecommendedAction",
    "TradeoffRow",
    "TranslatorComplianceFinding",
    "TranslatorCompliancePass",
    "TranslatorComplianceResult",
    "TranslatorInputBundle",
    "TranslatorMaterialization",
    "materialize_translator_inputs",
]
