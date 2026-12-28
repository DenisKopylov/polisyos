"""Deterministic compiler from claim/facet obligations to DataRequirementSpec."""

from __future__ import annotations

import hashlib
import importlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, ValidationError, model_validator

from polisyos.core import contracts
from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactStore,
    InputRef,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import (
    CapabilitySourceDiscoveryResult,
    CapabilitySourceDiscoveryUnavailableError,
    ModelInputContext,
    candidate_source_time_coverage,
)
from polisyos.ir import PolicyDomainIdentity
from polisyos.ir.governance import (
    PolicyLayerLevel,
    ProblemDomain,
    candidate_domain_name,
    select_candidate_domain,
)
from polisyos.obligation_graph import (
    ComplexityBudget,
    ObligationGraph,
    compile_obligation_graph,
)
from polisyos.obligation_rules import (
    ObligationRuleCatalog,
    build_seed_obligation_rule_catalog,
    select_governed_rules,
)
from polisyos.policy_grammar import (
    PolicyGrammarCompiler,
    PolicyGrammarConceptSpineRefs,
    PolicyGrammarIntent,
    facet_snapshots_for_obligation_graph,
)

if TYPE_CHECKING:
    from datetime import datetime

    from polisyos.core.contracts import ModelInputContext

    from .model_input_requirements import ModelInputCompilationReport

from ._impl.models import (
    CAPABILITY_REQUIREMENT_RESOLUTION_SCHEMA_VERSION,
    DATA_REQUIREMENT_COMPILATION_SCHEMA_VERSION,
    DATA_REQUIREMENT_COMPILATION_V1_SCHEMA_VERSION,
    CapabilityBindingSnapshot,
    CapabilityRequirementResolution,
    DataQualityMinimums,
    DataRequirementBasisResolution,
    DataRequirementCompilationReport,
    DataRequirementCompilationReportV1,
    DataRequirementScope,
    DataRequirementSpec,
    DataRequirementTimeRole,
    data_requirement_authority_boundary,
    data_requirement_compilation_event_ref,
)

UniversalAuthorityProfile = contracts.UniversalAuthorityProfile


@dataclass(frozen=True)
class DataRequirementObligationCompilation:
    """Existing policy-grammar and obligation-owner outputs for one requirement basis."""

    case: contracts.UniversalPolicyDesignCase
    facets: tuple[dict[str, object], ...] | None
    rule_catalog: ObligationRuleCatalog | None
    obligation_graph: ObligationGraph | None


CapabilityBindingLike = contracts.CapabilityBindingLike
CapabilityResolverPort = contracts.CapabilityResolverPort
RequirementToCapabilityQuery = contracts.RequirementToCapabilityQuery
construct_for_legacy_family = contracts.construct_for_legacy_family
legacy_family_for_construct = contracts.legacy_family_for_construct

_MANDATORY_FACETS: tuple[str, ...] = (
    "source_contract_ref",
    "source_rights",
    "dictionary_ref",
    "schema_ref",
    "field_refs",
    "unit_refs",
    "geography_refs",
    "time_coverage_refs",
    "freshness_ref",
    "lineage_refs",
    "transformation_refs",
    "quality_assertion_refs",
    "missingness_refs",
    "outlier_refs",
    "construct_validity_refs",
    "claim_bindability_refs",
)
_ADMISSIBILITY_PREDICATES: tuple[str, ...] = (
    "source_family_matches_compiled_requirement",
    "source_contract_active",
    "observation_time_covers_claim_time",
    "lineage_preserves_required_transformations",
    "missingness_within_tolerance",
    "quality_minima_satisfied",
    "claim_bindability_refs_present",
)
_DECISION_CLAIM_USES = {
    "decision_support",
    "method_precondition",
    "superiority",
    "implementation_readiness",
}
_DECISION_CLAIM_FAMILIES = {
    "causal",
    "distributional",
    "welfare",
    "forecast",
    "implementation",
    "implementation_feasibility",
    "acceptability",
    "legitimacy",
}

_REPO_ROOT = Path(__file__).resolve().parents[3]
_GOVERNED_CAPABILITY_ROWS_PATH = (
    _REPO_ROOT / "architecture/policy_design_case/layer2_s3_governed_capability_rows.json"
)


@dataclass(frozen=True)
class _ScenarioScopeProfile:
    """Explicit, versioned scope context owned by the scenario adapter."""

    profile_id: str
    jurisdiction: str | None = None
    time_start: str | None = None
    time_end: str | None = None
    time_role: DataRequirementTimeRole | None = None
    granularity: str | None = None
    population: str | None = None
    entity_scope: str | None = None
    unrepresented_fields: tuple[str, ...] = ()
    required_constructs: tuple[str, ...] = ()
    candidate_construct_proposals: tuple[str, ...] = ()
    candidate_occurrence: CandidateScopeOccurrence | None = None


@dataclass(frozen=True)
class CandidateScopeOccurrence:
    """Candidate-only need identity bound to the exact compiler profile content."""

    schema_version: str
    need_id: str
    scope_content_sha256: str
    measurement_unit: str | None = None
    period_basis: str | None = None


_CANDIDATE_SCOPE_OCCURRENCE_SCHEMA_VERSION = (
    "policyos.data_requirement.candidate_scope_occurrence.v1"
)


class ScenarioScopeProfileInputError(ValueError):
    """Typed refusal for a supplied scenario scope profile that cannot be admitted."""

    code = "scenario_scope_profile_invalid"

    def __init__(self, reason_code: str, field_path: str) -> None:
        self.reason_code = reason_code
        self.field_path = field_path
        super().__init__(f"{self.code}:{reason_code}:{field_path}")


class ScenarioFamilyDeclarationInputError(ValueError):
    """Typed refusal for a malformed or ambiguous legacy family declaration."""

    code = "scenario_family_declaration_invalid"

    def __init__(self, reason_code: str, field_path: str) -> None:
        self.reason_code = reason_code
        self.field_path = field_path
        super().__init__(f"{self.code}:{reason_code}:{field_path}")


class ScenarioDomainInputError(ValueError):
    """Refuse malformed or conflicting declared scenario domain inputs."""

    code = "scenario_domain_input_invalid"

    def __init__(self, reason_code: str, field_path: str) -> None:
        self.reason_code = reason_code
        self.field_path = field_path
        super().__init__(f"{self.code}:{reason_code}:{field_path}")


class ClaimConstructDeclarationInputError(ValueError):
    """Refuse a construct declaration outside the supported per-claim shape."""

    code = "claim_construct_declaration_invalid"

    def __init__(self, reason_code: str, field_path: str) -> None:
        self.reason_code = reason_code
        self.field_path = field_path
        super().__init__(f"{self.code}:{reason_code}:{field_path}")


class ClaimScopeInputError(ScenarioScopeProfileInputError):
    """Refuse a claim scope that cannot be bound to one selected facet set."""

    code = "claim_scope_input_invalid"


_SCENARIO_DOMAIN_RULE_REF = "policyos.data_requirement.scenario_domain.v1"
_SCENARIO_DOMAIN_IDENTITY_RULE_REF = "policyos.data_requirement.scenario_domain.v2"
_SCENARIO_PI_DOMAIN_RULE_REF = "policyos.data_requirement.pi_domain_resolution.v1"
_UNVERIFIED_OBLIGATION_SOURCE_RULE_REF = "policyos.data_requirement.unverified_obligation_source.v1"
_SCENARIO_AUTHORITY_RULE_REF = "policyos.data_requirement.scenario_authority_type.v1"
_SCENARIO_LAYER_INVARIANT_CONSTRUCTS_RULE_REF = (
    "policyos.data_requirement.scenario_layer_invariant_construct_candidates.v1"
)
_CLAIM_CONSTRUCT_KEYS = (
    "required_evidence_constructs",
    "required_constructs",
    "explicit_constructs",
    "construct_refs",
    "construct_ref",
)


class _PIDomainResolution(BaseModel):
    """Candidate PI domain statement; it never confers source authority."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["unknown", "candidate", "contested"]
    source: Literal["unresolved", "user_hint", "llm_candidate"]
    reason_code: Literal[
        "llm_frame_unparseable",
        "domain_candidates_disagree",
        "llm_domain_not_supplied",
        "llm_domain_invalid",
        "llm_domain_unspecified",
        "domain_candidate_only",
    ]
    user_hint: str | None
    llm_candidate: str | None
    authoritative_for: tuple[str, ...]
    may_not_use_for: tuple[str, ...]

    @model_validator(mode="after")
    def _validate_candidate_boundary(self) -> _PIDomainResolution:
        if self.authoritative_for or not {
            "domain_semantic_support",
            "source_authority",
        } <= set(self.may_not_use_for):
            raise ValueError("pi_domain_authority_not_candidate_only")
        selected = select_candidate_domain(self.user_hint, self.llm_candidate)
        if self.source != selected.source or self.status != selected.status:
            raise ValueError("pi_domain_status_source_mismatch")
        if (self.reason_code == "domain_candidates_disagree") != (
            self.status == "contested"
        ) and self.reason_code != "llm_frame_unparseable":
            raise ValueError("pi_domain_reason_status_mismatch")
        return self


@dataclass(frozen=True)
class _ScenarioDomainResolution:
    """Declared routing vocabulary and its original, unpromoted input."""

    domain: ProblemDomain
    raw_inputs: tuple[tuple[str, str], ...]
    status: str
    reason_code: str
    identity: PolicyDomainIdentity | None = None
    pi_resolution: _PIDomainResolution | None = None
    pi_frame_status: Literal["candidate_unverified", "unparsed"] | None = None
    pi_source_sha256: str | None = None

    @property
    def rule_version_ref(self) -> str:
        """Keep the historic routing rule distinct from candidate identity binding."""
        if self.pi_resolution is not None:
            return _SCENARIO_PI_DOMAIN_RULE_REF
        return (
            _SCENARIO_DOMAIN_IDENTITY_RULE_REF
            if self.identity is not None
            else _SCENARIO_DOMAIN_RULE_REF
        )

    def metadata(self) -> dict[str, Any]:
        metadata: dict[str, Any] = {
            "rule_version_ref": self.rule_version_ref,
            "canonical_domain": self.domain.value,
            "raw_inputs": dict(self.raw_inputs),
            "status": self.status,
            "reason_code": self.reason_code,
            "purpose": "routing_vocabulary_only",
            "may_not_use_for": ["domain_semantic_support", "source_authority"],
        }
        if self.identity is not None:
            metadata.update(
                candidate_identity=self.identity.model_dump(mode="json"),
                candidate_identity_ref=self.identity.candidate_ref(),
                candidate_identity_status="candidate_only",
            )
        if self.pi_resolution is not None:
            metadata.update(
                routing_status=self.status,
                status=self.pi_resolution.status,
                reason_code=self.pi_resolution.reason_code,
                pi_frame_status=self.pi_frame_status,
                pi_source_sha256=self.pi_source_sha256,
                pi_domain_resolution=self.pi_resolution.model_dump(mode="json"),
                source_provenance="consumer_asserted",
                authoritative_for=[],
            )
        return metadata


@dataclass(frozen=True)
class _ScenarioAuthorityResolution:
    """Resolve only an explicit canonical grammar layer from scenario context."""

    authority_type: PolicyLayerLevel | None
    source: str | None
    status: str
    reason_code: str
    raw_value: str | None = None
    raw_value_type: str | None = None

    def metadata(self) -> dict[str, Any]:
        return {
            "rule_version_ref": _SCENARIO_AUTHORITY_RULE_REF,
            "authority_type": (
                self.authority_type.value if self.authority_type is not None else None
            ),
            "source": self.source,
            "raw_value": self.raw_value,
            "raw_value_type": self.raw_value_type,
            "status": self.status,
            "reason_code": self.reason_code,
            "purpose": "policy_grammar_layer_input_only",
            "may_not_use_for": [
                "legal_or_source_authority",
                "policy_execution",
                "policy_publication",
            ],
        }


_SCENARIO_PROFILE_TOP_LEVEL_ALIASES = (
    "scenario_profile",
    "pilot_profile",
    "scope_profile",
    "profile",
)
_SCENARIO_PROFILE_CONTEXT_ALIASES = ("scenario_profile", "pilot_profile", "scope_profile")
_SCENARIO_DIRECT_REQUIRED_CONSTRUCT_ALIASES = ("required_constructs", "construct_refs")
_SCENARIO_DIRECT_CANDIDATE_CONSTRUCT_ALIASES = ("candidate_construct_proposals",)
_SCENARIO_PROFILE_REQUIRED_CONSTRUCT_ALIASES = (
    "required_constructs",
    "required_evidence_constructs",
    "declared_constructs",
)
_SCENARIO_PROFILE_CANDIDATE_CONSTRUCT_ALIASES = (
    "candidate_construct_proposals",
    "construct_proposals",
    "topic_proposals",
)


@dataclass(frozen=True)
class _ScenarioAdapterInput:
    """Semantic inputs handed from a scenario mapping to the compiler."""

    scenario_id: str
    text: str
    domain: ProblemDomain
    authority_resolution: _ScenarioAuthorityResolution
    domain_resolution: _ScenarioDomainResolution
    scope_profile: _ScenarioScopeProfile | None = None


@dataclass(frozen=True)
class _ConstructResolutionInputs:
    """Separate query inputs from proposals and candidate-only needs."""

    required_constructs: tuple[str, ...] = ()
    candidate_construct_proposals: tuple[str, ...] = ()
    candidate_only_constructs: tuple[str, ...] = ()
    candidate_only_source_layers: tuple[str, ...] = ()
    graph_global_constructs: tuple[str, ...] = ()
    graph_component_constructs: tuple[tuple[str, tuple[str, ...]], ...] = ()


def _load_governed_scenario_family_construct_rows() -> tuple[
    contracts.ScenarioFamilyConstructRow,
    ...,
]:
    if not _GOVERNED_CAPABILITY_ROWS_PATH.exists():
        return ()
    try:
        payload = json.loads(_GOVERNED_CAPABILITY_ROWS_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return ()
    rows = payload.get("scenario_family_construct_rows") if isinstance(payload, Mapping) else ()
    if not isinstance(rows, Sequence) or isinstance(rows, str | bytes | bytearray):
        return ()
    normalized: list[contracts.ScenarioFamilyConstructRow] = []
    for row in rows:
        try:
            normalized.append(contracts.ScenarioFamilyConstructRow.model_validate(row))
        except (TypeError, ValueError):
            continue
    return tuple(normalized)


def _common_scenario_layer_constructs(
    layer_constructs: Sequence[Sequence[str]],
) -> tuple[str, ...]:
    """Retain only constructs present in every layer probe, preserving first-layer order."""
    if not layer_constructs:
        return ()
    shared = set(layer_constructs[0])
    for constructs in layer_constructs[1:]:
        shared.intersection_update(constructs)
    return tuple(construct for construct in layer_constructs[0] if construct in shared)


def _compile_catalog_graph(
    *,
    run_id: str,
    facets: Sequence[Mapping[str, Any]],
    source_case: contracts.UniversalPolicyDesignCase,
    catalog: ObligationRuleCatalog,
    intent_text: str,
    generated_at: datetime | None = None,
    complexity_budget: ComplexityBudget | None = None,
) -> ObligationGraph:
    """Bind both live routes to the complete input before any facet pruning."""
    selected = select_governed_rules(catalog)
    catalog.require_complete_selection(selected)
    graph = compile_obligation_graph(
        run_id=run_id,
        facets=facets,
        source_case=source_case,
        governed_rules=tuple(rule.model_dump(mode="json") for rule in selected),
        generated_at=generated_at,
        complexity_budget=complexity_budget,
        intent_text=intent_text,
    )
    matched = {row.metadata["governed_rule_id"] for row in graph.candidate_ledger}
    governed = {rule.rule_id for rule in selected}
    return graph.model_copy(
        update={
            "telemetry": {
                **graph.telemetry,
                "rule_catalog_ref": catalog.catalog_ref,
                "rule_catalog_version": catalog.catalog_version,
                "governed_rule_ids": sorted(governed),
                "unmatched_governed_rule_ids": sorted(governed - matched),
                # The original catalog ref covers rule ids, status and logic only.
                "rule_catalog_content_sha256": _sha256_json_value(catalog.model_dump(mode="json")),
            }
        }
    )


class DataRequirementCompiler:
    """Compile claim-bound Fabric data needs from W6 facets and claim records."""

    def __init__(
        self,
        *,
        capability_resolver: CapabilityResolverPort | None = None,
        require_capability_index: bool = False,
        scenario_family_construct_rows: contracts.ScenarioFamilyConstructRows | None = None,
    ) -> None:
        """Initialize the compiler with optional release-backed capability resolution.

        Args:
            capability_resolver: Already-loaded resolver supplied by orchestration
                code that owns capability-index loading.
            require_capability_index: When true, fail closed unless a resolver is
                injected by the caller.
            scenario_family_construct_rows: Optional governed source-family rows.
                When omitted, the compiler reads the persisted governed capability
                row artifact instead of falling back to Python literals.
        """

        self._capability_resolver = capability_resolver
        self._require_capability_index = require_capability_index
        self._scenario_family_construct_rows = tuple(
            contracts.ScenarioFamilyConstructRow.model_validate(row)
            for row in (
                scenario_family_construct_rows
                if scenario_family_construct_rows is not None
                else _load_governed_scenario_family_construct_rows()
            )
        )

    @staticmethod
    def compile_model_input_obligations(
        store: ArtifactStore,
        *,
        obligation_set_ref: ArtifactRef,
        expected_context: ModelInputContext,
        expected_interface_ref: ArtifactRef,
    ) -> ModelInputCompilationReport:
        """Compile exact owner-produced missing model ports for source selection.

        Runtime must replay the selected preflight before providing its
        exact set ref. The compiler reopens the whole set and checks its
        candidate, interface and member bindings. This reports a measurement
        need without establishing execution, claim support or source admission.
        """
        from polisyos.core.contracts import (
            load_model_input_obligation_set,
            project_model_input_requirement,
            verify_model_input_port_semantics,
        )

        from .model_input_requirements import (
            CompiledModelInputRequirement,
            ModelInputCompilationReport,
        )

        obligation_set, members = load_model_input_obligation_set(store, obligation_set_ref)
        if obligation_set.invocation.context != expected_context or artifact_ref_identity_key(
            obligation_set.invocation.interface_ref
        ) != artifact_ref_identity_key(expected_interface_ref):
            raise ValueError("model_input_compiler_selected_origin_mismatch")
        if not members:
            raise ValueError("model_input_compiler_no_missing_inputs")
        requirements: list[CompiledModelInputRequirement] = []
        for ref, obligation in zip(obligation_set.obligation_refs, members, strict=True):
            port = obligation.port
            verify_model_input_port_semantics(store, port)
            requirement_id, scope = project_model_input_requirement(ref, port.scope)
            requirements.append(
                CompiledModelInputRequirement(
                    requirement_id=requirement_id,
                    obligation_ref=ref,
                    port=port,
                    scope=DataRequirementScope.model_validate(scope),
                )
            )
        return ModelInputCompilationReport(
            context=expected_context,
            interface_ref=expected_interface_ref,
            obligation_set_ref=obligation_set_ref,
            requirements=tuple(requirements),
        )

    def compile_for_claim_ledger(
        self,
        *,
        run_id: str,
        claim_ledger: object | Mapping[str, Any],
        facet_snapshots: Sequence[Mapping[str, Any]],
        obligation_graph: object | Mapping[str, Any] | None = None,
        scenario_id: str | None = None,
        authority_profile_refs: Sequence[str] = (),
        scope_profile: _ScenarioScopeProfile | None = None,
        candidate_only_constructs: Sequence[str] = (),
        candidate_only_source_layers: Sequence[str] = (),
    ) -> DataRequirementCompilationReport:
        """Compile data requirements for decision-bearing claims.

        Args:
            run_id: Runtime run/case identifier.
            claim_ledger: W6.D claim ledger or JSON payload.
            facet_snapshots: W6.A parallel facet snapshot interface.
            obligation_graph: Optional W6.C graph used for obligation refs.
            scenario_id: Optional scenario id for legacy bridge projections.
            authority_profile_refs: Additional authority refs from the run carrier.
            scope_profile: Explicit named-pilot scope context from the scenario
                adapter. Generic callers leave this unset.
            candidate_only_constructs: Separately marked candidate needs retained
                from layer-invariant grammar analysis; they grant no authority.
            candidate_only_source_layers: Supported layers included in that analysis.

        Returns:
            A claim-bound data requirement compilation report.
        """

        claims = _ledger_claims(claim_ledger)
        facets = tuple(dict(facet) for facet in facet_snapshots)
        facet_index = _facet_index(facets)
        resolution_inputs = _construct_resolution_inputs(
            facets=facets,
            claims=claims,
            obligation_graph=obligation_graph,
            scenario_id=scenario_id,
            scenario_family_construct_rows=self._scenario_family_construct_rows,
            declared_constructs=(scope_profile.required_constructs if scope_profile else ()),
            candidate_construct_proposals=(
                scope_profile.candidate_construct_proposals if scope_profile else ()
            ),
            candidate_only_constructs=candidate_only_constructs,
            candidate_only_source_layers=candidate_only_source_layers,
        )
        claim_scoped_constructs: dict[str, tuple[str, ...]] = {}
        claim_facets_by_id: dict[str, dict[str, Mapping[str, Any]]] = {}
        claim_scopes: dict[str, DataRequirementScope] = {}
        claim_obligation_refs: dict[str, tuple[str, ...]] = {}
        claim_construct_owners: dict[str, list[str]] = {}
        component_claim_owners: dict[str, list[str]] = {}
        graph_component_constructs = dict(resolution_inputs.graph_component_constructs)
        frontier_refs = _frontier_obligation_refs(obligation_graph)
        if graph_component_constructs and len({ref for ref, _, _ in frontier_refs}) != len(
            frontier_refs
        ):
            raise ClaimScopeInputError(
                "component_obligation_reference_ambiguous", "obligation_graph.blocking_frontier"
            )
        for claim in claims:
            if not _claim_requires_data(claim):
                continue
            claim_id = str(claim.claim_id)
            claim_facets = _facets_for_claim(claim, facet_index=facet_index)
            component_ids = _component_ids_for_facets(claim_facets)
            if len(component_ids) > 1 and graph_component_constructs:
                raise ClaimScopeInputError(
                    "claim_spans_multiple_components",
                    f"claims[{claim_id}].facet_refs",
                )
            component_id = next(iter(component_ids), None)
            scope_facets = _scope_facets_for_claim(
                claim,
                facet_index=facet_index,
                scope_profile=scope_profile,
            )
            claim_scope = _scope_from_facets(scope_facets, scope_profile=scope_profile)
            claim_constructs = _required_constructs_from_semantics(
                facets=tuple(claim_facets.values()), claims=(claim,), scenario_id=scenario_id
            )
            component_constructs = graph_component_constructs.get(component_id or "", ())
            claim_constructs = tuple(dict.fromkeys((*claim_constructs, *component_constructs)))
            scoped = tuple(
                construct
                for construct in claim_constructs
                if construct in resolution_inputs.required_constructs
            )
            claim_facets_by_id[claim_id] = scope_facets
            claim_scopes[claim_id] = claim_scope
            claim_obligation_refs[claim_id] = _select_claim_obligation_refs(
                claim,
                frontier_refs=frontier_refs,
                component_id=component_id,
                component_graph=bool(graph_component_constructs),
                unverified_graph=obligation_graph is not None,
            )
            claim_scoped_constructs[claim_id] = scoped
            if component_id is not None and component_constructs:
                component_claim_owners.setdefault(component_id, []).append(claim_id)
            for construct in scoped:
                claim_construct_owners.setdefault(construct, []).append(claim_id)

        shared_scope_constructs = set(
            _normalised_construct_refs(scope_profile.required_constructs)
            if scope_profile is not None
            else ()
        )
        component_constructs = {
            construct
            for _, constructs in resolution_inputs.graph_component_constructs
            for construct in constructs
        }
        if component_constructs & shared_scope_constructs:
            raise ClaimScopeInputError(
                "component_and_global_construct_scope_overlap",
                "scope_profile.required_constructs",
            )
        graph_scope_overlap = set(resolution_inputs.graph_global_constructs) & set(
            claim_construct_owners
        )
        if graph_scope_overlap:
            raise ClaimScopeInputError(
                "claim_and_graph_construct_scope_overlap",
                "obligation_graph.blocking_frontier",
            )
        unowned_component_constructs = tuple(
            component_id
            for component_id, constructs in resolution_inputs.graph_component_constructs
            if constructs and not component_claim_owners.get(component_id)
        )
        if unowned_component_constructs:
            raise ClaimScopeInputError(
                "component_obligation_claim_unlinked",
                "obligation_graph.blocking_frontier.component_facet_refs",
            )
        claim_bound_constructs = set(claim_construct_owners) - shared_scope_constructs
        global_constructs = tuple(
            construct
            for construct in resolution_inputs.required_constructs
            if construct not in claim_bound_constructs
        )
        global_scope = _scope_from_facets(
            facet_index if global_constructs else {}, scope_profile=scope_profile
        )
        global_inputs = _ConstructResolutionInputs(
            required_constructs=global_constructs,
            candidate_construct_proposals=resolution_inputs.candidate_construct_proposals,
            candidate_only_constructs=tuple(
                construct
                for construct in resolution_inputs.candidate_only_constructs
                if construct in global_constructs
            ),
            candidate_only_source_layers=resolution_inputs.candidate_only_source_layers,
        )
        global_bindings, global_resolutions = _resolve_capability_requirements(
            facets=facets,
            claims=claims,
            obligation_graph=obligation_graph,
            scenario_id=scenario_id,
            scope=global_scope,
            resolver=self._resolver_for_compilation(),
            scenario_family_construct_rows=self._scenario_family_construct_rows,
            scope_profile=scope_profile,
            resolution_inputs=global_inputs,
        )
        claim_bindings: dict[str, tuple[CapabilityBindingLike, ...]] = {}
        claim_resolutions: list[CapabilityRequirementResolution] = []
        for claim in claims:
            claim_id = str(claim.claim_id)
            constructs = claim_scoped_constructs.get(claim_id, ())
            if not constructs:
                continue
            bindings, resolutions = _resolve_capability_requirements(
                facets=tuple(claim_facets_by_id[claim_id].values()),
                claims=(claim,),
                obligation_graph=None,
                scenario_id=scenario_id,
                scope=claim_scopes[claim_id],
                resolver=self._resolver_for_compilation(),
                scenario_family_construct_rows=self._scenario_family_construct_rows,
                scope_profile=scope_profile,
                resolution_inputs=_ConstructResolutionInputs(required_constructs=constructs),
                query_claim_id=claim_id,
            )
            claim_bindings[claim_id] = bindings
            claim_resolutions.extend(resolutions)
        claim_binding_rows = tuple(binding for rows in claim_bindings.values() for binding in rows)
        capability_bindings = (*global_bindings, *claim_binding_rows)
        capability_resolutions = (*global_resolutions, *claim_resolutions)
        family_rules = tuple(
            dict.fromkeys(
                family
                for family in (
                    legacy_family_for_construct(
                        binding.construct_ref or "",
                        rows=self._scenario_family_construct_rows,
                    )
                    for binding in capability_bindings
                    if binding.construct_ref
                )
                if family
            )
        )
        global_family_rules = tuple(
            dict.fromkeys(
                family
                for family in (
                    legacy_family_for_construct(
                        binding.construct_ref or "",
                        rows=self._scenario_family_construct_rows,
                    )
                    for binding in global_bindings
                    if binding.construct_ref
                )
                if family
            )
        )
        bindings_by_family: dict[str, list[CapabilityBindingLike]] = {}
        for binding in global_bindings:
            if not binding.construct_ref:
                continue
            family = legacy_family_for_construct(
                binding.construct_ref,
                rows=self._scenario_family_construct_rows,
            )
            if family:
                bindings_by_family.setdefault(family, []).append(binding)
        bindings_by_claim_family: dict[tuple[str, str], list[CapabilityBindingLike]] = {}
        for claim_id, bindings in claim_bindings.items():
            for binding in bindings:
                if not binding.construct_ref:
                    continue
                family = legacy_family_for_construct(
                    binding.construct_ref,
                    rows=self._scenario_family_construct_rows,
                )
                if family:
                    bindings_by_claim_family.setdefault((claim_id, family), []).append(binding)
        families_by_claim = {
            claim_id: tuple(
                dict.fromkeys(
                    family
                    for binding in bindings
                    if binding.construct_ref
                    for family in (
                        legacy_family_for_construct(
                            binding.construct_ref or "",
                            rows=self._scenario_family_construct_rows,
                        ),
                    )
                    if family
                )
            )
            for claim_id, bindings in claim_bindings.items()
        }
        family_derivation = "capability_resolver" if family_rules else None
        family_rules = family_rules or ()
        specs: list[DataRequirementSpec] = []
        for claim in claims:
            if not _claim_requires_data(claim):
                continue
            claim_id = str(claim.claim_id)
            families = tuple(
                dict.fromkeys((*global_family_rules, *families_by_claim.get(claim_id, ())))
            )
            for family in families:
                family_bindings = (
                    *bindings_by_family.get(family, ()),
                    *bindings_by_claim_family.get((claim_id, family), ()),
                )
                bindings_to_emit: tuple[CapabilityBindingLike | None, ...] = family_bindings or (
                    None,
                )
                for capability_binding in bindings_to_emit:
                    binding_identity = None
                    if len(family_bindings) > 1 and capability_binding is not None:
                        binding_identity = (
                            f"{capability_binding.requirement_id}:"
                            f"{capability_binding.construct_ref}"
                        )
                    binding_identity = _candidate_scope_binding_identity(
                        scope_profile,
                        binding_identity=binding_identity,
                    )
                    specs.append(
                        _spec_for_claim_family(
                            run_id=run_id,
                            scenario_id=scenario_id,
                            claim=claim,
                            family=family,
                            facet_index=claim_facets_by_id[claim_id],
                            obligation_refs=claim_obligation_refs[claim_id],
                            authority_profile_refs=tuple(authority_profile_refs)
                            or tuple(claim.authority_profile_refs),
                            capability_binding=capability_binding,
                            family_derivation=family_derivation,
                            scope_profile=scope_profile,
                            scope=claim_scopes[claim_id],
                            binding_identity=binding_identity,
                        )
                    )
        if not specs and global_family_rules:
            for family in global_family_rules:
                family_bindings = tuple(bindings_by_family.get(family, ()))
                for capability_binding in family_bindings or (None,):
                    binding_identity = None
                    if len(family_bindings) > 1 and capability_binding is not None:
                        binding_identity = (
                            f"{capability_binding.requirement_id}:"
                            f"{capability_binding.construct_ref}"
                        )
                    binding_identity = _candidate_scope_binding_identity(
                        scope_profile,
                        binding_identity=binding_identity,
                    )
                    specs.append(
                        _spec_for_claim_family(
                            run_id=run_id,
                            scenario_id=scenario_id,
                            claim=None,
                            family=family,
                            facet_index=facet_index,
                            obligation_refs=tuple(
                                ref
                                for ref, kind, owner in frontier_refs
                                if kind == "data" and owner is None
                            ),
                            authority_profile_refs=tuple(authority_profile_refs)
                            or _authority_refs_from_facets(facets),
                            capability_binding=capability_binding,
                            family_derivation=family_derivation,
                            scope_profile=scope_profile,
                            binding_identity=binding_identity,
                        )
                    )
        deduped = tuple(_dedupe_specs(specs))
        producer_report_ref = data_requirement_compilation_event_ref(run_id)
        subject_refs = _data_requirement_subject_refs(
            run_id=run_id,
            scenario_id=scenario_id,
            claims=claims,
            facets=facets,
            obligation_graph=obligation_graph,
        )
        rule_version_refs = _data_requirement_rule_refs(
            specs=deduped,
            capability_resolutions=capability_resolutions,
            scenario_family_construct_rows=self._scenario_family_construct_rows,
        )
        if obligation_graph is not None:
            rule_version_refs = tuple(
                dict.fromkeys((*rule_version_refs, _UNVERIFIED_OBLIGATION_SOURCE_RULE_REF))
            )
        if (
            resolution_inputs.candidate_only_constructs
            or resolution_inputs.candidate_only_source_layers
        ):
            rule_version_refs = tuple(
                dict.fromkeys((*rule_version_refs, _SCENARIO_LAYER_INVARIANT_CONSTRUCTS_RULE_REF))
            )
        selection = _obligation_selection(obligation_graph)
        input_content_hash = _data_requirement_input_content_hash(
            selection=selection,
            run_id=run_id,
            scenario_id=scenario_id,
            claims=claims,
            facets=facets,
            obligation_graph=obligation_graph,
            authority_profile_refs=authority_profile_refs,
            scope_profile=scope_profile,
            resolution_inputs=resolution_inputs,
            capability_resolutions=capability_resolutions,
            scenario_family_construct_rows=self._scenario_family_construct_rows,
        )
        requirement_basis = _capability_requirement_basis(
            producer_report_ref=producer_report_ref,
            subject_refs=subject_refs,
            rule_version_refs=rule_version_refs,
            capability_resolutions=capability_resolutions,
            family_rules=family_rules,
            scenario_family_construct_rows=self._scenario_family_construct_rows,
        )
        return DataRequirementCompilationReport(
            run_id=run_id,
            scenario_id=scenario_id,
            specs=deduped,
            capability_resolution_schema_version=(CAPABILITY_REQUIREMENT_RESOLUTION_SCHEMA_VERSION),
            capability_requirement_resolutions=capability_resolutions,
            requirement_basis=requirement_basis,
            producer_report_ref=producer_report_ref,
            subject_refs=subject_refs,
            rule_version_refs=rule_version_refs,
            input_content_hash=input_content_hash,
            authority_boundary=data_requirement_authority_boundary(),
            metadata={
                "producer": "data_requirement_compiler",
                "obligation_selection": selection,
                "reuse_classification": "wire_existing",
                "consumes": [
                    "policy_grammar.facet_snapshots_for_obligation_graph",
                    "obligation_graph.candidate_frontier",
                    "scientist.claim_decomposition.ClaimLedger",
                    "core.contracts.CapabilityResolverPort",
                ],
                "capability_index_refs": tuple(
                    dict.fromkeys(
                        binding.capability_index_ref
                        for binding in capability_bindings
                        if binding.capability_index_ref
                    )
                ),
                "candidate_construct_proposals": resolution_inputs.candidate_construct_proposals,
                **(
                    {
                        "candidate_claim_obligation_refs": {
                            "source_basis_status": "not_established",
                            "rule_version_ref": _UNVERIFIED_OBLIGATION_SOURCE_RULE_REF,
                            "claims": [
                                {
                                    "claim_id": _text(getattr(claim, "claim_id", None))
                                    or "claim:unknown",
                                    "obligation_refs": list(
                                        _text_tuple(getattr(claim, "obligation_refs", ()))
                                    ),
                                }
                                for claim in claims
                                if _text_tuple(getattr(claim, "obligation_refs", ()))
                            ],
                        }
                    }
                    if obligation_graph is not None
                    and any(_text_tuple(getattr(claim, "obligation_refs", ())) for claim in claims)
                    else {}
                ),
                **(
                    {
                        "candidate_only_semantic_constructs": {
                            "rule_version_ref": _SCENARIO_LAYER_INVARIANT_CONSTRUCTS_RULE_REF,
                            "status": "candidate_only"
                            if resolution_inputs.candidate_only_constructs
                            else "not_established",
                            "constructs": list(resolution_inputs.candidate_only_constructs),
                            "hypothetical_authority_layers": list(
                                resolution_inputs.candidate_only_source_layers
                            ),
                            "limitations": [
                                "no_authority_layer_selected",
                                "grammar_does_not_establish_complete_intent_semantics",
                                "candidate_proposals_are_not_resolver_inputs",
                            ],
                        }
                    }
                    if (
                        resolution_inputs.candidate_only_constructs
                        or resolution_inputs.candidate_only_source_layers
                    )
                    else {}
                ),
            },
        )

    def compile_obligation_basis(
        self,
        *,
        intent: PolicyGrammarIntent,
        authority_profile: UniversalAuthorityProfile,
        concept_spine_refs: PolicyGrammarConceptSpineRefs,
        run_id: str,
        generated_at: datetime,
        intent_text: str,
    ) -> DataRequirementObligationCompilation:
        """Compile one typed W6.A basis through the existing W6.B/W6.C owners.

        The returned models are the objects produced by their owning compilers.
        A candidate or blocked grammar case is retained with no downstream
        compilation, so callers preserve its status and refuse downstream use.
        This stage establishes compilation only; it does not admit source
        authority or promote a resulting requirement.
        """
        case = PolicyGrammarCompiler().compile(
            intent=intent,
            authority_profile=authority_profile,
            concept_spine_refs=concept_spine_refs,
        )
        if case.status in {"blocked", "candidate_unverified"} or (
            case.facets is None and not case.components
        ):
            return DataRequirementObligationCompilation(
                case=case,
                facets=None,
                rule_catalog=None,
                obligation_graph=None,
            )

        facets = facet_snapshots_for_obligation_graph(case)
        rule_catalog = build_seed_obligation_rule_catalog()
        obligation_graph = _compile_catalog_graph(
            run_id=run_id,
            facets=facets,
            source_case=case,
            catalog=rule_catalog,
            generated_at=generated_at,
            intent_text=intent_text,
        )
        return DataRequirementObligationCompilation(
            case=case,
            facets=facets,
            rule_catalog=rule_catalog,
            obligation_graph=obligation_graph,
        )

    def compile_for_pi_scenario(
        self,
        scenario: Mapping[str, Any],
        *,
        pi_domain_resolution: Mapping[str, Any],
        pi_frame_status: Literal["candidate_unverified", "unparsed"],
    ) -> DataRequirementCompilationReport:
        """Compile a PI candidate while retaining its unresolved domain statement.

        The caller supplies a content reference to its PI frame in
        ``context.pi_source_sha256``. The reference and all domain fields remain
        consumer-asserted candidates until an external bridge reopens and
        verifies the originating frame.

        Args:
            scenario: Candidate scenario carrying the source digest in context.
            pi_domain_resolution: Complete original PI domain resolution.
            pi_frame_status: Candidate or unparsed status of the source frame.

        Returns:
            A data-requirement report retaining the candidate domain context.

        Raises:
            ScenarioDomainInputError: If the PI fields, context, or binding conflict.
        """
        if not isinstance(scenario, Mapping):
            raise ScenarioDomainInputError("pi_scenario_wrong_type", "scenario")
        if not isinstance(pi_domain_resolution, Mapping):
            raise ScenarioDomainInputError(
                "pi_domain_resolution_wrong_type", "pi_domain_resolution"
            )
        try:
            resolution = _PIDomainResolution.model_validate(pi_domain_resolution)
        except (TypeError, ValueError, ValidationError) as exc:
            raise ScenarioDomainInputError(
                "pi_domain_resolution_invalid", "pi_domain_resolution"
            ) from exc
        raw_context = scenario.get("context")
        if not isinstance(raw_context, Mapping):
            raise ScenarioDomainInputError("pi_domain_context_incomplete", "context")
        context = dict(raw_context)
        if "pi_domain_resolution" in context:
            supplied_resolution = context["pi_domain_resolution"]
            try:
                existing = _PIDomainResolution.model_validate(supplied_resolution)
            except (TypeError, ValueError, ValidationError) as exc:
                raise ScenarioDomainInputError(
                    "pi_domain_resolution_invalid", "context.pi_domain_resolution"
                ) from exc
            if existing != resolution:
                raise ScenarioDomainInputError(
                    "pi_domain_context_mismatch", "context.pi_domain_resolution"
                )
        if "pi_frame_status" in context and context["pi_frame_status"] != pi_frame_status:
            raise ScenarioDomainInputError("pi_domain_context_mismatch", "context.pi_frame_status")
        context["pi_domain_resolution"] = resolution.model_dump(mode="json")
        context["pi_frame_status"] = pi_frame_status
        bound_scenario = {**scenario, "context": context}
        _scenario_pi_domain_context(bound_scenario)
        return self.compile_for_scenario(bound_scenario)

    def compile_for_scenario(
        self,
        scenario: Mapping[str, Any],
    ) -> DataRequirementCompilationReport:
        """Compile data requirements for a golden scenario without reading legacy families."""

        adapter_input = _scenario_adapter_input(scenario)
        scenario_id = adapter_input.scenario_id
        if adapter_input.domain_resolution.identity is not None:
            # Avoid reusing a requirement identity across unrelated, explicitly
            # scoped domains that happen to have the same short label.
            domain_digest = adapter_input.domain_resolution.identity.candidate_ref().rsplit(":", 1)[
                1
            ]
            scenario_id = f"{scenario_id}-domain-{domain_digest}"
        text = adapter_input.text
        domain = adapter_input.domain
        authority_resolution = adapter_input.authority_resolution
        authority_type = authority_resolution.authority_type
        if authority_type is None:
            candidate_constructs, candidate_source_layers = (
                self._scenario_layer_invariant_construct_candidates(
                    scenario=scenario,
                    scope_profile=adapter_input.scope_profile,
                )
            )
            report = self._compile_from_legacy_scenario_fallback(
                scenario=scenario,
                scenario_id=scenario_id,
                scope_profile=adapter_input.scope_profile,
                candidate_only_constructs=candidate_constructs,
                candidate_only_source_layers=candidate_source_layers,
            )
            return _bind_scenario_compilation_inputs(
                report,
                scenario=scenario,
                domain_resolution=adapter_input.domain_resolution,
                authority_resolution=authority_resolution,
            )
        case = PolicyGrammarCompiler().compile(
            intent=PolicyGrammarIntent(
                intent_id=scenario_id,
                text=text,
                domain=domain,
            ),
            authority_profile=contracts.UniversalAuthorityProfile(
                profile_id=f"authority_profile.{scenario_id}",
                authority_type=authority_type,
            ),
            concept_spine_refs=PolicyGrammarConceptSpineRefs(
                concept_spine_ref=f"concept-spine://scenario/{scenario_id}",
                jurisdiction_spine_ref=f"jurisdiction-spine://scenario/{scenario_id}",
                canonical_concept_refs=(f"concept://scenario/{scenario_id}",),
            ),
        )
        if case.facets is None:
            report = self._compile_from_legacy_scenario_fallback(
                scenario=scenario,
                scenario_id=scenario_id,
                scope_profile=adapter_input.scope_profile,
            )
            return _bind_scenario_compilation_inputs(
                report,
                scenario=scenario,
                domain_resolution=adapter_input.domain_resolution,
                authority_resolution=authority_resolution,
            )
        facets = facet_snapshots_for_obligation_graph(case)
        graph = _compile_catalog_graph(
            run_id=f"scenario-{scenario_id}",
            facets=facets,
            source_case=case,
            catalog=build_seed_obligation_rule_catalog(),
            complexity_budget=ComplexityBudget(max_frontier_items=8),
            intent_text=text,
        )
        if not graph.blocking_frontier:
            # Claim decomposition requires an admitted obligation, which a
            # candidate-only graph cannot supply. Retain the graph's proposed
            # constructs through the existing candidate requirement route.
            report = self.compile_for_claim_ledger(
                run_id=f"scenario-{scenario_id}",
                scenario_id=scenario_id,
                claim_ledger={"claims": ()},
                facet_snapshots=facets,
                obligation_graph=graph,
                authority_profile_refs=(case.authority_profile.profile_id,),
                scope_profile=adapter_input.scope_profile,
            )
            return _bind_scenario_compilation_inputs(
                report,
                scenario=scenario,
                domain_resolution=adapter_input.domain_resolution,
                authority_resolution=authority_resolution,
            )
        claim_ledger = _compile_claim_decomposition(
            {
                "run_id": f"scenario-{scenario_id}",
                "intent": text,
                "facets": [
                    {
                        "facet_id": facet["facet_id"],
                        "facet_type": facet["facet_type"],
                        "value": facet["value"],
                        "concept_spine_refs": [facet["concept_ref"]],
                        "authority_profile_refs": [facet["authority_profile"]],
                        "metadata": dict(facet["metadata"])
                        if isinstance(facet.get("metadata"), Mapping)
                        else {},
                    }
                    for facet in facets
                ],
                "obligations": [
                    {
                        "obligation_id": item.frontier_id,
                        "family": item.bundle_key.family,
                        "description": item.obligation_text,
                        "facet_refs": [facet["facet_id"] for facet in facets],
                        "concept_spine_refs": [facet["concept_ref"] for facet in facets],
                        "authority_profile_refs": [facet["authority_profile"] for facet in facets],
                    }
                    for item in graph.blocking_frontier
                ],
                "named_alternatives": [
                    {
                        "alternative_id": f"alternative-{scenario_id}-status-quo-plus",
                        "label": "Status quo plus",
                        "description": "Incremental improvement to current practice.",
                    }
                ],
                "concept_spine_refs": [case.concept_spine_ref],
                "authority_profile_refs": [case.authority_profile.profile_id],
            }
        )
        report = self.compile_for_claim_ledger(
            run_id=f"scenario-{scenario_id}",
            scenario_id=scenario_id,
            claim_ledger=claim_ledger,
            facet_snapshots=facets,
            obligation_graph=graph,
            authority_profile_refs=(case.authority_profile.profile_id,),
            scope_profile=adapter_input.scope_profile,
        )
        return _bind_scenario_compilation_inputs(
            report,
            scenario=scenario,
            domain_resolution=adapter_input.domain_resolution,
            authority_resolution=authority_resolution,
        )

    def _scenario_layer_invariant_construct_candidates(
        self,
        *,
        scenario: Mapping[str, Any],
        scope_profile: _ScenarioScopeProfile | None,
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Probe canonical grammar/catalog queries without selecting an authority layer."""
        layers = tuple(PolicyLayerLevel)
        declared = set(scope_profile.required_constructs if scope_profile else ())
        layer_constructs: list[tuple[str, ...]] = []
        for layer in layers:
            variant = dict(scenario)
            raw_context = scenario.get("context")
            context = dict(raw_context) if isinstance(raw_context, Mapping) else {}
            context["authority_type"] = layer.value
            variant["context"] = context
            probe = DataRequirementCompiler(
                capability_resolver=None,
                scenario_family_construct_rows=self._scenario_family_construct_rows,
            ).compile_for_scenario(variant)
            layer_constructs.append(
                tuple(
                    dict.fromkeys(
                        row.query.construct
                        for row in probe.capability_requirement_resolutions or ()
                        if row.query.construct not in declared
                    )
                )
            )
        return _common_scenario_layer_constructs(layer_constructs), tuple(
            layer.value for layer in layers
        )

    def _compile_from_legacy_scenario_fallback(
        self,
        *,
        scenario: Mapping[str, Any],
        scenario_id: str,
        scope_profile: _ScenarioScopeProfile | None = None,
        candidate_only_constructs: Sequence[str] = (),
        candidate_only_source_layers: Sequence[str] = (),
    ) -> DataRequirementCompilationReport:
        families, family_declaration = _legacy_scenario_family_declaration(scenario)
        specs = tuple(
            _minimal_spec(
                scenario_id=scenario_id,
                family=family,
                source_requirement_ref=(
                    f"legacy-scenario-contract:{scenario_id}:admissible_data_source_families"
                ),
                scope_profile=scope_profile,
            )
            for family in families
        )
        # Keep explicit candidate needs through the canonical producer without
        # constructing a policy grammar authority profile or admitting sources.
        compiled = self.compile_for_claim_ledger(
            run_id=f"scenario-{scenario_id}",
            claim_ledger={"claims": ()},
            facet_snapshots=(),
            scenario_id=scenario_id,
            scope_profile=scope_profile,
            candidate_only_constructs=candidate_only_constructs,
            candidate_only_source_layers=candidate_only_source_layers,
        )
        canonical_families = {
            family for spec in compiled.specs for family in spec.required_data_families
        }
        legacy_only: list[DataRequirementSpec] = []
        slot_aliases: list[dict[str, str]] = []
        source_refs_by_requirement: dict[str, list[str]] = {}
        for spec in specs:
            if canonical_families.intersection(spec.required_data_families):
                continue
            world_slot = spec.required_data_families[0]
            matched = compiled_requirements_for_world_slot(
                world_slot=world_slot,
                specs=compiled.specs,
                capability_resolutions=compiled.capability_requirement_resolutions,
            )
            if len(matched) != 1:
                legacy_only.append(spec)
                continue
            canonical_ref = matched[0].requirement_id
            source_refs_by_requirement.setdefault(canonical_ref, []).extend(
                spec.source_requirement_refs
            )
            slot_aliases.append(
                {"world_slot": world_slot, "compiled_requirement_ref": canonical_ref}
            )
        canonical_specs = tuple(
            DataRequirementSpec.model_validate(
                {
                    **spec.model_dump(mode="json"),
                    "source_requirement_refs": list(
                        dict.fromkeys(
                            (
                                *spec.source_requirement_refs,
                                *source_refs_by_requirement.get(spec.requirement_id, ()),
                            )
                        )
                    ),
                }
            )
            for spec in compiled.specs
        )
        legacy_only_specs = tuple(legacy_only)
        candidate_families: dict[str, list[str]] = {}
        for construct in candidate_only_constructs:
            family = legacy_family_for_construct(
                construct, rows=self._scenario_family_construct_rows
            )
            if family:
                candidate_families.setdefault(family, []).append(construct)
        candidate_specs: list[DataRequirementSpec] = []
        for spec in (*canonical_specs, *legacy_only_specs):
            # Keep each request routable to the acquisition planner. Only the
            # compatibility projection omits inferred, undeclared families.
            metadata = {
                **spec.metadata,
                "candidate_status": "candidate_only",
                "scenario_authority_status": "not_established",
                "candidate_limitations": [
                    "no_authority_layer_selected",
                    "not_policy_or_source_authority",
                ],
            }
            semantic_constructs = candidate_families.get(spec.required_data_families[0], [])
            if semantic_constructs:
                metadata["candidate_only_semantic_constructs"] = list(semantic_constructs)
            candidate_specs.append(
                DataRequirementSpec.model_validate(
                    {**spec.model_dump(mode="json"), "metadata": metadata}
                )
            )
        basis = compiled.requirement_basis
        if candidate_only_constructs and family_declaration == "declared":
            basis = DataRequirementBasisResolution(
                state="established",
                source="explicit_scenario_family_declaration",
                basis_grade="consumer_asserted",
                reason_codes=("explicit_scenario_family_declaration_candidate_only",),
                source_refs=tuple(
                    dict.fromkeys(
                        (
                            *basis.source_refs,
                            f"scenario:{scenario_id}/expected_evidence_contract/admissible_data_source_families",
                        )
                    )
                ),
            )
        elif candidate_only_constructs:
            basis = DataRequirementBasisResolution(
                state="not_established",
                source="not_established",
                basis_grade="not_established",
                reason_codes=("scenario_authority_not_established",),
                source_refs=tuple(
                    dict.fromkeys(
                        (*basis.source_refs, _SCENARIO_LAYER_INVARIANT_CONSTRUCTS_RULE_REF)
                    )
                ),
            )
        elif legacy_only_specs:
            # A verified canonical subset cannot upgrade a caller-only tail.
            basis = DataRequirementBasisResolution(
                state="established",
                source="explicit_scenario_family_declaration",
                basis_grade="consumer_asserted",
                reason_codes=("explicit_scenario_family_declaration_candidate_only",),
                source_refs=tuple(
                    dict.fromkeys(
                        (
                            *basis.source_refs,
                            f"scenario:{scenario_id}/expected_evidence_contract/admissible_data_source_families",
                        )
                    )
                ),
            )
        payload = compiled.model_dump(mode="json")
        payload.update(
            {
                "specs": [spec.model_dump(mode="json") for spec in candidate_specs],
                "legacy_admissible_data_source_families": [],
                "requirement_basis": basis.model_dump(mode="json"),
                "metadata": {
                    **compiled.metadata,
                    "fallback": "candidate_requirements_when_grammar_facets_unavailable",
                    "candidate_only_semantic_constructs": {
                        "rule_version_ref": _SCENARIO_LAYER_INVARIANT_CONSTRUCTS_RULE_REF,
                        "status": "candidate_only"
                        if candidate_only_constructs
                        else "not_established",
                        "constructs": list(candidate_only_constructs),
                        "hypothetical_authority_layers": list(candidate_only_source_layers),
                        "limitations": [
                            "no_authority_layer_selected",
                            "grammar_does_not_establish_complete_intent_semantics",
                            "candidate_proposals_are_not_resolver_inputs",
                        ],
                    },
                    "grammar_facets_status": "not_established",
                    "grammar_may_not_use_for": [
                        "grounded_policy_design",
                        "claim_evidence",
                        "policy_execution",
                    ],
                    "family_declaration": family_declaration,
                    "declared_legacy_data_source_families": list(families),
                    "candidate_world_slot_aliases": slot_aliases,
                    "candidate_construct_proposals": (
                        scope_profile.candidate_construct_proposals if scope_profile else ()
                    ),
                },
            }
        )
        if slot_aliases:
            payload["rule_version_refs"] = list(
                dict.fromkeys(
                    (
                        *compiled.rule_version_refs,
                        "policyos.data_requirement.world_slot_projection.v1",
                    )
                )
            )
        return DataRequirementCompilationReport.model_validate(payload)

    def _resolver_for_compilation(self) -> CapabilityResolverPort | None:
        if self._capability_resolver is not None:
            return self._capability_resolver
        if self._require_capability_index:
            raise FileNotFoundError(
                "capability resolver is required for this data-requirement compilation"
            )
        return None


def _model_input_compilation_inputs(report: ModelInputCompilationReport) -> list[InputRef]:
    return [
        input_ref_from_artifact_ref(report.interface_ref, role="model_input_interface"),
        input_ref_from_artifact_ref(report.obligation_set_ref, role="model_input_obligation_set"),
        *(
            input_ref_from_artifact_ref(item.obligation_ref, role="model_input_obligation")
            for item in report.requirements
        ),
    ]


def _read_model_input_compilation_report(
    store: ArtifactStore, ref: ArtifactRef
) -> ModelInputCompilationReport:
    from .model_input_requirements import ModelInputCompilationReport

    if ref.manifest_profile_sha256 is None:
        raise ValueError("model_input_compiler_report_ref_unselected")
    report = validate_core_model_json_artifact(ModelInputCompilationReport, store, ref)
    if store.get_manifest(ref).inputs != _model_input_compilation_inputs(report):
        raise ValueError("model_input_compiler_report_lineage_mismatch")
    return report


def persist_model_input_compilation_report(
    store: ArtifactStore, report: ModelInputCompilationReport
) -> ArtifactRef:
    """Write the candidate compiler result and verify its exact CAS readback."""
    ref = store.put_json(
        report,
        PutOptions(
            kind=report.ARTIFACT_KIND,
            media_type=report.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=report.ARTIFACT_SCHEMA_NAME, version=report.ARTIFACT_SCHEMA_VERSION
            ),
            inputs=_model_input_compilation_inputs(report),
        ),
        return_selected_profile=True,
    )
    if _read_model_input_compilation_report(store, ref) != report:
        raise ValueError("model_input_compiler_report_readback_mismatch")
    return ref


def verify_model_input_compilation_report(
    store: ArtifactStore,
    ref: ArtifactRef,
    *,
    expected_context: ModelInputContext,
    expected_interface_ref: ArtifactRef,
    expected_obligation_set_ref: ArtifactRef,
) -> ModelInputCompilationReport:
    """Reopen a selected compiler result and reconcile it to its producer inputs."""
    report = _read_model_input_compilation_report(store, ref)
    expected = DataRequirementCompiler.compile_model_input_obligations(
        store,
        obligation_set_ref=expected_obligation_set_ref,
        expected_context=expected_context,
        expected_interface_ref=expected_interface_ref,
    )
    if report != expected:
        raise ValueError("model_input_compiler_report_selection_mismatch")
    return report


def compile_data_requirements_for_scenario(
    scenario: Mapping[str, Any],
) -> DataRequirementCompilationReport:
    """Compile data requirements for a scenario mapping."""

    return DataRequirementCompiler().compile_for_scenario(scenario)


def compiled_requirements_for_world_slot(
    *,
    world_slot: str,
    specs: Sequence[DataRequirementSpec],
    capability_resolutions: Sequence[CapabilityRequirementResolution] | None,
) -> tuple[DataRequirementSpec, ...]:
    """Recompute candidate slot-to-need joins from actual compiler carriers.

    Only an exact owner spec/query/profile and digest-validated source asset
    declaration can join a world slot to a construct. An empty result means no
    established join; multiple spec occurrences are ambiguous. Source
    alternatives inside one discovery remain intact for later selected-digest
    admission. This lookup grants neither source nor claim authority.
    """

    if not isinstance(world_slot, str) or not world_slot.strip():
        raise ValueError("compiled_requirement_world_slot_invalid")
    rows = tuple(
        CapabilityRequirementResolution.model_validate(row.model_dump(mode="json"))
        for row in capability_resolutions or ()
    )
    matches: list[DataRequirementSpec] = []
    for original in specs:
        if type(original) is not DataRequirementSpec:
            continue
        spec = DataRequirementSpec.model_validate(original.model_dump(mode="json"))
        linked = tuple(row for row in rows if _world_slot_spec_query_matches(spec, row))
        if len(linked) != 1:
            continue
        resolution = linked[0]
        discovery = resolution.candidate_discovery
        binding = resolution.binding
        if (
            discovery is not None
            and binding is not None
            and any(
                candidate.construct_ref.removeprefix("construct:")
                == binding.construct_ref.removeprefix("construct:")
                and any(
                    _world_slot_source_asset_matches(
                        world_slot, spec, resolution, candidate.scope, asset
                    )
                    for asset in candidate.source_assets
                )
                for candidate in discovery.candidates
            )
        ):
            matches.append(original)
    return tuple(matches)


def _world_slot_spec_query_matches(
    spec: DataRequirementSpec,
    resolution: CapabilityRequirementResolution,
) -> bool:
    binding = resolution.binding
    discovery = resolution.candidate_discovery
    if binding is None or discovery is None or discovery.state != "candidates_returned":
        return False
    if (
        spec.metadata.get("capability_binding") != binding.model_dump(mode="json")
        or spec.metadata.get("construct_ref") != binding.construct_ref
        or spec.metadata.get("capability_index_ref") != discovery.capability_index_ref
        or spec.required_data_families != (resolution.query.source_family_alias,)
    ):
        return False
    raw_profile = spec.metadata.get("scope_profile")
    if not isinstance(raw_profile, Mapping) or raw_profile.get("unrepresented_fields"):
        return False
    try:
        profile = _parse_scenario_scope_profile(
            {key: value for key, value in raw_profile.items() if key != "unrepresented_fields"},
            source="compiled_requirement.scope_profile",
        )
    except ScenarioScopeProfileInputError:
        return False
    query = resolution.query
    return (
        not profile.unrepresented_fields
        and profile.profile_id == resolution.scope_profile_id
        and query.construct in profile.required_constructs
        and profile.population is not None
        and profile.entity_scope is not None
        and profile.jurisdiction is not None
        and profile.time_start is not None
        and profile.time_end is not None
        and profile.granularity is not None
        and profile.time_role == spec.scope.time_role == "observation_time"
        and query.entity_scope == profile.entity_scope
        and query.population_filter == {"type": profile.population}
        and query.geography == profile.jurisdiction == spec.scope.jurisdiction
        and spec.scope.population == profile.population
        and query.time_window.start == profile.time_start
        and query.time_window.end == profile.time_end
    )


def _world_slot_source_asset_matches(
    world_slot: str,
    spec: DataRequirementSpec,
    resolution: CapabilityRequirementResolution,
    source_scope: Mapping[str, Any],
    asset: Mapping[str, Any],
) -> bool:
    query = resolution.query
    metadata = asset.get("metadata")
    if not isinstance(metadata, Mapping) or metadata.get("target_world_slot") != world_slot:
        return False
    if query.time_window.start is None or query.time_window.end is None:
        return False
    if any(
        source_scope.get(field) is not None
        and (not isinstance(source_scope[field], str) or not source_scope[field].strip())
        for field in (
            "geography",
            "jurisdiction",
            "entity_scope",
            "population",
            "time_start",
            "time_end",
        )
    ):
        return False
    fetch = metadata.get("catalog_fetch_binding")
    if (
        not isinstance(fetch, Mapping)
        or set(fetch) != {"metric_id", "connector_id", "dataset_id", "profile_id"}
        or any(
            not isinstance(fetch[field], str) or not fetch[field].strip()
            for field in ("metric_id", "connector_id", "dataset_id")
        )
        or (
            fetch["profile_id"] is not None
            and (not isinstance(fetch["profile_id"], str) or not fetch["profile_id"].strip())
        )
        or (
            metadata.get("indicator_id") is not None
            and metadata["indicator_id"] != fetch["dataset_id"]
        )
        or metadata.get("population_scope") != spec.scope.population
        or metadata.get("temporal_granularity") != spec.metadata["scope_profile"]["granularity"]
        or not isinstance(metadata.get("canonical_unit"), str)
        or not metadata["canonical_unit"].strip()
        or source_scope.get("entity_scope") != query.entity_scope
        or source_scope.get("population") != spec.scope.population
        or source_scope.get("geography") not in {query.geography, "global", "multi_context"}
        or source_scope.get("jurisdiction") not in {None, query.geography}
    ):
        return False
    time_refusal, _ = candidate_source_time_coverage(
        query_window=query.time_window,
        source_start=source_scope.get("time_start"),
        source_end=source_scope.get("time_end"),
    )
    return time_refusal is None


def _strict_report_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate keys before a versioned report is dispatched."""

    payload: dict[str, Any] = {}
    for key, value in pairs:
        if key in payload:
            raise ValueError(f"duplicate_data_requirement_report_json_key:{key}")
        payload[key] = value
    return payload


def parse_data_requirement_compilation_report(
    report: (
        DataRequirementCompilationReport
        | DataRequirementCompilationReportV1
        | Mapping[str, Any]
        | bytes
        | str
    ),
) -> DataRequirementCompilationReport | DataRequirementCompilationReportV1:
    """Read one strict versioned compiler report without promoting legacy bytes."""

    if isinstance(report, DataRequirementCompilationReport | DataRequirementCompilationReportV1):
        return report

    original_bytes: bytes | None = None
    if isinstance(report, bytes):
        original_bytes = report
        payload = json.loads(report, object_pairs_hook=_strict_report_json_object)
    elif isinstance(report, str):
        original_bytes = report.encode("utf-8")
        payload = json.loads(report, object_pairs_hook=_strict_report_json_object)
    elif isinstance(report, Mapping):
        payload = dict(report)
    else:
        raise TypeError("data_requirement_report_input_type_invalid")

    if not isinstance(payload, Mapping):
        raise ValueError("data_requirement_report_payload_must_be_object")

    schema_version = payload.get("schema_version")
    if schema_version == DATA_REQUIREMENT_COMPILATION_V1_SCHEMA_VERSION:
        legacy = DataRequirementCompilationReportV1.model_validate(dict(payload))
        if original_bytes is not None:
            object.__setattr__(legacy, "_source_bytes", original_bytes)
        return legacy
    if schema_version == DATA_REQUIREMENT_COMPILATION_SCHEMA_VERSION:
        current = DataRequirementCompilationReport.model_validate(dict(payload))
        if original_bytes is not None:
            object.__setattr__(current, "_source_bytes", original_bytes)
        return current
    raise ValueError(f"unsupported_data_requirement_compilation_schema_version:{schema_version}")


def data_requirement_compilation_audit_surface(
    report: (
        DataRequirementCompilationReport
        | DataRequirementCompilationReportV1
        | Mapping[str, Any]
        | bytes
        | str
    ),
) -> dict[str, Any]:
    """Return an audit/API projection of compiled data requirements."""

    model = parse_data_requirement_compilation_report(report)
    payload = model.model_dump(
        mode="json",
        exclude_unset=isinstance(model, DataRequirementCompilationReportV1),
    )
    payload["requirement_basis"] = model.requirement_basis.model_dump(mode="json")
    payload["surface"] = "data_requirement.audit_surface"
    payload["summary"] = {
        "requirement_count": len(model.specs),
        "claim_ids": sorted({spec.claim_id for spec in model.specs}),
        "required_data_families": sorted(
            {family for spec in model.specs for family in spec.required_data_families}
        ),
        "legacy_admissible_data_source_families": list(
            model.legacy_admissible_data_source_families
        ),
    }
    return payload


def write_data_requirement_compilation_report(
    report: (
        DataRequirementCompilationReport
        | DataRequirementCompilationReportV1
        | Mapping[str, Any]
        | bytes
        | str
    ),
    output_dir: str | Path,
) -> Path:
    """Persist immutable report bytes without rewriting an unchanged reader input.

    V2 report files are addressed by the digest of their exact serialized bytes.
    Historical V1 files retain their legacy run-based filename, but publication
    is write-once: exact existing bytes are reused and conflicting bytes refuse.
    """

    model = parse_data_requirement_compilation_report(report)
    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    source_bytes = model.original_bytes
    unchanged_source = source_bytes is not None and model.model_dump(
        mode="json"
    ) == parse_data_requirement_compilation_report(source_bytes).model_dump(mode="json")
    if unchanged_source:
        report_bytes = source_bytes
    else:
        payload = model.model_dump(
            mode="json",
            exclude_unset=isinstance(model, DataRequirementCompilationReportV1),
        )
        report_bytes = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")

    if isinstance(model, DataRequirementCompilationReportV1):
        path = directory / f"{_slug(model.run_id)}-data-requirements.json"
    else:
        digest = hashlib.sha256(report_bytes).hexdigest()
        path = directory / f"sha256-{digest}-data-requirements.json"

    from polisyos.core.artifacts import write_bytes_once

    created = write_bytes_once(path, report_bytes, durable_parent=True)
    if not created:
        if path.is_symlink() or not path.is_file():
            raise ValueError("data_requirement_report_content_conflict")
        try:
            existing_bytes = path.read_bytes()
        except OSError as exc:
            raise ValueError("data_requirement_report_content_conflict") from exc
        if existing_bytes != report_bytes:
            raise ValueError("data_requirement_report_content_conflict")
    return path


def _compile_claim_decomposition(payload: Mapping[str, Any]) -> Any:
    policy_design = importlib.import_module("polisyos.scientist.policy_design")
    return policy_design.compile_claim_decomposition(payload)


def _ledger_claims(claim_ledger: object | Mapping[str, Any]) -> tuple[Any, ...]:
    raw_claims = (
        claim_ledger.get("claims")
        if isinstance(claim_ledger, Mapping)
        else getattr(claim_ledger, "claims", ())
    )
    return tuple(
        _claim_record_like(item, field_path=f"claims[{index}]")
        for index, item in enumerate(raw_claims or ())
    )


def _claim_record_like(claim: object, *, field_path: str = "claim") -> Any:
    if not isinstance(claim, Mapping):
        return claim
    for key in _CLAIM_CONSTRUCT_KEYS:
        if key in claim:
            raise ClaimConstructDeclarationInputError(
                "unsupported_top_level_construct_declaration", f"{field_path}.{key}"
            )
    return SimpleNamespace(
        claim_id=_text(claim.get("claim_id")) or "claim:unknown",
        claim_family=claim.get("claim_family"),
        claim_type=claim.get("claim_type"),
        claim_use=claim.get("claim_use"),
        text=_text(claim.get("text")),
        metadata=claim.get("metadata") if isinstance(claim.get("metadata"), Mapping) else {},
        facet_refs=_text_tuple(claim.get("facet_refs")),
        obligation_refs=_text_tuple(claim.get("obligation_refs")),
        authority_profile_refs=_text_tuple(claim.get("authority_profile_refs")),
        concept_spine_refs=_text_tuple(claim.get("concept_spine_refs")),
        source_attribution=_text_tuple(claim.get("source_attribution")),
    )


def _spec_for_claim_family(
    *,
    run_id: str,
    scenario_id: str | None,
    claim: Any | None,
    family: str,
    facet_index: Mapping[str, Mapping[str, Any]],
    obligation_refs: Sequence[str],
    authority_profile_refs: Sequence[str],
    capability_binding: CapabilityBindingLike | None = None,
    family_derivation: str | None = None,
    scope_profile: _ScenarioScopeProfile | None = None,
    scope: DataRequirementScope | None = None,
    binding_identity: str | None = None,
) -> DataRequirementSpec:
    claim_id = claim.claim_id if claim is not None else f"claim:{family}"
    # Claim callers pass the exact selected scope facets prepared by the
    # compiler. Re-resolving the original refs here would drop axis facets
    # safely joined through one verified component.
    facets = dict(facet_index)
    scope = scope or _scope_from_facets(facets, scope_profile=scope_profile)
    concept_refs = _concept_refs_from_facets(facets) or tuple(
        claim.concept_spine_refs if claim else ()
    )
    authority_refs = tuple(authority_profile_refs) or tuple(
        claim.authority_profile_refs if claim else ()
    )
    if not concept_refs:
        concept_refs = ("concept://data-requirement/fallback",)
    if not authority_refs:
        authority_refs = ("authority_profile.data_requirement.default",)
    metadata: dict[str, Any] = {
        "run_id": run_id,
        "scenario_id": scenario_id,
        "family_derivation": family_derivation or _family_derivation_label(family),
        "scenario_family_authority_status": "sunset_projection_only",
        "may_not_use_for": [
            "scenario_family_authority_lookup",
            "source_family_authority_decision_path",
        ],
        "compatibility_projection": {
            "source_family": family,
            "replacement": "capability_index_v1",
        },
    }
    if scope_profile is not None:
        metadata["scope_profile"] = _scenario_scope_profile_metadata(scope_profile)
    if capability_binding is not None:
        metadata["capability_binding"] = _capability_binding_metadata(capability_binding)
        metadata["construct_ref"] = capability_binding.construct_ref
        metadata["capability_index_ref"] = capability_binding.capability_index_ref
        metadata["binding_status"] = capability_binding.status
    requirement_id = _requirement_id(
        run_id=run_id,
        scenario_id=scenario_id,
        claim_id=claim_id,
        family=family,
        binding_identity=binding_identity,
    )
    candidate_occurrence = scope_profile.candidate_occurrence if scope_profile is not None else None
    if candidate_occurrence is not None:
        requirement_id = (
            f"{requirement_id}:candidate:{candidate_occurrence.need_id}:"
            f"{candidate_occurrence.scope_content_sha256}"
        )
    return DataRequirementSpec(
        requirement_id=requirement_id,
        claim_id=claim_id,
        claim_family=_enum_value(getattr(claim, "claim_family", None)),
        claim_type=_enum_value(getattr(claim, "claim_type", None)),
        claim_use=_enum_value(getattr(claim, "claim_use", None)),
        required_data_families=(family,),
        scope=scope,
        recency_horizon=_recency_horizon(scope),
        lineage_strictness="strict",
        quality_minima=DataQualityMinimums(
            min_quality_score=0.8,
            min_completeness=0.95,
            required_quality_refs=("quality_assertion_refs", "construct_validity_refs"),
        ),
        missingness_tolerance=0.05,
        transformation_tolerance="traceable",
        admissibility_predicates=_ADMISSIBILITY_PREDICATES,
        mandatory_facets=_MANDATORY_FACETS,
        facet_refs=tuple(facets),
        obligation_refs=tuple(obligation_refs),
        concept_spine_refs=concept_refs,
        authority_profile_refs=tuple(authority_refs),
        source_requirement_refs=tuple(claim.source_attribution if claim else ()),
        metadata=metadata,
    )


def _scenario_scope_profile_metadata(
    scope_profile: _ScenarioScopeProfile,
) -> dict[str, Any]:
    """Project the admitted declaration without resolving it as an authority."""

    metadata: dict[str, Any] = {
        "profile_id": scope_profile.profile_id,
        "jurisdiction": scope_profile.jurisdiction,
        "time_window": {
            "start": scope_profile.time_start,
            "end": scope_profile.time_end,
        },
        "required_constructs": list(scope_profile.required_constructs),
        "candidate_construct_proposals": list(scope_profile.candidate_construct_proposals),
    }
    if scope_profile.time_role is not None:
        metadata["time_role"] = scope_profile.time_role
    if scope_profile.granularity is not None:
        metadata["granularity"] = scope_profile.granularity
    if scope_profile.population is not None:
        metadata["population"] = scope_profile.population
    if scope_profile.entity_scope is not None:
        metadata["entity_scope"] = scope_profile.entity_scope
    if scope_profile.unrepresented_fields:
        metadata["unrepresented_fields"] = list(scope_profile.unrepresented_fields)
    if scope_profile.candidate_occurrence is not None:
        occurrence = scope_profile.candidate_occurrence
        occurrence_metadata: dict[str, str] = {
            "schema_version": _CANDIDATE_SCOPE_OCCURRENCE_SCHEMA_VERSION,
            "need_id": occurrence.need_id,
            "scope_content_sha256": occurrence.scope_content_sha256,
        }
        if occurrence.measurement_unit is not None:
            occurrence_metadata["measurement_unit"] = occurrence.measurement_unit
        if occurrence.period_basis is not None:
            occurrence_metadata["period_basis"] = occurrence.period_basis
        metadata["candidate_occurrence"] = occurrence_metadata
    return metadata


def _candidate_scope_occurrence_from_profile(
    raw_occurrence: object,
    *,
    source: str,
    profile_id: str,
    jurisdiction: str | None,
    time_start: str | None,
    time_end: str | None,
    time_role: str | None,
    granularity: str | None,
    population: str | None,
    entity_scope: str | None,
    required_constructs: tuple[str, ...],
    candidate_construct_proposals: tuple[str, ...],
    unrepresented_fields: tuple[str, ...],
) -> CandidateScopeOccurrence | None:
    """Bind a candidate need ID to the parsed, exact scope profile bytes."""

    if raw_occurrence is None:
        return None
    if not isinstance(raw_occurrence, Mapping):
        raise ScenarioScopeProfileInputError("candidate_occurrence_wrong_type", source)
    allowed_fields = {
        "schema_version",
        "need_id",
        "scope_content_sha256",
        "measurement_unit",
        "period_basis",
    }
    if set(raw_occurrence) - allowed_fields:
        raise ScenarioScopeProfileInputError("candidate_occurrence_fields_unrecognized", source)
    if raw_occurrence.get("schema_version") != _CANDIDATE_SCOPE_OCCURRENCE_SCHEMA_VERSION:
        raise ScenarioScopeProfileInputError("candidate_occurrence_schema_version_invalid", source)
    need_id = raw_occurrence.get("need_id")
    if (
        not isinstance(need_id, str)
        or not need_id.strip()
        or re.fullmatch(r"[a-z][a-z0-9_]*", need_id) is None
    ):
        raise ScenarioScopeProfileInputError("candidate_occurrence_need_id_invalid", source)
    if not profile_id.startswith("candidate_acquisition_intent_") or not profile_id.endswith(
        f"_{need_id}"
    ):
        raise ScenarioScopeProfileInputError("candidate_occurrence_profile_id_mismatch", source)

    coordinate_values: dict[str, str | None] = {}
    for field in ("measurement_unit", "period_basis"):
        value = raw_occurrence.get(field)
        if value is not None and (
            not isinstance(value, str) or not value.strip() or value != value.strip()
        ):
            raise ScenarioScopeProfileInputError(
                "candidate_occurrence_coordinate_invalid",
                f"{source}.{field}",
            )
        coordinate_values[field] = value

    digest_payload = {
        "schema_version": _CANDIDATE_SCOPE_OCCURRENCE_SCHEMA_VERSION,
        "need_id": need_id,
        "profile_id": profile_id,
        "jurisdiction": jurisdiction,
        "time_window": {"start": time_start, "end": time_end},
        "time_role": time_role,
        "granularity": granularity,
        "population": population,
        "entity_scope": entity_scope,
        "required_constructs": required_constructs,
        "candidate_construct_proposals": candidate_construct_proposals,
        "unrepresented_fields": unrepresented_fields,
        "measurement_unit": coordinate_values["measurement_unit"],
        "period_basis": coordinate_values["period_basis"],
    }
    computed_digest = _sha256_json_value(digest_payload)
    supplied_digest = raw_occurrence.get("scope_content_sha256")
    if supplied_digest is not None and supplied_digest != computed_digest:
        raise ScenarioScopeProfileInputError("candidate_occurrence_scope_digest_mismatch", source)
    return CandidateScopeOccurrence(
        schema_version=_CANDIDATE_SCOPE_OCCURRENCE_SCHEMA_VERSION,
        need_id=need_id,
        scope_content_sha256=computed_digest,
        measurement_unit=coordinate_values["measurement_unit"],
        period_basis=coordinate_values["period_basis"],
    )


def verify_candidate_scope_occurrence_profile(
    profile: Mapping[str, Any],
) -> CandidateScopeOccurrence | None:
    """Replay one compiler-owned candidate occurrence and its exact scope digest.

    Profiles without a candidate occurrence remain compatible with the historical
    schema. A present occurrence is strictly parsed and checked against the
    normalized profile content by the same owner used during compilation.
    """

    parsed = _parse_scenario_scope_profile(
        profile,
        source="candidate_scope_occurrence_profile",
    )
    return parsed.candidate_occurrence


def _candidate_scope_binding_identity(
    scope_profile: _ScenarioScopeProfile | None,
    *,
    binding_identity: str | None,
) -> str | None:
    """Append the exact candidate occurrence only when explicitly selected."""

    occurrence = scope_profile.candidate_occurrence if scope_profile is not None else None
    if occurrence is None:
        return binding_identity
    occurrence_identity = f"candidate_need:{occurrence.need_id}:{occurrence.scope_content_sha256}"
    if binding_identity is None:
        return occurrence_identity
    return f"{occurrence_identity}:{binding_identity}"


def _minimal_spec(
    *,
    scenario_id: str,
    family: str,
    source_requirement_ref: str,
    scope_profile: _ScenarioScopeProfile | None = None,
) -> DataRequirementSpec:
    metadata = (
        {"scope_profile": _scenario_scope_profile_metadata(scope_profile)}
        if scope_profile is not None
        else {}
    )
    legacy_requirement_id = f"data-requirement:scenario-{scenario_id}:{family}"
    candidate_occurrence = scope_profile.candidate_occurrence if scope_profile is not None else None
    requirement_id = (
        legacy_requirement_id
        if candidate_occurrence is None
        else (
            f"{legacy_requirement_id}:candidate:{candidate_occurrence.need_id}:"
            f"{candidate_occurrence.scope_content_sha256}"
        )
    )
    return DataRequirementSpec(
        requirement_id=requirement_id,
        claim_id=f"scenario:{scenario_id}:legacy-data-claim",
        claim_family="context_only",
        claim_type="source_quality",
        claim_use="decision_support",
        required_data_families=(family,),
        scope=DataRequirementScope(
            population=(
                scope_profile.population
                if scope_profile and scope_profile.population
                else "scenario_population"
            ),
            geography="scenario_geography",
            time="scenario_time",
            time_role=(
                scope_profile.time_role
                if scope_profile is not None and scope_profile.time_role is not None
                else "observation_time"
            ),
            jurisdiction=scope_profile.jurisdiction if scope_profile else None,
        ),
        recency_horizon="P90D",
        lineage_strictness="strict",
        quality_minima=DataQualityMinimums(),
        missingness_tolerance=0.05,
        transformation_tolerance="traceable",
        admissibility_predicates=_ADMISSIBILITY_PREDICATES,
        mandatory_facets=_MANDATORY_FACETS,
        facet_refs=("legacy_scenario_contract",),
        obligation_refs=("legacy_scenario_contract",),
        concept_spine_refs=(f"concept://scenario/{scenario_id}",),
        authority_profile_refs=(f"authority_profile.{scenario_id}",),
        source_requirement_refs=(source_requirement_ref,),
        metadata=metadata,
    )


def _capability_queries_for_requirements(
    *,
    facets: Sequence[Mapping[str, Any]],
    claims: Sequence[Any],
    obligation_graph: object | Mapping[str, Any] | None,
    scenario_id: str | None,
    scope: DataRequirementScope,
    scenario_family_construct_rows: contracts.ScenarioFamilyConstructRows = (),
    scope_profile: _ScenarioScopeProfile | None = None,
    resolution_inputs: _ConstructResolutionInputs | None = None,
    query_claim_id: str | None = None,
) -> tuple[RequirementToCapabilityQuery, ...]:
    rows = tuple(
        contracts.ScenarioFamilyConstructRow.model_validate(row)
        for row in scenario_family_construct_rows
    )
    inputs = resolution_inputs or _construct_resolution_inputs(
        facets=facets,
        claims=claims,
        obligation_graph=obligation_graph,
        scenario_id=scenario_id,
        scenario_family_construct_rows=rows,
        declared_constructs=(scope_profile.required_constructs if scope_profile else ()),
        candidate_construct_proposals=(
            scope_profile.candidate_construct_proposals if scope_profile else ()
        ),
    )
    queries: list[RequirementToCapabilityQuery] = []
    for construct in inputs.required_constructs:
        if query_claim_id is None:
            requirement_id = f"data-requirement:{_slug(scenario_id or 'run')}:{construct}"
        else:
            scope_digest = _sha256_json_value(
                {"claim_id": query_claim_id, "scope": scope.model_dump(mode="json")}
            ).split(":", 1)[1][:12]
            requirement_id = (
                f"data-requirement:{_slug(scenario_id or 'run')}:"
                f"{_slug(query_claim_id)}:{_slug(construct)}:{scope_digest}"
            )
        queries.append(
            RequirementToCapabilityQuery(
                requirement_id=requirement_id,
                construct=construct,
                entity_scope=(
                    scope_profile.entity_scope
                    if scope_profile and scope_profile.entity_scope
                    else _entity_scope_for_construct(construct)
                ),
                population_filter=(
                    {"type": scope.population}
                    if scope_profile and scope_profile.population
                    else _population_filter_for_construct(construct, scope)
                ),
                geography=scope.jurisdiction or scope.geography,
                time_window={
                    "start": _time_start_for_scope(scope, scope_profile=scope_profile),
                    "end": _time_end_for_scope(scope, scope_profile=scope_profile),
                },
                authority_level="governed_pilot",
                claim_use="claim_evidence_closeout",
                required_evidence_modes=(
                    "observed",
                    "derived",
                    "proxy_observational",
                    "scholarly_causal_support",
                ),
                forbidden_evidence_modes=("simulation_only", "candidate_unverified"),
                source_family_alias=legacy_family_for_construct(construct, rows=rows),
            )
        )
    return tuple(queries)


def _capability_bindings_for_requirements(
    *,
    facets: Sequence[Mapping[str, Any]],
    claims: Sequence[Any],
    obligation_graph: object | Mapping[str, Any] | None,
    scenario_id: str | None,
    scope: DataRequirementScope,
    resolver: CapabilityResolverPort | None = None,
    scenario_family_construct_rows: contracts.ScenarioFamilyConstructRows = (),
    scope_profile: _ScenarioScopeProfile | None = None,
    resolution_inputs: _ConstructResolutionInputs | None = None,
) -> tuple[CapabilityBindingLike, ...]:
    """Resolve required constructs through the existing binding-only adapter."""

    if resolver is None:
        return ()
    return tuple(
        resolver.resolve(query)
        for query in _capability_queries_for_requirements(
            facets=facets,
            claims=claims,
            obligation_graph=obligation_graph,
            scenario_id=scenario_id,
            scope=scope,
            scenario_family_construct_rows=scenario_family_construct_rows,
            scope_profile=scope_profile,
            resolution_inputs=resolution_inputs,
        )
    )


def _resolve_capability_requirements(
    *,
    facets: Sequence[Mapping[str, Any]],
    claims: Sequence[Any],
    obligation_graph: object | Mapping[str, Any] | None,
    scenario_id: str | None,
    scope: DataRequirementScope,
    resolver: CapabilityResolverPort | None,
    scenario_family_construct_rows: contracts.ScenarioFamilyConstructRows = (),
    scope_profile: _ScenarioScopeProfile | None = None,
    resolution_inputs: _ConstructResolutionInputs | None = None,
    query_claim_id: str | None = None,
) -> tuple[tuple[CapabilityBindingLike, ...], tuple[CapabilityRequirementResolution, ...]]:
    queries = _capability_queries_for_requirements(
        facets=facets,
        claims=claims,
        obligation_graph=obligation_graph,
        scenario_id=scenario_id,
        scope=scope,
        scenario_family_construct_rows=scenario_family_construct_rows,
        scope_profile=scope_profile,
        resolution_inputs=resolution_inputs,
        query_claim_id=query_claim_id,
    )
    bindings: list[CapabilityBindingLike] = []
    resolutions: list[CapabilityRequirementResolution] = []
    for query in queries:
        binding = resolver.resolve(query) if resolver is not None else None
        snapshot = _capability_binding_snapshot(binding) if binding is not None else None
        discover_sources = getattr(resolver, "discover_sources", None)
        discovery = None
        discovery_reasons: tuple[str, ...] = ()
        if callable(discover_sources):
            try:
                raw_discovery = discover_sources(query)
            except CapabilitySourceDiscoveryUnavailableError as exc:
                raw_discovery = None
                discovery_reasons = ("candidate_source_discovery_unavailable", exc.reason_code)
            if raw_discovery is None and not discovery_reasons:
                raise ValueError("candidate_source_discovery_result_missing")
            raw_payload = (
                raw_discovery.model_dump(mode="json")
                if isinstance(raw_discovery, CapabilitySourceDiscoveryResult)
                else raw_discovery
            )
            # Reparse wire fields: frozen/model_copy DTOs alone are not validation.
            discovery = (
                CapabilitySourceDiscoveryResult.model_validate(raw_payload)
                if raw_payload is not None
                else None
            )
            if discovery is not None and discovery.query != query:
                raise ValueError("candidate_source_discovery_original_query_mismatch")
            if (
                discovery is not None
                and snapshot is not None
                and snapshot.capability_index_ref is not None
                and discovery.capability_index_ref != snapshot.capability_index_ref
            ):
                raise ValueError("candidate_source_discovery_index_mismatch")
        resolutions.append(
            CapabilityRequirementResolution(
                scope_profile_id=scope_profile.profile_id if scope_profile else None,
                query=query,
                state="binding_returned" if snapshot is not None else "not_established",
                binding=snapshot,
                candidate_discovery=discovery,
                reason_codes=(
                    (() if snapshot is not None else ("capability_resolver_not_established",))
                    + discovery_reasons
                ),
            )
        )
        if binding is not None:
            bindings.append(binding)
    return tuple(bindings), tuple(resolutions)


def _capability_binding_snapshot(
    binding: CapabilityBindingLike,
) -> CapabilityBindingSnapshot:
    """Copy resolver-port fields into the versioned compilation carrier."""

    return CapabilityBindingSnapshot(
        schema_version=str(binding.schema_version),
        rule_version_ref=str(binding.rule_version_ref),
        requirement_id=str(binding.requirement_id or ""),
        status=str(binding.status),
        selected_capability_ref=binding.selected_capability_ref,
        construct_ref=str(binding.construct_ref or ""),
        capability_index_ref=binding.capability_index_ref,
        authority_level=str(binding.authority_level),
        authority_envelope_result=str(binding.authority_envelope_result),
        binding_reasons=tuple(binding.binding_reasons),
        blocked_reasons=tuple(binding.blocked_reasons),
        limitations=tuple(binding.limitations),
        acquisition_strategies=tuple(dict(item) for item in binding.acquisition_strategies),
        rejected_alternatives=tuple(dict(item) for item in binding.rejected_alternatives),
        conflict_markers=tuple(dict(item) for item in binding.conflict_markers),
    )


def _construct_resolution_inputs(
    *,
    facets: Sequence[Mapping[str, Any]],
    claims: Sequence[Any],
    obligation_graph: object | Mapping[str, Any] | None,
    scenario_id: str | None,
    scenario_family_construct_rows: contracts.ScenarioFamilyConstructRows = (),
    declared_constructs: Sequence[str] = (),
    candidate_construct_proposals: Sequence[str] = (),
    candidate_only_constructs: Sequence[str] = (),
    candidate_only_source_layers: Sequence[str] = (),
) -> _ConstructResolutionInputs:
    """Build query inputs while keeping proposals and candidate-only needs separate."""

    rows = tuple(
        contracts.ScenarioFamilyConstructRow.model_validate(row)
        for row in scenario_family_construct_rows
    )
    graph_global_constructs, graph_component_constructs = _obligation_graph_construct_bindings(
        obligation_graph,
        facets=facets,
        scenario_family_construct_rows=rows,
    )
    candidate_graph_global, candidate_graph_components = _obligation_graph_construct_bindings(
        obligation_graph,
        facets=facets,
        scenario_family_construct_rows=rows,
        candidate_view=True,
    )
    graph_constructs = tuple(
        dict.fromkeys(
            (
                *graph_global_constructs,
                *(
                    construct
                    for _, component_constructs in graph_component_constructs
                    for construct in component_constructs
                ),
            )
        )
    )
    declared = _required_constructs_from_semantics(
        facets=facets,
        claims=claims,
        scenario_id=scenario_id,
    )
    explicit = _normalised_construct_refs(declared_constructs)
    candidate_only = _normalised_construct_refs(candidate_only_constructs)
    required_constructs = tuple(
        dict.fromkeys((*graph_constructs, *explicit, *declared, *candidate_only))
    )
    source_layers = tuple(
        layer.value
        for layer in PolicyLayerLevel
        if layer.value in set(candidate_only_source_layers)
    )
    proposals = tuple(
        dict.fromkeys(
            (
                *_normalised_construct_refs(candidate_construct_proposals),
                *_construct_proposals_from_semantics(facets=facets, claims=claims),
                *candidate_graph_global,
                *(
                    construct
                    for _, component_constructs in candidate_graph_components
                    for construct in component_constructs
                ),
            )
        )
    )
    return _ConstructResolutionInputs(
        required_constructs=required_constructs,
        candidate_construct_proposals=proposals,
        candidate_only_constructs=candidate_only,
        candidate_only_source_layers=source_layers,
        graph_global_constructs=graph_global_constructs,
        graph_component_constructs=graph_component_constructs,
    )


def _required_constructs_from_obligation_graph(
    obligation_graph: object | Mapping[str, Any] | None,
    *,
    scenario_family_construct_rows: contracts.ScenarioFamilyConstructRows = (),
) -> tuple[str, ...]:
    global_constructs, component_constructs = _obligation_graph_construct_bindings(
        obligation_graph,
        facets=(),
        scenario_family_construct_rows=scenario_family_construct_rows,
        validate_components=False,
    )
    return tuple(
        dict.fromkeys(
            (
                *global_constructs,
                *(construct for _, constructs in component_constructs for construct in constructs),
            )
        )
    )


def _obligation_frontier_view(
    value: object | Mapping[str, Any] | None, *, candidate_view: bool
) -> tuple[Any, ...]:
    """Read unverified graph selections only as candidate inputs.

    W6.C currently has no receiver-verifiable source basis. A supplied status,
    old frontier, or self-labelled proof therefore cannot authorize a data
    requirement. The candidate view preserves proposed material for review.
    """
    if value is None or not candidate_view:
        return ()
    if isinstance(value, Mapping):
        schema_version = value.get("schema_version")
        items = (
            value.get("candidate_frontier")
            if schema_version == "policyos.obligation_graph.v2"
            else value.get("blocking_frontier")
        )
    else:
        schema_version = getattr(value, "schema_version", None)
        items = (
            getattr(value, "candidate_frontier", ())
            if schema_version == "policyos.obligation_graph.v2"
            else getattr(value, "blocking_frontier", ())
        )
    if not isinstance(items, Sequence) or isinstance(items, str | bytes | bytearray):
        return ()
    return tuple(items)


def _obligation_graph_construct_bindings(
    obligation_graph: object | Mapping[str, Any] | None,
    *,
    facets: Sequence[Mapping[str, Any]],
    scenario_family_construct_rows: contracts.ScenarioFamilyConstructRows = (),
    validate_components: bool = True,
    candidate_view: bool = False,
) -> tuple[tuple[str, ...], tuple[tuple[str, tuple[str, ...]], ...]]:
    """Separate global graph constructs from component-bound constructs.

    Component evidence requirements retain the exact W6.C component and facet
    lineage. Candidate-view results are proposals only; they do not enter the
    required resolver input or establish a claim-scoped obligation.
    """
    if obligation_graph is None:
        return (), ()
    frontier = _obligation_frontier_view(obligation_graph, candidate_view=candidate_view)
    rows = tuple(
        contracts.ScenarioFamilyConstructRow.model_validate(row)
        for row in scenario_family_construct_rows
    )
    facet_index = _facet_index(facets)
    component_facets: dict[str, dict[str, Mapping[str, Any]]] = {}
    component_digests: dict[str, set[str]] = {}
    if validate_components:
        for facet_id, facet in facet_index.items():
            metadata = facet.get("metadata")
            if not isinstance(metadata, Mapping) or "component_id" not in metadata:
                continue
            component_id = _text(metadata.get("component_id")) or None
            digest = _text(metadata.get("source_intervention_sha256")) or None
            if component_id is None or digest is None:
                raise ClaimScopeInputError(
                    "component_facet_lineage_incomplete",
                    f"facet_snapshots[{facet_id}].metadata",
                )
            component_facets.setdefault(component_id, {})[facet_id] = facet
            component_digests.setdefault(component_id, set()).add(digest)

    global_constructs: list[str] = []
    component_constructs: dict[str, list[str]] = {}
    for item in frontier or ():
        metadata = (
            item.get("metadata") if isinstance(item, Mapping) else getattr(item, "metadata", {})
        )
        bundle_key = (
            item.get("bundle_key")
            if isinstance(item, Mapping)
            else getattr(item, "bundle_key", None)
        )
        if not isinstance(metadata, Mapping):
            bundle_component_id = (
                _text(
                    bundle_key.get("component_id")
                    if isinstance(bundle_key, Mapping)
                    else getattr(bundle_key, "component_id", None)
                )
                or None
            )
            if bundle_component_id is not None:
                raise ClaimScopeInputError(
                    "component_obligation_lineage_incomplete",
                    "obligation_graph.blocking_frontier.metadata",
                )
            continue
        metadata_component_id = _text(metadata.get("component_id")) or None
        bundle_component_id = (
            _text(
                bundle_key.get("component_id")
                if isinstance(bundle_key, Mapping)
                else getattr(bundle_key, "component_id", None)
            )
            or None
        )
        has_component_lineage = (
            metadata_component_id is not None
            or bundle_component_id is not None
            or bool(_text(metadata.get("source_intervention_sha256")))
            or bool(_text_tuple(metadata.get("component_facet_refs")))
        )
        if has_component_lineage:
            if (
                metadata_component_id is None
                or bundle_component_id is None
                or metadata_component_id != bundle_component_id
            ):
                raise ClaimScopeInputError(
                    "component_obligation_lineage_incomplete",
                    "obligation_graph.blocking_frontier.component_id",
                )
            if validate_components:
                raw_refs = _text_tuple(metadata.get("component_facet_refs"))
                refs = tuple(dict.fromkeys(raw_refs))
                expected_refs = tuple(sorted(component_facets.get(metadata_component_id, {})))
                digest = _text(metadata.get("source_intervention_sha256")) or None
                bundle_digest = (
                    _text(
                        bundle_key.get("source_intervention_sha256")
                        if isinstance(bundle_key, Mapping)
                        else getattr(bundle_key, "source_intervention_sha256", None)
                    )
                    or None
                )
                expected_digests = component_digests.get(metadata_component_id, set())
                if (
                    not refs
                    or len(raw_refs) != len(refs)
                    or tuple(sorted(refs)) != expected_refs
                    or len(expected_digests) != 1
                    or digest not in expected_digests
                    or bundle_digest != digest
                ):
                    raise ClaimScopeInputError(
                        "component_obligation_facet_binding_invalid",
                        "obligation_graph.blocking_frontier.component_facet_refs",
                    )
        elif _text(metadata.get("source_intervention_sha256")) or _text_tuple(
            metadata.get("component_facet_refs")
        ):
            raise ClaimScopeInputError(
                "component_obligation_lineage_incomplete",
                "obligation_graph.blocking_frontier.component_id",
            )

        constructs: list[str] = []
        for key in ("required_evidence_constructs", "construct_refs", "construct_ref"):
            for construct in _text_tuple(metadata.get(key)):
                normalized = construct.removeprefix("construct:")
                if normalized and normalized not in constructs:
                    constructs.append(normalized)
        for key in (
            "legacy_evidence_family_alias",
            "data_family",
            "evidence_family",
            "required_evidence_family",
        ):
            token = _text(metadata.get(key))
            mapped = construct_for_legacy_family(token, rows=rows) if token else None
            if mapped and mapped not in constructs:
                constructs.append(mapped)
        destination = (
            component_constructs.setdefault(metadata_component_id, [])
            if metadata_component_id is not None
            else global_constructs
        )
        for construct in constructs:
            if construct not in destination:
                destination.append(construct)
    return (
        tuple(global_constructs),
        tuple(
            (component_id, tuple(constructs))
            for component_id, constructs in sorted(component_constructs.items())
        ),
    )


def _required_constructs_from_semantics(
    *,
    facets: Sequence[Mapping[str, Any]],
    claims: Sequence[Any],
    scenario_id: str | None,
) -> tuple[str, ...]:
    """Return only explicitly declared construct refs from semantic records.

    Text and scenario identifiers may produce candidate proposals, but they do
    not establish the construct set sent to the capability resolver.
    """

    del scenario_id
    constructs: list[str] = []
    for facet in facets:
        if not isinstance(facet, Mapping):
            continue
        for key in (
            "required_evidence_constructs",
            "required_constructs",
            "explicit_constructs",
            "construct_refs",
            "construct_ref",
        ):
            for construct in _normalised_construct_refs(facet.get(key)):
                if construct not in constructs:
                    constructs.append(construct)
    for claim in claims:
        metadata = getattr(claim, "metadata", {})
        sources: tuple[object, ...] = (metadata,)
        if isinstance(claim, Mapping):
            sources = (claim, metadata)
        for source in sources:
            if not isinstance(source, Mapping):
                continue
            for key in (
                "required_evidence_constructs",
                "required_constructs",
                "explicit_constructs",
                "construct_refs",
                "construct_ref",
            ):
                for construct in _normalised_construct_refs(source.get(key)):
                    if construct not in constructs:
                        constructs.append(construct)
    return tuple(constructs)


def _construct_proposals_from_semantics(
    *,
    facets: Sequence[Mapping[str, Any]],
    claims: Sequence[Any],
) -> tuple[str, ...]:
    """Discover bounded lexical candidates without granting resolver authority."""

    values = {str(facet.get("facet_type")): _enum_text(facet.get("value")) for facet in facets}
    words = _semantic_words(facets=facets, claims=claims)
    proposals: list[str] = []

    def add_if(condition: bool, construct: str) -> None:
        if condition and construct not in proposals:
            proposals.append(construct)

    add_if(values.get("population_predicate") == "msmes", "firm_survival")
    add_if(
        values.get("instrument_type") == "credit"
        or values.get("delivery_channel") == "credit_registry",
        "credit_program_enrollment",
    )
    add_if(
        bool(words.intersection({"displaced", "displacement"}))
        or values.get("geography_predicate") == "displacement_affected",
        "regional_displacement_pressure",
    )
    add_if(
        values.get("population_predicate") == "msmes"
        and values.get("instrument_type") == "credit"
        and values.get("geography_predicate") == "state_or_region",
        "regional_displacement_pressure",
    )
    add_if(
        bool(words.intersection({"housing", "rent", "voucher"}))
        or values.get("population_predicate") == "low_income_renters",
        "housing_rent_burden",
    )
    add_if(
        values.get("instrument_type") == "subsidy" or {"means", "tested"}.issubset(words),
        "program_participation_rate",
    )
    return tuple(proposals)


def _semantic_words(
    *,
    facets: Sequence[Mapping[str, Any]],
    claims: Sequence[Any],
) -> set[str]:
    values = [_enum_text(facet.get("value")) for facet in facets]
    claim_values: list[str] = []
    for claim in claims:
        claim_values.append(_text(getattr(claim, "text", None)))
        metadata = getattr(claim, "metadata", {})
        if isinstance(metadata, Mapping):
            claim_values.extend(_text(value) for value in metadata.values())
    return {
        word.strip(".,;:!?()[]{}\"'")
        for value in (*values, *claim_values)
        for word in _token_text(value).casefold().replace("-", " ").split()
        if word.strip(".,;:!?()[]{}\"'")
    }


def _normalised_construct_refs(value: object) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            normalized
            for raw in _text_tuple(value)
            if (normalized := raw.removeprefix("construct:"))
        )
    )


def _entity_scope_for_construct(construct: str) -> str:
    return {
        "firm_survival": "firm",
        "credit_program_enrollment": "firm_or_program",
        "regional_displacement_pressure": "region",
    }.get(construct.removeprefix("construct:"), "entity")


def _population_filter_for_construct(
    construct: str,
    scope: DataRequirementScope,
) -> dict[str, str]:
    return {
        "regional_displacement_pressure": {"type": "displacement_affected_regions"},
    }.get(construct.removeprefix("construct:"), {"type": scope.population})


def _time_start_for_scope(
    scope: DataRequirementScope,
    *,
    scope_profile: _ScenarioScopeProfile | None = None,
) -> str | None:
    """Return only an interval explicitly supplied by a named scope profile."""

    del scope
    return scope_profile.time_start if scope_profile else None


def _time_end_for_scope(
    scope: DataRequirementScope,
    *,
    scope_profile: _ScenarioScopeProfile | None = None,
) -> str | None:
    """Return the named profile's explicit interval end, if present."""

    del scope
    return scope_profile.time_end if scope_profile else None


def _capability_binding_metadata(binding: CapabilityBindingLike) -> dict[str, Any]:
    return {
        "schema_version": binding.schema_version,
        "rule_version_ref": binding.rule_version_ref,
        "requirement_id": binding.requirement_id,
        "status": binding.status,
        "selected_capability_ref": binding.selected_capability_ref,
        "construct_ref": binding.construct_ref,
        "capability_index_ref": binding.capability_index_ref,
        "authority_level": binding.authority_level,
        "authority_envelope_result": binding.authority_envelope_result,
        "binding_reasons": list(binding.binding_reasons),
        "blocked_reasons": list(binding.blocked_reasons),
        "limitations": list(binding.limitations),
        "acquisition_strategies": list(binding.acquisition_strategies),
        "rejected_alternatives": list(binding.rejected_alternatives),
        "conflict_markers": list(binding.conflict_markers),
    }


def _capability_requirement_basis(
    *,
    producer_report_ref: str,
    subject_refs: tuple[str, ...],
    rule_version_refs: tuple[str, ...],
    capability_resolutions: tuple[CapabilityRequirementResolution, ...],
    family_rules: Sequence[str],
    scenario_family_construct_rows: contracts.ScenarioFamilyConstructRows,
) -> DataRequirementBasisResolution:
    """Grade only the source basis actually emitted by the producer."""

    source_refs = [producer_report_ref, *subject_refs, *rule_version_refs]
    if capability_resolutions:
        source_refs.extend(
            f"capability-requirement:{item.query.requirement_id}" for item in capability_resolutions
        )
        source_refs.extend(
            f"capability-index:{item.binding.capability_index_ref}"
            for item in capability_resolutions
            if item.binding is not None and item.binding.capability_index_ref
        )
        source_refs.extend(
            f"resolver-rule:{item.binding.rule_version_ref}"
            for item in capability_resolutions
            if item.binding is not None
        )
        every_query_resolved_and_mapped = all(
            item.state == "binding_returned"
            and legacy_family_for_construct(
                item.query.construct, rows=scenario_family_construct_rows
            )
            for item in capability_resolutions
        )
        if family_rules and every_query_resolved_and_mapped:
            return DataRequirementBasisResolution(
                state="established",
                source="governed_capability_resolution",
                basis_grade="recomputed",
                reason_codes=("governed_capability_basis_resolved",),
                source_refs=tuple(dict.fromkeys(source_refs)),
            )
        return DataRequirementBasisResolution(
            state="not_established",
            source="governed_capability_resolution",
            basis_grade="not_established",
            reason_codes=("governed_capability_resolution_incomplete",),
            source_refs=tuple(dict.fromkeys(source_refs)),
        )
    return DataRequirementBasisResolution(
        state="not_established",
        source="not_established",
        basis_grade="not_established",
        reason_codes=("no_explicit_or_governed_data_basis",),
        source_refs=tuple(dict.fromkeys(source_refs)),
    )


def _bind_scenario_compilation_inputs(
    report: DataRequirementCompilationReport,
    *,
    scenario: Mapping[str, Any],
    domain_resolution: _ScenarioDomainResolution,
    authority_resolution: _ScenarioAuthorityResolution,
) -> DataRequirementCompilationReport:
    """Bind the scenario's declared candidate basis to its actual report."""

    scenario_id = _text(scenario.get("scenario_id")) or report.scenario_id or "scenario"
    families, declaration = _legacy_scenario_family_declaration(scenario)
    scenario_ref = f"scenario:{scenario_id}"
    declaration_ref = (
        f"scenario:{scenario_id}/expected_evidence_contract/admissible_data_source_families"
    )
    has_declaration_path = declaration != "not_supplied"
    subject_refs = tuple(
        dict.fromkeys(
            (
                *report.subject_refs,
                f"run:{report.run_id}",
                scenario_ref,
                *((declaration_ref,) if has_declaration_path else ()),
            )
        )
    )
    rule_version_refs = tuple(
        dict.fromkeys(
            (
                *report.rule_version_refs,
                "policyos.data_requirement.compiler.v2",
                domain_resolution.rule_version_ref,
                _SCENARIO_AUTHORITY_RULE_REF,
                *(spec.rule_version_ref for spec in report.specs),
                *(
                    item.binding.rule_version_ref
                    for item in report.capability_requirement_resolutions or ()
                    if item.binding is not None
                ),
                *(
                    item.candidate_discovery.rule_version_ref
                    for item in report.capability_requirement_resolutions or ()
                    if item.candidate_discovery is not None
                ),
            )
        )
    )
    input_content_hash = _sha256_json_value(
        {
            "compiler_input_content_hash": report.input_content_hash,
            "scenario_input": scenario,
            "scenario_domain_resolution": domain_resolution.metadata(),
            "scenario_authority_resolution": authority_resolution.metadata(),
        }
    )
    source_refs = list(report.requirement_basis.source_refs)
    source_refs.extend(
        (
            report.producer_report_ref or report.runtime_event_ref or "",
            *subject_refs,
            *rule_version_refs,
        )
    )
    if has_declaration_path:
        source_refs.append(declaration_ref)
    source_refs = list(dict.fromkeys(item for item in source_refs if item))

    if report.requirement_basis.state == "established":
        reasons = list(report.requirement_basis.reason_codes)
        if declaration == "declared" and families:
            reasons.append("explicit_scenario_family_declaration_candidate_only")
        elif declaration == "explicit_empty":
            reasons.append("explicit_empty_family_declaration_not_proof")
        basis = report.requirement_basis.model_copy(
            update={
                "reason_codes": tuple(dict.fromkeys(reasons)),
                "source_refs": tuple(source_refs),
            }
        )
    elif declaration == "declared" and families:
        basis = DataRequirementBasisResolution(
            state="established",
            source="explicit_scenario_family_declaration",
            basis_grade="consumer_asserted",
            reason_codes=("explicit_scenario_family_declaration_candidate_only",),
            source_refs=tuple(source_refs),
        )
    elif declaration == "explicit_empty":
        basis = DataRequirementBasisResolution(
            state="not_established",
            source="explicit_scenario_family_declaration",
            basis_grade="not_established",
            reason_codes=(
                "explicit_empty_family_declaration_not_proof",
                "empty_compilation_not_proof_of_no_data",
            ),
            source_refs=tuple(source_refs),
        )
    else:
        reasons = list(report.requirement_basis.reason_codes)
        if declaration == "explicit_empty":
            reasons.append("explicit_empty_family_declaration_not_proof")
        basis = report.requirement_basis.model_copy(
            update={
                "reason_codes": tuple(dict.fromkeys(reasons)),
                "source_refs": tuple(source_refs),
            }
        )

    payload = report.model_dump(mode="python")
    if domain_resolution.identity is not None or domain_resolution.pi_resolution is not None:
        identity_metadata = domain_resolution.metadata()
        payload["specs"] = tuple(
            spec.model_copy(
                update={
                    "metadata": {
                        **spec.metadata,
                        "scenario_domain_resolution": identity_metadata,
                    }
                }
            )
            for spec in report.specs
        )
        # Keep the user-supplied identifier at the report surface. Internal run
        # and requirement references remain scoped to the declared identity.
        payload["scenario_id"] = scenario_id
    payload.update(
        {
            "requirement_basis": basis,
            "subject_refs": subject_refs,
            "rule_version_refs": rule_version_refs,
            "input_content_hash": input_content_hash,
            "metadata": {
                **report.metadata,
                "scenario_domain_resolution": domain_resolution.metadata(),
                "scenario_authority_resolution": authority_resolution.metadata(),
            },
        }
    )
    return DataRequirementCompilationReport.model_validate(payload)


def _data_requirement_subject_refs(
    *,
    run_id: str,
    scenario_id: str | None,
    claims: Sequence[Any],
    facets: Sequence[Mapping[str, Any]],
    obligation_graph: object | Mapping[str, Any] | None,
) -> tuple[str, ...]:
    refs = [f"run:{run_id}"]
    if scenario_id:
        refs.append(f"scenario:{scenario_id}")
    refs.extend(
        f"claim:{_text(getattr(claim, 'claim_id', None))}"
        for claim in claims
        if _text(getattr(claim, "claim_id", None))
    )
    refs.extend(
        f"facet:{_text(facet.get('facet_id'))}" for facet in facets if _text(facet.get("facet_id"))
    )
    refs.extend(f"obligation:{item}" for item in _data_obligation_refs(obligation_graph))
    return tuple(dict.fromkeys(refs))


def _data_requirement_rule_refs(
    *,
    specs: Sequence[DataRequirementSpec],
    capability_resolutions: Sequence[CapabilityRequirementResolution],
    scenario_family_construct_rows: contracts.ScenarioFamilyConstructRows,
) -> tuple[str, ...]:
    refs = ["policyos.data_requirement.compiler.v2"]
    if any(
        isinstance(spec.metadata.get("scope_profile"), Mapping)
        and any(key in spec.metadata["scope_profile"] for key in ("population", "entity_scope"))
        for spec in specs
    ):
        refs.append("policyos.data_requirement.declared_scope.v1")
    refs.extend(spec.rule_version_ref for spec in specs)
    refs.extend(
        item.binding.rule_version_ref for item in capability_resolutions if item.binding is not None
    )
    refs.extend(
        item.candidate_discovery.rule_version_ref
        for item in capability_resolutions
        if item.candidate_discovery is not None
    )
    used_constructs = {item.query.construct for item in capability_resolutions}
    refs.extend(
        f"scenario-family-construct-row:{row.producer_ref}"
        for row in scenario_family_construct_rows
        if row.construct in used_constructs
    )
    return tuple(dict.fromkeys(refs))


def _obligation_selection(value: object) -> dict[str, Any]:
    """Expose structural omissions without granting evidence or closeout authority."""
    if isinstance(value, ObligationGraph):
        graph = ObligationGraph.model_validate(value.model_dump(mode="python"))
    elif isinstance(value, Mapping) and "bundle_ledger" in value:
        graph = ObligationGraph.model_validate(value)
    else:
        selection = {
            "issues": ["obligation_ledger_not_established"],
            "source_basis_status": "not_established",
            "unselected_mandatory_ids": None,
        }
        if value is not None:
            selection["source_basis_rule_version_ref"] = _UNVERIFIED_OBLIGATION_SOURCE_RULE_REF
        return selection
    # A caller-supplied graph, including a historical v1 frontier, does not
    # establish an independently verified W6.C source. Keep it as candidate
    # information and surface the missing authority basis explicitly.
    issues = ["obligation_facet_source_not_established"]
    catalog_digest = graph.telemetry.get("rule_catalog_content_sha256")
    if not catalog_digest or not graph.telemetry.get("rule_catalog_ref"):
        issues.append("catalog_basis_not_established")
    if not graph.selection_partition_complete:
        issues.append("obligation_partition_incomplete")
    if not graph.bundle_ledger:
        issues.append("no_matched_obligations")
    if graph.unselected_mandatory:
        issues.append("candidate_obligations_not_admitted")
    candidate_frontier = _obligation_frontier_view(graph, candidate_view=True)
    return {
        "issues": issues,
        "graph_ref": graph.graph_id,
        "rule_catalog_ref": graph.telemetry.get("rule_catalog_ref"),
        "rule_catalog_content_sha256": catalog_digest,
        "unselected_mandatory_ids": None,
        "candidate_unselected_ids": [row.bundle_id for row in graph.unselected_mandatory],
        "source_basis_status": "not_established",
        "source_basis_rule_version_ref": _UNVERIFIED_OBLIGATION_SOURCE_RULE_REF,
        "candidate_bundle_count": len(graph.bundle_ledger),
        "candidate_frontier_count": len(candidate_frontier),
        "deferred_record_count": len(graph.deferred_or_rejected),
        "selection_sha256": _sha256_json_value(
            {
                "candidates": [
                    row.model_dump(mode="json", exclude={"observed_at"})
                    for row in graph.candidate_ledger
                ],
                "budget": graph.complexity_budget.model_dump(mode="json"),
                "source_basis_status": "not_established",
                "candidate_frontier": candidate_frontier,
                "governed": graph.telemetry.get("governed_rule_ids"),
                "unmatched": graph.telemetry.get("unmatched_governed_rule_ids"),
                "deferred_or_rejected": [
                    row.model_dump(mode="json", exclude={"observed_at"})
                    for row in graph.deferred_or_rejected
                ],
            }
        ),
    }


def _data_requirement_input_content_hash(
    *,
    selection: Mapping[str, Any],
    run_id: str,
    scenario_id: str | None,
    claims: Sequence[Any],
    facets: Sequence[Mapping[str, Any]],
    obligation_graph: object | Mapping[str, Any] | None,
    authority_profile_refs: Sequence[str],
    scope_profile: _ScenarioScopeProfile | None,
    resolution_inputs: _ConstructResolutionInputs,
    capability_resolutions: Sequence[CapabilityRequirementResolution],
    scenario_family_construct_rows: contracts.ScenarioFamilyConstructRows,
) -> str:
    """Hash the normalized source inputs and rules used by the compiler."""

    claim_fields = (
        "claim_id",
        "claim_family",
        "claim_type",
        "claim_use",
        "text",
        "facet_refs",
        "obligation_refs",
        "authority_profile_refs",
        "concept_spine_refs",
        "source_attribution",
        "metadata",
    )
    claim_rows = [
        {field: getattr(claim, field, None) for field in claim_fields} for claim in claims
    ]
    frontier = _obligation_frontier_view(obligation_graph, candidate_view=False)
    obligation_rows = []
    for item in frontier or ():
        metadata = (
            item.get("metadata") if isinstance(item, Mapping) else getattr(item, "metadata", {})
        )
        bundle_key = (
            item.get("bundle_key")
            if isinstance(item, Mapping)
            else getattr(item, "bundle_key", None)
        )
        family = (
            bundle_key.get("family")
            if isinstance(bundle_key, Mapping)
            else getattr(bundle_key, "family", None)
        )
        obligation_rows.append(
            {
                "frontier_id": (
                    item.get("frontier_id")
                    if isinstance(item, Mapping)
                    else getattr(item, "frontier_id", None)
                ),
                "family": family,
                "metadata": metadata,
            }
        )
    scope: dict[str, Any] | None = None
    if scope_profile is not None:
        scope = {
            "profile_id": scope_profile.profile_id,
            "jurisdiction": scope_profile.jurisdiction,
            "time_start": scope_profile.time_start,
            "time_end": scope_profile.time_end,
            "time_role": scope_profile.time_role,
            "granularity": scope_profile.granularity,
            "population": scope_profile.population,
            "entity_scope": scope_profile.entity_scope,
            "unrepresented_fields": scope_profile.unrepresented_fields,
            "required_constructs": scope_profile.required_constructs,
            "candidate_construct_proposals": scope_profile.candidate_construct_proposals,
        }
        occurrence = scope_profile.candidate_occurrence
        if occurrence is not None:
            scope["candidate_occurrence"] = {
                "schema_version": occurrence.schema_version,
                "need_id": occurrence.need_id,
                "scope_content_sha256": occurrence.scope_content_sha256,
                "measurement_unit": occurrence.measurement_unit,
                "period_basis": occurrence.period_basis,
            }
    rows = [row.model_dump(mode="json", by_alias=True) for row in scenario_family_construct_rows]
    capability_rows = [
        item.model_dump(mode="json", by_alias=True) for item in capability_resolutions
    ]
    payload = {
        "run_id": run_id,
        "scenario_id": scenario_id,
        "claims": claim_rows,
        "facets": facets,
        "obligation_frontier": obligation_rows,
        "obligation_selection": selection,
        "authority_profile_refs": authority_profile_refs,
        "scope_profile": scope,
        "required_constructs": resolution_inputs.required_constructs,
        "candidate_construct_proposals": resolution_inputs.candidate_construct_proposals,
        "candidate_only_constructs": resolution_inputs.candidate_only_constructs,
        "candidate_only_source_layers": resolution_inputs.candidate_only_source_layers,
        "capability_resolutions": capability_rows,
        "scenario_family_construct_rows": rows,
    }
    candidate_frontier = _obligation_frontier_view(obligation_graph, candidate_view=True)
    if candidate_frontier:
        payload["candidate_obligation_frontier"] = candidate_frontier
    return _sha256_json_value(payload)


def _sha256_json_value(value: object) -> str:
    encoded = json.dumps(
        _json_binding_value(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def _json_binding_value(value: object) -> object:
    """Convert typed compiler inputs to deterministic JSON without string fallback."""

    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, Mapping):
        return {str(key): _json_binding_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_binding_value(item) for item in value]
    if isinstance(value, set | frozenset):
        converted = [_json_binding_value(item) for item in value]
        return sorted(converted, key=lambda item: json.dumps(item, sort_keys=True))
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return _json_binding_value(model_dump(mode="json", by_alias=True))
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return isoformat()
    enum_value = getattr(value, "value", None)
    if isinstance(enum_value, str | int | float | bool):
        return enum_value
    raise TypeError(f"unsupported_data_requirement_input_value:{type(value).__name__}")


def _claim_requires_data(claim: Any) -> bool:
    claim_use = _enum_value(claim.claim_use)
    family = _enum_value(claim.claim_family)
    claim_type = _enum_value(claim.claim_type)
    if claim_use == "context-only" or family == "context_only":
        return False
    return (
        claim_use in _DECISION_CLAIM_USES
        or family in _DECISION_CLAIM_FAMILIES
        or claim_type in {"causal", "distributional", "welfare", "forecast", "implementation"}
    )


def _facet_index(facets: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    return {str(facet.get("facet_id")): dict(facet) for facet in facets if facet.get("facet_id")}


def _facets_for_claim(
    claim: Any | None,
    *,
    facet_index: Mapping[str, Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    if claim is None:
        return dict(facet_index)
    facet_refs = tuple(claim.facet_refs)
    if not facet_refs:
        return dict(facet_index)
    missing = tuple(facet_ref for facet_ref in facet_refs if facet_ref not in facet_index)
    if missing:
        raise ClaimScopeInputError(
            "claim_facet_reference_unresolved",
            f"claims[{claim.claim_id}].facet_refs",
        )
    return {facet_ref: facet_index[facet_ref] for facet_ref in facet_refs}


def _component_ids_for_facets(facets: Mapping[str, Mapping[str, Any]]) -> set[str]:
    component_ids: set[str] = set()
    for facet_id, facet in facets.items():
        metadata = facet.get("metadata")
        if not isinstance(metadata, Mapping) or "component_id" not in metadata:
            continue
        component_id = _text(metadata.get("component_id")) or None
        if component_id is None:
            raise ClaimScopeInputError(
                "component_facet_lineage_incomplete",
                f"facet_snapshots[{facet_id}].metadata.component_id",
            )
        component_ids.add(component_id)
    return component_ids


def _scope_facets_for_claim(
    claim: Any,
    *,
    facet_index: Mapping[str, Mapping[str, Any]],
    scope_profile: _ScenarioScopeProfile | None = None,
) -> dict[str, Mapping[str, Any]]:
    """Fill scope axes from the linked component or an unambiguous legacy scope."""

    selected = _facets_for_claim(claim, facet_index=facet_index)
    axes = ("population_predicate", "geography_predicate", "time_predicate")
    selected_types = {_text(facet.get("facet_type")) for facet in selected.values()}
    component_ids = _component_ids_for_facets(selected)
    if len(component_ids) > 1:
        raise ClaimScopeInputError(
            "claim_spans_multiple_components",
            f"claims[{claim.claim_id}].facet_refs",
        )
    component_id = next(iter(component_ids), None)
    component_facets: dict[str, Mapping[str, Any]] = {}
    if component_id is not None:
        for facet_id, facet in facet_index.items():
            metadata = facet.get("metadata")
            if (
                isinstance(metadata, Mapping)
                and (_text(metadata.get("component_id")) or None) == component_id
            ):
                component_facets[facet_id] = facet
        component_digests = {
            _text(metadata.get("source_intervention_sha256")) or None
            for facet in component_facets.values()
            if isinstance((metadata := facet.get("metadata")), Mapping)
        }
        if not component_facets or None in component_digests or len(component_digests) != 1:
            raise ClaimScopeInputError(
                "component_facet_lineage_incomplete",
                f"claims[{claim.claim_id}].facet_refs",
            )
    for facet_type in axes:
        if facet_type in selected_types:
            continue
        source_facets = component_facets if component_id is not None else facet_index
        matching = [
            (facet_id, facet)
            for facet_id, facet in source_facets.items()
            if _text(facet.get("facet_type")) == facet_type and _enum_text(facet.get("value"))
        ]
        values = {_enum_text(facet.get("value")) for _, facet in matching}
        if len(values) > 1:
            raise ClaimScopeInputError(
                "scope_axis_unlinked_and_ambiguous",
                f"claims[{claim.claim_id}].facet_refs.{facet_type}",
            )
        if len(values) == 1:
            selected_ref, selected_facet = min(matching, key=lambda row: row[0])
            selected[selected_ref] = selected_facet
        elif component_id is not None and not (
            facet_type == "population_predicate" and scope_profile and scope_profile.population
        ):
            raise ClaimScopeInputError(
                "component_scope_axis_unrepresented",
                f"claims[{claim.claim_id}].facet_refs.{facet_type}",
            )
    return selected


def _scope_from_facets(
    facets: Mapping[str, Mapping[str, Any]],
    *,
    scope_profile: _ScenarioScopeProfile | None = None,
) -> DataRequirementScope:
    values_by_type: dict[str, set[str]] = {}
    for facet in facets.values():
        facet_type = _text(facet.get("facet_type"))
        value = _enum_text(facet.get("value"))
        if facet_type and value:
            values_by_type.setdefault(facet_type, set()).add(value)
    for facet_type in (
        "population_predicate",
        "geography_predicate",
        "time_predicate",
    ):
        if len(values_by_type.get(facet_type, ())) > 1:
            raise ClaimScopeInputError("scope_axis_ambiguous", f"facet_snapshots.{facet_type}")
    by_type = {str(facet.get("facet_type")): facet for facet in facets.values()}
    facet_population = _enum_text(by_type.get("population_predicate", {}).get("value"))
    if (
        scope_profile is not None
        and scope_profile.population
        and facet_population
        and scope_profile.population != facet_population
    ):
        raise ClaimScopeInputError(
            "scope_profile_population_conflicts_with_facets",
            "scope_profile.population",
        )
    population = facet_population or (
        scope_profile.population if scope_profile and scope_profile.population else "population"
    )
    geography = _enum_text(by_type.get("geography_predicate", {}).get("value")) or "geography"
    time = _enum_text(by_type.get("time_predicate", {}).get("value")) or "time"
    return DataRequirementScope(
        population=population,
        geography=geography,
        time=time,
        time_role=(
            scope_profile.time_role
            if scope_profile is not None and scope_profile.time_role is not None
            else "observation_time"
        ),
        jurisdiction=_jurisdiction_for_geography(
            geography,
            scope_profile=scope_profile,
        ),
    )


def _recency_horizon(scope: DataRequirementScope) -> str:
    if scope.time in {"single_period", "annual", "phased_rollout", "event_triggered"}:
        return "P90D"
    return "P180D"


def _concept_refs_from_facets(facets: Mapping[str, Mapping[str, Any]]) -> tuple[str, ...]:
    refs = [_text(facet.get("concept_ref")) for facet in facets.values()]
    return tuple(dict.fromkeys(ref for ref in refs if ref))


def _authority_refs_from_facets(facets: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    refs = [_text(facet.get("authority_profile")) for facet in facets]
    return tuple(dict.fromkeys(ref for ref in refs if ref))


def _frontier_obligation_refs(
    obligation_graph: object | Mapping[str, Any] | None,
) -> tuple[tuple[str, str, str | None], ...]:
    if obligation_graph is None:
        return ()
    frontier = _obligation_frontier_view(obligation_graph, candidate_view=False)
    refs: list[tuple[str, str, str | None]] = []
    for item in frontier or ():
        ref = _text(
            item.get("frontier_id")
            if isinstance(item, Mapping)
            else getattr(item, "frontier_id", None)
        )
        bundle_key = (
            item.get("bundle_key")
            if isinstance(item, Mapping)
            else getattr(item, "bundle_key", None)
        )
        if isinstance(bundle_key, Mapping):
            family = _enum_text(bundle_key.get("family"))
            component_id = _text(bundle_key.get("component_id")) or None
        else:
            family = _enum_text(getattr(bundle_key, "family", None))
            component_id = _text(getattr(bundle_key, "component_id", None)) or None
        if ref:
            refs.append((ref, family, component_id))
    return tuple(refs)


def _data_obligation_refs(obligation_graph: object | Mapping[str, Any] | None) -> tuple[str, ...]:
    return tuple(
        ref for ref, family, _ in _frontier_obligation_refs(obligation_graph) if family == "data"
    )


def _select_claim_obligation_refs(
    claim: Any,
    *,
    frontier_refs: tuple[tuple[str, str, str | None], ...],
    component_id: str | None,
    component_graph: bool,
    unverified_graph: bool,
) -> tuple[str, ...]:
    """Keep scoped obligations with their own claim and retain declared global obligations."""
    owners = (None, component_id)
    data_refs = tuple(
        ref for ref, family, owner in frontier_refs if family == "data" and owner in owners
    )
    if data_refs:
        return data_refs
    claim_refs = tuple(claim.obligation_refs)
    if (component_id is not None or component_graph) and set(claim_refs) - {
        ref for ref, _, owner in frontier_refs if owner in owners
    }:
        raise ClaimScopeInputError(
            "claim_obligation_reference_outside_component_scope",
            f"claims[{claim.claim_id}].obligation_refs",
        )
    if unverified_graph:
        # The claim may merely copy ids from the supplied, unverified graph.
        # Preserve them separately as candidates, never as requirement refs.
        return ()
    return claim_refs


def _dedupe_specs(specs: Sequence[DataRequirementSpec]) -> list[DataRequirementSpec]:
    seen: dict[str, DataRequirementSpec] = {}
    deduped: list[DataRequirementSpec] = []
    for spec in specs:
        prior = seen.get(spec.requirement_id)
        if prior is not None:
            if prior != spec:
                raise ValueError("data_requirement_id_collision")
            continue
        seen[spec.requirement_id] = spec
        deduped.append(spec)
    return deduped


def _requirement_id(
    *,
    run_id: str,
    scenario_id: str | None,
    claim_id: str,
    family: str,
    binding_identity: str | None = None,
) -> str:
    scope = scenario_id or run_id
    identity = f"{scope}:{claim_id}:{family}"
    if binding_identity is not None:
        identity = f"{identity}:{binding_identity}"
    digest = hashlib.sha256(identity.encode()).hexdigest()[:12]
    return f"data-requirement:{scope}:{claim_id}:{family}:{digest}"


def _scenario_adapter_input(scenario: Mapping[str, Any]) -> _ScenarioAdapterInput:
    """Normalize one scenario mapping without promoting identity to content."""

    resolution = _problem_domain_for_scenario(scenario)
    return _ScenarioAdapterInput(
        scenario_id=_text(scenario.get("scenario_id")) or "scenario",
        text=_scenario_text(scenario),
        domain=resolution.domain,
        authority_resolution=_scenario_authority_resolution(scenario),
        domain_resolution=resolution,
        scope_profile=_scenario_scope_profile(scenario),
    )


def _legacy_scenario_family_declaration(
    scenario: Mapping[str, Any],
) -> tuple[tuple[str, ...], str]:
    """Keep a missing legacy family frontier distinct from an explicit empty one."""

    contract = scenario.get("expected_evidence_contract")
    if "expected_evidence_contract" not in scenario:
        return (), "not_supplied"
    if not isinstance(contract, Mapping):
        raise ScenarioFamilyDeclarationInputError(
            "family_contract_wrong_type", "expected_evidence_contract"
        )
    field = "admissible_data_source_families"
    if field not in contract:
        return (), "not_supplied"
    raw = contract[field]
    if isinstance(raw, str):
        values: tuple[object, ...] = (raw,)
    elif isinstance(raw, Sequence) and not isinstance(raw, bytes | bytearray):
        values = tuple(raw)
    else:
        raise ScenarioFamilyDeclarationInputError(
            "family_frontier_wrong_type", f"expected_evidence_contract.{field}"
        )
    families: list[str] = []
    for index, value in enumerate(values):
        if not isinstance(value, str) or not value.strip():
            raise ScenarioFamilyDeclarationInputError(
                "family_name_invalid", f"expected_evidence_contract.{field}[{index}]"
            )
        family = value.strip()
        if family not in families:
            families.append(family)
    if families:
        return tuple(families), "declared"
    return (), "explicit_empty"


def _scenario_scope_profile(
    scenario: Mapping[str, Any],
) -> _ScenarioScopeProfile | None:
    """Join every supplied scope and required-construct source without promotion."""

    source_profiles: list[tuple[str, object]] = []
    for key in _SCENARIO_PROFILE_TOP_LEVEL_ALIASES:
        if key in scenario:
            source_profiles.append((key, scenario[key]))
    context = scenario.get("context")
    if isinstance(context, Mapping):
        for key in _SCENARIO_PROFILE_CONTEXT_ALIASES:
            if key in context:
                source_profiles.append((f"context.{key}", context[key]))

    parsed = tuple(
        _parse_scenario_scope_profile(raw_profile, source=source)
        for source, raw_profile in source_profiles
    )
    direct_required = tuple(
        dict.fromkeys(
            construct
            for key in _SCENARIO_DIRECT_REQUIRED_CONSTRUCT_ALIASES
            if key in scenario
            for construct in _scenario_profile_construct_aliases(
                {key: scenario[key]},
                source="scenario",
                aliases=(key,),
                conflict_code="scenario_direct_construct_alias_conflict",
            )
        )
    )
    direct_proposals = (
        tuple(
            dict.fromkeys(
                construct
                for key in _SCENARIO_DIRECT_CANDIDATE_CONSTRUCT_ALIASES
                if key in scenario
                for construct in _scenario_profile_construct_aliases(
                    {key: scenario[key]},
                    source="scenario",
                    aliases=(key,),
                    conflict_code="scenario_candidate_proposal_alias_conflict",
                )
            )
        )
        if any(key in scenario for key in _SCENARIO_DIRECT_CANDIDATE_CONSTRUCT_ALIASES)
        else ()
    )

    if not parsed:
        required = direct_required
        proposals = direct_proposals
        if not required and not proposals:
            return None
        return _ScenarioScopeProfile(
            profile_id=_text(scenario.get("scenario_id")) or "scenario",
            required_constructs=required,
            candidate_construct_proposals=proposals,
        )

    primary = parsed[0]
    primary_scope = (
        primary.profile_id,
        primary.jurisdiction,
        primary.time_start,
        primary.time_end,
        primary.time_role,
        primary.granularity,
        primary.population,
        primary.entity_scope,
        primary.candidate_occurrence,
    )
    if any(
        (
            profile.profile_id,
            profile.jurisdiction,
            profile.time_start,
            profile.time_end,
            profile.time_role,
            profile.granularity,
            profile.population,
            profile.entity_scope,
            profile.candidate_occurrence,
        )
        != primary_scope
        for profile in parsed[1:]
    ):
        raise ScenarioScopeProfileInputError(
            "profile_source_alias_conflict",
            ",".join(source for source, _ in source_profiles),
        )
    return _ScenarioScopeProfile(
        profile_id=primary.profile_id,
        jurisdiction=primary.jurisdiction,
        time_start=primary.time_start,
        time_end=primary.time_end,
        time_role=primary.time_role,
        granularity=primary.granularity,
        population=primary.population,
        entity_scope=primary.entity_scope,
        candidate_occurrence=primary.candidate_occurrence,
        unrepresented_fields=tuple(
            sorted({field for profile in parsed for field in profile.unrepresented_fields})
        ),
        required_constructs=tuple(
            dict.fromkeys(
                construct
                for values in (
                    *(profile.required_constructs for profile in parsed),
                    direct_required,
                )
                for construct in values
            )
        ),
        candidate_construct_proposals=tuple(
            dict.fromkeys(
                proposal
                for values in (
                    *(profile.candidate_construct_proposals for profile in parsed),
                    direct_proposals,
                )
                for proposal in values
            )
        ),
    )


def _parse_scenario_scope_profile(
    raw_profile: object,
    *,
    source: str,
) -> _ScenarioScopeProfile:
    if not isinstance(raw_profile, Mapping):
        raise ScenarioScopeProfileInputError("profile_source_wrong_type", source)

    identity_values: list[tuple[str, str]] = []
    for key in ("profile_id", "profile_ref", "versioned_profile_id", "id", "name"):
        if key not in raw_profile:
            continue
        value = raw_profile[key]
        if not isinstance(value, str) or not value.strip():
            raise ScenarioScopeProfileInputError("profile_identity_invalid", f"{source}.{key}")
        identity_values.append((key, value.strip()))
    if not identity_values:
        raise ScenarioScopeProfileInputError("profile_identity_missing", source)
    profile_id = identity_values[0][1]
    if any(value != profile_id for _, value in identity_values[1:]):
        raise ScenarioScopeProfileInputError("profile_identity_alias_conflict", source)

    scope_value = raw_profile.get("scope", {})
    if "scope" in raw_profile and not isinstance(scope_value, Mapping):
        raise ScenarioScopeProfileInputError("profile_scope_wrong_type", f"{source}.scope")
    scope = scope_value if isinstance(scope_value, Mapping) else {}

    jurisdiction = _scenario_profile_text_alias(
        tuple(
            (path, mapping[key])
            for path, mapping in ((source, raw_profile), (f"{source}.scope", scope))
            for key in ("jurisdiction",)
            if key in mapping
        ),
        conflict_code="profile_jurisdiction_alias_conflict",
    )

    interval_sources: list[tuple[str, Mapping[str, Any]]] = []
    for path, mapping in ((source, raw_profile), (f"{source}.scope", scope)):
        for key in ("time_window", "temporal_interval"):
            if key not in mapping:
                continue
            interval = mapping[key]
            if not isinstance(interval, Mapping):
                raise ScenarioScopeProfileInputError("profile_interval_wrong_type", f"{path}.{key}")
            interval_sources.append((f"{path}.{key}", interval))

    start_values = [
        (f"{path}.{key}", mapping[key])
        for path, mapping in ((source, raw_profile), (f"{source}.scope", scope))
        for key in ("time_start", "start")
        if key in mapping
    ]
    start_values.extend(
        (f"{path}.{key}", interval[key])
        for path, interval in interval_sources
        for key in ("start", "from")
        if key in interval
    )
    time_start = _scenario_profile_text_alias(
        tuple(start_values),
        conflict_code="profile_time_start_alias_conflict",
    )

    end_values = [
        (f"{path}.{key}", mapping[key])
        for path, mapping in ((source, raw_profile), (f"{source}.scope", scope))
        for key in ("time_end", "end")
        if key in mapping
    ]
    end_values.extend(
        (f"{path}.{key}", interval[key])
        for path, interval in interval_sources
        for key in ("end", "to")
        if key in interval
    )
    time_end = _scenario_profile_text_alias(
        tuple(end_values),
        conflict_code="profile_time_end_alias_conflict",
    )
    time_role = _scenario_profile_text_alias(
        tuple(
            (f"{path}.time_role", mapping["time_role"])
            for path, mapping in ((source, raw_profile), (f"{source}.scope", scope))
            if "time_role" in mapping
        ),
        conflict_code="profile_time_role_alias_conflict",
    )
    if time_role is not None and time_role not in get_args(DataRequirementTimeRole):
        raise ScenarioScopeProfileInputError("profile_time_role_invalid", f"{source}.time_role")
    granularity = _scenario_profile_text_alias(
        tuple(
            (f"{path}.granularity", mapping["granularity"])
            for path, mapping in ((source, raw_profile), (f"{source}.scope", scope))
            if "granularity" in mapping
        ),
        conflict_code="profile_granularity_alias_conflict",
    )
    population = _scenario_profile_text_alias(
        tuple(
            (f"{path}.population", mapping["population"])
            for path, mapping in ((source, raw_profile), (f"{source}.scope", scope))
            if "population" in mapping
        ),
        conflict_code="profile_population_alias_conflict",
    )
    entity_scope = _scenario_profile_text_alias(
        tuple(
            (f"{path}.entity_scope", mapping["entity_scope"])
            for path, mapping in ((source, raw_profile), (f"{source}.scope", scope))
            if "entity_scope" in mapping
        ),
        conflict_code="profile_entity_scope_alias_conflict",
    )

    required_constructs = _scenario_profile_construct_aliases(
        raw_profile,
        source=source,
        aliases=_SCENARIO_PROFILE_REQUIRED_CONSTRUCT_ALIASES,
        conflict_code="profile_required_construct_alias_conflict",
    )
    candidate_construct_proposals = _scenario_profile_construct_aliases(
        raw_profile,
        source=source,
        aliases=_SCENARIO_PROFILE_CANDIDATE_CONSTRUCT_ALIASES,
        conflict_code="profile_candidate_construct_alias_conflict",
    )
    known_profile_fields = {
        "profile_id",
        "profile_ref",
        "versioned_profile_id",
        "id",
        "name",
        "scope",
        "jurisdiction",
        "time_window",
        "temporal_interval",
        "time_start",
        "start",
        "time_end",
        "end",
        "time_role",
        "granularity",
        "population",
        "entity_scope",
        "candidate_occurrence",
        *_SCENARIO_PROFILE_REQUIRED_CONSTRUCT_ALIASES,
        *_SCENARIO_PROFILE_CANDIDATE_CONSTRUCT_ALIASES,
    }
    unrepresented_fields = [
        f"{source}.{key}" for key in raw_profile if key not in known_profile_fields
    ]
    known_scope_fields = {
        "jurisdiction",
        "time_window",
        "temporal_interval",
        "time_start",
        "start",
        "time_end",
        "end",
        "time_role",
        "granularity",
        "population",
        "entity_scope",
    }
    unrepresented_fields.extend(
        f"{source}.scope.{key}" for key in scope if key not in known_scope_fields
    )
    for interval_path, interval in interval_sources:
        unrepresented_fields.extend(
            f"{interval_path}.{key}"
            for key in interval
            if key not in {"start", "from", "end", "to"}
        )
    candidate_occurrence = _candidate_scope_occurrence_from_profile(
        raw_profile.get("candidate_occurrence"),
        source=f"{source}.candidate_occurrence",
        profile_id=profile_id,
        jurisdiction=jurisdiction,
        time_start=time_start,
        time_end=time_end,
        time_role=time_role,
        granularity=granularity,
        population=population,
        entity_scope=entity_scope,
        required_constructs=required_constructs,
        candidate_construct_proposals=candidate_construct_proposals,
        unrepresented_fields=tuple(sorted(set(unrepresented_fields))),
    )
    return _ScenarioScopeProfile(
        profile_id=profile_id,
        jurisdiction=jurisdiction,
        time_start=time_start,
        time_end=time_end,
        time_role=time_role,
        granularity=granularity,
        population=population,
        entity_scope=entity_scope,
        unrepresented_fields=tuple(sorted(set(unrepresented_fields))),
        required_constructs=required_constructs,
        candidate_construct_proposals=candidate_construct_proposals,
        candidate_occurrence=candidate_occurrence,
    )


def _scenario_profile_text_alias(
    values: tuple[tuple[str, object], ...],
    *,
    conflict_code: str,
) -> str | None:
    normalized: list[tuple[str, str | None]] = []
    for path, value in values:
        if value is None:
            normalized.append((path, None))
        elif isinstance(value, str) and value.strip():
            normalized.append((path, value.strip()))
        else:
            raise ScenarioScopeProfileInputError("profile_text_invalid", path)
    if not normalized:
        return None
    first = normalized[0][1]
    if any(value != first for _, value in normalized[1:]):
        raise ScenarioScopeProfileInputError(
            conflict_code, ",".join(path for path, _ in normalized)
        )
    return first


def _scenario_profile_construct_aliases(
    raw_profile: Mapping[str, Any],
    *,
    source: str,
    aliases: tuple[str, ...],
    conflict_code: str,
) -> tuple[str, ...]:
    normalized: list[tuple[str, tuple[str, ...]]] = []
    for key in aliases:
        if key not in raw_profile:
            continue
        raw_value = raw_profile[key]
        if raw_value is None:
            raise ScenarioScopeProfileInputError("profile_constructs_wrong_type", f"{source}.{key}")
        elif isinstance(raw_value, str):
            values = (raw_value,)
        elif isinstance(raw_value, Sequence) and not isinstance(raw_value, bytes | bytearray):
            values = tuple(raw_value)
        else:
            raise ScenarioScopeProfileInputError("profile_constructs_wrong_type", f"{source}.{key}")
        refs: list[str] = []
        for value in values:
            if not isinstance(value, str) or not value.strip():
                raise ScenarioScopeProfileInputError("profile_construct_invalid", f"{source}.{key}")
            construct = value.strip().removeprefix("construct:")
            if not construct:
                raise ScenarioScopeProfileInputError("profile_construct_invalid", f"{source}.{key}")
            if construct not in refs:
                refs.append(construct)
        normalized.append((key, tuple(refs)))
    if not normalized:
        return ()
    first = normalized[0][1]
    if any(value != first for _, value in normalized[1:]):
        raise ScenarioScopeProfileInputError(
            conflict_code, f"{source}." + ",".join(key for key, _ in normalized)
        )
    return first


def _scenario_text(scenario: Mapping[str, Any]) -> str:
    supplied_text = _text(scenario.get("text")) or _text(scenario.get("request"))
    if supplied_text:
        return supplied_text
    context = scenario.get("context") if isinstance(scenario.get("context"), Mapping) else {}
    metadata = (
        scenario.get("scenario_evidence_contract")
        if isinstance(scenario.get("scenario_evidence_contract"), Mapping)
        else {}
    )
    expected = (
        scenario.get("expected_evidence_contract")
        if isinstance(scenario.get("expected_evidence_contract"), Mapping)
        else {}
    )
    parts = [
        scenario.get("title"),
        scenario.get("domain_hint"),
        *[_token_text(context.get(key)) for key in sorted(context) if key.startswith("query_")],
        context.get("policy_domain"),
        context.get("target_population"),
        context.get("country"),
        _token_text(metadata.get("authority_scope")),
        _token_text(metadata.get("instrument_type")),
        _token_text(metadata.get("beneficiary_class")),
        _token_text(expected.get("normative_fact_classes")),
        _token_text(expected.get("foundry_method_expectations")),
        _token_text(expected.get("conflict_checks")),
        _token_text(expected.get("unacceptable_recommendations")),
    ]
    return " ".join(_text(part) for part in parts if _text(part)) or "compile policy data needs"


def _token_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple, set)):
        return " ".join(_token_text(item) for item in value)
    return str(value).replace("_", " ").replace("-", " ")


def _scenario_pi_domain_context(
    scenario: Mapping[str, Any],
) -> tuple[_PIDomainResolution, Literal["candidate_unverified", "unparsed"], str] | None:
    context = scenario.get("context")
    if not isinstance(context, Mapping):
        return None
    keys = ("pi_domain_resolution", "pi_frame_status", "pi_source_sha256")
    if not any(key in context for key in keys):
        return None
    if not all(key in context for key in keys):
        raise ScenarioDomainInputError("pi_domain_context_incomplete", "context")
    raw_resolution = context["pi_domain_resolution"]
    if not isinstance(raw_resolution, Mapping):
        raise ScenarioDomainInputError(
            "pi_domain_resolution_wrong_type", "context.pi_domain_resolution"
        )
    try:
        resolution = _PIDomainResolution.model_validate(raw_resolution)
    except (TypeError, ValueError, ValidationError) as exc:
        raise ScenarioDomainInputError(
            "pi_domain_resolution_invalid", "context.pi_domain_resolution"
        ) from exc
    frame_status = context["pi_frame_status"]
    if frame_status not in ("candidate_unverified", "unparsed") or not isinstance(
        frame_status, str
    ):
        raise ScenarioDomainInputError("pi_frame_status_invalid", "context.pi_frame_status")
    if (frame_status == "unparsed") != (resolution.reason_code == "llm_frame_unparseable"):
        raise ScenarioDomainInputError("pi_frame_reason_mismatch", "context.pi_frame_status")
    if frame_status != "unparsed":
        candidate = resolution.llm_candidate
        if resolution.status == "contested":
            allowed_reasons = {"domain_candidates_disagree"}
        elif candidate is None:
            # The serialized PI output cannot distinguish a missing value
            # from a non-string value; neither is promoted to a domain.
            allowed_reasons = {"llm_domain_not_supplied", "llm_domain_invalid"}
        elif not candidate.strip():
            allowed_reasons = {"llm_domain_invalid"}
        elif candidate_domain_name(candidate) is None:
            allowed_reasons = {"llm_domain_unspecified"}
        else:
            allowed_reasons = {"domain_candidate_only"}
        if resolution.reason_code not in allowed_reasons:
            raise ScenarioDomainInputError(
                "pi_domain_reason_mismatch", "context.pi_domain_resolution.reason_code"
            )
    source_ref = context["pi_source_sha256"]
    if not isinstance(source_ref, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", source_ref) is None:
        raise ScenarioDomainInputError("pi_source_sha256_invalid", "context.pi_source_sha256")
    return resolution, frame_status, source_ref


def _problem_domain_for_scenario(scenario: Mapping[str, Any]) -> _ScenarioDomainResolution:
    """Resolve exact declared vocabulary, never content or an opaque identifier."""

    pi_context = _scenario_pi_domain_context(scenario)
    identity = None
    if "domain_identity" in scenario:
        raw_identity = scenario["domain_identity"]
        if not isinstance(raw_identity, Mapping):
            raise ScenarioDomainInputError("domain_identity_wrong_type", "domain_identity")
        try:
            identity = PolicyDomainIdentity.model_validate(raw_identity)
        except (TypeError, ValueError) as exc:
            raise ScenarioDomainInputError("domain_identity_invalid", "domain_identity") from exc
    if pi_context is not None:
        resolution, _, _ = pi_context
        raw_domain = scenario.get("domain")
        if not isinstance(raw_domain, str) or raw_domain.strip().casefold() != "custom":
            raise ScenarioDomainInputError("pi_domain_requires_custom_route", "domain")
        selected = select_candidate_domain(resolution.user_hint, resolution.llm_candidate)
        selected_name = None if selected.status == "unknown" else selected.name
        if (selected_name is None) != (identity is None) or (
            identity is not None and identity.name != selected_name
        ):
            raise ScenarioDomainInputError("pi_domain_identity_mismatch", "domain_identity")
        if identity is not None and (identity.namespace is not None or identity.labels):
            raise ScenarioDomainInputError(
                "pi_domain_identity_scope_not_in_frame", "domain_identity"
            )

    def spelling(value: str) -> tuple[str, ...]:
        return tuple(value.casefold().replace("-", " ").replace("_", " ").split())

    aliases = {
        spelling(token): domain for domain in ProblemDomain for token in (domain.name, domain.value)
    }
    # Explicit vocabulary aliases, not a token-presence or topic classifier.
    aliases.update(
        {
            ("health",): ProblemDomain.HEALTHCARE,
            ("health", "care"): ProblemDomain.HEALTHCARE,
            ("образование",): ProblemDomain.EDUCATION,
        }
    )
    raw_inputs: list[tuple[str, str]] = []
    resolutions: list[tuple[tuple[str, ...], ProblemDomain | None]] = []
    for key in ("domain", "domain_hint"):
        if key not in scenario:
            continue
        raw = scenario[key]
        if not isinstance(raw, str):
            raise ScenarioDomainInputError("domain_wrong_type", key)
        text = raw.value if isinstance(raw, ProblemDomain) else str(raw)
        token = spelling(text)
        if not token:
            raise ScenarioDomainInputError("domain_empty", key)
        raw_inputs.append((key, text))
        base_token = token[:-1] if token[-1] == "policy" else token
        resolutions.append((token, aliases.get(base_token)))
    if not resolutions:
        return _ScenarioDomainResolution(
            ProblemDomain.CUSTOM,
            (),
            "not_supplied",
            "domain_not_supplied",
            identity,
            *(pi_context or (None, None, None)),
        )
    first_token, first_domain = resolutions[0]
    if len(resolutions) == 2:
        second_token, second_domain = resolutions[1]
        compatible = (first_domain is not None and first_domain == second_domain) or (
            first_domain is None and second_domain is None and first_token == second_token
        )
        if not compatible:
            raise ScenarioDomainInputError("domain_alias_conflict", "domain_hint")
    return _ScenarioDomainResolution(
        first_domain or ProblemDomain.CUSTOM,
        tuple(raw_inputs),
        "resolved" if first_domain is not None else "unresolved",
        "domain_vocabulary_resolved" if first_domain is not None else "domain_vocabulary_unknown",
        identity,
        *(pi_context or (None, None, None)),
    )


def _scenario_authority_resolution(
    scenario: Mapping[str, Any],
) -> _ScenarioAuthorityResolution:
    """Resolve an explicit canonical grammar layer without topic or country inference."""

    context = scenario.get("context")
    if not isinstance(context, Mapping) or "authority_type" not in context:
        return _ScenarioAuthorityResolution(
            authority_type=None,
            source=None,
            status="not_established",
            reason_code="scenario_authority_type_not_supplied",
        )

    raw_value = context["authority_type"]
    if isinstance(raw_value, PolicyLayerLevel):
        authority_type = raw_value
        raw_spelling = raw_value.value
        raw_type = "PolicyLayerLevel"
    elif isinstance(raw_value, str):
        raw_spelling = raw_value
        raw_type = "str"
        try:
            authority_type = PolicyLayerLevel(raw_value)
        except ValueError:
            authority_type = None
    else:
        authority_type = None
        raw_spelling = None
        raw_type = type(raw_value).__name__

    if authority_type is None:
        return _ScenarioAuthorityResolution(
            authority_type=None,
            source="context.authority_type",
            status="not_established",
            reason_code="scenario_authority_type_invalid",
            raw_value=raw_spelling,
            raw_value_type=raw_type,
        )
    return _ScenarioAuthorityResolution(
        authority_type=authority_type,
        source="context.authority_type",
        status="resolved",
        reason_code="explicit_context_authority_type",
        raw_value=raw_spelling,
        raw_value_type=raw_type,
    )


def _authority_type_for_scenario(
    scenario: Mapping[str, Any],
) -> PolicyLayerLevel | None:
    """Return only the explicitly declared canonical context layer, if valid."""

    return _scenario_authority_resolution(scenario).authority_type


def _jurisdiction_for_geography(
    geography: str,
    *,
    scope_profile: _ScenarioScopeProfile | None = None,
) -> str | None:
    """Resolve jurisdiction only from an explicit named profile."""

    del geography
    return scope_profile.jurisdiction if scope_profile else None


def _family_derivation_label(family: str) -> str:
    return {
        "production_msme_panel": "population_predicate:msmes",
        "credit_program_registry": "instrument_or_delivery:credit",
        "regional_displacement_indicators": "scope_or_claim_text:displacement",
    }.get(family, "facet_claim_composition")


def _enum_value(value: object) -> str | None:
    text = _enum_text(value)
    return text or None


def _enum_text(value: object) -> str:
    if value is None:
        return ""
    enum_value = getattr(value, "value", value)
    return str(enum_value).strip()


def _text(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _text_tuple(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    raw_values = value if isinstance(value, (list, tuple, set)) else (value,)
    return tuple(dict.fromkeys(text for item in raw_values if (text := _text(item))))


def _slug(value: str) -> str:
    text = str(value or "").strip().casefold()
    chars = [char if char.isalnum() else "-" for char in text]
    slug = "-".join(part for part in "".join(chars).split("-") if part)
    return slug or "unknown"


__all__ = [
    "CandidateScopeOccurrence",
    "ClaimConstructDeclarationInputError",
    "DataRequirementCompiler",
    "ScenarioDomainInputError",
    "compile_data_requirements_for_scenario",
    "compiled_requirements_for_world_slot",
    "data_requirement_compilation_audit_surface",
    "parse_data_requirement_compilation_report",
    "verify_candidate_scope_occurrence_profile",
    "write_data_requirement_compilation_report",
]
