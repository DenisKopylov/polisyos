"""Deterministic compiler for W6.A universal policy grammar."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Literal

from polisyos.core import artifacts, canon, contracts
from polisyos.core.contracts import ResolvedLimit, resolve_limit
from polisyos.ir import PolicyProgram, PolicyProgramPart
from polisyos.ir.loading import (
    DEFAULT_RESOURCE_ARITHMETIC_DIGIT_BUDGET,
    PortfolioResourcePlan,
)

from .artifacts import load_universal_policy_design_case, persist_universal_policy_design_case
from .authority import (
    bind_authority_profile,
    status_for_authority_profile,
    withheld_authority_purposes,
)
from .facets import (
    FACET_NAMES,
    FacetDerivationResult,
    derive_facets,
    directly_negated_instrument_mentions,
)
from .mechanisms import MechanismCandidateRegistry
from .normalizer import normalise_component_intent, normalize_intent
from .schema import (
    CompiledPolicyProgramArtifact,
    PolicyGrammarIntent,
    PolicyProgramBinding,
    PolicyProgramGrammarManifest,
    PolicyProgramPartArtifact,
    PolicyProgramResourceAssessment,
    ReadPolicyProgram,
    ReadPolicyProgramPart,
)

if TYPE_CHECKING:
    from polisyos.ir.governance import InterventionSpec

    from .schema import (
        CompiledUniversalPolicyDesignCaseArtifact,
        PolicyGrammarConceptSpineRefs,
    )

FileSystemCAS = artifacts.FileSystemCAS
UniversalAuthorityProfile = contracts.UniversalAuthorityProfile
UniversalPolicyComponentFacets = contracts.UniversalPolicyComponentFacets
UniversalPolicyDesignCase = contracts.UniversalPolicyDesignCase
UniversalPolicyDesignCaseAuditSurface = contracts.UniversalPolicyDesignCaseAuditSurface
UniversalPolicyFacets = contracts.UniversalPolicyFacets
UniversalPolicyGrammarBlocker = contracts.UniversalPolicyGrammarBlocker
_PROGRAM_SOURCE_KIND = "policyos.policy_program"
_PROGRAM_MANIFEST_KIND = "policyos.policy_program_grammar"
_PROGRAM_SCHEMA_VERSION = "policyos.policy_program_grammar.v1"
_PROGRAM_RESTRICTED_SCHEMA_VERSION = "policyos.policy_program_grammar.v2"
_PROGRAM_CANDIDATE_FACET_SCHEMA_VERSION = "policyos.policy_program_grammar.v3"
_PROGRAM_SOURCE_VERSION = "1.1"
_PROGRAM_PRODUCER = "polisyos.policy_grammar.compiler.PolicyGrammarCompiler"
_AUTHORITY_LIMITATION_CODE = "policy_grammar_protected_authority_not_established"


class PolicyGrammarCompiler:
    """Compile policy intent into a typed, compilation-only policy design case."""

    def compile(
        self,
        *,
        intent: PolicyGrammarIntent,
        authority_profile: UniversalAuthorityProfile,
        concept_spine_refs: PolicyGrammarConceptSpineRefs,
    ) -> UniversalPolicyDesignCase:
        """Compile intent, authority profile, and concept-spine refs into W6.A facets."""
        return self._compile(
            intent=intent,
            authority_profile=authority_profile,
            concept_spine_refs=concept_spine_refs,
            legacy_candidate_facets=False,
        )

    def _compile(
        self,
        *,
        intent: PolicyGrammarIntent,
        authority_profile: UniversalAuthorityProfile,
        concept_spine_refs: PolicyGrammarConceptSpineRefs,
        legacy_candidate_facets: bool,
    ) -> UniversalPolicyDesignCase:
        """Compile current output or reconcile the exact older candidate representation."""
        if intent.mechanism_ref is not None and intent.mechanism_registry is None:
            raise ValueError("mechanism_ref requires a registry snapshot")
        if (
            intent.mechanism_ref is not None
            and intent.policy_spec is not None
            and len(intent.policy_spec.interventions) != 1
        ):
            raise ValueError("mechanism_ref is only valid for a single action")
        source_normalized = normalize_intent(intent)
        negated_instruments = directly_negated_instrument_mentions(source_normalized)
        if negated_instruments:
            return self._compile_unresolved_instrument_negation(
                intent=intent,
                authority_profile=authority_profile,
                concept_spine_refs=concept_spine_refs,
                source_contract_refs=source_normalized.source_contract_refs,
                mentions=negated_instruments,
            )
        if intent.policy_spec is not None and (
            len(intent.policy_spec.interventions) != 1
            or intent.policy_spec.composition is not None
            or intent.policy_spec.mechanism_design is not None
            or bool(intent.policy_spec.temporal_constraints)
        ):
            return self._compile_components(
                intent=intent,
                authority_profile=authority_profile,
                concept_spine_refs=concept_spine_refs,
                legacy_candidate_facets=legacy_candidate_facets,
            )
        normalized = (
            normalise_component_intent(intent, intervention=intent.policy_spec.interventions[0])
            if intent.policy_spec is not None
            else source_normalized
        )
        mechanism_ref = intent.mechanism_ref
        if intent.policy_spec is not None:
            kind = intent.policy_spec.interventions[0].kind
            if mechanism_ref is not None and mechanism_ref != kind:
                registry = intent.mechanism_registry
                selected = registry.resolve(mechanism_ref) if registry is not None else None
                if selected is None or selected != registry.resolve(kind):
                    raise ValueError("mechanism_ref does not identify the action's mechanism")
            mechanism_ref = mechanism_ref or kind
        envelope = bind_authority_profile(authority_profile)
        derivation = derive_facets(
            normalized=normalized,
            authority_type=authority_profile.authority_type,
            concept_spine_refs=concept_spine_refs,
            mechanism_registry=intent.mechanism_registry,
            mechanism_ref=mechanism_ref,
            candidate_extensions_only=not legacy_candidate_facets,
        )
        authority_limitations = _authority_limitations(authority_profile)
        if authority_limitations:
            derivation = FacetDerivationResult(
                facets=derivation.facets,
                blockers=(*derivation.blockers, *authority_limitations),
            )
        if intent.program_binding is not None:
            derivation = FacetDerivationResult(
                facets=derivation.facets,
                blockers=(*derivation.blockers, _program_limitation(intent.program_binding)),
            )
        projections: tuple[dict[str, object], ...] = ()
        pending = next(
            (
                blocker
                for blocker in derivation.blockers
                if blocker.code == "policy_grammar_candidate_facets_not_established"
            ),
            None,
        )
        if (
            not legacy_candidate_facets
            and derivation.facets is None
            and pending is not None
            and all(
                blocker is pending or blocker.severity != "blocked"
                for blocker in derivation.blockers
            )
        ):
            intervention = (
                intent.policy_spec.interventions[0] if intent.policy_spec is not None else None
            )
            projection = _candidate_facet_projection(
                intent=intent,
                mechanism_ref=mechanism_ref,
                blocker=pending,
                intervention=intervention,
            )
            if projection is not None:
                projections = (projection,)
                details = dict(pending.details)
                if intervention is not None:
                    details["component_id"] = intervention.intervention_id
                derivation = FacetDerivationResult(
                    facets=None,
                    blockers=tuple(
                        blocker.model_copy(update={"severity": "warning", "details": details})
                        if blocker is pending
                        else blocker
                        for blocker in derivation.blockers
                    ),
                )
        status = status_for_authority_profile(
            authority_profile,
            blocked=any(blocker.severity == "blocked" for blocker in derivation.blockers),
            has_candidate=intent.candidate is not None
            or intent.program_binding is not None
            or any(
                blocker.code
                in {
                    "policy_grammar_mechanism_candidate_unverified",
                    "policy_grammar_delivery_candidate_unverified",
                    "policy_grammar_candidate_facets_not_established",
                }
                for blocker in derivation.blockers
            ),
        )
        case_id = _case_id(
            intent_id=intent.intent_id,
            facets=derivation.facets,
            authority_profile=authority_profile,
            concept_spine_refs=concept_spine_refs,
        )
        schema_version: Literal[
            "policyos.universal_policy_design_case.v1",
            "policyos.universal_policy_design_case.v2",
            "policyos.universal_policy_design_case.v3",
        ] = "policyos.universal_policy_design_case.v1"
        source_fields: dict[str, str] = {}
        if (
            intent.candidate is not None
            or intent.mechanism_registry is not None
            or intent.program_binding is not None
            or (intent.policy_spec is not None and (intent.text or intent.problem_frame))
            or (
                derivation.facets is not None
                and derivation.facets.population_predicate.value == "renters"
            )
            or any("details" in blocker.model_fields_set for blocker in derivation.blockers)
        ):
            schema_version = "policyos.universal_policy_design_case.v2"
            case_id, source_intent_sha256 = _extended_case_identity(
                intent=intent,
                authority_profile=authority_profile,
                concept_spine_refs=concept_spine_refs,
                facets=derivation.facets,
                blockers=derivation.blockers,
                candidate_facet_projections=projections,
            )
            source_fields["source_intent_sha256"] = source_intent_sha256
        if projections:
            schema_version = "policyos.universal_policy_design_case.v3"
        audit_surface = UniversalPolicyDesignCaseAuditSurface(
            case_id=case_id,
            status=status,
            authoritative_for=envelope.authoritative_for,
            may_not_use_for=envelope.may_not_use_for,
            facet_names=FACET_NAMES if derivation.facets is not None else (),
            blocker_codes=tuple(blocker.code for blocker in derivation.blockers),
            consumer_components=(
                "obligation_graph",
                "claim_decomposition",
                "requirement_compilers",
            ),
            capability_reality_label="verification_missing" if projections else "implemented",
        )
        return UniversalPolicyDesignCase(
            schema_version=schema_version,
            case_id=case_id,
            intent_id=intent.intent_id,
            status=status,
            authority_profile=authority_profile,
            authority_envelope=envelope,
            concept_spine_ref=concept_spine_refs.concept_spine_ref,
            jurisdiction_spine_ref=concept_spine_refs.jurisdiction_spine_ref,
            facets=derivation.facets,
            **({"candidate_facet_projections": projections} if projections else {}),
            blockers=derivation.blockers,
            audit_surface=audit_surface,
            capability_reality_label="verification_missing" if projections else "implemented",
            reuse_classification="build_new",
            reuse_evidence=normalized.source_contract_refs,
            **source_fields,
        )

    def _compile_unresolved_instrument_negation(
        self,
        *,
        intent: PolicyGrammarIntent,
        authority_profile: UniversalAuthorityProfile,
        concept_spine_refs: PolicyGrammarConceptSpineRefs,
        source_contract_refs: tuple[str, ...],
        mentions: tuple[dict[str, object], ...],
    ) -> UniversalPolicyDesignCase:
        """Refuse an unbound negative instrument before deriving any candidate facets."""
        blocker = UniversalPolicyGrammarBlocker(
            code="policy_grammar_negated_instrument_binding_not_established",
            message=(
                "An explicitly negated instrument cannot be bound to an action component, "
                "population, and period by the current W6.A grammar. No candidate facets "
                "were emitted."
            ),
            facet_name="instrument_type",
            pattern_refs=("P02", "P10", "P15"),
            missing_capability_label="bridge_missing",
            details={
                "semantic_scope_provenance": "not_established",
                "negative_constraint_binding": "not_established",
                "source_mentions": [dict(mention) for mention in mentions],
            },
        )
        blockers = (blocker, *_authority_limitations(authority_profile))
        envelope = bind_authority_profile(authority_profile)
        status = status_for_authority_profile(
            authority_profile,
            blocked=True,
            has_candidate=intent.candidate is not None,
        )
        case_id, source_intent_sha256 = _extended_case_identity(
            intent=intent,
            authority_profile=authority_profile,
            concept_spine_refs=concept_spine_refs,
            blockers=blockers,
        )
        return UniversalPolicyDesignCase(
            schema_version="policyos.universal_policy_design_case.v2",
            case_id=case_id,
            intent_id=intent.intent_id,
            status=status,
            authority_profile=authority_profile,
            authority_envelope=envelope,
            concept_spine_ref=concept_spine_refs.concept_spine_ref,
            jurisdiction_spine_ref=concept_spine_refs.jurisdiction_spine_ref,
            facets=None,
            components=(),
            source_intent_sha256=source_intent_sha256,
            blockers=blockers,
            audit_surface=UniversalPolicyDesignCaseAuditSurface(
                case_id=case_id,
                status=status,
                authoritative_for=envelope.authoritative_for,
                may_not_use_for=envelope.may_not_use_for,
                blocker_codes=tuple(item.code for item in blockers),
                consumer_components=(
                    "obligation_graph",
                    "claim_decomposition",
                    "requirement_compilers",
                ),
                capability_reality_label="implemented",
            ),
            capability_reality_label="implemented",
            reuse_classification="extend_existing",
            reuse_evidence=source_contract_refs,
        )

    def _compile_components(
        self,
        *,
        intent: PolicyGrammarIntent,
        authority_profile: UniversalAuthorityProfile,
        concept_spine_refs: PolicyGrammarConceptSpineRefs,
        legacy_candidate_facets: bool,
    ) -> UniversalPolicyDesignCase:
        """Compile explicit action components without a global scalar projection."""
        policy = intent.policy_spec
        if policy is None:
            raise ValueError("component compilation requires PolicySpec")
        blockers: list[UniversalPolicyGrammarBlocker] = list(
            _authority_limitations(authority_profile)
        )
        if intent.program_binding is not None:
            blockers.append(_program_limitation(intent.program_binding))
        if not policy.interventions:
            blockers.append(
                UniversalPolicyGrammarBlocker(
                    code="policy_grammar_explicit_empty_action_set",
                    message="The supplied PolicySpec declares no actions to compile.",
                    pattern_refs=("P04", "P10", "P33"),
                )
            )
        unsupported = []
        if intent.candidate is not None:
            unsupported.append("shared candidate target")
        if policy.composition is not None:
            unsupported.append("policy composition plan")
        if policy.mechanism_design is not None:
            unsupported.append("mechanism design")
        if policy.temporal_constraints:
            unsupported.append("cross-component temporal constraints")
        if unsupported:
            blockers.append(
                UniversalPolicyGrammarBlocker(
                    code="policy_grammar_component_context_unsupported",
                    message=(
                        "Independent action compilation cannot bind "
                        + ", ".join(unsupported)
                        + " to the declared components."
                    ),
                    pattern_refs=("P10", "P31", "P33"),
                    missing_capability_label="bridge_missing",
                )
            )
        if policy.interventions and (
            intent.text or intent.problem_frame is not None or policy.description or policy.labels
        ):
            blockers.append(
                UniversalPolicyGrammarBlocker(
                    code="policy_grammar_shared_context_not_component_scoped",
                    severity="warning",
                    message=(
                        "Shared prose and problem context are retained in the source identity; "
                        "only explicit intervention declarations ground the component facets. "
                        "This result does not establish complete interpretation of shared prose."
                    ),
                    pattern_refs=("P10", "P33"),
                    missing_capability_label="semantic_test_missing",
                )
            )
        components: list[UniversalPolicyComponentFacets] = []
        unknown_components: list[UniversalPolicyGrammarBlocker] = []
        projections: list[dict[str, object]] = []
        for intervention in sorted(policy.interventions, key=lambda row: row.intervention_id):
            normalized = normalise_component_intent(intent, intervention=intervention)
            derivation = derive_facets(
                normalized=normalized,
                authority_type=authority_profile.authority_type,
                concept_spine_refs=concept_spine_refs,
                mechanism_registry=intent.mechanism_registry,
                mechanism_ref=intervention.kind,
                candidate_extensions_only=not legacy_candidate_facets,
            )
            pending_facet = next(
                (
                    blocker
                    for blocker in derivation.blockers
                    if blocker.code == "policy_grammar_candidate_facets_not_established"
                ),
                None,
            )
            if (
                intent.mechanism_registry is not None
                and intervention.enabled
                and derivation.facets is None
                and pending_facet is not None
            ):
                projection = (
                    None
                    if legacy_candidate_facets
                    else _candidate_facet_projection(
                        intent=intent,
                        mechanism_ref=intervention.kind,
                        blocker=pending_facet,
                        intervention=intervention,
                    )
                )
                if projection is not None:
                    projections.append(projection)
                blockers.extend(
                    blocker.model_copy(
                        update={
                            "message": (
                                f"Component {intervention.intervention_id}: {blocker.message}"
                            )
                        }
                    )
                    for blocker in derivation.blockers
                    if blocker is not pending_facet
                )
                unknown_components.append(
                    pending_facet.model_copy(
                        update={
                            "severity": "warning",
                            "message": (
                                f"Component {intervention.intervention_id} retains its candidate "
                                "extension facets without an established compatibility projection."
                            ),
                            "details": {
                                **pending_facet.details,
                                "component_id": intervention.intervention_id,
                            },
                        }
                    )
                )
                continue
            unknown = (
                intent.mechanism_registry is not None
                and intervention.enabled
                and derivation.facets is None
                and len(derivation.blockers) == 1
                and derivation.blockers[0].code == "policy_grammar_mechanism_unknown"
            )
            if unknown:
                unknown_components.append(
                    derivation.blockers[0].model_copy(
                        update={
                            "severity": "warning",
                            "message": (
                                f"Component {intervention.intervention_id} has no registered "
                                "mechanism candidate and is omitted from this partial view."
                            ),
                            "details": {
                                "component_id": intervention.intervention_id,
                                "mechanism_ref": intervention.kind,
                            },
                        }
                    )
                )
                continue
            blockers.extend(
                blocker.model_copy(
                    update={
                        "message": f"Component {intervention.intervention_id}: {blocker.message}"
                    }
                )
                for blocker in derivation.blockers
            )
            if not intervention.enabled:
                blockers.append(
                    UniversalPolicyGrammarBlocker(
                        code="policy_grammar_disabled_component_unsupported",
                        message=(
                            f"Component {intervention.intervention_id} is disabled; "
                            "the independent-action envelope cannot treat it as active."
                        ),
                        pattern_refs=("P04", "P33"),
                        missing_capability_label="bridge_missing",
                    )
                )
            if derivation.facets is not None:
                components.append(
                    UniversalPolicyComponentFacets(
                        component_id=intervention.intervention_id,
                        source_intervention_sha256=_content_digest(
                            intervention.model_dump(mode="json")
                        ),
                        facets=derivation.facets,
                        source_contract_refs=normalized.source_contract_refs,
                    )
                )
        represented = {projection["component_id"] for projection in projections}
        all_unknown_represented = bool(projections) and all(
            blocker.details.get("component_id") in represented for blocker in unknown_components
        )
        if unknown_components and (components or all_unknown_represented):
            blockers.extend(unknown_components)
        elif unknown_components:
            blockers.extend(
                blocker.model_copy(update={"severity": "blocked"}) for blocker in unknown_components
            )
        blocked = any(blocker.severity == "blocked" for blocker in blockers)
        if blocked:
            components.clear()
            projections.clear()
        status = status_for_authority_profile(
            authority_profile,
            blocked=blocked,
            has_candidate=(
                intent.candidate is not None
                or intent.program_binding is not None
                or bool(unknown_components)
                or any(
                    blocker.code
                    in {
                        "policy_grammar_mechanism_candidate_unverified",
                        "policy_grammar_delivery_candidate_unverified",
                    }
                    for blocker in blockers
                )
            ),
        )
        case_id, source_intent_sha256 = _extended_case_identity(
            intent=intent,
            authority_profile=authority_profile,
            concept_spine_refs=concept_spine_refs,
            components=tuple(components),
            blockers=tuple(blockers),
            candidate_facet_projections=tuple(projections),
        )
        envelope = bind_authority_profile(authority_profile)
        return UniversalPolicyDesignCase(
            schema_version=(
                "policyos.universal_policy_design_case.v3"
                if projections
                else "policyos.universal_policy_design_case.v2"
            ),
            case_id=case_id,
            intent_id=intent.intent_id,
            status=status,
            authority_profile=authority_profile,
            authority_envelope=envelope,
            concept_spine_ref=concept_spine_refs.concept_spine_ref,
            jurisdiction_spine_ref=concept_spine_refs.jurisdiction_spine_ref,
            facets=None,
            components=tuple(components),
            **({"candidate_facet_projections": tuple(projections)} if projections else {}),
            source_intent_sha256=source_intent_sha256,
            blockers=tuple(blockers),
            audit_surface=UniversalPolicyDesignCaseAuditSurface(
                case_id=case_id,
                status=status,
                authoritative_for=envelope.authoritative_for,
                may_not_use_for=envelope.may_not_use_for,
                facet_names=FACET_NAMES if components else (),
                blocker_codes=tuple(blocker.code for blocker in blockers),
                consumer_components=(
                    "obligation_graph",
                    "claim_decomposition",
                    "requirement_compilers",
                ),
                capability_reality_label="verification_missing" if projections else "implemented",
            ),
            capability_reality_label="verification_missing" if projections else "implemented",
            reuse_classification="extend_existing",
            reuse_evidence=tuple(
                dict.fromkeys(
                    ref for component in components for ref in component.source_contract_refs
                )
            ),
        )

    def compile_and_persist_program(
        self,
        *,
        store: FileSystemCAS,
        program: PolicyProgram,
        authority_profile: UniversalAuthorityProfile,
        concept_spine_refs: PolicyGrammarConceptSpineRefs,
        mechanism_registry: MechanismCandidateRegistry | None = None,
        resource_plan: PortfolioResourcePlan | None = None,
        resource_limit: ResolvedLimit | None = None,
    ) -> CompiledPolicyProgramArtifact:
        """Persist a program and its source-bound, non-authoritative part cases.

        Each fragment uses the existing compiler and a separate CAS artifact.
        This records syntax and local facets. Joint feasibility, effects and
        authority remain unestablished until their own consumers verify them.
        """
        validated = PolicyProgram.model_validate(program.model_dump(mode="python"))
        if resource_plan is None and resource_limit is not None:
            raise ValueError("resource limit requires a resource plan")
        if resource_plan is not None:
            resource_plan = PortfolioResourcePlan.model_validate(
                resource_plan.model_dump(mode="python")
            )
        selected_limit = (
            _program_resource_limit(resource_limit) if resource_plan is not None else None
        )
        resource_assessment = (
            self.assess_program_resources(
                program=validated, resource_plan=resource_plan, resource_limit=selected_limit
            )
            if resource_plan is not None
            else None
        )
        if mechanism_registry is not None:
            mechanism_registry = MechanismCandidateRegistry.model_validate(
                mechanism_registry.model_dump(mode="python")
            )
        registry_digest = (
            _content_digest(mechanism_registry.model_dump(mode="json"))
            if mechanism_registry is not None
            else None
        )
        source_payload = _program_source_payload(validated)
        digest = _content_digest(source_payload)
        source_ref = _persist_program_json(
            store, source_payload, _PROGRAM_SOURCE_KIND, _PROGRAM_SOURCE_VERSION
        )
        parts: list[PolicyProgramPartArtifact] = []
        statuses: list[str] = []
        has_candidate_facet_case = False
        for part in validated.parts:
            intent = _program_part_intent(
                program=validated,
                part=part,
                digest=digest,
                mechanism_registry=mechanism_registry,
                registry_digest=registry_digest,
            )
            case = self.compile(
                intent=intent,
                authority_profile=authority_profile,
                concept_spine_refs=concept_spine_refs,
            )
            result = persist_universal_policy_design_case(
                store=store, case=case, return_selected_profile=True
            )
            statuses.append(result.case.status)
            has_candidate_facet_case |= (
                result.case.schema_version == "policyos.universal_policy_design_case.v3"
            )
            parts.append(
                PolicyProgramPartArtifact(part_id=part.part_id, case_ref=result.artifact_ref)
            )
        program_schema = (
            _PROGRAM_CANDIDATE_FACET_SCHEMA_VERSION
            if has_candidate_facet_case
            else _PROGRAM_RESTRICTED_SCHEMA_VERSION
            if withheld_authority_purposes(authority_profile)
            else _PROGRAM_SCHEMA_VERSION
        )
        manifest = PolicyProgramGrammarManifest(
            schema_version=program_schema,
            program_ref=source_ref,
            program_sha256=digest,
            authority_profile=authority_profile,
            concept_spine_refs=concept_spine_refs,
            mechanism_registry=mechanism_registry,
            resource_plan=resource_plan,
            resource_limit=selected_limit.model_dump(mode="json") if selected_limit else None,
            resource_assessment=resource_assessment,
            parts=tuple(parts),
            status=(
                "blocked"
                if "blocked" in statuses
                or (resource_assessment is not None and resource_assessment.status == "invalid")
                else "candidate_unverified"
            ),
        )
        artifact_ref = _persist_program_json(
            store,
            manifest.model_dump(mode="json"),
            _PROGRAM_MANIFEST_KIND,
            program_schema,
            inputs=_program_manifest_inputs(manifest),
        )
        return CompiledPolicyProgramArtifact(manifest=manifest, artifact_ref=artifact_ref)

    def assess_program_resources(
        self,
        *,
        program: PolicyProgram,
        resource_plan: PortfolioResourcePlan,
        resource_limit: ResolvedLimit | None = None,
    ) -> PolicyProgramResourceAssessment:
        """Assess declared shared resources using the existing resource plan.

        All named parts are assessed as simultaneously selected. A supplied
        limit must be resolved by the trusted calling operation. The result
        does not verify source authority, causal effects, or program execution.
        """
        checked = PolicyProgram.model_validate(program.model_dump(mode="python"))
        checked_resources = PortfolioResourcePlan.model_validate(
            resource_plan.model_dump(mode="python")
        )
        limit = _program_resource_limit(resource_limit)
        if limit.effective is None or limit.effective == 0:
            return PolicyProgramResourceAssessment(
                status="not_established", reason="policy_program_resource_limit_unavailable"
            )
        policies = [part.policy for part in checked.parts]
        policy_ids = [policy.policy_id for policy in policies]
        if len(policy_ids) != len(set(policy_ids)):
            return PolicyProgramResourceAssessment(
                status="not_established", reason="policy_program_part_policy_ids_not_unique"
            )
        if set(checked_resources.covered_policy_ids) - set(policy_ids):
            return PolicyProgramResourceAssessment(
                status="not_established", reason="policy_program_resource_plan_incompatible"
            )
        resources = checked_resources.assess(
            set(policy_ids), arithmetic_digit_budget=limit.effective
        )
        status: Literal["valid", "invalid", "not_established"] = (
            "valid"
            if resources.status == "fit"
            else "invalid"
            if resources.status == "exceeded"
            else "not_established"
        )
        return PolicyProgramResourceAssessment(
            status=status,
            reason=resources.reason,
            resource_ref=resources.resource_ref,
            period_index=resources.period_index,
            shortage=resources.shortage,
            arithmetic_digits_required=resources.arithmetic_digits_required,
            arithmetic_digit_budget=limit.effective,
        )

    def read_program(
        self,
        *,
        store: FileSystemCAS,
        artifact_ref: artifacts.ArtifactRef,
        resource_limit: ResolvedLimit | None = None,
    ) -> ReadPolicyProgram:
        """Reopen and independently recompute every part from the persisted program."""
        artifact_schema = store.get_manifest(artifact_ref).artifact_schema
        if artifact_schema is None or artifact_schema.version not in (
            _PROGRAM_SCHEMA_VERSION,
            _PROGRAM_RESTRICTED_SCHEMA_VERSION,
            _PROGRAM_CANDIDATE_FACET_SCHEMA_VERSION,
        ):
            raise ValueError("policy_program_artifact_manifest_mismatch")
        payload = _load_program_json(
            store, artifact_ref, _PROGRAM_MANIFEST_KIND, artifact_schema.version
        )
        manifest = PolicyProgramGrammarManifest.model_validate(payload)
        if manifest.schema_version != artifact_schema.version:
            raise ValueError("policy_program_artifact_manifest_mismatch")
        if store.get_manifest(artifact_ref).inputs != _program_manifest_inputs(manifest):
            raise ValueError("policy_program_grammar_lineage_mismatch")
        if (manifest.resource_plan is None) != (manifest.resource_assessment is None):
            raise ValueError("policy_program_resource_assessment_missing")
        selected_limit = None
        if manifest.resource_plan is not None:
            selected_limit = _program_resource_limit(resource_limit)
            if manifest.resource_limit != selected_limit.model_dump(mode="json"):
                raise ValueError("policy_program_resource_profile_mismatch")
        elif manifest.resource_limit is not None or resource_limit is not None:
            raise ValueError("policy_program_resource_profile_mismatch")
        source_payload = _load_program_json(
            store, manifest.program_ref, _PROGRAM_SOURCE_KIND, _PROGRAM_SOURCE_VERSION
        )
        program = _program_from_source_payload(source_payload)
        digest = _content_digest(source_payload)
        if digest != manifest.program_sha256:
            raise ValueError("policy_program_source_digest_mismatch")
        if tuple(part.part_id for part in program.parts) != tuple(
            part.part_id for part in manifest.parts
        ):
            raise ValueError("policy_program_grammar_part_inventory_mismatch")
        parts: list[ReadPolicyProgramPart] = []
        source_parts = {part.part_id: part for part in program.parts}
        registry_digest = (
            _content_digest(manifest.mechanism_registry.model_dump(mode="json"))
            if manifest.mechanism_registry is not None
            else None
        )
        for part in manifest.parts:
            if part.case_ref.manifest_profile_sha256 is None:
                raise ValueError("policy_program_grammar_case_profile_missing")
            actual = load_universal_policy_design_case(store, part.case_ref)
            intent = _program_part_intent(
                program=program,
                part=source_parts[part.part_id],
                digest=digest,
                mechanism_registry=manifest.mechanism_registry,
                registry_digest=registry_digest,
            )
            expected = self._compile(
                intent=intent,
                authority_profile=manifest.authority_profile,
                concept_spine_refs=manifest.concept_spine_refs,
                legacy_candidate_facets=(
                    manifest.schema_version != _PROGRAM_CANDIDATE_FACET_SCHEMA_VERSION
                ),
            )
            actual_body = actual.model_dump(mode="json", exclude={"persisted_artifact_ref"})
            expected_body = expected.model_dump(mode="json", exclude={"persisted_artifact_ref"})
            if manifest.schema_version == _PROGRAM_SCHEMA_VERSION and withheld_authority_purposes(
                manifest.authority_profile
            ):
                # Reconcile the exact old representation without treating its
                # historical authority claim as a new authority decision.
                legacy = _legacy_authority_case_for_program_read(
                    expected,
                    intent=intent,
                    authority_profile=manifest.authority_profile,
                    concept_spine_refs=manifest.concept_spine_refs,
                )
                if legacy is None or actual_body != legacy.model_dump(
                    mode="json", exclude={"persisted_artifact_ref"}
                ):
                    raise ValueError("policy_program_grammar_case_mismatch")
            elif actual_body != expected_body:
                raise ValueError("policy_program_grammar_case_mismatch")
            parts.append(
                ReadPolicyProgramPart(
                    part_id=part.part_id,
                    case=actual,
                    historical_authority_status=(
                        "not_established"
                        if manifest.schema_version == _PROGRAM_SCHEMA_VERSION
                        and withheld_authority_purposes(manifest.authority_profile)
                        else None
                    ),
                )
            )
        if manifest.resource_plan is not None and selected_limit is not None:
            expected_resources = self.assess_program_resources(
                program=program,
                resource_plan=manifest.resource_plan,
                resource_limit=selected_limit,
            )
            if manifest.resource_assessment != expected_resources:
                raise ValueError("policy_program_resource_assessment_mismatch")
        expected_status = (
            "blocked"
            if any(part.case.status == "blocked" for part in parts)
            or (
                manifest.resource_assessment is not None
                and manifest.resource_assessment.status == "invalid"
            )
            else "candidate_unverified"
        )
        if manifest.status != expected_status:
            raise ValueError("policy_program_grammar_status_mismatch")
        return ReadPolicyProgram(program=program, manifest=manifest, parts=tuple(parts))

    def compile_and_persist(
        self,
        *,
        store: FileSystemCAS,
        intent: PolicyGrammarIntent,
        authority_profile: UniversalAuthorityProfile,
        concept_spine_refs: PolicyGrammarConceptSpineRefs,
    ) -> CompiledUniversalPolicyDesignCaseArtifact:
        """Compile and persist a universal policy design case artifact."""
        case = self.compile(
            intent=intent,
            authority_profile=authority_profile,
            concept_spine_refs=concept_spine_refs,
        )
        return persist_universal_policy_design_case(store=store, case=case)


def _legacy_authority_case_for_program_read(
    case: UniversalPolicyDesignCase,
    *,
    intent: PolicyGrammarIntent,
    authority_profile: UniversalAuthorityProfile,
    concept_spine_refs: PolicyGrammarConceptSpineRefs,
) -> UniversalPolicyDesignCase | None:
    """Reconstruct the historical case only for exact program reconciliation."""
    if not withheld_authority_purposes(authority_profile):
        return None
    legacy_blockers = tuple(
        item for item in case.blockers if item.code != _AUTHORITY_LIMITATION_CODE
    )
    if len(legacy_blockers) + 1 != len(case.blockers):
        return None
    case_id, source_intent_sha256 = _extended_case_identity(
        intent=intent,
        authority_profile=authority_profile,
        concept_spine_refs=concept_spine_refs,
        facets=case.facets,
        components=case.components,
        blockers=legacy_blockers,
    )
    legacy_envelope = case.authority_envelope.model_copy(
        update={
            "authoritative_for": authority_profile.authoritative_for,
            "may_not_use_for": tuple(dict.fromkeys(authority_profile.may_not_use_for)),
        }
    )
    return case.model_copy(
        update={
            "case_id": case_id,
            "source_intent_sha256": source_intent_sha256,
            "blockers": legacy_blockers,
            "authority_envelope": legacy_envelope,
            "audit_surface": case.audit_surface.model_copy(
                update={
                    "case_id": case_id,
                    "authoritative_for": legacy_envelope.authoritative_for,
                    "may_not_use_for": legacy_envelope.may_not_use_for,
                    "blocker_codes": tuple(item.code for item in legacy_blockers),
                }
            ),
        }
    )


def _authority_limitations(
    profile: UniversalAuthorityProfile,
) -> tuple[UniversalPolicyGrammarBlocker, ...]:
    withheld = withheld_authority_purposes(profile)
    if not withheld:
        return ()
    return (
        UniversalPolicyGrammarBlocker(
            code=_AUTHORITY_LIMITATION_CODE,
            severity="warning",
            message=(
                "The grammar case is compilation-only; the requested protected purposes "
                "require independently verified authority outside this case."
            ),
            pattern_refs=("P05", "P10", "P32", "P37"),
            missing_capability_label="verification_missing",
            details={
                "withheld_purposes": list(withheld),
                "authority_provenance": "not_established",
                "rule_version_ref": "policyos.policy_grammar.compilation_only_authority.v2",
            },
        ),
    )


def _program_resource_limit(resource_limit: ResolvedLimit | None) -> ResolvedLimit:
    """Resolve a trusted executor profile without reading limits from the program."""
    if resource_limit is None:
        return resolve_limit(
            operation="policy_program_resource_arithmetic",
            unit="digits",
            constraints={"portfolio_default": DEFAULT_RESOURCE_ARITHMETIC_DIGIT_BUDGET},
            profile_version="policyos.portfolio.default.v1",
        )
    checked = ResolvedLimit.model_validate(resource_limit.model_dump(mode="python"))
    if checked.operation != "policy_program_resource_arithmetic" or checked.unit != "digits":
        raise ValueError("policy_program_resource_profile_scope_mismatch")
    return checked


def _program_limitation(binding: PolicyProgramBinding) -> UniversalPolicyGrammarBlocker:
    return UniversalPolicyGrammarBlocker(
        code="policy_grammar_program_joint_not_established",
        severity="warning",
        message=(
            "This component is bound to a declared program. Joint constraints, effects, "
            "authority and complete interpretation of the program are not established."
        ),
        pattern_refs=("P01", "P05", "P10", "P17"),
        missing_capability_label="verification_missing",
        details=binding.model_dump(mode="json"),
    )


def _program_part_intent(
    *,
    program: PolicyProgram,
    part: PolicyProgramPart,
    digest: str,
    mechanism_registry: MechanismCandidateRegistry | None,
    registry_digest: str | None,
) -> PolicyGrammarIntent:
    part_registry = None
    if mechanism_registry is not None:
        selected = {}
        for intervention in part.policy.interventions:
            entry = mechanism_registry.resolve(intervention.kind)
            if entry is not None:
                selected.setdefault(entry.mechanism_id, entry)
        part_registry = MechanismCandidateRegistry(
            registry_id=mechanism_registry.registry_id,
            version=mechanism_registry.version,
            entries=tuple(selected.values()),
        )
    return PolicyGrammarIntent(
        intent_id=f"{program.program_id}:{part.part_id}",
        policy_spec=part.policy,
        mechanism_registry=part_registry,
        program_binding=PolicyProgramBinding(
            program_id=program.program_id,
            part_id=part.part_id,
            program_sha256=digest,
            registry_sha256=registry_digest,
        ),
    )


def _persist_program_json(
    store: FileSystemCAS,
    payload: object,
    kind: str,
    version: str,
    *,
    inputs: list[artifacts.InputRef] | None = None,
) -> artifacts.ArtifactRef:
    return store.put_json(
        payload,
        artifacts.PutOptions(
            kind=kind,
            media_type="application/json",
            schema=artifacts.SchemaInfo(name=kind, version=version),
            producer=artifacts.ProducerInfo(component=_PROGRAM_PRODUCER, version="1.0"),
            inputs=inputs,
        ),
        canon_spec=canon.CanonSpec(),
        return_selected_profile=True,
    )


def _program_manifest_inputs(manifest: PolicyProgramGrammarManifest) -> list[artifacts.InputRef]:
    return [
        artifacts.input_ref_from_artifact_ref(manifest.program_ref, role="policy_program_source"),
        *(
            artifacts.input_ref_from_artifact_ref(
                part.case_ref, role=f"policy_program_part:{part.part_id}"
            )
            for part in manifest.parts
        ),
    ]


def _program_source_payload(program: PolicyProgram) -> dict[str, object]:
    """Preserve decimals within untyped policy parameters across JSON readback."""
    source = program.model_dump(mode="python")
    encoded = program.model_dump(mode="json")
    decimal_paths: list[dict[str, object]] = []

    def visit(original: object, serialized: object, path: tuple[str | int, ...]) -> None:
        if isinstance(original, Decimal):
            if serialized != str(original):
                raise ValueError("policy_program_decimal_encoding_mismatch")
            decimal_paths.append({"path": list(path), "value": str(original)})
        elif isinstance(original, dict):
            if not isinstance(serialized, dict) or original.keys() != serialized.keys():
                raise ValueError("policy_program_source_type_not_preserved")
            if any(not isinstance(key, str) for key in original):
                raise ValueError("policy_program_source_type_not_preserved")
            for key in sorted(original):
                visit(original[key], serialized[key], (*path, key))
        elif isinstance(original, (tuple, list)):
            if not isinstance(serialized, list) or len(original) != len(serialized):
                raise ValueError("policy_program_source_type_not_preserved")
            for index, (left, right) in enumerate(zip(original, serialized, strict=True)):
                visit(left, right, (*path, index))

    visit(source, encoded, ())
    payload: dict[str, object] = {"program": encoded, "decimal_paths": decimal_paths}
    if _program_from_source_payload(payload, check_canonical=False) != program:
        raise ValueError("policy_program_source_type_not_preserved")
    return payload


def _program_from_source_payload(payload: object, *, check_canonical: bool = True) -> PolicyProgram:
    if not isinstance(payload, dict) or set(payload) != {"program", "decimal_paths"}:
        raise ValueError("policy_program_source_shape_invalid")
    encoded = payload["program"]
    decimals = payload["decimal_paths"]
    if not isinstance(encoded, dict) or not isinstance(decimals, list):
        raise ValueError("policy_program_source_shape_invalid")
    # Copy before restoring types. Never modify the bytes used for the source digest.
    value = json.loads(json.dumps(encoded))
    seen: set[tuple[str | int, ...]] = set()
    for entry in decimals:
        if not isinstance(entry, dict) or set(entry) != {"path", "value"}:
            raise ValueError("policy_program_decimal_path_invalid")
        path, number = entry["path"], entry["value"]
        if not isinstance(path, list) or not path or not isinstance(number, str):
            raise ValueError("policy_program_decimal_path_invalid")
        if any(not isinstance(item, str) and type(item) is not int for item in path):
            raise ValueError("policy_program_decimal_path_invalid")
        key = tuple(path)
        if key in seen:
            raise ValueError("policy_program_decimal_path_invalid")
        seen.add(key)
        cursor = value
        try:
            for item in path[:-1]:
                cursor = cursor[item]
            last = path[-1]
            if cursor[last] != number:
                raise ValueError("policy_program_decimal_value_mismatch")
            cursor[last] = Decimal(number)
        except (KeyError, IndexError, TypeError, InvalidOperation) as exc:
            raise ValueError("policy_program_decimal_path_invalid") from exc
    program = PolicyProgram.model_validate(value)
    if check_canonical and _program_source_payload(program) != payload:
        raise ValueError("policy_program_source_not_canonical")
    return program


def _load_program_json(
    store: FileSystemCAS, ref: artifacts.ArtifactRef, kind: str, version: str
) -> object:
    if (
        ref.kind != kind
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise ValueError("policy_program_artifact_type_mismatch")
    manifest = store.get_manifest(ref)
    if (
        manifest.kind != kind
        or manifest.artifact_schema is None
        or manifest.artifact_schema.name != kind
        or manifest.artifact_schema.version != version
        or manifest.producer is None
        or manifest.producer.component != _PROGRAM_PRODUCER
    ):
        raise ValueError("policy_program_artifact_manifest_mismatch")
    return artifacts.load_core_json_artifact(store, ref)


def _case_id(
    *,
    intent_id: str,
    facets: UniversalPolicyFacets | None,
    authority_profile: UniversalAuthorityProfile,
    concept_spine_refs: PolicyGrammarConceptSpineRefs,
) -> str:
    payload = {
        "intent_id": intent_id,
        "facets": facets.model_dump(mode="json") if facets is not None else None,
        "authority_profile": authority_profile.model_dump(mode="json"),
        "concept_spine_refs": concept_spine_refs.model_dump(mode="json"),
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return f"universal-policy-design-case:{intent_id}:{digest}"


def _content_digest(payload: object) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def _candidate_facet_projection(
    *,
    intent: PolicyGrammarIntent,
    mechanism_ref: str | None,
    blocker: UniversalPolicyGrammarBlocker,
    intervention: InterventionSpec | None,
) -> dict[str, object] | None:
    """Retain only actual registered values; missing fields do not become values."""
    registry = intent.mechanism_registry
    mechanism = registry.resolve(mechanism_ref) if registry is not None and mechanism_ref else None
    if mechanism is None or not mechanism.facet_extensions:
        return None
    missing = blocker.details.get("missing_compatibility_facets", [])
    values = [
        facet.model_dump(mode="json", exclude_none=True) for facet in mechanism.facet_extensions
    ]
    if (
        not isinstance(missing, list)
        or any(not isinstance(name, str) or not name.strip() for name in missing)
        or blocker.details.get("mechanism_id") != mechanism.mechanism_id
        or blocker.details.get("facet_extensions") != values
    ):
        raise ValueError("policy_grammar_candidate_facet_source_mismatch")
    return {
        "registry_id": registry.registry_id,
        "registry_version": registry.version,
        "mechanism_id": mechanism.mechanism_id,
        "component_id": intervention.intervention_id if intervention is not None else None,
        "source_intervention_sha256": (
            _content_digest(intervention.model_dump(mode="json"))
            if intervention is not None
            else None
        ),
        "facet_extensions": [facet.model_dump(mode="json") for facet in mechanism.facet_extensions],
        **({"missing_compatibility_facets": missing} if missing else {}),
        "status": "candidate_unverified",
    }


def _extended_case_identity(
    *,
    intent: PolicyGrammarIntent,
    authority_profile: UniversalAuthorityProfile,
    concept_spine_refs: PolicyGrammarConceptSpineRefs,
    facets: UniversalPolicyFacets | None = None,
    components: tuple[UniversalPolicyComponentFacets, ...] = (),
    blockers: tuple[UniversalPolicyGrammarBlocker, ...] = (),
    candidate_facet_projections: tuple[dict[str, object], ...] = (),
) -> tuple[str, str]:
    source_intent_sha256 = _content_digest(intent.model_dump(mode="json"))
    payload: dict[str, object] = {
        "source_intent_sha256": source_intent_sha256,
        "components": [component.model_dump(mode="json") for component in components],
        "blockers": [blocker.model_dump(mode="json") for blocker in blockers],
        "authority_profile": authority_profile.model_dump(mode="json"),
        "concept_spine_refs": concept_spine_refs.model_dump(mode="json"),
    }
    if facets is not None:
        payload["facets"] = facets.model_dump(mode="json")
    if candidate_facet_projections:
        payload["candidate_facet_projections"] = list(candidate_facet_projections)
    case_digest = _content_digest(payload)
    return (
        f"universal-policy-design-case:{intent.intent_id}:{case_digest[7:]}",
        source_intent_sha256,
    )


__all__ = ["PolicyGrammarCompiler"]
