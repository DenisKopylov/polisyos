"""Canonical in-cycle N9 promotion sequence over real enforcement owners.

Owner breadcrumbs: promotion vocabulary and derivation traces live in
``polisyos.pdc._impl.gy_waist``; S6/S7/S8 posture gates live in
``polisyos.pdc._impl.layer2_design_search``; value/calibration/transport
receipts are emitted by N8 in ``runtime.quality.generation_cycle``; CG2 bind
promotability is resolved by ``runtime.quality.grounding_bind``. This module is
the single N6/N9 sequence over those owners, not a second champion or G4 engine.
"""

from __future__ import annotations

import ast
import copy
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from weakref import WeakKeyDictionary

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from polisyos.core import artifacts as core_artifacts
from polisyos.core import contracts as core_contracts
from polisyos.data_forge.read_api import catalog as catalog_api
from polisyos.fabric.retrieval.providers import RetrievalProviders  # noqa: TC001

if TYPE_CHECKING:
    from polisyos.core.contracts import ProtectedPromotionRequest
    from polisyos.runtime.quality.data_forge_binding import MeasurementRootExecutionBinding

# The former TC001-suppressed posture DTOs remain eager for Pydantic runtime resolution.
from polisyos.pdc import (
    GY_PROMOTION_SEQUENCE_SCHEMA_VERSION,
    PROMOTION_RISK_CONDITIONALITY_CAVEAT,
    ArtifactEnvelope,
    ArtifactRef,
    AuthorityBoundary,
    AuthorityDerivationTrace,
    EvidenceBasis,
    GyComparisonAdmission,
    GyComparisonOwnerRule,
    Layer2S6BlindSpotPostureInput,
    Layer2S7DelegationPostureInput,
    Layer2S8ValuePostureInput,
    PromotionFailClosedReason,
    PromotionGateId,
    PromotionObligationClass,
    PromotionObligationDraft,
    PromotionObligationRecord,
    PromotionObligationStatus,
    PromotionRiskSpendRecord,
    PromotionRiskSpendSummary,
    SearchTerminalKind,
    evaluate_s6_blind_spot_promotion_gate,
    evaluate_s7_mandate_delegation_promotion_gate,
    evaluate_s8_value_posture_promotion_gate,
    gy_content_hash,
    gy_recorded_content_hash,
    is_gy_declared_non_authority_block,
    promotion_obligation_instance_id,
)
from polisyos.runtime.quality.authority_reconciliation import (
    resolve_authority_diagnostic_event_ref,
)
from polisyos.runtime.quality.confidence_ledger import (
    DEFAULT_REGISTRY_RELATIVE_PATH,
    CertificateClassRoute,
    ConfidenceLedgerCheck,
    ConfidenceLedgerError,
    ConfidenceLedgerReceipt,
    ConfidenceLedgerRegistry,
    ConfidenceLedgerSession,
    ConfidenceRiskBudgetScope,
    N9PromotionCertificateProjection,
    N9PromotionLedgerRow,
    N9PromotionSemanticLedgerProjection,
    PredictableClaimSpec,
    PromotionCertificateOffer,
    _require_protected_execution_current,
    capture_loaded_deployment_identity,
    load_confidence_ledger_registry,
    project_n9_promotion_certificate,
    project_n9_promotion_semantic_ledger,
    recompute_confidence_owner_projection_hash,
    validate_confidence_ledger_receipt,
)
from polisyos.runtime.quality.credal_reference import (
    CREDAL_REFERENCE_LEGACY_SCHEMA_VERSION,
    CREDAL_REFERENCE_SCHEMA_VERSION,
    AdmissibleCompletion,
    CredalReference,
    CredalReferenceCatalogSourceProfile,
    CredalReferenceEdge,
    replace_reference_edge,
)
from polisyos.runtime.quality.credal_replay import (
    CredalReplayPages,
    persist_credal_replay_pages,
    requires_paged_credal_replay,
)
from polisyos.runtime.quality.epoch_validity_cascade import (
    PersistedPromotionOwnerQueryContext,
    _persist_model,
    _raw_hash,
    _read_model,
    _semantic_hash,
    promotion_candidate_summary_content_hash,
)
from polisyos.runtime.quality.generation_cycle import (
    CandidateSummary,
    DesignProblem,
    PromotionPortObservation,
    ValueGateReceipt,
)
from polisyos.runtime.quality.grounding_bind import (
    GroundingDecisionCertificate,
    GroundingPromotabilityResolution,
    resolve_grounding_decision_promotability,
    resolve_grounding_decision_promotability_for_contract_testing,
)
from polisyos.runtime.quality.grounding_relation import (
    GroundingRelationCertificate,
    GroundingRelationEngine,
)
from polisyos.runtime.quality.intervention_atom_binding import (
    InterventionAtomBinding,
)
from polisyos.runtime.quality.intervention_substrate import (
    InterventionLeverResolution,
    InterventionSubstrateBundle,
    resolve_intervention_lever,
)
from polisyos.runtime.quality.open_world_risk import (
    OpenWorldRiskArtifactResolver,
    OpenWorldRiskPromotionGate,
    OpenWorldRiskResolutionNonReceipt,
    PromotionRuntime,
    VerifiedOpenWorldRiskVector,
)
from polisyos.runtime.quality.promotion_permit import (
    N9ProtectedPromotionPermit,
    ProtectedPromotionHead,
    ProtectedPromotionRefusalError,
    _sign_n9_permit,
    read_promotion_selection,
)
from polisyos.runtime.quality.promotion_safety import (
    PROMOTION_SAFETY_REQUEST_SCHEMA,
    PROMOTION_SAFETY_REQUEST_TYPE,
    PROTECTED_PROMOTION_MODES,
    PromotionSafetyOwner,
    PromotionSafetyResolution,
    PromotionSafetyScope,
    PromotionSafetySourceTrust,
)
from polisyos.runtime.quality.world_model_record import WorldModelRecord

_PromotionEvidenceKind = Literal[
    "effective_independence",
    "measurement_root",
    "effect_obligation",
]
_PromotionEvidenceSourceKind = Literal[
    "polisyos.gy.n9_effective_independence_producer_record",
    "policyos.gy.measurement_root_payload",
    "polisyos.gy.n9_effect_obligation_producer_record",
]

PROMOTION_SEQUENCE_REF = (
    "polisyos.runtime.quality.promotion_sequence.run_canonical_promotion_sequence"
)
PROMOTION_STRANGLE_REF = (
    "polisyos.runtime.quality.promotion_sequence.LegacyPromotionStrangleReceipt"
)
CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION: Literal[
    "policyos.policy_design_case.layer3_gy.n9_promotion.v8"
] = "policyos.policy_design_case.layer3_gy.n9_promotion.v8"
CANONICAL_PROMOTION_OWNER_PROJECTION_SCHEMA_VERSION: Literal[
    "policyos.policy_design_case.layer3_gy.n9_owner_projection.v4"
] = "policyos.policy_design_case.layer3_gy.n9_owner_projection.v4"
_LEGACY_PROMOTION_OWNER_PROJECTION_V3_SCHEMA_VERSION: Literal[
    "policyos.policy_design_case.layer3_gy.n9_owner_projection.v3"
] = "policyos.policy_design_case.layer3_gy.n9_owner_projection.v3"
_LEGACY_PROMOTION_OWNER_PROJECTION_SCHEMA_VERSION: Literal[
    "policyos.policy_design_case.layer3_gy.n9_owner_projection.v1"
] = "policyos.policy_design_case.layer3_gy.n9_owner_projection.v1"
_LEGACY_PROMOTION_OWNER_PROJECTION_V2_SCHEMA_VERSION: Literal[
    "policyos.policy_design_case.layer3_gy.n9_owner_projection.v2"
] = "policyos.policy_design_case.layer3_gy.n9_owner_projection.v2"
_SELF_PROMOTION_ROOTS = frozenset(
    {
        "llm_candidate",
        "llm_critic",
        "llm_drafter",
        "surrogate_score",
        "evidence_count",
        "candidate_supplied",
    }
)
_ALLOWED_POLICY_PROMOTION_CALLERS = frozenset(
    {
        "src/polisyos/scientist/nodes/builtins/decide/run_policy_promotion.py",
    }
)
_G4_PROMOTION_RECORDS_PATH = Path(
    "architecture/policy_design_case/layer3_g4_promotion_records.json"
)
_VERIFICATION_NON_PROMOTABLE_REASON = "verification_only_replay"
_PROMOTION_OBLIGATION_SCOPE_RULE_VERSION = (
    "polisyos.policy_design_case.layer3_gy.n9_obligation_scope.v4"
)
_PROMOTION_CLASS_GATE_SOURCE_RULE_VERSION = (
    "polisyos.policy_design_case.layer3_gy.n9_class_gate_source.v1"
)
_PROMOTION_EVIDENCE_BRIDGE_SCHEMA_VERSION: Literal[
    "policyos.policy_design_case.layer3_gy.n9_evidence_bridge.v4"
] = "policyos.policy_design_case.layer3_gy.n9_evidence_bridge.v4"
_LEGACY_PROMOTION_EVIDENCE_BRIDGE_SCHEMA_VERSION: Literal[
    "policyos.policy_design_case.layer3_gy.n9_evidence_bridge.v1"
] = "policyos.policy_design_case.layer3_gy.n9_evidence_bridge.v1"
_PROMOTION_EVIDENCE_BRIDGE_KIND = "polisyos.gy.n9_promotion_evidence_bridge"
_N9_EVIDENCE_SOURCE_INPUT_ROLE = "n9_promotion_evidence_source"
_EFFECTIVE_INDEPENDENCE_SOURCE_KIND: Literal[
    "polisyos.gy.n9_effective_independence_producer_record"
] = "polisyos.gy.n9_effective_independence_producer_record"
_MEASUREMENT_ROOT_SOURCE_KIND: Literal["policyos.gy.measurement_root_payload"] = (
    "policyos.gy.measurement_root_payload"
)
_EFFECT_OBLIGATION_SOURCE_KIND: Literal["polisyos.gy.n9_effect_obligation_producer_record"] = (
    "polisyos.gy.n9_effect_obligation_producer_record"
)
_EFFECT_OBLIGATION_V1_SCHEMA_VERSION = (
    "policyos.policy_design_case.layer3_gy.n9_effect_obligation_source.v1"
)
_EFFECT_OBLIGATION_V2_SCHEMA_VERSION = (
    "policyos.policy_design_case.layer3_gy.n9_effect_obligation_source.v2"
)
_EFFECT_OBLIGATION_SOURCE_SCHEMA_VERSION: Literal[
    "policyos.policy_design_case.layer3_gy.n9_effect_obligation_source.v3"
] = "policyos.policy_design_case.layer3_gy.n9_effect_obligation_source.v3"
_MEASUREMENT_ROOT_SCHEMA_VERSION = "policyos.gy.fabric_measurement_root.v2"
_LEGACY_MEASUREMENT_ROOT_SCHEMA_VERSION = "policyos.policy_design_case.layer3_gy_loop.v1"
_PROMOTION_EVIDENCE_VERIFIER_KIND = "polisyos.gy.n9_promotion_evidence_verifier"
_PROMOTION_EVIDENCE_VERIFIER_BYTES = b"polisyos.n9-promotion-evidence.verifier.v3\n"
_EFFECTIVE_INDEPENDENCE_BRIDGE_TYPE = "N9EffectiveIndependenceBridge"
_MEASUREMENT_ROOT_BRIDGE_TYPE = "N9MeasurementRootBridge"
_EFFECT_OBLIGATION_BRIDGE_TYPE = "N9EffectObligationBridge"
_EFFECTIVE_INDEPENDENCE_OWNER_REF = (
    "polisyos.evidence.portfolio.effective_independence_graph.build_effective_independence_graph"
)
_MEASUREMENT_ROOT_OWNER_REF = (
    "polisyos.runtime.quality.data_forge_binding.MeasurementRootProducer.produce_from_fabric_fetch"
)
_EFFECT_OBLIGATION_OWNER_REF = (
    "polisyos.runtime.quality.promotion_sequence."
    "N9PromotionEvidenceBridgeRepository.persist_effect_obligation"
)
_INTERVENTION_ATOM_OWNER_REF = "runtime.quality.intervention_substrate"


@dataclass(frozen=True)
class _CG2OwnerPromotabilityAttempt:
    resolution: GroundingPromotabilityResolution | None
    owner_ref: str
    error: str | None = None


class _StrictModel(BaseModel):
    """Strict immutable base for N9 runtime DTOs."""

    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)


class _CredalCompletionReplayRecord(_StrictModel):
    """JSON-safe replay shape for one admissible reference completion."""

    completion_kind: Literal[
        "fixed",
        "alternative",
        "may_exist",
        "may_not_exist",
        "partial",
        "excluded",
    ]
    value: dict[str, Any] = Field(default_factory=dict)
    reason: str = ""

    @classmethod
    def from_completion(cls, completion: AdmissibleCompletion) -> _CredalCompletionReplayRecord:
        return cls.model_validate(completion.to_payload())

    def to_completion(self) -> AdmissibleCompletion:
        return AdmissibleCompletion(
            completion_kind=self.completion_kind,
            value=self.value,
            reason=self.reason,
        )


class _CredalEdgeReplayRecord(_StrictModel):
    """JSON-safe replay shape for one content-addressed reference edge."""

    modality: str = Field(min_length=1)
    edge_id: str = Field(min_length=1)
    status: Literal["confirmed", "contested", "incomplete", "deprecated", "out_of_scope"]
    admissible_completions: tuple[_CredalCompletionReplayRecord, ...]
    provenance: dict[str, Any] = Field(default_factory=dict)
    unit: str | None = None
    scale: str | None = None
    content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")

    @classmethod
    def from_edge(cls, edge: CredalReferenceEdge) -> _CredalEdgeReplayRecord:
        return cls.model_validate(edge.to_payload())

    def to_edge(self) -> CredalReferenceEdge:
        edge = CredalReferenceEdge(
            modality=self.modality,
            edge_id=self.edge_id,
            status=self.status,
            admissible_completions=tuple(
                item.to_completion() for item in self.admissible_completions
            ),
            provenance=self.provenance,
            unit=self.unit,
            scale=self.scale,
            content_hash=self.content_hash,
        )
        if edge.with_content_hash().content_hash != edge.content_hash:
            raise ValueError("effect_credal_reference_edge_hash_mismatch")
        return edge


class _CredalReferenceReplayRecord(_StrictModel):
    """Exact, JSON-safe CredalReference inputs retained for CG1 replay."""

    schema_version: str = Field(min_length=1)
    reference_epoch: str = Field(min_length=1)
    reference_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    as_of: str = Field(min_length=1)
    component_versions: dict[str, str]
    essential_edges: tuple[_CredalEdgeReplayRecord, ...]
    data_forge_catalog_source_profile: CredalReferenceCatalogSourceProfile | None = None

    @model_validator(mode="after")
    def _validate_catalog_source_epoch(self) -> _CredalReferenceReplayRecord:
        profile = self.data_forge_catalog_source_profile
        component_hash = self.component_versions.get("DATA_FORGE_CATALOG_SOURCE_PROFILE")
        if self.schema_version == CREDAL_REFERENCE_SCHEMA_VERSION:
            if profile is None or component_hash != profile.content_hash:
                raise ValueError("effect_credal_reference_catalog_source_profile_missing")
        elif self.schema_version in {
            "policyos.runtime.grounding_credal_reference.v1",
            CREDAL_REFERENCE_LEGACY_SCHEMA_VERSION,
        }:
            if profile is not None or component_hash is not None:
                raise ValueError("historical_credal_reference_catalog_profile_not_allowed")
        else:
            raise ValueError("effect_credal_reference_schema_not_supported")
        return self

    @model_serializer(mode="wrap")
    def _serialize_catalog_source_epoch(
        self,
        handler: SerializerFunctionWrapHandler,
    ) -> dict[str, Any]:
        payload = handler(self)
        if self.data_forge_catalog_source_profile is None:
            payload.pop("data_forge_catalog_source_profile", None)
        return payload

    @classmethod
    def from_reference(cls, reference: CredalReference) -> _CredalReferenceReplayRecord:
        """Capture a complete reference in canonical hash order for deterministic replay.

        The existing record contract retains every edge as a tuple, so this snapshot
        is still proportional to the reference size. The canonical owner iterator
        lets disk-backed references supply that order from SQLite without building a
        second full edge list in this consumer.
        """
        return cls(
            schema_version=reference.schema_version,
            reference_epoch=reference.reference_epoch,
            reference_hash=reference.reference_hash,
            as_of=reference.as_of,
            component_versions=dict(reference.component_versions),
            essential_edges=tuple(
                _CredalEdgeReplayRecord.from_edge(edge)
                for edge in reference.iter_edges_sorted(order_by="content_hash")
            ),
            data_forge_catalog_source_profile=reference.data_forge_catalog_source_profile,
        )

    def to_reference(self) -> CredalReference:
        edges = tuple(item.to_edge() for item in self.essential_edges)
        edge_index = {item.key: item for item in edges}
        if not edges or len(edge_index) != len(edges):
            raise ValueError("effect_credal_reference_edge_denominator_invalid")
        reference = CredalReference(
            schema_version=self.schema_version,
            reference_epoch=self.reference_epoch,
            reference_hash=self.reference_hash,
            as_of=self.as_of,
            component_versions=self.component_versions,
            essential_edges=edge_index,
            data_forge_catalog_source_profile=self.data_forge_catalog_source_profile,
        )
        if replace_reference_edge(reference, edges[0]) != reference:
            raise ValueError("effect_credal_reference_hash_mismatch")
        return reference


class N9DesignProblemBinding(_StrictModel):
    """Narrow owner binding from one real design problem into N9 and N11."""

    design_problem_id: str = Field(..., min_length=1)
    problem_content_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    model_spec_ref: str | None = None
    problem_schema_version: str = Field(..., min_length=1)

    @classmethod
    def from_problem(cls, problem: DesignProblem) -> N9DesignProblemBinding:
        """Derive the binding from the complete typed problem owner."""

        return cls(
            design_problem_id=problem.design_problem_id,
            problem_content_hash=gy_content_hash(problem.model_dump(mode="json")),
            model_spec_ref=problem.model_spec_ref,
            problem_schema_version=problem.schema_version,
        )


class _EffectiveIndependenceProducerRecord(_StrictModel):
    """Persist the exact inputs and output of the real independence producer."""

    schema_version: Literal[
        "policyos.policy_design_case.layer3_gy.n9_effective_independence_source.v1",
        "policyos.policy_design_case.layer3_gy.n9_effective_independence_source.v2",
    ] = "policyos.policy_design_case.layer3_gy.n9_effective_independence_source.v2"
    synthetic: Literal[True] | None = None
    evidence_lines: tuple[dict[str, Any], ...]
    portfolio_designs: tuple[dict[str, Any], ...]
    graph_id: str = Field(min_length=1)
    producer_execution_started_at: str | None = None
    feature_flags: dict[str, bool] = Field(default_factory=dict)
    graded_independence_config: dict[str, Any] | None = None
    rare_domain_context: dict[str, Any] | None = None
    graph: dict[str, Any]

    @model_validator(mode="after")
    def _validate_marker_epoch(self) -> _EffectiveIndependenceProducerRecord:
        _validate_evidence_source_epoch(self)
        return self

    @model_serializer(mode="wrap")
    def _serialize_marker_epoch(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return _evidence_source_epoch_payload(handler(self), self.schema_version)


class _EffectObligationProducerRecord(_StrictModel):
    """Exact replay inputs and outcome for the RACE O_effect producer."""

    schema_version: Literal[
        "policyos.policy_design_case.layer3_gy.n9_effect_obligation_source.v1",
        "policyos.policy_design_case.layer3_gy.n9_effect_obligation_source.v2",
        "policyos.policy_design_case.layer3_gy.n9_effect_obligation_source.v3",
    ] = _EFFECT_OBLIGATION_V2_SCHEMA_VERSION
    synthetic: Literal[True] | None = None
    intervention_atom: InterventionAtomBinding
    intervention_substrate: InterventionSubstrateBundle
    world_model_record: WorldModelRecord
    operator_kind: str = Field(min_length=1)
    parameter_value: float | int | str | bool
    proposal: dict[str, Any]
    proposal_id: str = Field(min_length=1)
    declared_estimand: str | None = None
    causal_mechanism_ref: str | None = None
    credal_reference: _CredalReferenceReplayRecord | CredalReplayPages
    l6_resolution: InterventionLeverResolution
    grounding_relation: GroundingRelationCertificate
    disposition: Literal["established", "blocked"]
    limitation_code: str = Field(min_length=1)

    @field_validator("credal_reference", mode="before")
    @classmethod
    def _decode_paged_reference(cls, value: object) -> object:
        if isinstance(value, dict) and "replay_schema" in value:
            return CredalReplayPages.from_payload(value)
        return value

    @model_validator(mode="after")
    def _validate_marker_epoch(self) -> _EffectObligationProducerRecord:
        _validate_evidence_source_epoch(self)
        if self.schema_version == _EFFECT_OBLIGATION_SOURCE_SCHEMA_VERSION:
            if type(self.credal_reference) is not CredalReplayPages:
                raise ValueError("effect_credal_reference_pages_required")
        elif type(self.credal_reference) is not _CredalReferenceReplayRecord:
            raise ValueError("historical_effect_credal_reference_pages_not_allowed")
        return self

    @model_serializer(mode="wrap")
    def _serialize_marker_epoch(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return _evidence_source_epoch_payload(handler(self), self.schema_version)


def _validate_evidence_source_epoch(
    source: _EffectiveIndependenceProducerRecord | _EffectObligationProducerRecord,
) -> None:
    if source.schema_version.endswith(".v1") and "synthetic" in source.model_fields_set:
        raise ValueError("historical_evidence_source_cannot_be_restamped")


def _evidence_source_epoch_payload(payload: dict[str, Any], schema_version: str) -> dict[str, Any]:
    if schema_version.endswith(".v1"):
        payload.pop("synthetic", None)
    return payload


def _synthetic_evidence_payload(*values: object) -> Literal[True] | None:
    """Carry any marked ancestry across the complete owned emission payload."""
    pending = list(values)
    marked = False
    while pending:
        item = pending.pop()
        if isinstance(item, BaseModel):
            pending.append(item.model_dump(mode="json"))
        elif isinstance(item, Mapping):
            if "synthetic" in item:
                value = item["synthetic"]
                if value is not None and type(value) is not bool:
                    raise ValueError("promotion_evidence_synthetic_marker_invalid")
                marked = marked or value is True
            pending.extend(item.values())
        elif isinstance(item, (tuple, list)):
            pending.extend(item)
    return True if marked else None


class _LegacyN9PromotionEvidenceBridgeRecordV1(_StrictModel):
    """Exact pre-EFFECT evidence bridge retained solely for history reads."""

    schema_version: Literal["policyos.policy_design_case.layer3_gy.n9_evidence_bridge.v1"] = (
        _LEGACY_PROMOTION_EVIDENCE_BRIDGE_SCHEMA_VERSION
    )
    evidence_kind: Literal["effective_independence", "measurement_root"]
    candidate_id: str = Field(min_length=1)
    candidate_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    design_problem_binding: N9DesignProblemBinding
    source_owner_ref: str = Field(min_length=1)
    source_artifact_id: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    source_artifact_kind: Literal[
        "polisyos.gy.n9_effective_independence_producer_record",
        "policyos.gy.measurement_root_payload",
    ]
    source_semantic_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    source_schema_ref: str = Field(min_length=1)
    source_root_ref: ArtifactRef | None = None
    disposition: Literal["established", "blocked"]
    limitation_code: str = Field(min_length=1)
    verifier_provenance_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class N9PromotionEvidenceBridgeRecord(_StrictModel):
    """Current candidate/problem binding from a real producer artifact into N9."""

    schema_version: Literal[
        "policyos.policy_design_case.layer3_gy.n9_evidence_bridge.v2",
        "policyos.policy_design_case.layer3_gy.n9_evidence_bridge.v3",
        "policyos.policy_design_case.layer3_gy.n9_evidence_bridge.v4",
    ] = _PROMOTION_EVIDENCE_BRIDGE_SCHEMA_VERSION
    evidence_kind: _PromotionEvidenceKind
    candidate_id: str = Field(min_length=1)
    candidate_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    design_problem_binding: N9DesignProblemBinding
    source_owner_ref: str = Field(min_length=1)
    source_artifact_id: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    source_artifact_kind: _PromotionEvidenceSourceKind
    source_semantic_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    source_schema_ref: str = Field(min_length=1)
    source_root_ref: ArtifactRef | None = None
    disposition: Literal["established", "blocked"]
    limitation_code: str = Field(min_length=1)
    verifier_provenance_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    verifier_provenance_manifest_profile_sha256: str | None = Field(
        default=None, exclude_if=lambda value: value is None, pattern=r"^sha256:[0-9a-f]{64}$"
    )

    synthetic: Literal[True] | None = None
    source_disposition: Literal["established", "blocked"] | None = None
    source_limitation_code: str | None = None

    @model_validator(mode="after")
    def _validate_source_authority_projection(self) -> N9PromotionEvidenceBridgeRecord:
        fields = {"synthetic", "source_disposition", "source_limitation_code"}
        if self.schema_version.endswith(".v4"):
            if self.verifier_provenance_manifest_profile_sha256 is None:
                raise ValueError("evidence_bridge_verifier_profile_missing")
        elif "verifier_provenance_manifest_profile_sha256" in self.model_fields_set:
            raise ValueError("historical_evidence_bridge_cannot_be_restamped")
        if self.schema_version.endswith(".v2"):
            if fields & self.model_fields_set:
                raise ValueError("historical_evidence_bridge_cannot_be_restamped")
        elif self.source_disposition is None or not self.source_limitation_code:
            raise ValueError("evidence_bridge_source_outcome_missing")
        elif self.synthetic is True and (
            self.disposition != "blocked"
            or self.limitation_code != "synthetic_evidence_cannot_grant_authority"
        ):
            raise ValueError("synthetic_evidence_bridge_cannot_grant_authority")
        return self

    @model_serializer(mode="wrap")
    def _serialize_bridge_epoch(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        payload = handler(self)
        if self.schema_version.endswith(".v2"):
            for field in ("synthetic", "source_disposition", "source_limitation_code"):
                payload.pop(field, None)
        return payload


class _LegacyN9PromotionEvidenceBridgeRecordV2(N9PromotionEvidenceBridgeRecord):
    """Exact catalog-only bridge epoch retained without current admission."""

    schema_version: Literal["policyos.policy_design_case.layer3_gy.n9_evidence_bridge.v2"] = (
        "policyos.policy_design_case.layer3_gy.n9_evidence_bridge.v2"
    )


def parse_n9_promotion_evidence_bridge_history(
    value: Mapping[str, object],
) -> N9PromotionEvidenceBridgeRecord | _LegacyN9PromotionEvidenceBridgeRecordV1:
    """Read declared bridge epochs without invoking current authority admission."""

    schema = value.get("schema_version")
    if schema in {
        _PROMOTION_EVIDENCE_BRIDGE_SCHEMA_VERSION,
        "policyos.policy_design_case.layer3_gy.n9_evidence_bridge.v3",
    }:
        return N9PromotionEvidenceBridgeRecord.model_validate(value)
    if schema == "policyos.policy_design_case.layer3_gy.n9_evidence_bridge.v2":
        return _LegacyN9PromotionEvidenceBridgeRecordV2.model_validate(value)
    if schema == _LEGACY_PROMOTION_EVIDENCE_BRIDGE_SCHEMA_VERSION:
        return _LegacyN9PromotionEvidenceBridgeRecordV1.model_validate(value)
    raise ValueError("promotion_evidence_history_schema_invalid")


class N9PromotionEvidenceResolution(_StrictModel):
    """Independently resolved predicate result consumed by obligation owners."""

    evidence_kind: _PromotionEvidenceKind
    status: Literal["established", "refused", "not_established"]
    owner_ref: str = Field(min_length=1)
    limitation_code: str = Field(min_length=1)
    evidence_refs: tuple[str, ...] = ()
    predicate_class: Literal["independently_reconciled", "not_established"]


class _EffectiveIndependenceWriterInput(_StrictModel):
    """Producer inputs accepted only by the N9 evidence writer boundary."""

    evidence_lines: tuple[dict[str, Any], ...]
    portfolio_designs: tuple[dict[str, Any], ...]
    graph_id: str = Field(min_length=1)
    producer_execution_started_at: str | None = None
    feature_flags: dict[str, bool] = Field(default_factory=dict)
    graded_independence_config: dict[str, Any] | None = None
    rare_domain_context: dict[str, Any] | None = None


class _MeasurementRootWriterInput(_StrictModel):
    """Real MeasurementRoot envelope accepted by the N9 writer boundary."""

    envelope: ArtifactEnvelope


class N9PromotionEvidenceSourceSelection(_StrictModel):
    """Deployment-selected producer inputs for one exact candidate and problem."""

    design_problem_binding: N9DesignProblemBinding
    candidate_id: str = Field(min_length=1)
    candidate_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    candidate_summary_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    effective_independence: _EffectiveIndependenceWriterInput | None = None
    measurement_root: _MeasurementRootWriterInput | None = None
    promotion_safety_source_refs: tuple[str, ...] = ()
    g4_governed_promotion_ref: str | None = None


class N9PromotionEvidenceSourceResolution(_StrictModel):
    """Auditable selection result; selection itself grants no evidence authority."""

    schema_version: Literal["policyos.runtime.n9_evidence_source_resolution.v1"] = (
        "policyos.runtime.n9_evidence_source_resolution.v1"
    )
    authority_purpose: Literal["candidate_producer_input_selection_only"] = (
        "candidate_producer_input_selection_only"
    )
    status: Literal["selected", "unresolved_by_construction"]
    limitation_code: str
    inputs_read: tuple[str, ...]
    unresolved_by_construction: tuple[str, ...]
    selected_configuration_hash: str | None = None
    selection: N9PromotionEvidenceSourceSelection | None = Field(default=None, exclude=True)


@dataclass(frozen=True)
class N9PromotionEvidenceSource:
    """Exact configured input selector; canonical producers still decide admissibility."""

    selections: tuple[N9PromotionEvidenceSourceSelection, ...] = ()
    measurement_catalog: catalog_api.DatasetCatalogGraph | None = None
    measurement_providers: RetrievalProviders | None = None
    _selection_json: tuple[str, ...] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if type(self.selections) is not tuple or any(
            type(row) is not N9PromotionEvidenceSourceSelection for row in self.selections
        ):
            raise TypeError("promotion_evidence_source_selection_must_be_typed")
        object.__setattr__(
            self, "_selection_json", tuple(row.model_dump_json() for row in self.selections)
        )

    def resolve(
        self,
        candidate_summary: CandidateSummary,
        problem: DesignProblem,
    ) -> N9PromotionEvidenceSourceResolution:
        """Inspect the complete configured set and refuse missing or ambiguous identity."""

        binding = N9DesignProblemBinding.from_problem(problem)
        inputs = [
            "candidate_summary@" + promotion_candidate_summary_content_hash(candidate_summary),
            "design_problem@" + binding.problem_content_hash,
        ]
        matches: list[tuple[N9PromotionEvidenceSourceSelection, str]] = []
        for row_json in self._selection_json:
            row = N9PromotionEvidenceSourceSelection.model_validate_json(row_json)
            content_hash = gy_content_hash(row.model_dump(mode="json"))
            inputs.append("configured_promotion_evidence_selection@" + content_hash)
            if (
                row.design_problem_binding == binding
                and row.candidate_id == candidate_summary.candidate_id
                and row.candidate_content_hash == candidate_summary.content_hash
                and row.candidate_summary_content_hash
                == promotion_candidate_summary_content_hash(candidate_summary)
            ):
                matches.append((row, content_hash))
        selected = matches[0] if len(matches) == 1 else None
        code = (
            "promotion_evidence_source_selected"
            if selected is not None
            else "promotion_evidence_source_unconfigured"
            if not self._selection_json
            else "promotion_evidence_source_ambiguous"
            if len(matches) > 1
            else "promotion_evidence_source_identity_mismatch"
        )
        return N9PromotionEvidenceSourceResolution(
            status="selected" if selected is not None else "unresolved_by_construction",
            limitation_code=code,
            inputs_read=tuple(inputs),
            unresolved_by_construction=(
                "external_evidence_outside_configured_selection",
                "promotion_authority_not_established_by_source_selection",
                "s6_s7_s8_independently_verified_posture_admission",
            ),
            selected_configuration_hash=selected[1] if selected is not None else None,
            selection=selected[0] if selected is not None else None,
        )

    def context_for(
        self,
        *,
        candidate_summary: CandidateSummary,
        problem: DesignProblem,
        store: core_artifacts.ArtifactStore,
    ) -> Mapping[str, Any]:
        """Persist the selector boundary and pass only typed inputs to existing writers."""

        resolution = self.resolve(candidate_summary, problem)
        ref, semantic_hash, _ = _persist_model(
            store=store,
            value=resolution,
            kind="runtime.n9_evidence_source_resolution",
            selected_profile=False,
        )
        context: dict[str, Any] = {
            "producer_root_refs": (
                ArtifactRef(
                    artifact_id=str(ref.artifact_id),
                    artifact_type="N9PromotionEvidenceSourceResolution",
                    content_hash=semantic_hash,
                    schema_ref=resolution.schema_version,
                    uri=f"cas://{ref.artifact_id}",
                    version="v1",
                ),
            )
        }
        selection = resolution.selection
        if selection is not None:
            if selection.effective_independence is not None:
                context["effective_independence_writer_input"] = selection.effective_independence
            if selection.measurement_root is not None:
                context["measurement_root_writer_input"] = selection.measurement_root
            context["promotion_safety_source_refs"] = selection.promotion_safety_source_refs
            context["g4_governed_promotion_ref"] = selection.g4_governed_promotion_ref
        return context


class _EffectObligationWriterInput(_StrictModel):
    """Owner inputs accepted only by the RACE O_effect producer boundary."""

    intervention_atom: InterventionAtomBinding
    intervention_substrate: InterventionSubstrateBundle
    world_model_record: WorldModelRecord
    operator_kind: str = Field(min_length=1)
    parameter_value: float | int | str | bool
    proposal: dict[str, Any]
    proposal_id: str = Field(min_length=1)
    declared_estimand: str | None = None
    causal_mechanism_ref: str | None = None


class N9PromotionEvidenceBridgeRepository:
    """Persist and independently replay N9 producer bindings from exact CAS bytes."""

    def __init__(
        self,
        *,
        store: core_artifacts.ArtifactStore,
        measurement_catalog: catalog_api.DatasetCatalogGraph | None = None,
        measurement_providers: RetrievalProviders | None = None,
        promotion_safety_source_trust: PromotionSafetySourceTrust | None = None,
        signature_verifier: core_artifacts.SignatureVerifyingArtifactStore | None = None,
        execution_scope_binding: MeasurementRootExecutionBinding | None = None,
    ) -> None:
        self._store = store
        self._promotion_safety = PromotionSafetyOwner(
            store=store,
            trust=promotion_safety_source_trust,
            signature_verifier=signature_verifier,
        )
        self._measurement_catalog = measurement_catalog
        self._measurement_providers = measurement_providers
        self._execution_scope_binding = execution_scope_binding

    def persist_promotion_safety_request(
        self,
        *,
        promotion_input: CanonicalPromotionInput,
        source_refs: tuple[str, ...] = (),
        source_input_error: str | None = None,
    ) -> ArtifactRef:
        """Persist the protected-purpose request without assigning promotion authority."""
        ref = self._promotion_safety.produce(
            scope=_promotion_safety_scope(promotion_input),
            source_refs=source_refs,
            source_input_error=source_input_error,
        )
        identity = str(ref.artifact_id)
        return ArtifactRef(
            artifact_id=identity,
            artifact_type=PROMOTION_SAFETY_REQUEST_TYPE,
            version="v1",
            content_hash=identity,
            schema_ref=PROMOTION_SAFETY_REQUEST_SCHEMA,
            uri=identity,
        )

    def resolve_promotion_safety(
        self, *, promotion_input: CanonicalPromotionInput
    ) -> PromotionSafetyResolution | None:
        """Consume only the exact candidate's independently replayed request."""
        receipt = promotion_input.value_receipt
        if receipt is None or receipt.evaluation_mode not in PROTECTED_PROMOTION_MODES:
            return None
        refs = tuple(
            ref
            for ref in promotion_input.producer_root_refs
            if ref.artifact_type == PROMOTION_SAFETY_REQUEST_TYPE
        )
        if not refs:
            return None
        if len(refs) != 1:
            return PromotionSafetyResolution(limitation_code="promotion_safety_request_duplicate")
        ref = refs[0]
        if (
            ref.artifact_id != ref.uri
            or ref.content_hash != ref.uri
            or ref.schema_ref != PROMOTION_SAFETY_REQUEST_SCHEMA
            or ref.version != "v1"
        ):
            return PromotionSafetyResolution(
                limitation_code="promotion_safety_request_ref_mismatch"
            )
        return self._promotion_safety.resolve(
            request_ref=ref.uri, scope=_promotion_safety_scope(promotion_input)
        )

    def persist_effective_independence(
        self,
        *,
        promotion_input: CanonicalPromotionInput,
        evidence_lines: Sequence[Mapping[str, Any]],
        portfolio_designs: Sequence[Mapping[str, Any]],
        graph_id: str,
        producer_execution_started_at: str | None = None,
        feature_flags: Mapping[str, bool] | None = None,
        graded_independence_config: Mapping[str, Any] | None = None,
        rare_domain_context: Mapping[str, Any] | None = None,
    ) -> ArtifactRef:
        """Invoke, persist, and candidate-bind the real independence calculus."""

        from polisyos.evidence import build_effective_independence_graph

        normalized_lines = tuple(dict(item) for item in evidence_lines)
        normalized_designs = tuple(dict(item) for item in portfolio_designs)
        normalized_flags = dict(feature_flags or {})
        normalized_config = (
            dict(graded_independence_config) if graded_independence_config is not None else None
        )
        normalized_scarcity = dict(rare_domain_context) if rare_domain_context is not None else None
        graph = build_effective_independence_graph(
            normalized_lines,
            portfolio_designs=normalized_designs,
            graph_id=graph_id,
            producer_execution_started_at=producer_execution_started_at,
            feature_flags=normalized_flags,
            graded_independence_config=normalized_config,
            rare_domain_context=normalized_scarcity,
        )
        producer_record = _EffectiveIndependenceProducerRecord(
            evidence_lines=normalized_lines,
            portfolio_designs=normalized_designs,
            graph_id=graph_id,
            producer_execution_started_at=producer_execution_started_at,
            feature_flags=normalized_flags,
            graded_independence_config=normalized_config,
            rare_domain_context=normalized_scarcity,
            graph=graph,
        )
        producer_record = producer_record.model_copy(
            update={"synthetic": _synthetic_evidence_payload(producer_record, promotion_input)}
        )
        source_ref, source_semantic_hash, _raw = _persist_model(
            store=self._store,
            value=producer_record,
            kind=_EFFECTIVE_INDEPENDENCE_SOURCE_KIND,
            selected_profile=True,
        )
        disposition, limitation = _effective_independence_disposition(graph)
        return self._persist_bridge(
            promotion_input=promotion_input,
            evidence_kind="effective_independence",
            source_owner_ref=_EFFECTIVE_INDEPENDENCE_OWNER_REF,
            source_ref=source_ref,
            source_artifact_kind=_EFFECTIVE_INDEPENDENCE_SOURCE_KIND,
            source_semantic_hash=source_semantic_hash,
            source_schema_ref=str(graph["schema_version"]),
            source_root_ref=None,
            disposition=disposition,
            limitation_code=limitation,
        )

    def persist_measurement_root(
        self,
        *,
        promotion_input: CanonicalPromotionInput,
        envelope: ArtifactEnvelope,
    ) -> ArtifactRef:
        """Resolve a real MeasurementRoot envelope before binding it to N9."""
        from polisyos.core.artifacts import load_core_json_artifact

        if envelope.payload_manifest_profile_sha256 is None:
            raise ValueError("measurement_root_selected_profile_missing")
        source_ref = core_artifacts.ArtifactRef(
            artifact_id=core_artifacts.ArtifactID(envelope.payload_ref),
            kind=_MEASUREMENT_ROOT_SOURCE_KIND,
            media_type="application/json",
            manifest_profile_sha256=envelope.payload_manifest_profile_sha256,
        )
        resolved_envelope = self._resolve_measurement_envelope(source_ref)
        if envelope != resolved_envelope:
            raise ValueError("measurement_root_envelope_binding_invalid")
        root = resolved_envelope.producer_roots[0]
        payload = load_core_json_artifact(self._store, source_ref)
        problem = DesignProblem.model_validate(payload["design_problem"])
        if N9DesignProblemBinding.from_problem(problem) != promotion_input.design_problem_binding:
            raise ValueError("measurement_root_design_problem_binding_mismatch")
        return self._persist_bridge(
            promotion_input=promotion_input,
            evidence_kind="measurement_root",
            source_owner_ref=_MEASUREMENT_ROOT_OWNER_REF,
            source_ref=source_ref,
            source_artifact_kind=_MEASUREMENT_ROOT_SOURCE_KIND,
            source_semantic_hash=gy_content_hash(payload),
            source_schema_ref=envelope.payload_schema_ref,
            source_root_ref=root,
            disposition="established",
            limitation_code="measurement_root_established",
        )

    def persist_effect_obligation(
        self,
        *,
        promotion_input: CanonicalPromotionInput,
        intervention_atom: InterventionAtomBinding,
        intervention_substrate: InterventionSubstrateBundle,
        world_model_record: WorldModelRecord,
        operator_kind: str,
        parameter_value: float | int | str | bool,
        proposal: Mapping[str, Any],
        proposal_id: str,
        declared_estimand: str | None,
        causal_mechanism_ref: str | None,
    ) -> ArtifactRef:
        """Produce and bind a replayable RACE O_effect decision."""

        reference = promotion_input.credal_reference
        if not isinstance(reference, CredalReference):
            raise ValueError("effect_credal_reference_full_record_required")
        normalized_proposal = json.loads(json.dumps(dict(proposal), sort_keys=True))
        if not isinstance(normalized_proposal, dict):
            raise TypeError("effect_proposal_payload_invalid")
        l6_resolution = resolve_intervention_lever(
            intervention_substrate,
            operator_kind=operator_kind,
            parameter_value=parameter_value,
            world_model_record=world_model_record,
        )
        if not isinstance(l6_resolution, InterventionLeverResolution):
            raise ValueError("effect_intervention_owner_binding_refused")
        grounding_relation = GroundingRelationEngine(reference).certificate_for(
            normalized_proposal,
            proposal_id=proposal_id,
        )
        disposition, limitation = _effect_obligation_disposition(
            intervention_atom=intervention_atom,
            l6_resolution=l6_resolution,
            grounding_relation=grounding_relation,
            grounding_decision=promotion_input.grounding_decision_certificate,
            cg2_attempt=_resolve_cg2_owner_promotability(promotion_input),
            allow_contract_testing_bind=_effect_contract_lane(promotion_input),
            proposal=normalized_proposal,
            declared_estimand=declared_estimand,
            causal_mechanism_ref=causal_mechanism_ref,
        )
        paged_reference = requires_paged_credal_replay(reference)
        credal_replay: _CredalReferenceReplayRecord | CredalReplayPages = (
            persist_credal_replay_pages(reference, self._store)
            if paged_reference
            else _CredalReferenceReplayRecord.from_reference(reference)
        )
        source = _EffectObligationProducerRecord(
            schema_version=(
                _EFFECT_OBLIGATION_SOURCE_SCHEMA_VERSION
                if paged_reference
                else _EFFECT_OBLIGATION_V2_SCHEMA_VERSION
            ),
            intervention_atom=intervention_atom,
            intervention_substrate=intervention_substrate,
            world_model_record=world_model_record,
            operator_kind=operator_kind,
            parameter_value=parameter_value,
            proposal=normalized_proposal,
            proposal_id=proposal_id,
            declared_estimand=declared_estimand,
            causal_mechanism_ref=causal_mechanism_ref,
            credal_reference=credal_replay,
            l6_resolution=l6_resolution,
            grounding_relation=grounding_relation,
            disposition=disposition,
            limitation_code=limitation,
        )
        source = source.model_copy(
            update={"synthetic": _synthetic_evidence_payload(source, promotion_input)}
        )
        source_ref, source_semantic_hash, _raw = _persist_model(
            store=self._store,
            value=source,
            kind=_EFFECT_OBLIGATION_SOURCE_KIND,
            inputs=(credal_replay.input_refs() if paged_reference else None),
            selected_profile=True,
        )
        return self._persist_bridge(
            promotion_input=promotion_input,
            evidence_kind="effect_obligation",
            source_owner_ref=_EFFECT_OBLIGATION_OWNER_REF,
            source_ref=source_ref,
            source_artifact_kind=_EFFECT_OBLIGATION_SOURCE_KIND,
            source_semantic_hash=source_semantic_hash,
            source_schema_ref=source.schema_version,
            source_root_ref=None,
            disposition=disposition,
            limitation_code=limitation,
        )

    def resolve(
        self,
        *,
        bridge_ref: ArtifactRef,
        promotion_input: CanonicalPromotionInput,
        evidence_kind: _PromotionEvidenceKind,
    ) -> N9PromotionEvidenceResolution:
        """Read one evidence bridge, exposing only its verified projection."""

        resolution, _reference = self.resolve_with_credal_reference(
            bridge_ref=bridge_ref,
            promotion_input=promotion_input,
            evidence_kind=evidence_kind,
        )
        return resolution

    def resolve_with_credal_reference(
        self,
        *,
        bridge_ref: ArtifactRef,
        promotion_input: CanonicalPromotionInput,
        evidence_kind: _PromotionEvidenceKind,
    ) -> tuple[N9PromotionEvidenceResolution, CredalReference | None]:
        """Resolve a bridge and return K_ref only from its bound effect record."""

        owner_ref = _promotion_evidence_owner_ref(evidence_kind)
        resolved_reference: CredalReference | None = None
        try:
            expected_type = _promotion_evidence_bridge_type(evidence_kind)
            if (
                bridge_ref.artifact_type != expected_type
                or (bridge_ref.schema_ref, bridge_ref.version)
                not in {
                    (_PROMOTION_EVIDENCE_BRIDGE_SCHEMA_VERSION, "v4"),
                    ("policyos.policy_design_case.layer3_gy.n9_evidence_bridge.v3", "v3"),
                }
                or bridge_ref.uri != f"cas://{bridge_ref.artifact_id}"
                or bridge_ref.manifest_profile_sha256 is None
            ):
                raise ValueError("promotion_evidence_bridge_ref_invalid")
            core_ref = core_artifacts.ArtifactRef(
                artifact_id=core_artifacts.ArtifactID(bridge_ref.artifact_id),
                kind=_PROMOTION_EVIDENCE_BRIDGE_KIND,
                media_type="application/vnd.polisyos.chronology+json",
                manifest_profile_sha256=bridge_ref.manifest_profile_sha256,
            )
            # The owner writes exactly one selected source edge. Preflight that
            # shape before reading; bind its id to the typed payload below.
            source_inputs = self._store.get_manifest(core_ref).inputs
            if (
                source_inputs is None
                or len(source_inputs) != 1
                or source_inputs[0].role != _N9_EVIDENCE_SOURCE_INPUT_ROLE
                or source_inputs[0].manifest_profile_sha256 is None
            ):
                raise ValueError("promotion_evidence_source_lineage_invalid")
            record = _read_model(
                store=self._store,
                ref=core_ref,
                model=N9PromotionEvidenceBridgeRecord,
                kind=_PROMOTION_EVIDENCE_BRIDGE_KIND,
                input_closure=core_contracts.epoch._ExactManifestInputClosure((source_inputs[0],)),
            )
            if not isinstance(record, N9PromotionEvidenceBridgeRecord):
                raise TypeError("promotion_evidence_bridge_model_invalid")
            if (
                bridge_ref.content_hash != gy_content_hash(record.model_dump(mode="json"))
                or record.schema_version != bridge_ref.schema_ref
                or record.evidence_kind != evidence_kind
                or record.candidate_id != promotion_input.candidate_summary.candidate_id
                or record.candidate_content_hash != promotion_input.candidate_summary.content_hash
                or record.design_problem_binding != promotion_input.design_problem_binding
                or record.source_owner_ref != owner_ref
                or record.verifier_provenance_ref != _raw_hash(_PROMOTION_EVIDENCE_VERIFIER_BYTES)
                or not self._verifier_provenance_is_exact(
                    record.verifier_provenance_ref,
                    record.verifier_provenance_manifest_profile_sha256,
                )
            ):
                raise ValueError("promotion_evidence_bridge_binding_invalid")
            source_ref = self._source_ref_from_bridge_manifest(core_ref, record)
            if evidence_kind == "effective_independence":
                disposition, limitation, source_refs = self._resolve_independence_record(
                    record, source_ref=source_ref
                )
            elif evidence_kind == "measurement_root":
                disposition, limitation, source_refs = self._resolve_measurement_record(
                    record, source_ref=source_ref
                )
            else:
                disposition, limitation, source_refs, resolved_reference = (
                    self._resolve_effect_record(
                        record, promotion_input=promotion_input, source_ref=source_ref
                    )
                )
            if (
                record.source_disposition != disposition
                or record.source_limitation_code != limitation
            ):
                raise ValueError("promotion_evidence_bridge_disposition_drift")
            synthetic = self._source_synthetic_provenance(
                source_ref, promotion_input=promotion_input
            )
            if record.synthetic is not synthetic:
                raise ValueError("promotion_evidence_bridge_synthetic_provenance_drift")
            if synthetic is True:
                disposition, limitation = "blocked", "synthetic_evidence_cannot_grant_authority"
            if record.disposition != disposition or record.limitation_code != limitation:
                raise ValueError("promotion_evidence_bridge_authority_projection_drift")
            return (
                N9PromotionEvidenceResolution(
                    evidence_kind=evidence_kind,
                    status="established" if disposition == "established" else "refused",
                    owner_ref=owner_ref,
                    limitation_code=limitation,
                    evidence_refs=tuple(dict.fromkeys((bridge_ref.artifact_id, *source_refs))),
                    predicate_class="independently_reconciled",
                ),
                resolved_reference,
            )
        except (KeyError, OSError, TypeError, ValueError):
            return (
                N9PromotionEvidenceResolution(
                    evidence_kind=evidence_kind,
                    status="not_established",
                    owner_ref=owner_ref,
                    limitation_code=f"{evidence_kind}_evidence_not_established",
                    predicate_class="not_established",
                ),
                None,
            )

    def _persist_bridge(
        self,
        *,
        promotion_input: CanonicalPromotionInput,
        evidence_kind: _PromotionEvidenceKind,
        source_owner_ref: str,
        source_ref: core_artifacts.ArtifactRef,
        source_artifact_kind: _PromotionEvidenceSourceKind,
        source_semantic_hash: str,
        source_schema_ref: str,
        source_root_ref: ArtifactRef | None,
        disposition: Literal["established", "blocked"],
        limitation_code: str,
    ) -> ArtifactRef:
        expected_media_type = (
            "application/json"
            if source_artifact_kind == _MEASUREMENT_ROOT_SOURCE_KIND
            else "application/vnd.polisyos.chronology+json"
        )
        if (
            source_ref.kind != source_artifact_kind
            or source_ref.media_type != expected_media_type
            or source_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("promotion_evidence_source_selector_invalid")
        source_artifact_id = str(source_ref.artifact_id)
        synthetic = self._source_synthetic_provenance(source_ref, promotion_input=promotion_input)
        # Write only when producing a bridge, under the caller's active owner scope.
        # Construction and replay must never claim a tenant's immutable artifact.
        verifier_ref = self._store.put_bytes(
            _PROMOTION_EVIDENCE_VERIFIER_BYTES,
            core_artifacts.ArtifactWriteOptions(
                kind=_PROMOTION_EVIDENCE_VERIFIER_KIND,
                media_type="text/plain",
            ),
            return_selected_profile=True,
        )
        if verifier_ref.manifest_profile_sha256 is None:
            raise ValueError("promotion_evidence_verifier_selected_profile_missing")
        record = N9PromotionEvidenceBridgeRecord(
            evidence_kind=evidence_kind,
            candidate_id=promotion_input.candidate_summary.candidate_id,
            candidate_content_hash=promotion_input.candidate_summary.content_hash,
            design_problem_binding=promotion_input.design_problem_binding,
            source_owner_ref=source_owner_ref,
            source_artifact_id=source_artifact_id,
            source_artifact_kind=source_artifact_kind,
            source_semantic_hash=source_semantic_hash,
            source_schema_ref=source_schema_ref,
            source_root_ref=source_root_ref,
            synthetic=synthetic,
            source_disposition=disposition,
            source_limitation_code=limitation_code,
            disposition="blocked" if synthetic is True else disposition,
            limitation_code=(
                "synthetic_evidence_cannot_grant_authority"
                if synthetic is True
                else limitation_code
            ),
            verifier_provenance_ref=str(verifier_ref.artifact_id),
            verifier_provenance_manifest_profile_sha256=verifier_ref.manifest_profile_sha256,
        )
        ref, _semantic, _raw = _persist_model(
            store=self._store,
            value=record,
            kind=_PROMOTION_EVIDENCE_BRIDGE_KIND,
            inputs=[
                core_artifacts.input_ref_from_artifact_ref(
                    source_ref, role=_N9_EVIDENCE_SOURCE_INPUT_ROLE
                )
            ],
            selected_profile=True,
        )
        artifact_type = _promotion_evidence_bridge_type(evidence_kind)
        return ArtifactRef(
            artifact_id=str(ref.artifact_id),
            artifact_type=artifact_type,
            content_hash=gy_content_hash(record.model_dump(mode="json")),
            schema_ref=_PROMOTION_EVIDENCE_BRIDGE_SCHEMA_VERSION,
            uri=f"cas://{ref.artifact_id}",
            version="v4",
            manifest_profile_sha256=ref.manifest_profile_sha256,
        )

    def _source_ref_from_bridge_manifest(
        self,
        bridge_ref: core_artifacts.ArtifactRef,
        record: N9PromotionEvidenceBridgeRecord,
    ) -> core_artifacts.ArtifactRef:
        """Resolve the one producer-selected source view declared by this bridge."""
        inputs = self._store.get_manifest(bridge_ref).inputs
        if inputs is None or len(inputs) != 1:
            raise ValueError("promotion_evidence_source_lineage_cardinality_invalid")
        source_input = inputs[0]
        if (
            source_input.role != _N9_EVIDENCE_SOURCE_INPUT_ROLE
            or str(source_input.artifact_id) != record.source_artifact_id
            or source_input.manifest_profile_sha256 is None
        ):
            raise ValueError("promotion_evidence_source_lineage_invalid")
        media = (
            "application/json"
            if record.source_artifact_kind == _MEASUREMENT_ROOT_SOURCE_KIND
            else "application/vnd.polisyos.chronology+json"
        )
        source_ref = core_artifacts.ArtifactRef(
            artifact_id=source_input.artifact_id,
            kind=record.source_artifact_kind,
            media_type=media,
            manifest_profile_sha256=source_input.manifest_profile_sha256,
        )
        if record.source_artifact_kind in {
            _EFFECTIVE_INDEPENDENCE_SOURCE_KIND,
            _EFFECT_OBLIGATION_SOURCE_KIND,
        }:
            source_manifest = self._store.get_manifest(source_ref)
            effect_pages_required = (
                record.source_artifact_kind == _EFFECT_OBLIGATION_SOURCE_KIND
                and record.source_schema_ref == _EFFECT_OBLIGATION_SOURCE_SCHEMA_VERSION
            )
            selected_inputs_valid = (
                isinstance(source_manifest.inputs, list)
                and bool(source_manifest.inputs)
                and all(
                    item.role == "credal_replay_page" and item.manifest_profile_sha256 is not None
                    for item in source_manifest.inputs
                )
                and len({str(item.artifact_id) for item in source_manifest.inputs})
                == len(source_manifest.inputs)
                if effect_pages_required
                else source_manifest.inputs == []
            )
            if (
                not selected_inputs_valid
                or source_manifest.producer is not None
                or source_manifest.env is not None
                or source_manifest.governance is not None
                or source_manifest.tenant_context is not None
                or source_manifest.same_input_closure is not None
                or source_manifest.authority is not None
                or source_manifest.warnings != []
                or source_manifest.integrity.optional is not None
            ):
                raise ValueError("promotion_evidence_source_manifest_profile_invalid")
        return source_ref

    def _source_synthetic_provenance(
        self, source_ref: core_artifacts.ArtifactRef, *, promotion_input: CanonicalPromotionInput
    ) -> Literal[True] | None:
        """Recompute marked ancestry from actual source bytes and their bound candidate.

        An absent marker is retained as unknown, never asserted to establish a
        real source. Existing evidence owners still decide the source outcome.
        """
        from polisyos.core.artifacts import load_core_json_artifact

        if source_ref.manifest_profile_sha256 is None:
            raise ValueError("promotion_evidence_source_selector_missing")
        raw = self._store.get_bytes(source_ref)
        if _raw_hash(raw) != str(source_ref.artifact_id) or not self._store.verify(source_ref).ok:
            raise ValueError("promotion_evidence_source_content_mismatch")
        return _synthetic_evidence_payload(
            load_core_json_artifact(self._store, source_ref, raw_payload_bytes=raw),
            promotion_input,
        )

    def _resolve_independence_record(
        self, record: N9PromotionEvidenceBridgeRecord, *, source_ref: core_artifacts.ArtifactRef
    ) -> tuple[Literal["established", "blocked"], str, tuple[str, ...]]:
        from polisyos.evidence import (
            build_effective_independence_graph,
            validate_effective_independence_graph_record,
        )

        if (
            record.source_artifact_kind != _EFFECTIVE_INDEPENDENCE_SOURCE_KIND
            or record.source_root_ref is not None
        ):
            raise ValueError("effective_independence_bridge_source_invalid")
        if source_ref.kind != _EFFECTIVE_INDEPENDENCE_SOURCE_KIND:
            raise ValueError("effective_independence_bridge_source_invalid")
        source = _read_model(
            store=self._store,
            ref=source_ref,
            model=_EffectiveIndependenceProducerRecord,
            kind=_EFFECTIVE_INDEPENDENCE_SOURCE_KIND,
        )
        if not isinstance(source, _EffectiveIndependenceProducerRecord):
            raise TypeError("effective_independence_source_model_invalid")
        if (
            _semantic_hash(_EFFECTIVE_INDEPENDENCE_SOURCE_KIND, source)
            != record.source_semantic_hash
            or source.graph.get("schema_version") != record.source_schema_ref
        ):
            raise ValueError("effective_independence_source_binding_invalid")
        recomputed = build_effective_independence_graph(
            source.evidence_lines,
            portfolio_designs=source.portfolio_designs,
            graph_id=source.graph_id,
            producer_execution_started_at=source.producer_execution_started_at,
            feature_flags=source.feature_flags,
            graded_independence_config=source.graded_independence_config,
            rare_domain_context=source.rare_domain_context,
        )
        if validate_effective_independence_graph_record(source.graph) != recomputed:
            raise ValueError("effective_independence_source_recomputation_mismatch")
        disposition, limitation = _effective_independence_disposition(recomputed)
        return (
            disposition,
            limitation,
            (
                record.source_artifact_id,
                str(recomputed["graph_id"]),
            ),
        )

    def _resolve_measurement_record(
        self, record: N9PromotionEvidenceBridgeRecord, *, source_ref: core_artifacts.ArtifactRef
    ) -> tuple[Literal["established", "blocked"], str, tuple[str, ...]]:
        if (
            record.source_artifact_kind != _MEASUREMENT_ROOT_SOURCE_KIND
            or record.source_root_ref is None
        ):
            raise ValueError("measurement_root_bridge_source_invalid")
        if source_ref.kind != _MEASUREMENT_ROOT_SOURCE_KIND:
            raise ValueError("measurement_root_bridge_source_invalid")
        payload, root = self._resolve_measurement_source(
            source_ref=source_ref, source_root_ref=record.source_root_ref
        )
        if (
            gy_content_hash(payload) != record.source_semantic_hash
            or root.schema_ref != record.source_schema_ref
            or N9DesignProblemBinding.from_problem(
                DesignProblem.model_validate(payload["design_problem"])
            )
            != record.design_problem_binding
        ):
            raise ValueError("measurement_root_source_binding_invalid")
        return (
            "established",
            "measurement_root_established",
            (
                record.source_artifact_id,
                root.content_hash,
                *(
                    payload[name]["artifact_id"]
                    for name in ("fetch_receipt_ref", "payload_ref", "catalog_binding_ref")
                ),
            ),
        )

    def _resolve_effect_record(
        self,
        record: N9PromotionEvidenceBridgeRecord,
        *,
        promotion_input: CanonicalPromotionInput,
        source_ref: core_artifacts.ArtifactRef,
    ) -> tuple[Literal["established", "blocked"], str, tuple[str, ...], CredalReference]:
        if (
            record.source_artifact_kind != _EFFECT_OBLIGATION_SOURCE_KIND
            or record.source_root_ref is not None
            or record.source_schema_ref
            not in {
                _EFFECT_OBLIGATION_V1_SCHEMA_VERSION,
                _EFFECT_OBLIGATION_V2_SCHEMA_VERSION,
                _EFFECT_OBLIGATION_SOURCE_SCHEMA_VERSION,
            }
        ):
            raise ValueError("effect_obligation_bridge_source_invalid")
        if source_ref.kind != _EFFECT_OBLIGATION_SOURCE_KIND:
            raise ValueError("effect_obligation_bridge_source_invalid")
        source_manifest = self._store.get_manifest(source_ref)
        if source_manifest.inputs is None:
            raise ValueError("effect_obligation_source_manifest_inputs_missing")
        source = self._read_effect_obligation_source(source_ref, source_manifest)
        if source.schema_version != record.source_schema_ref:
            raise ValueError("effect_obligation_source_schema_mismatch")
        if _semantic_hash(_EFFECT_OBLIGATION_SOURCE_KIND, source) != record.source_semantic_hash:
            raise ValueError("effect_obligation_source_binding_invalid")
        promotion_reference = promotion_input.credal_reference
        if promotion_reference is None:
            raise ValueError("effect_credal_reference_missing")
        reference = (
            source.credal_reference.to_reference(self._store)
            if isinstance(source.credal_reference, CredalReplayPages)
            else source.credal_reference.to_reference()
        )
        if (
            reference.schema_version != promotion_reference.schema_version
            or reference.reference_epoch != promotion_reference.reference_epoch
            or reference.reference_hash != promotion_reference.reference_hash
            or reference.as_of != promotion_reference.as_of
        ):
            raise ValueError("effect_credal_reference_binding_mismatch")
        l6_resolution = resolve_intervention_lever(
            source.intervention_substrate,
            operator_kind=source.operator_kind,
            parameter_value=source.parameter_value,
            world_model_record=source.world_model_record,
        )
        if not isinstance(l6_resolution, InterventionLeverResolution):
            raise ValueError("effect_intervention_owner_binding_refused")
        grounding_relation = GroundingRelationEngine(reference).certificate_for(
            source.proposal,
            proposal_id=source.proposal_id,
        )
        if l6_resolution != source.l6_resolution or grounding_relation != source.grounding_relation:
            raise ValueError("effect_obligation_source_recomputation_mismatch")
        disposition, limitation = _effect_obligation_disposition(
            intervention_atom=source.intervention_atom,
            l6_resolution=l6_resolution,
            grounding_relation=grounding_relation,
            grounding_decision=promotion_input.grounding_decision_certificate,
            cg2_attempt=_resolve_cg2_owner_promotability(
                promotion_input.model_copy(update={"credal_reference": reference})
            ),
            allow_contract_testing_bind=_effect_contract_lane(promotion_input),
            proposal=source.proposal,
            declared_estimand=source.declared_estimand,
            causal_mechanism_ref=source.causal_mechanism_ref,
        )
        return (
            disposition,
            limitation,
            (
                record.source_artifact_id,
                source.intervention_atom.content_hash,
                l6_resolution.content_hash,
                grounding_relation.content_hash,
            ),
            reference,
        )

    def _read_effect_obligation_source(
        self,
        source_ref: core_artifacts.ArtifactRef,
        source_manifest: core_artifacts.ArtifactManifest,
    ) -> _EffectObligationProducerRecord:
        """Reopen the selected chronology view before checking its semantic page inputs."""
        if source_ref.manifest_profile_sha256 is None or source_manifest.inputs is None:
            raise ValueError("effect_obligation_source_manifest_inputs_missing")
        source = _read_model(
            store=self._store,
            ref=source_ref,
            model=_EffectObligationProducerRecord,  # type: ignore[arg-type]
            kind=_EFFECT_OBLIGATION_SOURCE_KIND,
            input_closure=core_contracts.epoch._ExactManifestInputClosure(
                tuple(source_manifest.inputs)
            ),
        )
        if not isinstance(source, _EffectObligationProducerRecord):
            raise TypeError("effect_obligation_source_model_invalid")
        expected = (
            list(source.credal_reference.input_refs())
            if isinstance(source.credal_reference, CredalReplayPages)
            else []
        )
        if source_manifest.inputs != expected:
            raise ValueError("effect_credal_reference_page_input_binding_mismatch")
        return source

    def _resolve_measurement_envelope(
        self, source_ref: core_artifacts.ArtifactRef
    ) -> ArtifactEnvelope:
        from polisyos.runtime.quality.data_forge_binding import resolve_fabric_measurement_root

        if not isinstance(self._measurement_catalog, catalog_api.DatasetCatalogGraph):
            raise ValueError("measurement_root_catalog_not_established")
        if source_ref.manifest_profile_sha256 is None:
            raise ValueError("measurement_root_selected_profile_missing")
        return resolve_fabric_measurement_root(
            store=self._store,
            source_artifact_id=str(source_ref.artifact_id),
            manifest_profile_sha256=source_ref.manifest_profile_sha256,
            catalog=self._measurement_catalog,
            providers=self._measurement_providers,
            execution_scope_binding=self._execution_scope_binding,
        )

    def _resolve_measurement_source(
        self,
        *,
        source_ref: core_artifacts.ArtifactRef,
        source_root_ref: ArtifactRef | None,
    ) -> tuple[dict[str, Any], ArtifactRef]:
        from polisyos.core.artifacts import load_core_json_artifact

        envelope = self._resolve_measurement_envelope(source_ref)
        if (
            envelope.producer_roots != [source_root_ref]
            or envelope.payload_manifest_profile_sha256 != source_ref.manifest_profile_sha256
        ):
            raise ValueError("measurement_root_source_projection_mismatch")
        payload = load_core_json_artifact(self._store, source_ref)
        return payload, envelope.producer_roots[0]

    def _resolve_measurement_source_v1_history(
        self,
        *,
        source_artifact_id: str,
        source_root_ref: ArtifactRef | None,
    ) -> tuple[dict[str, Any], ArtifactRef]:
        from polisyos.core.artifacts import load_core_json_artifact

        if source_root_ref is None or source_root_ref.artifact_type != "MeasurementRoot":
            raise ValueError("measurement_root_source_ref_missing")
        artifact_id = core_artifacts.ArtifactID(source_artifact_id)
        report = self._store.verify(artifact_id)
        raw = self._store.get_bytes(artifact_id)
        manifest = self._store.get_manifest(artifact_id)
        producer = manifest.producer
        schema = manifest.artifact_schema
        canon = manifest.canon
        tenant = manifest.tenant_context
        closure = manifest.same_input_closure
        authority = manifest.authority
        if (
            not report.ok
            or _raw_hash(raw) != source_artifact_id
            or manifest.artifact_id != artifact_id
            or manifest.kind != _MEASUREMENT_ROOT_SOURCE_KIND
            or manifest.media_type != "application/json"
            or manifest.byte_size != len(raw)
            or schema
            != core_artifacts.SchemaInfo(
                name=_LEGACY_MEASUREMENT_ROOT_SCHEMA_VERSION,
                version="v1",
            )
            or canon != core_artifacts.CanonInfo(forbid_floats=False)
            or manifest.inputs != []
            or producer is None
            or producer.component
            != "polisyos.runtime.quality.data_forge_binding.MeasurementRootProducer"
            or producer.version != "1.0.0"
            or producer.git is not None
            or manifest.env is not None
            or manifest.governance is not None
            or tenant is None
            or tenant.tenant_id != "policyos-system"
            or tenant.cell_id is not None
            or closure is None
            or closure.status != "closed"
            or closure.tenant_id != "policyos-system"
            or closure.cell_id is not None
            or closure.evidence_input_refs != ()
            or authority is None
            or authority.payload_sha256 != artifact_id.hex
            or authority.manifest_ref != f"cas-manifest://{artifact_id}"
            or manifest.integrity.sha256 != artifact_id.hex
            or manifest.integrity.optional is not None
            or manifest.warnings != []
        ):
            raise ValueError("measurement_root_source_manifest_invalid")
        linked_refs = (
            core_artifacts.resolve_authority_envelope_ref(self._store, authority),
            resolve_authority_diagnostic_event_ref(self._store, authority),
        )
        for linked_ref in linked_refs:
            linked_id = (
                linked_ref.artifact_id
                if isinstance(linked_ref, core_artifacts.ArtifactRef)
                else linked_ref
            )
            linked_ref_value = str(linked_id)
            linked_raw = self._store.get_bytes(linked_ref)
            linked_report = self._store.verify(linked_ref)
            linked_manifest = self._store.get_manifest(linked_ref)
            if (
                not linked_report.ok
                or _raw_hash(linked_raw) != linked_ref_value
                or linked_manifest.artifact_id != linked_id
                or linked_manifest.byte_size != len(linked_raw)
                or linked_manifest.integrity.sha256 != linked_id.hex
            ):
                raise ValueError("measurement_root_authority_linkage_invalid")
        payload = load_core_json_artifact(
            self._store,
            source_root_ref,
            raw_payload_bytes=raw,
            manifest_profile_sha256=core_artifacts.artifact_manifest_profile_sha256(manifest),
        )
        if not isinstance(payload, dict):
            raise TypeError("measurement_root_payload_invalid")
        rows = payload.get("measurement_rows")
        source_contract = payload.get("source_contract_admission")
        bindings = payload.get("catalog_binding_refs")
        catalog_result = payload.get("catalog_result")
        distributions = payload.get("distributions")
        applicability = payload.get("applicability_result")
        fixture_id = payload.get("fixture_id")
        if (
            payload.get("producer_root_kind") != "measurement"
            or not isinstance(rows, list)
            or not rows
            or any(
                not isinstance(row, Mapping)
                or not isinstance(row.get("row_id"), str)
                or not row["row_id"]
                for row in rows
            )
            or not isinstance(source_contract, Mapping)
            or source_contract.get("status") != "applicable"
            or not isinstance(applicability, Mapping)
            or applicability.get("status") != "applicable"
            or not isinstance(bindings, list)
            or len(bindings) != 1
            or not isinstance(bindings[0], str)
            or not bindings[0]
            or not isinstance(catalog_result, Mapping)
            or catalog_result.get("id") != bindings[0]
            or not isinstance(distributions, list)
            or not isinstance(fixture_id, str)
            or not fixture_id
        ):
            raise ValueError("measurement_root_source_contract_invalid")
        catalog_connector_type = str(catalog_result.get("connector_type") or "").strip()
        distribution_connector_type = (
            str(distributions[0].get("connector_type") or "").strip()
            if distributions and isinstance(distributions[0], Mapping)
            else ""
        )
        connector_type = catalog_connector_type or distribution_connector_type
        if not connector_type:
            raise ValueError("measurement_root_connector_not_established")
        artifact_slug = _measurement_root_slug(fixture_id)
        expected_root = ArtifactRef.from_payload(
            artifact_id=f"measurement-root-{artifact_slug}",
            artifact_type="MeasurementRoot",
            payload={
                "dataset_id": bindings[0],
                "connector_type": connector_type,
                "producer_root_kind": payload["producer_root_kind"],
                "measurement_row_count": len(rows),
                "measurement_row_refs": [row["row_id"] for row in rows],
            },
            schema_ref=_LEGACY_MEASUREMENT_ROOT_SCHEMA_VERSION,
            uri=f"gy://slice0/{fixture_id}/measurement-root",
            version="v1",
        )
        if expected_root != source_root_ref:
            raise ValueError("measurement_root_source_projection_mismatch")
        return payload, source_root_ref

    def _verifier_provenance_is_exact(
        self, artifact_id_value: str, manifest_profile_sha256: str | None
    ) -> bool:
        try:
            artifact_id = core_artifacts.ArtifactID(artifact_id_value)
            ref = core_artifacts.ArtifactRef(
                artifact_id=artifact_id,
                kind=_PROMOTION_EVIDENCE_VERIFIER_KIND,
                media_type="text/plain",
                manifest_profile_sha256=manifest_profile_sha256,
            )
            report = self._store.verify(ref)
            raw = self._store.get_bytes(ref)
            manifest = self._store.get_manifest(ref)
            return bool(
                report.ok
                and raw == _PROMOTION_EVIDENCE_VERIFIER_BYTES
                and manifest.artifact_id == artifact_id
                and (
                    manifest_profile_sha256 is None
                    or core_artifacts.artifact_manifest_profile_sha256(manifest)
                    == manifest_profile_sha256
                )
                and manifest.kind == _PROMOTION_EVIDENCE_VERIFIER_KIND
                and manifest.media_type == "text/plain"
                and manifest.byte_size == len(raw)
                and manifest.artifact_schema is None
                and manifest.canon is None
                and manifest.inputs == []
                and manifest.producer is None
                and manifest.env is None
                and manifest.governance is None
                and manifest.tenant_context is None
                and manifest.same_input_closure is None
                and manifest.authority is None
                and manifest.warnings == []
                and manifest.integrity.sha256 == artifact_id.hex
                and manifest.integrity.optional is None
                and _raw_hash(raw) == str(artifact_id)
            )
        except (KeyError, OSError, TypeError, ValueError):
            return False


def _promotion_evidence_owner_ref(
    evidence_kind: _PromotionEvidenceKind,
) -> str:
    if evidence_kind == "effective_independence":
        return _EFFECTIVE_INDEPENDENCE_OWNER_REF
    if evidence_kind == "measurement_root":
        return _MEASUREMENT_ROOT_OWNER_REF
    return _EFFECT_OBLIGATION_OWNER_REF


def _promotion_evidence_bridge_type(
    evidence_kind: _PromotionEvidenceKind,
) -> str:
    if evidence_kind == "effective_independence":
        return _EFFECTIVE_INDEPENDENCE_BRIDGE_TYPE
    if evidence_kind == "measurement_root":
        return _MEASUREMENT_ROOT_BRIDGE_TYPE
    return _EFFECT_OBLIGATION_BRIDGE_TYPE


def _effect_obligation_disposition(
    *,
    intervention_atom: InterventionAtomBinding,
    l6_resolution: InterventionLeverResolution,
    grounding_relation: GroundingRelationCertificate,
    grounding_decision: GroundingDecisionCertificate | None,
    cg2_attempt: _CG2OwnerPromotabilityAttempt,
    allow_contract_testing_bind: bool,
    proposal: Mapping[str, Any],
    declared_estimand: str | None,
    causal_mechanism_ref: str | None,
) -> tuple[Literal["established", "blocked"], str]:
    """Recompute the three RACE §12.3 conjuncts after owner binding."""

    owner_resolution = l6_resolution.owner_resolution
    if (
        intervention_atom.status != "grounded"
        or intervention_atom.producer_ref != _INTERVENTION_ATOM_OWNER_REF
        or owner_resolution.get("atom_id") != intervention_atom.atom_id
        or owner_resolution.get("atom_content_hash") != intervention_atom.content_hash
        or tuple(l6_resolution.target_world_slots) != intervention_atom.target_world_slots
        or intervention_atom.operator_kind.trinity_kind
        != intervention_atom.direct_effect_bundle.mechanism_id
    ):
        return "blocked", "effect_atom_binding_shadow_only"
    shadow_tokens = (
        *intervention_atom.provenance_refs,
        *tuple(
            str(item) for item in intervention_atom.causal_do_expr.context.get("assumptions", ())
        ),
    )
    if any(
        marker in value
        for value in shadow_tokens
        for marker in (
            "llm_candidate_shadow_only",
            "grounding_relation_certificate",
            "grounding_decision_certificate",
        )
    ):
        return "blocked", "effect_atom_binding_shadow_only"

    signature = _effect_proposal_signature(grounding_relation)
    proposal_estimand = str(signature.get("estimand") or "").strip()
    mapped_estimand = str(declared_estimand or "").strip()
    atom_estimand = str(intervention_atom.intended_downstream_estimand.functional or "").strip()
    if not proposal_estimand or not mapped_estimand or not atom_estimand:
        return "blocked", "effect_estimand_mapping_missing"
    if not (
        proposal_estimand == mapped_estimand == atom_estimand
        and intervention_atom.intended_downstream_estimand.outcome_variables
    ):
        return "blocked", "effect_estimand_mapping_mismatch"

    effect_path = tuple(str(item).strip() for item in signature.get("effect_path", ()))
    effect_path = tuple(item for item in effect_path if item)
    mechanism_ref = str(causal_mechanism_ref or "").strip()
    if not effect_path and not mechanism_ref:
        return "blocked", "effect_causal_path_or_mechanism_missing"
    if mechanism_ref and mechanism_ref != intervention_atom.direct_effect_bundle.mechanism_id:
        return "blocked", "effect_causal_path_or_mechanism_mismatch"

    raw_grounding = str(
        proposal.get("effect_grounding")
        or signature.get("effect_grounding")
        or signature.get("admissibility")
        or ""
    ).casefold()
    if raw_grounding in {"ungrounded", "explicitly_ungrounded"}:
        return "blocked", "effect_claim_ungrounded"
    if grounding_relation.selected_relation not in {
        "exact",
        "certified-specialization",
    }:
        return "blocked", "effect_claim_ungrounded"
    effect_axis_relations = {item.axis: item.relation for item in grounding_relation.axis_witnesses}
    if any(
        effect_axis_relations.get(axis) not in {"equivalent", "narrower"}
        for axis in ("sign", "outcome", "effect_path", "estimand")
    ):
        return "blocked", "effect_claim_ungrounded"
    eligible_atom_ids = {
        str(item.get("atom_id") or "")
        for item in grounding_relation.relation_set.get("candidate_results", ())
        if isinstance(item, Mapping)
        and item.get("selected_relation") == grounding_relation.selected_relation
        and not str(item.get("atom_id") or "").startswith("cg1_counter_")
    }
    cg2_resolution = cg2_attempt.resolution
    cg2_binding_established = bool(
        cg2_attempt.error is None
        and cg2_resolution is not None
        and cg2_resolution.content_hash_valid
        and cg2_resolution.reference_epoch_match
        and (
            _cg2_resolution_is_production_promotable(cg2_attempt)
            or (
                allow_contract_testing_bind
                and _cg2_resolution_is_contract_lane_bind(cg2_resolution)
            )
        )
    )
    if not cg2_binding_established:
        return "blocked", "effect_binding_authority_not_established"
    if (
        grounding_decision is None
        or grounding_decision.decision != "bind"
        or not grounding_decision.bound_atom_id
        or grounding_decision.bound_atom_id not in eligible_atom_ids
    ):
        return "blocked", "effect_claim_ungrounded"
    if grounding_relation.selected_relation == "certified-specialization":
        return "established", "effect_claim_bounded"
    return "established", "effect_claim_entailed"


def _effect_contract_lane(promotion_input: CanonicalPromotionInput) -> bool:
    return (
        promotion_input.open_world_gate is None
        and promotion_input.epoch_validity_projection is None
    )


def _effect_proposal_signature(
    grounding_relation: GroundingRelationCertificate,
) -> Mapping[str, Any]:
    hypotheses = grounding_relation.proposal_signature.get("hypotheses")
    if not isinstance(hypotheses, Sequence) or len(hypotheses) != 1:
        return {}
    hypothesis = hypotheses[0]
    if not isinstance(hypothesis, Mapping):
        return {}
    signature = hypothesis.get("signature")
    return signature if isinstance(signature, Mapping) else {}


def _effective_independence_disposition(
    graph: Mapping[str, Any],
) -> tuple[Literal["established", "blocked"], str]:
    raw_count = int(graph.get("raw_evidence_line_count") or 0)
    effective_count = int(graph.get("hard_effective_line_count") or 0)
    mass_report = graph.get("mass_report")
    deficits = (
        tuple(str(item) for item in mass_report.get("limiting_deficits", ()))
        if isinstance(mass_report, Mapping)
        else ()
    )
    independence_status = (
        str(mass_report.get("independence_status") or "not_established")
        if isinstance(mass_report, Mapping)
        else "not_established"
    )
    graded_calculus = graph.get("graded_calculus")
    authority_posture = (
        str(graded_calculus.get("authority_posture") or "not_established")
        if isinstance(graded_calculus, Mapping)
        else "not_established"
    )
    if raw_count <= 0 or effective_count <= 0:
        return "blocked", "no_support_evidence"
    if deficits:
        return "blocked", deficits[0]
    if independence_status != "recomputed":
        return "blocked", "independence_not_established"
    if raw_count != effective_count:
        return "blocked", "dependent_evidence_collapsed"
    # The strict graph can establish non-duplication for one supporting line.
    # This grants no second line of support and uses no advisory weight.
    if (
        authority_posture == "strict_hard_collapse_only"
        and raw_count == 1
        and isinstance(mass_report, Mapping)
        and mass_report.get("hard_effective_support_count") == 1
        and mass_report.get("raw_support_line_count") == 1
    ):
        return "established", "effective_independence_established"
    return "blocked", "independence_authority_not_established"


def _measurement_root_slug(value: str) -> str:
    normalized = "".join(char.lower() if char.isalnum() else "-" for char in value)
    compact = "-".join(part for part in normalized.split("-") if part)
    return compact or "item"


class CredalReferencePromotabilityProjection(_StrictModel):
    """Narrow CG2 dependency used by the owner-store promotability resolver."""

    schema_version: str = Field(..., min_length=1)
    reference_epoch: str = Field(..., min_length=1)
    reference_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    as_of: str = Field(..., min_length=1)


class CanonicalPromotionInput(_StrictModel):
    """Complete input to one canonical N9 promotion attempt."""

    schema_version: Literal["policyos.policy_design_case.layer3_gy.n9_promotion.v8"] = (
        CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION
    )
    design_problem_binding: N9DesignProblemBinding
    candidate_summary: CandidateSummary
    value_receipt: ValueGateReceipt | None = None
    world_model_record: WorldModelRecord | None = None
    grounding_decision_certificate: GroundingDecisionCertificate | None = Field(
        default=None,
        exclude=True,
    )
    credal_reference: CredalReference | CredalReferencePromotabilityProjection | None = Field(
        default=None,
        exclude=True,
    )
    s6_blind_spot_posture: Layer2S6BlindSpotPostureInput | None = None
    s7_delegation_posture: Layer2S7DelegationPostureInput | None = None
    s8_value_posture: Layer2S8ValuePostureInput | None = None
    repo_root: Path | None = Field(default=None, exclude=True)
    operation_invocation_id: str = Field(default="n9.promotion.sequence", min_length=1)
    declared_authority_transform: dict[str, Any] = Field(default_factory=dict)
    producer_root_classes: tuple[str, ...] = ("deterministic_producer",)
    producer_root_refs: tuple[ArtifactRef, ...] = ()
    verifier_refs: tuple[str, ...] = ("verifier://n9/canonical-sequence",)
    certificate_offers: tuple[PromotionCertificateOffer, ...] = ()
    open_world_gate: OpenWorldRiskPromotionGate | None = None
    epoch_validity_projection: core_contracts.EpochValidityN9Projection | None = None
    g4_governed_promotion_ref: str | None = (
        "g4-promotion-record:g4-request:ua-msme-source-only-valid"
    )
    force_proof_timeout: bool = False

    @model_validator(mode="after")
    def _owner_candidates_are_coherent(self) -> CanonicalPromotionInput:
        if (
            self.value_receipt is not None
            and self.value_receipt.candidate_id != self.candidate_summary.candidate_id
        ):
            raise ValueError("promotion_value_candidate_binding_mismatch")
        request_keys = [item.request_key for item in self.certificate_offers]
        if len(request_keys) != len(set(request_keys)):
            raise ValueError("duplicate_promotion_certificate_offer")
        epoch = self.epoch_validity_projection
        open_world = self.open_world_gate
        if (
            epoch is not None
            and open_world is not None
            and (
                epoch.owner_query_context_ref != open_world.aggregate_context_ref
                or epoch.owner_query_context_content_hash
                != open_world.aggregate_context_content_hash
                or epoch.bound_member_ref != open_world.bound_member_ref
                or epoch.bound_member_content_hash != open_world.bound_member_content_hash
                or epoch.candidate_occurrence_ref != open_world.candidate_occurrence_ref
                or epoch.candidate_occurrence_content_hash
                != open_world.candidate_occurrence_content_hash
            )
        ):
            raise ValueError("promotion_epoch_open_world_context_mismatch")
        return self


@dataclass(frozen=True)
class _PromotionEvidenceResolutionBundle:
    """Ephemeral verified evidence projections plus a full replay-resolved K_ref."""

    resolutions: dict[str, N9PromotionEvidenceResolution]
    credal_reference: CredalReference | None


def _promotion_evidence_resolutions_with_reference(
    promotion_input: CanonicalPromotionInput,
    *,
    resolver: N9PromotionEvidenceBridgeRepository | None,
) -> _PromotionEvidenceResolutionBundle:
    resolutions: dict[str, N9PromotionEvidenceResolution] = {}
    resolved_reference: CredalReference | None = None
    evidence_specs: tuple[tuple[_PromotionEvidenceKind, str, str], ...] = (
        (
            "effective_independence",
            _EFFECTIVE_INDEPENDENCE_BRIDGE_TYPE,
            _EFFECTIVE_INDEPENDENCE_OWNER_REF,
        ),
        (
            "measurement_root",
            _MEASUREMENT_ROOT_BRIDGE_TYPE,
            _MEASUREMENT_ROOT_OWNER_REF,
        ),
        (
            "effect_obligation",
            _EFFECT_OBLIGATION_BRIDGE_TYPE,
            _EFFECT_OBLIGATION_OWNER_REF,
        ),
    )
    for evidence_kind, artifact_type, owner_ref in evidence_specs:
        refs = tuple(
            item
            for item in promotion_input.producer_root_refs
            if item.artifact_type == artifact_type
        )
        if resolver is not None and len(refs) == 1:
            if evidence_kind == "effect_obligation":
                resolution, effect_reference = resolver.resolve_with_credal_reference(
                    bridge_ref=refs[0],
                    promotion_input=promotion_input,
                    evidence_kind=evidence_kind,
                )
                marker = promotion_input.credal_reference
                if (
                    effect_reference is not None
                    and marker is not None
                    and (
                        effect_reference.schema_version != marker.schema_version
                        or effect_reference.reference_epoch != marker.reference_epoch
                        or effect_reference.reference_hash != marker.reference_hash
                        or effect_reference.as_of != marker.as_of
                    )
                ):
                    effect_reference = None
                resolved_reference = effect_reference
            else:
                resolution = resolver.resolve(
                    bridge_ref=refs[0],
                    promotion_input=promotion_input,
                    evidence_kind=evidence_kind,
                )
            resolutions[evidence_kind] = resolution
            continue
        limitation = (
            f"{evidence_kind}_bridge_duplicate"
            if len(refs) > 1
            else f"{evidence_kind}_evidence_not_established"
        )
        resolutions[evidence_kind] = N9PromotionEvidenceResolution(
            evidence_kind=evidence_kind,
            status="not_established",
            owner_ref=owner_ref,
            limitation_code=limitation,
            predicate_class="not_established",
        )
    return _PromotionEvidenceResolutionBundle(
        resolutions=resolutions,
        credal_reference=resolved_reference,
    )


def _promotion_evidence_resolutions(
    promotion_input: CanonicalPromotionInput,
    *,
    resolver: N9PromotionEvidenceBridgeRepository | None,
) -> dict[str, N9PromotionEvidenceResolution]:
    """Return the public evidence projection without widening its persisted shape."""

    return _promotion_evidence_resolutions_with_reference(
        promotion_input,
        resolver=resolver,
    ).resolutions


def _input_with_resolved_credal_reference(
    promotion_input: CanonicalPromotionInput,
    reference: CredalReference | None,
) -> CanonicalPromotionInput:
    """Rebind a narrow marker only to its fully validated persisted effect record."""

    marker = promotion_input.credal_reference
    if reference is None or isinstance(marker, CredalReference):
        return promotion_input
    if marker is None or (
        reference.schema_version != marker.schema_version
        or reference.reference_epoch != marker.reference_epoch
        or reference.reference_hash != marker.reference_hash
        or reference.as_of != marker.as_of
    ):
        return promotion_input
    return promotion_input.model_copy(update={"credal_reference": reference})


def _bind_production_promotion_evidence(
    promotion_input: CanonicalPromotionInput,
    *,
    context: Mapping[str, Any],
    repository: N9PromotionEvidenceBridgeRepository | None,
) -> CanonicalPromotionInput:
    """Persist real producer outputs and carry only their verified bridge refs."""

    if repository is None:
        return promotion_input
    producer_root_refs = list(promotion_input.producer_root_refs)
    receipt = promotion_input.value_receipt
    if receipt is not None and receipt.evaluation_mode in PROTECTED_PROMOTION_MODES:
        raw_sources = context.get("promotion_safety_source_refs", ())
        valid_sources = isinstance(raw_sources, (tuple, list)) and all(
            isinstance(ref, str) and bool(ref) for ref in raw_sources
        )
        producer_root_refs.append(
            repository.persist_promotion_safety_request(
                promotion_input=promotion_input,
                source_refs=tuple(raw_sources) if valid_sources else (),
                source_input_error=(
                    None if valid_sources else "promotion_safety_source_refs_invalid"
                ),
            )
        )
    raw_independence = context.get("effective_independence_writer_input")
    if raw_independence is not None:
        try:
            independence_input = _EffectiveIndependenceWriterInput.model_validate(raw_independence)
            producer_root_refs.append(
                repository.persist_effective_independence(
                    promotion_input=promotion_input,
                    evidence_lines=independence_input.evidence_lines,
                    portfolio_designs=independence_input.portfolio_designs,
                    graph_id=independence_input.graph_id,
                    producer_execution_started_at=(
                        independence_input.producer_execution_started_at
                    ),
                    feature_flags=independence_input.feature_flags,
                    graded_independence_config=(independence_input.graded_independence_config),
                    rare_domain_context=independence_input.rare_domain_context,
                )
            )
        except (KeyError, OSError, TypeError, ValueError):
            pass
    raw_measurement = context.get("measurement_root_writer_input")
    if raw_measurement is not None:
        try:
            measurement_input = _MeasurementRootWriterInput.model_validate(raw_measurement)
            producer_root_refs.append(
                repository.persist_measurement_root(
                    promotion_input=promotion_input,
                    envelope=measurement_input.envelope,
                )
            )
        except (KeyError, OSError, TypeError, ValueError):
            pass
    raw_effect = context.get("effect_obligation_writer_input")
    if raw_effect is not None:
        try:
            effect_input = _EffectObligationWriterInput.model_validate(raw_effect)
            producer_root_refs.append(
                repository.persist_effect_obligation(
                    promotion_input=promotion_input,
                    intervention_atom=effect_input.intervention_atom,
                    intervention_substrate=effect_input.intervention_substrate,
                    world_model_record=effect_input.world_model_record,
                    operator_kind=effect_input.operator_kind,
                    parameter_value=effect_input.parameter_value,
                    proposal=effect_input.proposal,
                    proposal_id=effect_input.proposal_id,
                    declared_estimand=effect_input.declared_estimand,
                    causal_mechanism_ref=effect_input.causal_mechanism_ref,
                )
            )
        except (KeyError, OSError, TypeError, ValueError):
            pass
    if tuple(producer_root_refs) == promotion_input.producer_root_refs:
        return promotion_input
    return promotion_input.model_copy(update={"producer_root_refs": tuple(producer_root_refs)})


def _promotion_safety_scope(promotion_input: CanonicalPromotionInput) -> PromotionSafetyScope:
    receipt = promotion_input.value_receipt
    if receipt is None or receipt.evaluation_mode not in PROTECTED_PROMOTION_MODES:
        raise ValueError("promotion_safety_request_requires_protected_mode")
    binding = promotion_input.design_problem_binding
    return PromotionSafetyScope(
        design_problem_id=binding.design_problem_id,
        problem_content_hash=binding.problem_content_hash,
        candidate_id=promotion_input.candidate_summary.candidate_id,
        candidate_content_hash=promotion_input.candidate_summary.content_hash,
        candidate_summary_content_hash=gy_content_hash(
            promotion_input.candidate_summary.model_dump(mode="json")
        ),
        value_receipt_content_hash=gy_content_hash(receipt.model_dump(mode="json")),
        evaluation_mode=receipt.evaluation_mode,
        promotion_schema_version=promotion_input.schema_version,
    )


def _canonical_historical_json(value: object) -> str:
    """Encode JSON values canonically for byte-preserving typed history checks."""

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _historical_summary_wire_keys(model_type: type[BaseModel]) -> frozenset[str]:
    """Derive a historical summary's complete serialized key set from its DTO."""

    return frozenset(
        field.serialization_alias or field.alias or name
        for name, field in model_type.model_fields.items()
        if field.exclude is not True
    )


def _parse_lossless_historical_summary[HistoricalModelT: BaseModel](
    value: object,
    *,
    allowed_profiles: tuple[type[HistoricalModelT], ...],
) -> HistoricalModelT:
    """Select exactly one historical summary profile and refuse normalization."""

    if not isinstance(value, Mapping):
        raise ValueError("n9_historical_candidate_summary_payload_not_lossless")
    payload = dict(value)
    supplied_keys = frozenset(payload)
    matches = tuple(
        profile
        for profile in allowed_profiles
        if supplied_keys == _historical_summary_wire_keys(profile)
    )
    if len(matches) != 1:
        raise ValueError("n9_historical_candidate_summary_payload_not_lossless")
    parsed = matches[0].model_validate(payload)
    if _canonical_historical_json(parsed.model_dump(mode="json")) != (
        _canonical_historical_json(payload)
    ):
        raise ValueError("n9_historical_candidate_summary_payload_not_lossless")
    return parsed


class _HistoricalCandidateSummaryP0(_StrictModel):
    """Frozen original N9 candidate summary projection (22 serialized fields)."""

    candidate_id: str = Field(..., min_length=1)
    content_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    cycle_index: int = Field(ge=0)
    generation_channel: Literal["n4_owner", "grammar_fallback"] = "n4_owner"
    proxy_score: float = Field(ge=0.0, le=1.0)
    voi_estimate: float = Field(ge=0.0)
    grounding_status: Literal[
        "current_valid",
        "grounded_shadow",
        "grounding_gap",
        "grounding_failed",
        "grounding_unavailable",
    ]
    grounding_source: Literal["cgf_firewall", "grounding_unavailable"] = "grounding_unavailable"
    grounding_disposition: str | None = None
    grounding_score: float = Field(ge=0.0, le=1.0)
    current_valid: bool
    value_status: Literal[
        "value_pending_n8",
        "value_ready",
        "value_conditional",
        "value_blocked",
    ] = "value_pending_n8"
    value_decision_grade: Literal["blocked", "low", "medium", "high"] | None = None
    value_ref: str | None = None
    value_blockers: tuple[str, ...] = ()
    value_receipt: ValueGateReceipt | None = Field(default=None, exclude=True)
    certified_by_n9: bool = False
    front: Literal["decision", "research", "quarantine", "portfolio"]
    high_proxy: bool
    low_grounding: bool
    quarantine_action: Literal["none", "adversarial_validate"] = "none"
    adversarial_validation_status: Literal[
        "not_required",
        "required_before_decision",
        "completed_shadow_only",
    ] = "not_required"
    counterexample_ref: str | None = None


class _HistoricalCandidateSummaryP1(_StrictModel):
    """Frozen p1 summary with grounding issue detail but no content source hash."""

    candidate_id: str = Field(..., min_length=1)
    content_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    cycle_index: int = Field(ge=0)
    generation_channel: Literal["n4_owner", "grammar_fallback"] = "n4_owner"
    proxy_score: float = Field(ge=0.0, le=1.0)
    voi_estimate: float = Field(ge=0.0)
    grounding_status: Literal[
        "current_valid",
        "grounded_shadow",
        "grounding_gap",
        "grounding_failed",
        "grounding_unavailable",
    ]
    grounding_source: Literal["cgf_firewall", "grounding_unavailable"] = "grounding_unavailable"
    grounding_disposition: str | None = None
    grounding_issue_codes: tuple[str, ...] = ()
    grounding_report_ref: str | None = None
    grounding_score: float = Field(ge=0.0, le=1.0)
    current_valid: bool
    value_status: Literal[
        "value_pending_n8",
        "value_ready",
        "value_conditional",
        "value_blocked",
    ] = "value_pending_n8"
    value_decision_grade: Literal["blocked", "low", "medium", "high"] | None = None
    value_ref: str | None = None
    value_blockers: tuple[str, ...] = ()
    value_receipt: ValueGateReceipt | None = Field(default=None, exclude=True)
    certified_by_n9: bool = False
    front: Literal["decision", "research", "quarantine", "portfolio"]
    high_proxy: bool
    low_grounding: bool
    quarantine_action: Literal["none", "adversarial_validate"] = "none"
    adversarial_validation_status: Literal[
        "not_required",
        "required_before_decision",
        "completed_shadow_only",
    ] = "not_required"
    counterexample_ref: str | None = None


class _HistoricalCandidateSummaryP2(_StrictModel):
    """Frozen p2 current-shape summary retained for v7 history."""

    candidate_id: str = Field(..., min_length=1)
    content_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    source_content_hash: str | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    cycle_index: int = Field(ge=0)
    generation_channel: Literal["n4_owner", "grammar_fallback"] = "n4_owner"
    proxy_score: float = Field(ge=0.0, le=1.0)
    voi_estimate: float = Field(ge=0.0)
    grounding_status: Literal[
        "current_valid",
        "grounded_shadow",
        "grounding_gap",
        "grounding_failed",
        "grounding_unavailable",
    ]
    grounding_source: Literal["cgf_firewall", "grounding_unavailable"] = "grounding_unavailable"
    grounding_disposition: str | None = None
    grounding_issue_codes: tuple[str, ...] = ()
    grounding_report_ref: str | None = None
    grounding_score: float = Field(ge=0.0, le=1.0)
    current_valid: bool
    value_status: Literal[
        "value_pending_n8",
        "value_ready",
        "value_conditional",
        "value_blocked",
    ] = "value_pending_n8"
    value_decision_grade: Literal["blocked", "low", "medium", "high"] | None = None
    value_ref: str | None = None
    value_blockers: tuple[str, ...] = ()
    value_receipt: ValueGateReceipt | None = Field(default=None, exclude=True)
    certified_by_n9: bool = False
    front: Literal["decision", "research", "quarantine", "portfolio"]
    high_proxy: bool
    low_grounding: bool
    quarantine_action: Literal["none", "adversarial_validate"] = "none"
    adversarial_validation_status: Literal[
        "not_required",
        "required_before_decision",
        "completed_shadow_only",
    ] = "not_required"
    counterexample_ref: str | None = None


class _LegacyCanonicalPromotionOwnerProjectionV1(_StrictModel):
    """Exact pre-OpenWorldRisk owner projection retained for history reads."""

    schema_version: Literal["policyos.policy_design_case.layer3_gy.n9_owner_projection.v1"] = (
        "policyos.policy_design_case.layer3_gy.n9_owner_projection.v1"
    )
    design_problem_binding: N9DesignProblemBinding
    candidate_summary: _HistoricalCandidateSummaryP0
    value_receipt: ValueGateReceipt | None = None
    world_model_record: WorldModelRecord | None = None
    grounding_decision_certificate: GroundingDecisionCertificate | None = None
    credal_reference: CredalReferencePromotabilityProjection | None = None
    s6_blind_spot_posture: Layer2S6BlindSpotPostureInput | None = None
    s7_delegation_posture: Layer2S7DelegationPostureInput | None = None
    s8_value_posture: Layer2S8ValuePostureInput | None = None
    operation_invocation_id: str = Field(..., min_length=1)
    declared_authority_transform: dict[str, Any] = Field(default_factory=dict)
    producer_root_classes: tuple[str, ...]
    producer_root_refs: tuple[ArtifactRef, ...]
    verifier_refs: tuple[str, ...]
    certificate_offers: tuple[PromotionCertificateOffer, ...] = ()
    g4_governed_promotion_ref: str | None
    effective_independence: bool
    admissibility: bool
    force_proof_timeout: bool
    projection_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")

    @field_validator("candidate_summary", mode="before")
    @classmethod
    def _candidate_summary_is_exact_p0(cls, value: object) -> BaseModel:
        return _parse_lossless_historical_summary(
            value,
            allowed_profiles=(_HistoricalCandidateSummaryP0,),
        )

    @field_validator("value_receipt", mode="before")
    @classmethod
    def _load_persisted_value_receipt(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        payload = dict(value)
        value_outer_set = payload.get("value_outer_set")
        if isinstance(value_outer_set, Mapping):
            payload["value_outer_set"] = core_contracts.ValueOuterSet.from_persisted_payload(
                value_outer_set
            )
        return ValueGateReceipt.model_validate(payload)

    @model_validator(mode="after")
    def _projection_hash_is_content_bound(
        self,
    ) -> _LegacyCanonicalPromotionOwnerProjectionV1:
        expected = gy_content_hash(
            self.model_dump(mode="json", exclude={"projection_hash"}, exclude_unset=True)
        )
        if self.projection_hash != expected:
            raise ValueError("n9_owner_projection_hash_mismatch")
        return self


class _LegacyCanonicalPromotionOwnerProjectionV2(_LegacyCanonicalPromotionOwnerProjectionV1):
    """Exact v4 owner bytes retained solely for history reads."""

    schema_version: Literal["policyos.policy_design_case.layer3_gy.n9_owner_projection.v2"] = (
        _LEGACY_PROMOTION_OWNER_PROJECTION_V2_SCHEMA_VERSION
    )
    open_world_gate: OpenWorldRiskPromotionGate | None
    epoch_validity_projection: core_contracts.EpochValidityN9Projection | None = None


class CanonicalPromotionOwnerProjection(_StrictModel):
    """Current owner projection without caller-asserted gate predicates."""

    schema_version: Literal["policyos.policy_design_case.layer3_gy.n9_owner_projection.v4"] = (
        CANONICAL_PROMOTION_OWNER_PROJECTION_SCHEMA_VERSION
    )
    design_problem_binding: N9DesignProblemBinding
    candidate_summary: CandidateSummary
    value_receipt: ValueGateReceipt | None = None
    world_model_record: WorldModelRecord | None = None
    grounding_decision_certificate: GroundingDecisionCertificate | None = None
    credal_reference: CredalReferencePromotabilityProjection | None = None
    s6_blind_spot_posture: Layer2S6BlindSpotPostureInput | None = None
    s7_delegation_posture: Layer2S7DelegationPostureInput | None = None
    s8_value_posture: Layer2S8ValuePostureInput | None = None
    operation_invocation_id: str = Field(..., min_length=1)
    declared_authority_transform: dict[str, Any] = Field(default_factory=dict)
    producer_root_classes: tuple[str, ...]
    producer_root_refs: tuple[ArtifactRef, ...]
    verifier_refs: tuple[str, ...]
    certificate_offers: tuple[PromotionCertificateOffer, ...] = ()
    open_world_gate: OpenWorldRiskPromotionGate | None
    epoch_validity_projection: core_contracts.EpochValidityN9Projection | None = None
    g4_governed_promotion_ref: str | None
    force_proof_timeout: bool
    projection_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")

    @field_validator("value_receipt", mode="before")
    @classmethod
    def _load_persisted_value_receipt(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        payload = dict(value)
        value_outer_set = payload.get("value_outer_set")
        if isinstance(value_outer_set, Mapping):
            payload["value_outer_set"] = core_contracts.ValueOuterSet.from_persisted_payload(
                value_outer_set
            )
        return ValueGateReceipt.model_validate(payload)

    @model_validator(mode="after")
    def _projection_hash_is_content_bound(self) -> CanonicalPromotionOwnerProjection:
        expected = gy_content_hash(self.model_dump(mode="json", exclude={"projection_hash"}))
        if self.projection_hash != expected:
            raise ValueError("n9_owner_projection_hash_mismatch")
        return self


class _LegacyCanonicalPromotionOwnerProjectionV3(_StrictModel):
    """Frozen v3 owner projection for v5/v6 receipts with p0 summaries."""

    schema_version: Literal["policyos.policy_design_case.layer3_gy.n9_owner_projection.v3"] = (
        _LEGACY_PROMOTION_OWNER_PROJECTION_V3_SCHEMA_VERSION
    )
    design_problem_binding: N9DesignProblemBinding
    candidate_summary: _HistoricalCandidateSummaryP0
    value_receipt: ValueGateReceipt | None = None
    world_model_record: WorldModelRecord | None = None
    grounding_decision_certificate: GroundingDecisionCertificate | None = None
    credal_reference: CredalReferencePromotabilityProjection | None = None
    s6_blind_spot_posture: Layer2S6BlindSpotPostureInput | None = None
    s7_delegation_posture: Layer2S7DelegationPostureInput | None = None
    s8_value_posture: Layer2S8ValuePostureInput | None = None
    operation_invocation_id: str = Field(..., min_length=1)
    declared_authority_transform: dict[str, Any] = Field(default_factory=dict)
    producer_root_classes: tuple[str, ...]
    producer_root_refs: tuple[ArtifactRef, ...]
    verifier_refs: tuple[str, ...]
    certificate_offers: tuple[PromotionCertificateOffer, ...] = ()
    open_world_gate: OpenWorldRiskPromotionGate | None
    epoch_validity_projection: core_contracts.EpochValidityN9Projection | None = None
    g4_governed_promotion_ref: str | None
    force_proof_timeout: bool
    projection_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")

    @field_validator("candidate_summary", mode="before")
    @classmethod
    def _candidate_summary_is_exact_p0(cls, value: object) -> BaseModel:
        return _parse_lossless_historical_summary(
            value,
            allowed_profiles=(_HistoricalCandidateSummaryP0,),
        )

    @field_validator("value_receipt", mode="before")
    @classmethod
    def _load_persisted_value_receipt(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        payload = dict(value)
        value_outer_set = payload.get("value_outer_set")
        if isinstance(value_outer_set, Mapping):
            payload["value_outer_set"] = core_contracts.ValueOuterSet.from_persisted_payload(
                value_outer_set
            )
        return ValueGateReceipt.model_validate(payload)

    @model_validator(mode="after")
    def _projection_hash_is_content_bound(
        self,
    ) -> _LegacyCanonicalPromotionOwnerProjectionV3:
        expected = gy_content_hash(
            self.model_dump(mode="json", exclude={"projection_hash"}, exclude_unset=True)
        )
        if self.projection_hash != expected:
            raise ValueError("n9_owner_projection_hash_mismatch")
        return self


class _LegacyCanonicalPromotionOwnerProjectionV3History(_StrictModel):
    """Frozen v7-history owner supporting exact p0/p1/p2 summary profiles."""

    schema_version: Literal["policyos.policy_design_case.layer3_gy.n9_owner_projection.v3"] = (
        _LEGACY_PROMOTION_OWNER_PROJECTION_V3_SCHEMA_VERSION
    )
    design_problem_binding: N9DesignProblemBinding
    candidate_summary: (
        _HistoricalCandidateSummaryP0
        | _HistoricalCandidateSummaryP1
        | _HistoricalCandidateSummaryP2
    )
    value_receipt: ValueGateReceipt | None = None
    world_model_record: WorldModelRecord | None = None
    grounding_decision_certificate: GroundingDecisionCertificate | None = None
    credal_reference: CredalReferencePromotabilityProjection | None = None
    s6_blind_spot_posture: Layer2S6BlindSpotPostureInput | None = None
    s7_delegation_posture: Layer2S7DelegationPostureInput | None = None
    s8_value_posture: Layer2S8ValuePostureInput | None = None
    operation_invocation_id: str = Field(..., min_length=1)
    declared_authority_transform: dict[str, Any] = Field(default_factory=dict)
    producer_root_classes: tuple[str, ...]
    producer_root_refs: tuple[ArtifactRef, ...]
    verifier_refs: tuple[str, ...]
    certificate_offers: tuple[PromotionCertificateOffer, ...] = ()
    open_world_gate: OpenWorldRiskPromotionGate | None
    epoch_validity_projection: core_contracts.EpochValidityN9Projection | None = None
    g4_governed_promotion_ref: str | None
    force_proof_timeout: bool
    projection_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")

    @field_validator("candidate_summary", mode="before")
    @classmethod
    def _candidate_summary_is_exact_profile(cls, value: object) -> BaseModel:
        return _parse_lossless_historical_summary(
            value,
            allowed_profiles=(
                _HistoricalCandidateSummaryP0,
                _HistoricalCandidateSummaryP1,
                _HistoricalCandidateSummaryP2,
            ),
        )

    @field_validator("value_receipt", mode="before")
    @classmethod
    def _load_persisted_value_receipt(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        payload = dict(value)
        value_outer_set = payload.get("value_outer_set")
        if isinstance(value_outer_set, Mapping):
            payload["value_outer_set"] = core_contracts.ValueOuterSet.from_persisted_payload(
                value_outer_set
            )
        return ValueGateReceipt.model_validate(payload)

    @model_validator(mode="after")
    def _projection_hash_is_content_bound(
        self,
    ) -> _LegacyCanonicalPromotionOwnerProjectionV3History:
        expected = gy_content_hash(
            self.model_dump(mode="json", exclude={"projection_hash"}, exclude_unset=True)
        )
        if self.projection_hash != expected:
            raise ValueError("n9_owner_projection_hash_mismatch")
        return self


class CanonicalPromotionReceipt(_StrictModel):
    """Replay-visible result of the canonical N9 sequence."""

    schema_version: Literal["policyos.policy_design_case.layer3_gy.n9_promotion.v8"] = (
        CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION
    )
    owner_projection: CanonicalPromotionOwnerProjection
    candidate_id: str = Field(..., min_length=1)
    status: Literal["grounded_partial_admissible", "shadow", "abstention"]
    promoted: bool
    terminal_kind: SearchTerminalKind
    obligations: tuple[PromotionObligationRecord, ...]
    risk_spend: PromotionRiskSpendSummary
    confidence_ledger_scope_ref: str = Field(pattern=r"^confidence-risk-scope:sha256:[0-9a-f]{64}$")
    confidence_ledger_head_id: str = Field(
        pattern=r"^(?:confidence-event|confidence-ledger-root):sha256:[0-9a-f]{64}$"
    )
    confidence_ledger_head_ref: str = Field(min_length=1, max_length=500)
    confidence_ledger_receipt_id: str = Field(pattern=r"^confidence-ledger:sha256:[0-9a-f]{64}$")
    confidence_ledger_projection: N9PromotionCertificateProjection
    confidence_ledger_semantic_projection: N9PromotionSemanticLedgerProjection | None = None
    computed_authority_boundary: AuthorityBoundary
    authority_derivation_trace: AuthorityDerivationTrace | None = None
    gate_outcome_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    trace_content_hash: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    refusal_reasons: tuple[str, ...] = ()
    value_receipt_ref: str | None = None
    value_method_family: str | None = None
    promotion_lane: Literal["production", "contract_testing", "unresolved"] = "unresolved"
    consumer_promotable: bool = False
    non_promotable_reason: str | None = None
    cg2_resolution_reason: str | None = None
    sequence_ref: str = PROMOTION_SEQUENCE_REF

    def historical_projection(self) -> dict[str, Any]:
        """Serialize this receipt in its own schema epoch's canonical wire shape.

        Legacy receipt DTOs may declare fields added after their stored epoch.
        Their projection preserves absent fields while retaining explicitly
        supplied nulls. The current v8 receipt keeps its complete DTO projection.
        """

        if self.schema_version == CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION:
            return self.model_dump(mode="json")
        return self.model_dump(mode="json", exclude_unset=True)

    @model_validator(mode="after")
    def _promoted_requires_trace(self) -> CanonicalPromotionReceipt:
        expected_scope = confidence_risk_scope_for_problem(
            self.owner_projection.design_problem_binding
        ).model_copy(update={"rule_ref": self.schema_version})
        if (
            self.owner_projection.candidate_summary.candidate_id != self.candidate_id
            or self.confidence_ledger_projection.risk_scope != expected_scope
        ):
            raise ValueError("promotion_receipt_owner_projection_mismatch")
        if (
            self.confidence_ledger_projection.scope_id != self.confidence_ledger_scope_ref
            or self.confidence_ledger_projection.head_event_id != self.confidence_ledger_head_id
            or self.confidence_ledger_projection.head_event_ref != self.confidence_ledger_head_ref
            or self.confidence_ledger_projection.ledger_receipt_id
            != self.confidence_ledger_receipt_id
        ):
            raise ValueError("promotion_receipt_confidence_ledger_locator_mismatch")
        semantic = self.confidence_ledger_semantic_projection
        if semantic is not None:
            projection = self.confidence_ledger_projection
            if (
                semantic.authority_provenance != projection.authority_provenance
                or semantic.risk_scope != projection.risk_scope
                or semantic.scope_id != projection.scope_id
                or semantic.registry_content_hash != projection.registry_content_hash
                or semantic.schedule_projection_hash != projection.schedule_projection_hash
                or semantic.total_spend != projection.total_spend
                or semantic.total_spend_decimal != projection.total_spend_decimal
                or semantic.budget_delta != projection.budget_delta
                or semantic.budget_delta_decimal != projection.budget_delta_decimal
                or semantic.within_budget is not projection.within_budget
                or semantic.good_event_clause != projection.good_event_clause
                or semantic.conditionality_clause != projection.conditionality_clause
                or semantic.maintained_assumptions != projection.maintained_assumptions
            ):
                raise ValueError("promotion_receipt_semantic_ledger_binding_mismatch")
            raw_rows = sorted(
                (
                    row.model_dump(
                        mode="json",
                        exclude={"check_id", "claim_execution_binding_hash"},
                    )
                    for row in projection.promotion_rows
                ),
                key=lambda row: json.dumps(row, sort_keys=True, separators=(",", ":")),
            )
            semantic_rows = sorted(
                (
                    {
                        "obligation_class": check.obligation_class,
                        "instrument_id": check.instrument_id,
                        "instrument_family": check.instrument_family,
                        "certificate_ref": check.certificate_ref,
                        "certificate_role": check.certificate_role,
                        "claim_polarity": check.claim_polarity,
                        "execution_status": check.execution_status,
                        "outcome": check.outcome,
                        "execution_ordinal": check.execution_ordinal,
                        "execution_id": check.execution_id,
                        "spend": check.spend.model_dump(mode="json"),
                        "spend_decimal": check.spend_decimal,
                        "anytime_valid": check.anytime_valid,
                        "supports_obligation": check.supports_obligation,
                        "eligible_for_promotion": check.eligible_for_promotion,
                    }
                    for check in semantic.checks
                    if check.certificate_role == "promotion"
                    and check.claim_polarity == "false_accept"
                ),
                key=lambda row: json.dumps(row, sort_keys=True, separators=(",", ":")),
            )
            if raw_rows != semantic_rows:
                raise ValueError("promotion_receipt_semantic_ledger_row_mismatch")
        if self.promoted and self.authority_derivation_trace is None:
            raise ValueError("promoted_receipt_requires_authority_derivation_trace")
        if self.promoted and self.status != "grounded_partial_admissible":
            raise ValueError("promoted_receipt_status_mismatch")
        if self.consumer_promotable and not self.promoted:
            raise ValueError("consumer_promotable_requires_promoted_receipt")
        if self.consumer_promotable and self.promotion_lane != "production":
            raise ValueError("consumer_promotable_requires_production_lane")
        if self.confidence_ledger_projection.authority_provenance == "verification" and (
            self.consumer_promotable
            or self.non_promotable_reason != _VERIFICATION_NON_PROMOTABLE_REASON
        ):
            raise ValueError("verification_receipt_cannot_be_consumer_promotable")
        if self.promotion_lane == "contract_testing" and not self.non_promotable_reason:
            raise ValueError("contract_lane_receipt_requires_non_promotable_reason")
        scope_gaps = [
            obligation
            for obligation in self.obligations
            if obligation.status == PromotionObligationStatus.SCOPE_INSUFFICIENT
        ]
        if (
            self.promoted
            and scope_gaps
            and (self.promotion_lane != "contract_testing" or self.consumer_promotable)
        ):
            raise ValueError("scope_insufficient_cannot_mint_authoritative_promotion")
        return self


_LEGACY_PROMOTION_SEQUENCE_V1_SCHEMA_VERSION = (
    "policyos.policy_design_case.layer3_gy.n9_promotion.v1"
)

_V1PromotionObligationClass = Literal[
    "syntax",
    "type",
    "slot",
    "param",
    "coupling",
    "effect",
    "identification",
    "calibration",
    "measurement",
    "data",
    "implementation",
    "equilibrium",
    "normative",
    "eval_safety",
    "value",
]
_V1PromotionGateId = Literal[
    "gy_waist",
    "ring2_waist",
    "cgf_grounding",
    "cg2_bind_promotability",
    "gyk_entailment",
    "n5_coupling",
    "n8_value",
    "n8_calibration",
    "n8_transport",
    "s6_blind_spot",
    "s7_mandate_delegation",
    "s8_value_posture",
    "g4_governed_promotion",
    "gy_o0_eval_safety",
]
_V1PromotionObligationStatus = Literal[
    "satisfied",
    "failed",
    "unknown",
    "scope_insufficient",
    "not_applicable_data_only",
]
_V1PromotionFailClosedReason = Literal[
    "single_obligation_fail",
    "joint_obligation_inconsistency",
    "proof_timeout",
    "scope_insufficient",
    "unknown",
]


class _LegacyV1PromotionRiskSpendRecord(_StrictModel):
    """Frozen risk-spend record from the flat N9 v1 projection."""

    obligation_class: _V1PromotionObligationClass
    certificate_ref: str = Field(..., min_length=1, max_length=300)
    instrument: str = Field(..., min_length=1, max_length=120)
    declared_delta_spend: float = Field(ge=0.0)
    deterministic_proof: bool = False
    n11_confidence_ledger_ref: str | None = Field(default=None, max_length=300)


class _LegacyV1PromotionObligation(_StrictModel):
    """Frozen N9 v1 obligation row, before run-scoped identity fields."""

    obligation_class: _V1PromotionObligationClass
    gate_id: _V1PromotionGateId
    status: _V1PromotionObligationStatus
    reason: _V1PromotionFailClosedReason | None = None
    owner_ref: str = Field(..., min_length=1, max_length=300)
    detail: str = Field(..., min_length=1, max_length=1000)
    evidence_refs: list[str] = Field(default_factory=list, max_length=40)
    risk_spend: _LegacyV1PromotionRiskSpendRecord | None = None
    semantic_scope: Literal["real_semantics", "scope_insufficient", "data_only_not_required"] = (
        "real_semantics"
    )

    @model_validator(mode="after")
    def _fail_closed_reason_matches_status(self) -> _LegacyV1PromotionObligation:
        if self.status in {"failed", "unknown", "scope_insufficient"} and self.reason is None:
            raise ValueError("unsatisfied_promotion_obligation_requires_reason")
        if self.status == "satisfied" and self.semantic_scope == "scope_insufficient":
            raise ValueError("obligation_class_vacuously_passed")
        return self


class _LegacyV1PromotionRiskSpendSummary(_StrictModel):
    """Frozen pre-N11 risk summary carried by a flat N9 v1 receipt."""

    total_declared_delta: float = Field(ge=0.0)
    budget_delta: float = Field(ge=0.0)
    within_budget: bool
    spend_records: list[_LegacyV1PromotionRiskSpendRecord] = Field(
        default_factory=list, max_length=80
    )
    caveat: str = (
        "The delta claim is conditional on obligation completeness and validator soundness; "
        "pre-N11 N9 records declared spend only, without anytime-valid confidence accounting. "
        "Mitigation before N11 is QuarantineFront plus adversarial validation plus N12 epochs."
    )


class _LegacyV1EvidenceBasis(_StrictModel):
    """Frozen Layer 2 evidence basis nested in a v1 authority boundary."""

    producer_roots: list[Any] = Field(default_factory=list, max_length=80)
    method_refs: list[str] = Field(default_factory=list, max_length=80)
    calibration_refs: list[Any] = Field(default_factory=list, max_length=80)
    counterexamples_closed: list[Any] = Field(default_factory=list, max_length=80)


class _LegacyV1AuthorityBoundary(_StrictModel):
    """Frozen authority boundary shape used by the flat v1 receipt."""

    boundary_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_.-]*$")
    authoritative_for: list[str] = Field(..., min_length=1, max_length=20)
    may_not_use_for: list[str] = Field(..., min_length=1, max_length=20)
    source_authority: Literal[
        "deterministic_producer",
        "governed_config",
        "human_governance",
        "llm_candidate",
        "llm_critic",
        "llm_drafter",
    ]
    posture: Literal["shadow", "advisory", "governed", "production"]
    rule_version_refs: list[str] = Field(..., min_length=1, max_length=20)
    evidence_kind: (
        Literal[
            "measurement",
            "derivation",
            "proxy",
            "transport",
            "bounds",
            "simulation",
            "elicitation",
            "incomparable_meet",
        ]
        | None
    ) = None
    decision_grade: (
        Literal[
            "unsupported",
            "descriptive_only",
            "advisory_admissible",
            "decision_admissible",
        ]
        | None
    ) = None
    evidence_basis: _LegacyV1EvidenceBasis | None = None
    known_limits: list[str] = Field(default_factory=list, max_length=80)

    @model_validator(mode="after")
    def _validate_llm_and_simulation_authority(self) -> _LegacyV1AuthorityBoundary:
        if self.source_authority.startswith("llm_") and self.posture != "shadow":
            raise ValueError("LLM authority boundary must remain shadow")
        if (
            self.evidence_kind == "simulation"
            and self.decision_grade in {"advisory_admissible", "decision_admissible"}
            and not (self.evidence_basis and self.evidence_basis.calibration_refs)
        ):
            raise ValueError("uncalibrated simulation cannot carry admissible authority")
        return self


class _LegacyV1ArtifactRef(_StrictModel):
    """Frozen artifact reference nested in a v1 authority trace."""

    artifact_id: str = Field(..., pattern=r"^(?:[a-z][a-z0-9_.-]*|sha256:[0-9a-f]{64})$")
    artifact_type: str = Field(..., min_length=1, max_length=80)
    content_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    schema_ref: str = Field(..., min_length=1, max_length=200)
    uri: str = Field(..., min_length=1, max_length=300)
    version: str = Field(..., min_length=1, max_length=80)


class _LegacyV1AuthorityDerivationTrace(_StrictModel):
    """Frozen trace schema from the original flat N9 v1 receipt."""

    operation_invocation_id: str = Field(..., min_length=1)
    output_artifact_ref: _LegacyV1ArtifactRef
    declared_authority_transform: dict[str, Any]
    computed_evidence_kind: Literal[
        "measurement",
        "derivation",
        "proxy",
        "transport",
        "bounds",
        "simulation",
        "elicitation",
        "incomparable_meet",
    ]
    computed_decision_grade: Literal[
        "unsupported",
        "descriptive_only",
        "advisory_admissible",
        "decision_admissible",
    ]
    producer_root_classes: list[str]
    method_classification: str
    applicability_result_ref: str
    calibration_refs: list[str] = Field(default_factory=list)
    counterexamples_closed: list[str] = Field(default_factory=list)
    certified_envelope_ref: str | None = None
    unresolved_blockers: list[str] = Field(default_factory=list)
    resulting_authority_boundary_ref: str
    transform_mismatch_disposition: Literal["matched", "downgraded", "rejected", "upgraded"]
    promotion_sequence_ref: str | None = Field(default=None, max_length=300)
    gate_outcome_hash: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    risk_spend_total: float = Field(default=0.0, ge=0.0)
    risk_budget_delta: float | None = Field(default=None, ge=0.0)
    trace_content_hash: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _reject_self_promotion(self) -> _LegacyV1AuthorityDerivationTrace:
        requested_kind = self.declared_authority_transform.get("requested_evidence_kind")
        requested_grade = self.declared_authority_transform.get("requested_decision_grade")
        if self.transform_mismatch_disposition not in {"matched", "downgraded", "rejected"}:
            raise ValueError("authority_transform hints cannot self-promote")
        kind_rank = {
            "unsupported": 0,
            "descriptive_only": 1,
            "advisory_admissible": 2,
            "decision_admissible": 3,
        }
        computed_covers_request = self.computed_evidence_kind == requested_kind
        if requested_kind == "elicitation":
            computed_covers_request = self.computed_evidence_kind != "incomparable_meet"
        elif self.computed_evidence_kind == "measurement":
            computed_covers_request = requested_kind in {
                "derivation",
                "proxy",
                "transport",
                "bounds",
                "simulation",
                "elicitation",
            }
        elif self.computed_evidence_kind == "derivation":
            computed_covers_request = requested_kind in {
                "proxy",
                "transport",
                "bounds",
                "simulation",
                "elicitation",
            }
        kind_self_promotes = isinstance(requested_kind, str) and not computed_covers_request
        grade_self_promotes = (
            isinstance(requested_grade, str)
            and kind_rank.get(requested_grade, 0) > kind_rank[self.computed_decision_grade]
        )
        if self.transform_mismatch_disposition == "matched" and (
            kind_self_promotes or grade_self_promotes
        ):
            raise ValueError("authority_transform hints cannot self-promote")
        if (
            requested_grade == "decision_admissible"
            and self.computed_decision_grade == "decision_admissible"
            and self.unresolved_blockers
        ):
            raise ValueError("authority_transform hints cannot self-promote past blockers")
        return self


class _LegacyCanonicalPromotionReceiptV1(_StrictModel):
    """Original flat N9 v1 receipt shape from the first canonical owner."""

    schema_version: Literal["policyos.policy_design_case.layer3_gy.n9_promotion.v1"] = (
        "policyos.policy_design_case.layer3_gy.n9_promotion.v1"
    )
    candidate_id: str = Field(..., min_length=1)
    status: Literal["grounded_partial_admissible", "shadow", "abstention"]
    promoted: bool
    terminal_kind: Literal[
        "a_spec_gap",
        "tool_failure",
        "composition_invalid",
        "recursive_blocked",
        "search_ceiling_repair_required",
        "human_decision_required",
        "acquisition_required",
        "budget_exhausted",
        "frontier_stable",
        "grounded_admissible",
        "grounded_partial_admissible",
        "grounded_abstention",
    ]
    obligations: tuple[_LegacyV1PromotionObligation, ...]
    risk_spend: _LegacyV1PromotionRiskSpendSummary
    computed_authority_boundary: _LegacyV1AuthorityBoundary
    authority_derivation_trace: _LegacyV1AuthorityDerivationTrace | None = None
    gate_outcome_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    trace_content_hash: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    refusal_reasons: tuple[str, ...] = ()
    value_receipt_ref: str | None = None
    value_method_family: str | None = None
    sequence_ref: str = PROMOTION_SEQUENCE_REF

    @model_validator(mode="after")
    def _promoted_requires_trace(self) -> _LegacyCanonicalPromotionReceiptV1:
        if self.promoted and self.authority_derivation_trace is None:
            raise ValueError("promoted_receipt_requires_authority_derivation_trace")
        if self.promoted and self.status != "grounded_partial_admissible":
            raise ValueError("promoted_receipt_status_mismatch")
        return self

    def historical_projection(self) -> dict[str, Any]:
        """Return only fields physically present in the frozen v1 receipt."""

        return self.model_dump(mode="json", exclude_unset=True)


_V1_CAPTURE_EXTENSION_FIELDS = frozenset(
    {"promotion_lane", "consumer_promotable", "non_promotable_reason", "cg2_resolution_reason"}
)


class _LegacyCanonicalPromotionReceiptV1Captured(_LegacyCanonicalPromotionReceiptV1):
    """Later flat fields persisted under the v1 label before a schema bump."""

    promotion_lane: Literal["production", "contract_testing", "unresolved"]
    consumer_promotable: bool
    non_promotable_reason: str | None
    cg2_resolution_reason: str | None

    @model_validator(mode="after")
    def _captured_status_is_consistent(
        self,
    ) -> _LegacyCanonicalPromotionReceiptV1Captured:
        if self.consumer_promotable and not self.promoted:
            raise ValueError("consumer_promotable_requires_promoted_receipt")
        if self.consumer_promotable and self.promotion_lane != "production":
            raise ValueError("consumer_promotable_requires_production_lane")
        if self.promotion_lane == "contract_testing" and not self.non_promotable_reason:
            raise ValueError("contract_lane_receipt_requires_non_promotable_reason")
        if (
            self.promoted
            and any(obligation.status == "scope_insufficient" for obligation in self.obligations)
            and (self.promotion_lane != "contract_testing" or self.consumer_promotable)
        ):
            raise ValueError("scope_insufficient_cannot_mint_authoritative_promotion")
        return self


class _LegacyCanonicalPromotionReceiptV7(CanonicalPromotionReceipt):
    """Typed v7 history; readable and projectable but never current authority."""

    schema_version: Literal["policyos.policy_design_case.layer3_gy.n9_promotion.v7"] = (
        "policyos.policy_design_case.layer3_gy.n9_promotion.v7"
    )
    owner_projection: _LegacyCanonicalPromotionOwnerProjectionV3History


class _LegacyCanonicalPromotionReceiptV6(CanonicalPromotionReceipt):
    """Exact scope-v3/catalog-only v6 receipt retained solely for historical reads."""

    schema_version: Literal["policyos.policy_design_case.layer3_gy.n9_promotion.v6"] = (
        "policyos.policy_design_case.layer3_gy.n9_promotion.v6"
    )
    owner_projection: _LegacyCanonicalPromotionOwnerProjectionV3


class _LegacyCanonicalPromotionReceiptV5(CanonicalPromotionReceipt):
    """Exact v5/v2 obligation-scope receipt retained only for history reads."""

    schema_version: Literal["policyos.policy_design_case.layer3_gy.n9_promotion.v5"] = (
        "policyos.policy_design_case.layer3_gy.n9_promotion.v5"
    )
    owner_projection: _LegacyCanonicalPromotionOwnerProjectionV3


class _LegacyCanonicalPromotionReceiptV4(_LegacyCanonicalPromotionReceiptV5):
    """Exact v4/v1 obligation-scope receipt retained only for history reads."""

    schema_version: Literal["policyos.policy_design_case.layer3_gy.n9_promotion.v4"] = (
        "policyos.policy_design_case.layer3_gy.n9_promotion.v4"
    )
    owner_projection: _LegacyCanonicalPromotionOwnerProjectionV2


class _LegacyCanonicalPromotionReceiptV3(CanonicalPromotionReceipt):
    """Exact pre-OpenWorldRisk v3 receipt retained only for history reads."""

    schema_version: Literal["policyos.policy_design_case.layer3_gy.n9_promotion.v3"] = (
        GY_PROMOTION_SEQUENCE_SCHEMA_VERSION
    )
    owner_projection: _LegacyCanonicalPromotionOwnerProjectionV1


class _LegacyCanonicalPromotionReceiptV2(_LegacyCanonicalPromotionReceiptV3):
    """Strict v2 custody shape admitted only by the comparison migrator."""

    schema_version: Literal["policyos.policy_design_case.layer3_gy.n9_promotion.v2"] = (
        "policyos.policy_design_case.layer3_gy.n9_promotion.v2"
    )
    obligations: tuple[PromotionObligationDraft, ...]


_LEGACY_PROMOTION_SEQUENCE_SCHEMA_VERSION = "policyos.policy_design_case.layer3_gy.n9_promotion.v2"
_LEGACY_PROMOTION_SEQUENCE_V7_SCHEMA_VERSION = (
    "policyos.policy_design_case.layer3_gy.n9_promotion.v7"
)
_LEGACY_PROMOTION_SEQUENCE_V6_SCHEMA_VERSION = (
    "policyos.policy_design_case.layer3_gy.n9_promotion.v6"
)
_LEGACY_PROMOTION_SEQUENCE_V5_SCHEMA_VERSION = (
    "policyos.policy_design_case.layer3_gy.n9_promotion.v5"
)
_LEGACY_PROMOTION_SEQUENCE_V4_SCHEMA_VERSION = (
    "policyos.policy_design_case.layer3_gy.n9_promotion.v4"
)
_HISTORICAL_PROMOTION_SEQUENCE_SCHEMA_VERSIONS = frozenset(
    {
        _LEGACY_PROMOTION_SEQUENCE_V1_SCHEMA_VERSION,
        _LEGACY_PROMOTION_SEQUENCE_V7_SCHEMA_VERSION,
        _LEGACY_PROMOTION_SEQUENCE_V6_SCHEMA_VERSION,
        _LEGACY_PROMOTION_SEQUENCE_V5_SCHEMA_VERSION,
        _LEGACY_PROMOTION_SEQUENCE_V4_SCHEMA_VERSION,
        GY_PROMOTION_SEQUENCE_SCHEMA_VERSION,
        _LEGACY_PROMOTION_SEQUENCE_SCHEMA_VERSION,
    }
)


def _historical_promotion_non_admission_code(
    schema_version: object,
) -> str | None:
    """Return the typed current-authority refusal for one readable history epoch."""

    if schema_version not in _HISTORICAL_PROMOTION_SEQUENCE_SCHEMA_VERSIONS:
        return None
    if schema_version == _LEGACY_PROMOTION_SEQUENCE_V1_SCHEMA_VERSION:
        return "legacy_n9_v1_authority_not_admitted"
    if schema_version == _LEGACY_PROMOTION_SEQUENCE_V7_SCHEMA_VERSION:
        return "legacy_promotion_epoch_v7_authority_not_admitted"
    if schema_version == _LEGACY_PROMOTION_SEQUENCE_V6_SCHEMA_VERSION:
        return "legacy_obligation_scope_v3_authority_not_admitted"
    if schema_version == _LEGACY_PROMOTION_SEQUENCE_V5_SCHEMA_VERSION:
        return "legacy_obligation_scope_v2_authority_not_admitted"
    if schema_version == _LEGACY_PROMOTION_SEQUENCE_V4_SCHEMA_VERSION:
        return "legacy_obligation_scope_v1_authority_not_admitted"
    return "legacy_open_world_gate_authority_not_admitted"


def _historical_receipt_projection(parsed: BaseModel) -> dict[str, Any]:
    """Serialize a supported receipt model through its own epoch projection."""

    if isinstance(parsed, (_LegacyCanonicalPromotionReceiptV1, CanonicalPromotionReceipt)):
        return parsed.historical_projection()
    raise ValueError("promotion_history_model_unsupported")


def _parse_lossless_historical_receipt[HistoricalModelT: BaseModel](
    model_type: type[HistoricalModelT],
    value: Mapping[str, object],
) -> HistoricalModelT:
    """Validate a historical DTO against that epoch's exact serialized bytes."""

    parsed = model_type.model_validate(value)
    if _canonical_historical_json(_historical_receipt_projection(parsed)) != (
        _canonical_historical_json(dict(value))
    ):
        raise ValueError("promotion_history_payload_not_lossless")
    return parsed


def parse_canonical_promotion_history_receipt(
    value: Mapping[str, object],
) -> (
    CanonicalPromotionReceipt
    | _LegacyCanonicalPromotionReceiptV1
    | _LegacyCanonicalPromotionReceiptV1Captured
    | _LegacyCanonicalPromotionReceiptV7
    | _LegacyCanonicalPromotionReceiptV6
    | _LegacyCanonicalPromotionReceiptV5
    | _LegacyCanonicalPromotionReceiptV4
    | _LegacyCanonicalPromotionReceiptV3
    | _LegacyCanonicalPromotionReceiptV2
):
    """Structurally read exact historical bytes without admitting current authority."""

    schema_version = value.get("schema_version")
    if schema_version == CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION:
        return CanonicalPromotionReceipt.model_validate(value)
    if schema_version == _LEGACY_PROMOTION_SEQUENCE_V1_SCHEMA_VERSION:
        model_type = (
            _LegacyCanonicalPromotionReceiptV1Captured
            if _V1_CAPTURE_EXTENSION_FIELDS.intersection(value)
            else _LegacyCanonicalPromotionReceiptV1
        )
        return _parse_lossless_historical_receipt(model_type, value)
    if schema_version == _LEGACY_PROMOTION_SEQUENCE_V7_SCHEMA_VERSION:
        return _parse_lossless_historical_receipt(
            _LegacyCanonicalPromotionReceiptV7,
            value,
        )
    if schema_version == _LEGACY_PROMOTION_SEQUENCE_V6_SCHEMA_VERSION:
        return _parse_lossless_historical_receipt(
            _LegacyCanonicalPromotionReceiptV6,
            value,
        )
    if schema_version == _LEGACY_PROMOTION_SEQUENCE_V5_SCHEMA_VERSION:
        return _parse_lossless_historical_receipt(
            _LegacyCanonicalPromotionReceiptV5,
            value,
        )
    if schema_version == _LEGACY_PROMOTION_SEQUENCE_V4_SCHEMA_VERSION:
        return _parse_lossless_historical_receipt(
            _LegacyCanonicalPromotionReceiptV4,
            value,
        )
    if schema_version == GY_PROMOTION_SEQUENCE_SCHEMA_VERSION:
        return _parse_lossless_historical_receipt(
            _LegacyCanonicalPromotionReceiptV3,
            value,
        )
    if schema_version == _LEGACY_PROMOTION_SEQUENCE_SCHEMA_VERSION:
        return _parse_lossless_historical_receipt(
            _LegacyCanonicalPromotionReceiptV2,
            value,
        )
    raise ValueError("promotion_history_schema_invalid")


CANONICAL_PROMOTION_VERIFICATION_COMPARISON_LEGACY_RULE = (
    "polisyos.runtime.quality.promotion_sequence."
    "canonical_promotion_receipt_verification_projection.v1"
)
CANONICAL_PROMOTION_VERIFICATION_COMPARISON_HISTORY_RULE = (
    "polisyos.runtime.quality.promotion_sequence."
    "canonical_promotion_receipt_verification_projection.v2"
)
CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V4_HISTORY_RULE = (
    "polisyos.runtime.quality.promotion_sequence."
    "canonical_promotion_receipt_verification_projection.v3"
)
CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V5_HISTORY_RULE = (
    "polisyos.runtime.quality.promotion_sequence."
    "canonical_promotion_receipt_verification_projection.v4"
)
CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V6_HISTORY_RULE = (
    "polisyos.runtime.quality.promotion_sequence."
    "canonical_promotion_receipt_verification_projection.v5"
)
CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V7_HISTORY_RULE = (
    "polisyos.runtime.quality.promotion_sequence."
    "canonical_promotion_receipt_verification_projection.v6"
)
CANONICAL_PROMOTION_VERIFICATION_COMPARISON_RULE = (
    "polisyos.runtime.quality.promotion_sequence."
    "canonical_promotion_receipt_verification_projection.v7"
)

_PROMOTION_OWNER_PROJECTION_LINEAGE_FIELDS = frozenset({"projection_hash"})
_PROMOTION_RECEIPT_LINEAGE_FIELDS = frozenset(
    {
        "confidence_ledger_scope_ref",
        "confidence_ledger_head_id",
        "confidence_ledger_head_ref",
        "confidence_ledger_receipt_id",
        "gate_outcome_hash",
        "trace_content_hash",
    }
)
_PROMOTION_CERTIFICATE_LINEAGE_FIELDS = frozenset(
    {
        "deployment_identity",
        "scope_id",
        "scope_anchor_ref",
        "ledger_root_id",
        "ledger_root_ref",
        "head_event_id",
        "head_event_ref",
        "ledger_receipt_id",
        "ledger_receipt_ref",
        "projection_hash",
    }
)
_PROMOTION_LEDGER_ROW_LINEAGE_FIELDS = frozenset(
    {
        "check_id",
        "execution_ordinal",
        "execution_id",
        "claim_execution_binding_hash",
    }
)
_PROMOTION_RISK_SPEND_LINEAGE_FIELDS = frozenset({"n11_confidence_ledger_ref"})
_PROMOTION_OBLIGATION_IDENTITY_FIELDS = frozenset(
    {
        "obligation_role",
        "source_obligation_ref",
        "source_obligation_content_hash",
        "instance_scope_content_hash",
        "identity_provenance",
        "obligation_instance_id",
    }
)
_PROMOTION_TRACE_LINEAGE_FIELDS = frozenset(
    {
        "applicability_result_ref",
        "gate_outcome_hash",
        "confidence_ledger_scope_ref",
        "confidence_ledger_head_id",
        "confidence_ledger_receipt_id",
        "confidence_ledger_projection_hash",
        "trace_content_hash",
    }
)


def _project_typed_fields(
    payload: Mapping[str, Any],
    *,
    model_type: type[BaseModel],
    lineage_fields: frozenset[str],
    context: str,
) -> dict[str, Any]:
    """Remove a typed lineage partition while every new field stays governing."""

    model_fields = frozenset(model_type.model_fields)
    if not lineage_fields <= model_fields:
        raise RuntimeError(f"{context}_lineage_partition_schema_drift")
    if frozenset(payload) != model_fields:
        raise ValueError(f"{context}_typed_payload_shape_drift")
    return {str(key): item for key, item in payload.items() if key not in lineage_fields}


def _project_promotion_receipt_payload(
    full_payload: dict[str, Any],
    *,
    model_type: type[BaseModel],
    owner_model_type: type[BaseModel],
    receipt_lineage_fields: frozenset[str],
) -> dict[str, Any]:
    """Project one already-validated receipt through its typed lineage partitions."""

    projected = _project_typed_fields(
        full_payload,
        model_type=model_type,
        lineage_fields=receipt_lineage_fields,
        context="promotion_receipt",
    )
    projected["owner_projection"] = _project_typed_fields(
        full_payload["owner_projection"],
        model_type=owner_model_type,
        lineage_fields=_PROMOTION_OWNER_PROJECTION_LINEAGE_FIELDS,
        context="promotion_owner_projection",
    )
    full_certificate = full_payload["confidence_ledger_projection"]
    certificate = _project_typed_fields(
        full_certificate,
        model_type=N9PromotionCertificateProjection,
        lineage_fields=_PROMOTION_CERTIFICATE_LINEAGE_FIELDS,
        context="promotion_certificate_projection",
    )
    certificate["promotion_rows"] = [
        _project_typed_fields(
            row,
            model_type=N9PromotionLedgerRow,
            lineage_fields=_PROMOTION_LEDGER_ROW_LINEAGE_FIELDS,
            context="promotion_ledger_row",
        )
        for row in full_certificate["promotion_rows"]
    ]
    projected["confidence_ledger_projection"] = certificate

    for obligation in projected["obligations"]:
        risk_spend = obligation.get("risk_spend")
        if not isinstance(risk_spend, dict):
            continue
        obligation["risk_spend"] = _project_typed_fields(
            risk_spend,
            model_type=PromotionRiskSpendRecord,
            lineage_fields=_PROMOTION_RISK_SPEND_LINEAGE_FIELDS,
            context="promotion_obligation_risk_spend",
        )
        ledger_ref = risk_spend.get("n11_confidence_ledger_ref")
        if isinstance(ledger_ref, str):
            obligation["evidence_refs"] = [
                ref for ref in obligation["evidence_refs"] if ref != ledger_ref
            ]

    projected["risk_spend"]["spend_records"] = [
        _project_typed_fields(
            spend_record,
            model_type=PromotionRiskSpendRecord,
            lineage_fields=_PROMOTION_RISK_SPEND_LINEAGE_FIELDS,
            context="promotion_risk_spend_record",
        )
        for spend_record in full_payload["risk_spend"]["spend_records"]
    ]

    full_trace = full_payload.get("authority_derivation_trace")
    if isinstance(full_trace, dict):
        trace = _project_typed_fields(
            full_trace,
            model_type=AuthorityDerivationTrace,
            lineage_fields=_PROMOTION_TRACE_LINEAGE_FIELDS,
            context="promotion_authority_trace",
        )
        trace["calibration_refs"] = [
            ref
            for ref in full_trace.get("calibration_refs", [])
            if not str(ref).startswith("confidence-check:")
        ]
        projected["authority_derivation_trace"] = trace
    return projected


def _normalize_legacy_promotion_rule_aliases(
    projected: dict[str, Any],
) -> dict[str, Any]:
    """Normalize only typed v2/v3 rule aliases after both raw receipts validate."""

    normalized = copy.deepcopy(projected)

    def alias(value: object) -> object:
        if value == GY_PROMOTION_SEQUENCE_SCHEMA_VERSION:
            return _LEGACY_PROMOTION_SEQUENCE_SCHEMA_VERSION
        return value

    normalized["schema_version"] = alias(normalized["schema_version"])
    certificate = normalized["confidence_ledger_projection"]
    certificate["risk_scope"]["rule_ref"] = alias(certificate["risk_scope"]["rule_ref"])

    boundaries: list[dict[str, Any]] = [normalized["computed_authority_boundary"]]
    owner_projection = normalized["owner_projection"]
    for posture_name in ("s7_delegation_posture", "s8_value_posture"):
        posture = owner_projection.get(posture_name)
        if isinstance(posture, dict):
            boundary = posture.get("authority_boundary")
            if isinstance(boundary, dict):
                boundaries.append(boundary)
    for boundary in boundaries:
        boundary["rule_version_refs"] = [alias(value) for value in boundary["rule_version_refs"]]

    trace = normalized.get("authority_derivation_trace")
    if isinstance(trace, dict):
        output_ref = trace.get("output_artifact_ref")
        if isinstance(output_ref, dict):
            output_ref["schema_ref"] = alias(output_ref.get("schema_ref"))
    return normalized


def _canonical_promotion_receipt_legacy_semantic_projection(
    value: Mapping[str, object],
) -> dict[str, Any]:
    """Down-project strict v2 or v3 custody solely for the v2-to-v3 migration."""

    schema_version = value.get("schema_version")
    if schema_version == GY_PROMOTION_SEQUENCE_SCHEMA_VERSION:
        receipt = _parse_lossless_historical_receipt(
            _LegacyCanonicalPromotionReceiptV3,
            value,
        )
        full_payload = receipt.historical_projection()
        class_rows = [
            _project_typed_fields(
                row,
                model_type=PromotionObligationRecord,
                lineage_fields=_PROMOTION_OBLIGATION_IDENTITY_FIELDS,
                context="promotion_obligation_v2_migration",
            )
            for row in full_payload["obligations"]
            if row.get("obligation_role") == "class_gate"
        ]
        if tuple(row["obligation_class"] for row in class_rows) != tuple(
            item.value for item in PromotionObligationClass
        ):
            raise ValueError("promotion_legacy_class_denominator_mismatch")
        full_payload["obligations"] = class_rows
        model_type: type[BaseModel] = _LegacyCanonicalPromotionReceiptV3
        owner_model_type: type[BaseModel] = _LegacyCanonicalPromotionOwnerProjectionV1
    elif schema_version == _LEGACY_PROMOTION_SEQUENCE_SCHEMA_VERSION:
        receipt = _parse_lossless_historical_receipt(
            _LegacyCanonicalPromotionReceiptV2,
            value,
        )
        full_payload = receipt.historical_projection()
        model_type = _LegacyCanonicalPromotionReceiptV2
        owner_model_type = _LegacyCanonicalPromotionOwnerProjectionV1
    else:
        raise ValueError("promotion_legacy_comparison_schema_invalid")
    if not is_gy_declared_non_authority_block(
        receipt.confidence_ledger_projection.model_dump(mode="json")
    ):
        raise ValueError("promotion_comparison_requires_verification_receipt")
    return _normalize_legacy_promotion_rule_aliases(
        _project_promotion_receipt_payload(
            full_payload,
            model_type=model_type,
            owner_model_type=owner_model_type,
            receipt_lineage_fields=(
                _PROMOTION_RECEIPT_LINEAGE_FIELDS
                | frozenset({"confidence_ledger_semantic_projection"})
            ),
        )
    )


def canonical_promotion_receipt_semantic_projection(
    value: Mapping[str, object],
) -> dict[str, Any]:
    """Project a verified receipt onto its v8 producer-owned semantics.

    The complete raw receipt remains the custody record. Physical ledger
    locators are non-decisive only when the confidence-ledger producer's full
    semantic event lineage is present and content-valid.
    """

    history_code = _historical_promotion_non_admission_code(value.get("schema_version"))
    if history_code is not None:
        parse_canonical_promotion_history_receipt(value)
        raise ValueError(history_code)
    receipt = CanonicalPromotionReceipt.model_validate(value)
    if type(receipt) is not CanonicalPromotionReceipt:
        raise ValueError("legacy_open_world_gate_authority_not_admitted")
    semantic = receipt.confidence_ledger_semantic_projection
    if semantic is None:
        raise ValueError("promotion_comparison_semantic_ledger_missing")
    if not is_gy_declared_non_authority_block(
        receipt.confidence_ledger_projection.model_dump(mode="json")
    ):
        raise ValueError("promotion_comparison_requires_verification_receipt")
    return _project_promotion_receipt_payload(
        receipt.model_dump(mode="json"),
        model_type=CanonicalPromotionReceipt,
        owner_model_type=CanonicalPromotionOwnerProjection,
        receipt_lineage_fields=_PROMOTION_RECEIPT_LINEAGE_FIELDS,
    )


def _canonical_promotion_receipt_v4_semantic_projection(
    value: Mapping[str, object],
) -> dict[str, Any]:
    """Project exact historical v4/v2-owner bytes under their frozen v3 rule ID."""

    receipt = _parse_lossless_historical_receipt(
        _LegacyCanonicalPromotionReceiptV4,
        value,
    )
    if receipt.confidence_ledger_semantic_projection is None:
        raise ValueError("promotion_comparison_semantic_ledger_missing")
    if not is_gy_declared_non_authority_block(
        receipt.confidence_ledger_projection.model_dump(mode="json")
    ):
        raise ValueError("promotion_comparison_requires_verification_receipt")
    return _project_promotion_receipt_payload(
        receipt.historical_projection(),
        model_type=_LegacyCanonicalPromotionReceiptV4,
        owner_model_type=_LegacyCanonicalPromotionOwnerProjectionV2,
        receipt_lineage_fields=_PROMOTION_RECEIPT_LINEAGE_FIELDS,
    )


def _canonical_promotion_receipt_v6_semantic_projection(
    value: Mapping[str, object],
) -> dict[str, Any]:
    """Project exact historical v6 bytes under their frozen v5 comparison rule."""

    receipt = _parse_lossless_historical_receipt(
        _LegacyCanonicalPromotionReceiptV6,
        value,
    )
    if receipt.confidence_ledger_semantic_projection is None:
        raise ValueError("promotion_comparison_semantic_ledger_missing")
    if not is_gy_declared_non_authority_block(
        receipt.confidence_ledger_projection.model_dump(mode="json")
    ):
        raise ValueError("promotion_comparison_requires_verification_receipt")
    return _project_promotion_receipt_payload(
        receipt.historical_projection(),
        model_type=_LegacyCanonicalPromotionReceiptV6,
        owner_model_type=_LegacyCanonicalPromotionOwnerProjectionV3,
        receipt_lineage_fields=_PROMOTION_RECEIPT_LINEAGE_FIELDS,
    )


def _canonical_promotion_receipt_v5_semantic_projection(
    value: Mapping[str, object],
) -> dict[str, Any]:
    """Project exact historical v5/v3-owner bytes under their frozen v4 rule ID."""

    receipt = _parse_lossless_historical_receipt(
        _LegacyCanonicalPromotionReceiptV5,
        value,
    )
    if receipt.confidence_ledger_semantic_projection is None:
        raise ValueError("promotion_comparison_semantic_ledger_missing")
    if not is_gy_declared_non_authority_block(
        receipt.confidence_ledger_projection.model_dump(mode="json")
    ):
        raise ValueError("promotion_comparison_requires_verification_receipt")
    return _project_promotion_receipt_payload(
        receipt.historical_projection(),
        model_type=_LegacyCanonicalPromotionReceiptV5,
        owner_model_type=_LegacyCanonicalPromotionOwnerProjectionV3,
        receipt_lineage_fields=_PROMOTION_RECEIPT_LINEAGE_FIELDS,
    )


def _canonical_promotion_receipt_v7_semantic_projection(
    value: Mapping[str, object],
) -> dict[str, Any]:
    """Project exact historical v7 bytes through frozen owner-v3 profiles."""

    receipt = _parse_lossless_historical_receipt(
        _LegacyCanonicalPromotionReceiptV7,
        value,
    )
    if receipt.confidence_ledger_semantic_projection is None:
        raise ValueError("promotion_comparison_semantic_ledger_missing")
    if not is_gy_declared_non_authority_block(
        receipt.confidence_ledger_projection.model_dump(mode="json")
    ):
        raise ValueError("promotion_comparison_requires_verification_receipt")
    return _project_promotion_receipt_payload(
        receipt.historical_projection(),
        model_type=_LegacyCanonicalPromotionReceiptV7,
        owner_model_type=_LegacyCanonicalPromotionOwnerProjectionV3History,
        receipt_lineage_fields=_PROMOTION_RECEIPT_LINEAGE_FIELDS,
    )


def _canonical_promotion_receipt_v3_semantic_projection(
    value: Mapping[str, object],
) -> dict[str, Any]:
    """Project exact historical v3/v1 bytes under their frozen v2 rule ID."""

    receipt = _parse_lossless_historical_receipt(
        _LegacyCanonicalPromotionReceiptV3,
        value,
    )
    if receipt.confidence_ledger_semantic_projection is None:
        raise ValueError("promotion_comparison_semantic_ledger_missing")
    if not is_gy_declared_non_authority_block(
        receipt.confidence_ledger_projection.model_dump(mode="json")
    ):
        raise ValueError("promotion_comparison_requires_verification_receipt")
    return _project_promotion_receipt_payload(
        receipt.historical_projection(),
        model_type=_LegacyCanonicalPromotionReceiptV3,
        owner_model_type=_LegacyCanonicalPromotionOwnerProjectionV1,
        receipt_lineage_fields=_PROMOTION_RECEIPT_LINEAGE_FIELDS,
    )


CANONICAL_PROMOTION_VERIFICATION_COMPARISON_LEGACY_OWNER_RULE = GyComparisonOwnerRule(
    projector=_canonical_promotion_receipt_legacy_semantic_projection,
    action="project",
    predicate_provenance="recomputed",
)


CANONICAL_PROMOTION_VERIFICATION_COMPARISON_HISTORY_OWNER_RULE = GyComparisonOwnerRule(
    projector=_canonical_promotion_receipt_v3_semantic_projection,
    action="project",
    predicate_provenance="recomputed",
)


CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V4_HISTORY_OWNER_RULE = GyComparisonOwnerRule(
    projector=_canonical_promotion_receipt_v4_semantic_projection,
    action="project",
    predicate_provenance="recomputed",
)


CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V5_HISTORY_OWNER_RULE = GyComparisonOwnerRule(
    projector=_canonical_promotion_receipt_v5_semantic_projection,
    action="project",
    predicate_provenance="recomputed",
)


CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V6_HISTORY_OWNER_RULE = GyComparisonOwnerRule(
    projector=_canonical_promotion_receipt_v6_semantic_projection,
    action="project",
    predicate_provenance="recomputed",
)


CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V7_HISTORY_OWNER_RULE = GyComparisonOwnerRule(
    projector=_canonical_promotion_receipt_v7_semantic_projection,
    action="project",
    predicate_provenance="recomputed",
)


CANONICAL_PROMOTION_VERIFICATION_COMPARISON_OWNER_RULE = GyComparisonOwnerRule(
    projector=canonical_promotion_receipt_semantic_projection,
    action="project",
    predicate_provenance="recomputed",
)


def canonical_promotion_verification_comparison_owner_rule_registry() -> dict[
    str, GyComparisonOwnerRule
]:
    """Return the complete owner registry for readable promotion epochs."""

    return {
        CANONICAL_PROMOTION_VERIFICATION_COMPARISON_LEGACY_RULE: (
            CANONICAL_PROMOTION_VERIFICATION_COMPARISON_LEGACY_OWNER_RULE
        ),
        CANONICAL_PROMOTION_VERIFICATION_COMPARISON_HISTORY_RULE: (
            CANONICAL_PROMOTION_VERIFICATION_COMPARISON_HISTORY_OWNER_RULE
        ),
        CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V4_HISTORY_RULE: (
            CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V4_HISTORY_OWNER_RULE
        ),
        CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V5_HISTORY_RULE: (
            CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V5_HISTORY_OWNER_RULE
        ),
        CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V6_HISTORY_RULE: (
            CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V6_HISTORY_OWNER_RULE
        ),
        CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V7_HISTORY_RULE: (
            CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V7_HISTORY_OWNER_RULE
        ),
        CANONICAL_PROMOTION_VERIFICATION_COMPARISON_RULE: (
            CANONICAL_PROMOTION_VERIFICATION_COMPARISON_OWNER_RULE
        ),
    }


class _CanonicalPromotionComparisonProof:
    """Opaque capability issued only after the live promotion owner validates."""

    __slots__ = ("__weakref__",)

    def __init__(self) -> None:
        raise TypeError("canonical_promotion_comparison_proof_owner_required")


_ISSUED_CANONICAL_PROMOTION_COMPARISON_PROOFS: WeakKeyDictionary[
    _CanonicalPromotionComparisonProof, GyComparisonAdmission
] = WeakKeyDictionary()


def _issue_canonical_promotion_comparison_proof(
    admission: GyComparisonAdmission,
) -> _CanonicalPromotionComparisonProof:
    proof = object.__new__(_CanonicalPromotionComparisonProof)
    _ISSUED_CANONICAL_PROMOTION_COMPARISON_PROOFS[proof] = admission
    return proof


class LegacyPromotionStrangleReceipt(_StrictModel):
    """Source-scan receipt proving policy champion promotion is not live for N9."""

    status: Literal["strangled", "drift"]
    default_sequence_ref: str = PROMOTION_SEQUENCE_REF
    predecessor_ref: str = (
        "polisyos.scientist.methods.search.judge_stack.PolicyPromotionCoordinator"
    )
    live_policy_champion_callers: tuple[str, ...] = ()
    allowed_legacy_helpers: tuple[str, ...] = tuple(sorted(_ALLOWED_POLICY_PROMOTION_CALLERS))
    verified_by: str = PROMOTION_STRANGLE_REF

    @classmethod
    def recompute(cls, repo_root: Path | None = None) -> LegacyPromotionStrangleReceipt:
        """Return the current policy champion-path strangle state."""

        callers = _legacy_policy_promotion_callers((repo_root or Path.cwd()).resolve())
        production_callers = tuple(
            caller
            for caller in callers
            if caller.split(":", 1)[0] not in _ALLOWED_POLICY_PROMOTION_CALLERS
        )
        return cls(
            status="strangled" if not production_callers else "drift",
            live_policy_champion_callers=production_callers,
        )


PromotionContextProvider = Callable[
    [CandidateSummary, DesignProblem],
    Mapping[str, Any],
]


def confidence_risk_scope_for_problem(
    binding: N9DesignProblemBinding,
) -> ConfidenceRiskBudgetScope:
    """Derive the only N11 risk scope admissible for one N9 problem binding."""

    return ConfidenceRiskBudgetScope(
        scope_owner_ref=PROMOTION_SEQUENCE_REF,
        authority_purpose="n9_promotion",
        owner_scope_key=f"design-problem:{binding.design_problem_id}",
        owner_projection_hash=binding.problem_content_hash,
        epoch_ref=None,
        model_ref=binding.model_spec_ref,
        rule_ref=CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION,
        schema_ref=binding.problem_schema_version,
    )


def _owner_projection_from_input(
    promotion_input: CanonicalPromotionInput,
) -> CanonicalPromotionOwnerProjection:
    reference = promotion_input.credal_reference
    payload: dict[str, Any] = {
        "schema_version": CANONICAL_PROMOTION_OWNER_PROJECTION_SCHEMA_VERSION,
        "design_problem_binding": promotion_input.design_problem_binding,
        "candidate_summary": promotion_input.candidate_summary,
        "value_receipt": promotion_input.value_receipt,
        "world_model_record": promotion_input.world_model_record,
        "grounding_decision_certificate": (promotion_input.grounding_decision_certificate),
        "credal_reference": (
            CredalReferencePromotabilityProjection(
                schema_version=reference.schema_version,
                reference_epoch=reference.reference_epoch,
                reference_hash=reference.reference_hash,
                as_of=reference.as_of,
            )
            if reference is not None
            else None
        ),
        "s6_blind_spot_posture": promotion_input.s6_blind_spot_posture,
        "s7_delegation_posture": promotion_input.s7_delegation_posture,
        "s8_value_posture": promotion_input.s8_value_posture,
        "operation_invocation_id": promotion_input.operation_invocation_id,
        "declared_authority_transform": promotion_input.declared_authority_transform,
        "producer_root_classes": promotion_input.producer_root_classes,
        "producer_root_refs": promotion_input.producer_root_refs,
        "verifier_refs": promotion_input.verifier_refs,
        "certificate_offers": promotion_input.certificate_offers,
        "open_world_gate": promotion_input.open_world_gate,
        "epoch_validity_projection": promotion_input.epoch_validity_projection,
        "g4_governed_promotion_ref": promotion_input.g4_governed_promotion_ref,
        "force_proof_timeout": promotion_input.force_proof_timeout,
    }
    payload["projection_hash"] = gy_content_hash(
        CanonicalPromotionOwnerProjection.model_construct(
            **payload,
            projection_hash="sha256:" + "0" * 64,
        ).model_dump(mode="json", exclude={"projection_hash"})
    )
    return CanonicalPromotionOwnerProjection.model_validate(payload)


def _input_from_owner_projection(
    projection: CanonicalPromotionOwnerProjection,
    *,
    repo_root: Path | None,
) -> CanonicalPromotionInput:
    reference = projection.credal_reference
    if reference is None:
        canonical_reference: CredalReference | CredalReferencePromotabilityProjection | None = None
    elif reference.schema_version == CREDAL_REFERENCE_SCHEMA_VERSION:
        canonical_reference = CredalReferencePromotabilityProjection(
            schema_version=reference.schema_version,
            reference_epoch=reference.reference_epoch,
            reference_hash=reference.reference_hash,
            as_of=reference.as_of,
        )
    elif reference.schema_version in {
        "policyos.runtime.grounding_credal_reference.v1",
        CREDAL_REFERENCE_LEGACY_SCHEMA_VERSION,
    }:
        canonical_reference = CredalReference(
            schema_version=reference.schema_version,
            reference_epoch=reference.reference_epoch,
            reference_hash=reference.reference_hash,
            as_of=reference.as_of,
            component_versions={},
            essential_edges={},
        )
    else:
        raise ValueError("promotion_credal_reference_schema_not_supported")
    return CanonicalPromotionInput(
        design_problem_binding=projection.design_problem_binding,
        candidate_summary=projection.candidate_summary,
        value_receipt=projection.value_receipt,
        world_model_record=projection.world_model_record,
        grounding_decision_certificate=projection.grounding_decision_certificate,
        credal_reference=canonical_reference,
        s6_blind_spot_posture=projection.s6_blind_spot_posture,
        s7_delegation_posture=projection.s7_delegation_posture,
        s8_value_posture=projection.s8_value_posture,
        repo_root=repo_root,
        operation_invocation_id=projection.operation_invocation_id,
        declared_authority_transform=projection.declared_authority_transform,
        producer_root_classes=projection.producer_root_classes,
        producer_root_refs=projection.producer_root_refs,
        verifier_refs=projection.verifier_refs,
        certificate_offers=projection.certificate_offers,
        open_world_gate=projection.open_world_gate,
        epoch_validity_projection=projection.epoch_validity_projection,
        g4_governed_promotion_ref=projection.g4_governed_promotion_ref,
        force_proof_timeout=projection.force_proof_timeout,
    )


def _resolve_pre_n9_batch_owner_binding(
    *,
    admitted_batch: core_contracts.PersistedPreN9AdmittedCandidateBatch,
    promotion_runtime: PromotionRuntime,
    problem: DesignProblem | None = None,
) -> tuple[Any, Any]:
    """Reject a shaped batch before any unrelated confidence-ledger mutation."""

    if admitted_batch.batch_content_hash != core_contracts.c4_semantic_digest(
        "pre_n9_admitted_candidate_batch", admitted_batch
    ):
        raise ValueError("pre_n9_admitted_batch_hash_mismatch")
    aggregate = promotion_runtime.context_repository.resolve_verified(
        context_ref=admitted_batch.aggregate_context_ref
    )
    if (
        type(aggregate) is not PersistedPromotionOwnerQueryContext
        or aggregate.serialization_status != "current_serialization"
    ):
        raise ValueError("pre_n9_admitted_batch_aggregate_unresolved")
    if (
        problem is not None
        and aggregate.statement.design_problem_binding_content_hash
        != _semantic_hash("runtime.design_problem", problem)
    ):
        raise ValueError("pre_n9_admitted_batch_problem_mismatch")
    denominator = promotion_runtime.context_repository.resolve_denominator(
        denominator_ref=admitted_batch.candidate_denominator_ref
    )
    denominator_hash = core_contracts.c4_semantic_digest("candidate_denominator", denominator)
    if (
        admitted_batch.candidate_denominator_ref != aggregate.statement.candidate_denominator_ref
        or admitted_batch.candidate_denominator_content_hash
        != aggregate.statement.candidate_denominator_content_hash
        or admitted_batch.candidate_denominator_content_hash != denominator_hash
    ):
        raise ValueError("pre_n9_admitted_batch_denominator_binding_mismatch")
    expected_occurrences = tuple(
        str(ref.artifact_id) for ref in denominator.ordered_occurrence_refs
    )
    observed_occurrences = tuple(
        str(row.candidate_occurrence_ref.artifact_id) for row in admitted_batch.ordered_admissions
    )
    if expected_occurrences != observed_occurrences or denominator.declared_candidate_count != len(
        admitted_batch.ordered_admissions
    ):
        raise ValueError("pre_n9_admitted_batch_denominator_mismatch")
    return aggregate, denominator


class CanonicalN9PromotionPort:
    """N6 PromotionPort implementation backed by the canonical N9 sequence."""

    def __init__(
        self,
        *,
        context_provider: PromotionContextProvider | None = None,
        promotion_runtime: PromotionRuntime | None = None,
        epoch_n9_evidence_resolver: core_contracts.EpochValidityN9EvidenceResolver | None = None,
        repo_root: Path | None = None,
        measurement_catalog: catalog_api.DatasetCatalogGraph | None = None,
        measurement_providers: RetrievalProviders | None = None,
        execution_scope_binding: MeasurementRootExecutionBinding | None = None,
        protected_promotion_signer: core_artifacts.Ed25519Signer | None = None,
    ) -> None:
        source = (
            promotion_runtime.promotion_evidence_source if promotion_runtime is not None else None
        )
        if source is not None:
            if measurement_catalog is None:
                measurement_catalog = source.measurement_catalog
            if measurement_providers is None:
                measurement_providers = source.measurement_providers
            if context_provider is None and promotion_runtime is not None:
                source_store = promotion_runtime.store

                def source_context(
                    summary: CandidateSummary,
                    problem: DesignProblem,
                ) -> Mapping[str, Any]:
                    return source.context_for(
                        candidate_summary=summary,
                        problem=problem,
                        store=source_store,
                    )

                context_provider = source_context
        runtime_epoch_resolver = (
            promotion_runtime.epoch_n9_evidence_resolver if promotion_runtime is not None else None
        )
        if epoch_n9_evidence_resolver is not None and promotion_runtime is None:
            raise ValueError("epoch_n9_evidence_resolver_requires_owner_runtime")
        if (
            epoch_n9_evidence_resolver is not None
            and epoch_n9_evidence_resolver is not runtime_epoch_resolver
        ):
            raise ValueError("epoch_n9_evidence_resolver_owner_mismatch")
        self._measurement_catalog = measurement_catalog
        self._measurement_providers = measurement_providers
        self._execution_scope_binding = execution_scope_binding
        self._context_provider = context_provider
        self._promotion_runtime = promotion_runtime
        self._promotion_evidence_resolver = (
            N9PromotionEvidenceBridgeRepository(
                store=promotion_runtime.store,
                promotion_safety_source_trust=promotion_runtime.promotion_safety_source_trust,
                signature_verifier=promotion_runtime.signature_verifier,
                measurement_catalog=measurement_catalog,
                measurement_providers=measurement_providers,
                execution_scope_binding=execution_scope_binding,
            )
            if promotion_runtime is not None
            else None
        )
        self._epoch_n9_evidence_resolver = runtime_epoch_resolver
        self._repo_root = repo_root
        self._ledger_root = (repo_root or Path(__file__).resolve().parents[4]).resolve()
        self._protected_promotion_signer = protected_promotion_signer

    @property
    def protected_promotion_artifacts(self) -> core_artifacts.ArtifactStore:
        """Return the actual artifact store bound to this N9 instance."""
        if self._promotion_runtime is None:
            raise ProtectedPromotionRefusalError("protected_promotion_n9_source_owner_unavailable")
        return self._promotion_runtime.store

    def issue_protected_promotion_permit(
        self, request: ProtectedPromotionRequest, *, head: ProtectedPromotionHead
    ) -> N9ProtectedPromotionPermit:
        """Issue an exact permit after resolving the appointed action and live evidence."""
        signer = self._protected_promotion_signer
        if signer is None:
            raise ProtectedPromotionRefusalError("protected_promotion_n9_issuer_unavailable")
        head.require_live_request(request, now=datetime.now(UTC))
        payload = read_promotion_selection(self.protected_promotion_artifacts, request)
        if request.scope.purpose == "internal_policy_status_promotion":
            try:
                source = CanonicalPromotionReceipt.model_validate(payload)
            except ValueError as exc:
                raise ProtectedPromotionRefusalError(
                    "protected_promotion_canonical_source_invalid"
                ) from exc
            owner = source.owner_projection
            if (
                owner.design_problem_binding.design_problem_id != request.scope.subject_id
                or owner.candidate_summary.content_hash != str(request.candidate_ref.artifact_id)
                or not source.consumer_promotable
                or not source.promoted
                or source.promotion_lane != "production"
                or source.non_promotable_reason is not None
                or validate_canonical_promotion_receipt(
                    source,
                    repo_root=self._repo_root,
                    open_world_resolver=self.open_world_resolver,
                    epoch_validity_resolver=self.epoch_validity_resolver,
                    promotion_evidence_resolver=self.promotion_evidence_resolver,
                )
            ):
                raise ProtectedPromotionRefusalError(
                    "protected_promotion_canonical_source_not_current"
                )
            try:
                _require_protected_execution_current()
            except ConfidenceLedgerError as exc:
                raise ProtectedPromotionRefusalError(
                    f"confidence_ledger_refused:{exc.code}"
                ) from exc
        return _sign_n9_permit(request=request, head=head, signer=signer, now=datetime.now(UTC))

    @property
    def open_world_resolver(self) -> OpenWorldRiskArtifactResolver | None:
        """Return the independently constructed reader used by decision-front replay."""

        return self._promotion_runtime.resolver if self._promotion_runtime is not None else None

    @property
    def promotion_evidence_resolver(
        self,
    ) -> N9PromotionEvidenceBridgeRepository | None:
        """Return the owner-store reader for N9 producer bridge artifacts."""

        return self._promotion_evidence_resolver

    @property
    def epoch_validity_resolver(
        self,
    ) -> core_contracts.EpochValidityN9EvidenceResolver | None:
        """Return the owner-configured epoch-evidence reader used by replay."""

        return self._epoch_n9_evidence_resolver

    def _open_confidence_ledger_session(
        self,
        binding: N9DesignProblemBinding,
    ) -> ConfidenceLedgerSession:
        """Open or resume the durable N9 risk scope owned by one design problem."""

        return ConfidenceLedgerSession.from_repo(
            self._ledger_root,
            risk_scope=confidence_risk_scope_for_problem(binding),
        )

    @classmethod
    def _for_verification(
        cls,
        *,
        repo_root: Path,
        confidence_ledger_session: ConfidenceLedgerSession | None = None,
        confidence_ledger_session_factory: (
            Callable[[DesignProblem, Sequence[CandidateSummary]], ConfidenceLedgerSession] | None
        ) = None,
    ) -> _VerificationN9PromotionPort:
        """Build a private port whose receipts can never authorize N6."""

        del cls
        if (confidence_ledger_session is None) == (confidence_ledger_session_factory is None):
            raise ValueError("confidence_ledger_verification_session_source_invalid")
        owner_root = repo_root.resolve()
        if owner_root != Path(__file__).resolve().parents[4]:
            raise ValueError("verification_owner_repo_root_invalid")
        if confidence_ledger_session is not None:
            _require_verification_confidence_ledger_session(
                confidence_ledger_session,
                repo_root=owner_root,
            )
        return _VerificationN9PromotionPort(
            repo_root=owner_root,
            confidence_ledger_session=confidence_ledger_session,
            confidence_ledger_session_factory=confidence_ledger_session_factory,
        )

    def deployment_identity_refusal(self, deployment_identity: str | None) -> str | None:
        """Return a typed refusal when N6 identity is absent or not current."""

        if deployment_identity is None:
            return "confidence_ledger_refused:deployment_identity_not_established"
        current_identity = capture_loaded_deployment_identity()
        if current_identity.status != "established":
            code = current_identity.reason_code or "deployment_identity_not_established"
            return f"confidence_ledger_refused:{code}"
        if deployment_identity != current_identity.deployment_identity:
            return "confidence_ledger_refused:deployment_identity_mismatch"
        return None

    def __call__(
        self,
        *,
        admitted_batch: core_contracts.PersistedPreN9AdmittedCandidateBatch | None,
        problem: DesignProblem,
        deployment_identity: str | None,
    ) -> PromotionPortObservation:
        """Certify only when the explicit identity matches canonical admission."""

        identity_refusal = self.deployment_identity_refusal(deployment_identity)
        if identity_refusal is not None:
            return PromotionPortObservation(
                status="not_promoted",
                reason=identity_refusal,
            )
        if self._promotion_runtime is None:
            return PromotionPortObservation(
                status="not_promoted",
                reason="epoch_validity_refused:promotion_runtime_not_established",
            )
        if admitted_batch is None:
            return PromotionPortObservation(
                status="not_promoted",
                reason="epoch_validity_refused:pre_n9_admitted_batch_missing",
            )
        if self._epoch_n9_evidence_resolver is None:
            return PromotionPortObservation(
                status="not_promoted",
                reason="epoch_validity_refused:epoch_validity_owner_not_established",
            )
        aggregate, _denominator = _resolve_pre_n9_batch_owner_binding(
            admitted_batch=admitted_batch,
            promotion_runtime=self._promotion_runtime,
            problem=problem,
        )
        for admission in admitted_batch.ordered_admissions:
            epoch_projection = self._epoch_n9_evidence_resolver.resolve_verified(
                admission=admission,
                expected_design_problem_ref=aggregate.statement.design_problem_binding_ref,
            )
            if isinstance(epoch_projection, core_contracts.EpochValidityGateNonReceipt):
                return PromotionPortObservation(
                    status="not_promoted",
                    reason=f"epoch_validity_refused:{epoch_projection.code}",
                )
        problem_binding = N9DesignProblemBinding.from_problem(problem)
        try:
            confidence_ledger_session = self._open_confidence_ledger_session(problem_binding)
        except ConfidenceLedgerError as exc:
            return PromotionPortObservation(
                status="not_promoted",
                certified_candidate_ids=(),
                reason=f"confidence_ledger_refused:{exc.code}",
                receipts=(),
                strangle_receipt=LegacyPromotionStrangleReceipt.recompute(
                    self._repo_root
                ).model_dump(mode="json"),
            )
        if (
            not confidence_ledger_session.is_authority_session
            or confidence_ledger_session.deployment_identity != deployment_identity
        ):
            return PromotionPortObservation(
                status="not_promoted",
                reason="confidence_ledger_refused:deployment_identity_mismatch",
            )
        return self._evaluate_admitted_batch(
            admitted_batch=admitted_batch,
            problem=problem,
            problem_binding=problem_binding,
            confidence_ledger_session=confidence_ledger_session,
        )

    def _replay_admitted_batch_for_verification(
        self,
        *,
        admitted_batch: core_contracts.PersistedPreN9AdmittedCandidateBatch,
        problem: DesignProblem,
        confidence_ledger_session: ConfidenceLedgerSession,
    ) -> PromotionPortObservation:
        """Reopen owner evidence under an isolated ledger without issuing authority."""
        root = Path(__file__).resolve().parents[4]
        if self._ledger_root != root:
            raise ValueError("verification_owner_repo_root_invalid")
        _require_verification_confidence_ledger_session(confidence_ledger_session, repo_root=root)
        if admitted_batch is None or self._promotion_runtime is None:
            raise ValueError("pre_n9_admitted_batch_composition_mismatch")
        return self._evaluate_admitted_batch(
            admitted_batch=admitted_batch,
            problem=problem,
            problem_binding=N9DesignProblemBinding.from_problem(problem),
            confidence_ledger_session=confidence_ledger_session,
        )

    def _evaluate_admitted_batch(
        self,
        *,
        admitted_batch: core_contracts.PersistedPreN9AdmittedCandidateBatch,
        problem: DesignProblem,
        problem_binding: N9DesignProblemBinding,
        confidence_ledger_session: ConfidenceLedgerSession,
    ) -> PromotionPortObservation:
        """Share the owner-bound input path while preserving the ledger's provenance."""
        return _run_n9_promotion_port_batch(
            admitted_batch=admitted_batch,
            problem=problem,
            problem_binding=problem_binding,
            context_provider=self._context_provider,
            measurement_catalog=self._measurement_catalog,
            measurement_providers=self._measurement_providers,
            promotion_runtime=self._promotion_runtime,
            epoch_n9_evidence_resolver=self._epoch_n9_evidence_resolver,
            execution_scope_binding=self._execution_scope_binding,
            repo_root=self._repo_root,
            confidence_ledger_session=confidence_ledger_session,
        )


class _VerificationN9PromotionPort:
    """Private N6 checker port over an isolated verification ledger."""

    def __init__(
        self,
        *,
        repo_root: Path,
        confidence_ledger_session: ConfidenceLedgerSession | None,
        confidence_ledger_session_factory: (
            Callable[[DesignProblem, Sequence[CandidateSummary]], ConfidenceLedgerSession] | None
        ),
    ) -> None:
        self._repo_root = repo_root.resolve()
        self._confidence_ledger_session = confidence_ledger_session
        self._confidence_ledger_session_factory = confidence_ledger_session_factory

    def __call__(
        self,
        *,
        summaries: Sequence[CandidateSummary],
        problem: DesignProblem,
    ) -> PromotionPortObservation:
        """Replay owners while emitting no consumer certification."""

        session = (
            self._confidence_ledger_session_factory(problem, summaries)
            if self._confidence_ledger_session_factory is not None
            else self._confidence_ledger_session
        )
        if session is None:
            raise ValueError("confidence_ledger_verification_session_source_invalid")
        _require_verification_confidence_ledger_session(session, repo_root=self._repo_root)
        return _run_n9_promotion_port_batch(
            summaries=summaries,
            problem=problem,
            problem_binding=N9DesignProblemBinding.from_problem(problem),
            context_provider=None,
            promotion_runtime=None,
            repo_root=self._repo_root,
            confidence_ledger_session=session,
        )


def _run_n9_promotion_port_batch(
    *,
    measurement_catalog: catalog_api.DatasetCatalogGraph | None = None,
    measurement_providers: RetrievalProviders | None = None,
    admitted_batch: core_contracts.PersistedPreN9AdmittedCandidateBatch | None = None,
    summaries: Sequence[CandidateSummary] = (),
    problem: DesignProblem,
    problem_binding: N9DesignProblemBinding,
    context_provider: PromotionContextProvider | None,
    promotion_runtime: PromotionRuntime | None,
    epoch_n9_evidence_resolver: core_contracts.EpochValidityN9EvidenceResolver | None = None,
    execution_scope_binding: MeasurementRootExecutionBinding | None = None,
    repo_root: Path | None,
    confidence_ledger_session: ConfidenceLedgerSession,
) -> PromotionPortObservation:
    """Run one adaptive batch against a pre-authorized ledger session."""

    expected_scope = confidence_risk_scope_for_problem(problem_binding)
    if confidence_ledger_session.risk_scope != expected_scope:
        raise ValueError("confidence_ledger_scope_binding_mismatch")
    verification = confidence_ledger_session.authority_provenance == "verification"
    promotion_evidence_resolver = (
        N9PromotionEvidenceBridgeRepository(
            store=promotion_runtime.store,
            promotion_safety_source_trust=promotion_runtime.promotion_safety_source_trust,
            signature_verifier=promotion_runtime.signature_verifier,
            measurement_catalog=measurement_catalog,
            measurement_providers=measurement_providers,
            execution_scope_binding=execution_scope_binding,
        )
        if promotion_runtime is not None
        else None
    )
    epoch_projections: tuple[core_contracts.EpochValidityN9Projection | None, ...]
    open_world_gates: tuple[OpenWorldRiskPromotionGate | None, ...]
    if admitted_batch is not None:
        if (
            promotion_runtime is None
            or epoch_n9_evidence_resolver is None
            or epoch_n9_evidence_resolver is not promotion_runtime.epoch_n9_evidence_resolver
            or summaries
        ):
            raise ValueError("pre_n9_admitted_batch_composition_mismatch")
        aggregate, _denominator = _resolve_pre_n9_batch_owner_binding(
            admitted_batch=admitted_batch,
            promotion_runtime=promotion_runtime,
            problem=problem,
        )
        if verification:
            owner_root = Path(__file__).resolve().parents[4]
            _require_verification_confidence_ledger_session(
                confidence_ledger_session, repo_root=owner_root
            )
        if problem_binding != N9DesignProblemBinding.from_problem(problem):
            raise ValueError("pre_n9_admitted_batch_problem_mismatch")
        resolved_summaries: list[CandidateSummary] = []
        resolved_epoch: list[core_contracts.EpochValidityN9Projection] = []
        resolved_open_world: list[OpenWorldRiskPromotionGate] = []
        for admission in admitted_batch.ordered_admissions:
            occurrence = promotion_runtime.context_repository.resolve_occurrence(
                occurrence_ref=admission.candidate_occurrence_ref
            )
            if admission.candidate_occurrence_content_hash != core_contracts.c4_semantic_digest(
                "candidate_occurrence", occurrence
            ):
                raise ValueError("pre_n9_admitted_occurrence_hash_mismatch")
            projection = epoch_n9_evidence_resolver.resolve_verified(
                admission=admission,
                expected_design_problem_ref=aggregate.statement.design_problem_binding_ref,
            )
            if isinstance(projection, core_contracts.EpochValidityGateNonReceipt):
                return PromotionPortObservation(
                    status="not_promoted",
                    reason=f"epoch_validity_refused:{projection.code}",
                )
            verified_open_world = (
                promotion_runtime.open_world_authority.prepare_verified_projection(
                    bound_member_ref=admission.bound_member_ref
                )
            )
            if not isinstance(verified_open_world, VerifiedOpenWorldRiskVector):
                return PromotionPortObservation(
                    status="not_promoted",
                    reason=f"open_world_risk_refused:{verified_open_world.code}",
                )
            resolved_summaries.append(occurrence.candidate_summary)
            resolved_epoch.append(projection)
            resolved_open_world.append(
                OpenWorldRiskPromotionGate.from_verified(
                    verified_open_world,
                    aggregate_context_content_hash=(admission.aggregate_context_content_hash),
                    bound_member_content_hash=admission.bound_member_content_hash,
                    candidate_occurrence_content_hash=(admission.candidate_occurrence_content_hash),
                )
            )
        summaries = tuple(resolved_summaries)
        epoch_projections = tuple(resolved_epoch)
        open_world_gates = tuple(resolved_open_world)
    else:
        if not verification:
            return PromotionPortObservation(
                status="not_promoted",
                certified_candidate_ids=(),
                reason="epoch_validity_refused:pre_n9_admitted_batch_missing",
                receipts=(),
                strangle_receipt=LegacyPromotionStrangleReceipt.recompute(repo_root).model_dump(
                    mode="json"
                ),
            )
        epoch_projections = tuple(None for _ in summaries)
        open_world_gates = tuple(None for _ in summaries)
    contexts = tuple(
        dict(context_provider(summary, problem)) if context_provider is not None else {}
        for summary in summaries
    )
    if any("open_world_gate" in context for context in contexts):
        raise ValueError("promotion_context_cannot_supply_open_world_gate")
    legacy_gate_predicates = frozenset({"admissibility", "effective_independence"})
    if any(legacy_gate_predicates.intersection(context) for context in contexts):
        raise ValueError("promotion_context_cannot_supply_gate_predicate")
    receipts_with_inputs: list[tuple[CanonicalPromotionReceipt, CanonicalPromotionInput]] = []
    for summary, context, open_world_gate, epoch_projection in zip(
        summaries,
        contexts,
        open_world_gates,
        epoch_projections,
        strict=True,
    ):
        value_receipt = context.get("value_receipt", summary.value_receipt)
        promotion_input = CanonicalPromotionInput(
            design_problem_binding=problem_binding,
            candidate_summary=summary,
            value_receipt=value_receipt,
            world_model_record=context.get("world_model_record"),
            grounding_decision_certificate=context.get("grounding_decision_certificate"),
            credal_reference=context.get("credal_reference"),
            s6_blind_spot_posture=context.get("s6_blind_spot_posture"),
            s7_delegation_posture=context.get("s7_delegation_posture"),
            s8_value_posture=context.get("s8_value_posture"),
            repo_root=repo_root,
            operation_invocation_id=str(
                context.get("operation_invocation_id")
                or f"n9.{problem.design_problem_id}.{summary.candidate_id}"
            ),
            declared_authority_transform=dict(context.get("declared_authority_transform") or {}),
            producer_root_classes=tuple(
                str(item)
                for item in context.get(
                    "producer_root_classes",
                    ("deterministic_producer",),
                )
            ),
            producer_root_refs=tuple(context.get("producer_root_refs") or ()),
            verifier_refs=tuple(context.get("verifier_refs") or ()),
            certificate_offers=tuple(context.get("certificate_offers") or ()),
            open_world_gate=open_world_gate,
            epoch_validity_projection=epoch_projection,
            g4_governed_promotion_ref=context.get(
                "g4_governed_promotion_ref",
                "g4-promotion-record:g4-request:ua-msme-source-only-valid",
            ),
            force_proof_timeout=bool(context.get("force_proof_timeout", False)),
        )
        promotion_input = _bind_production_promotion_evidence(
            promotion_input,
            context=context,
            repository=promotion_evidence_resolver,
        )
        runner = (
            _run_canonical_promotion_sequence_for_verification
            if verification
            else _run_canonical_promotion_sequence_with_owner_gate
        )
        receipts_with_inputs.append(
            (
                runner(
                    promotion_input,
                    confidence_ledger_session=confidence_ledger_session,
                    promotion_evidence_resolver=promotion_evidence_resolver,
                ),
                promotion_input,
            )
        )
    final_ledger_receipt = confidence_ledger_session.receipt()
    final_ledger_projection = project_n9_promotion_certificate(
        final_ledger_receipt,
        session=confidence_ledger_session,
    )
    final_ledger_semantic_projection = project_n9_promotion_semantic_ledger(
        final_ledger_receipt,
        session=confidence_ledger_session,
    )
    receipts = [
        _rebind_promotion_receipt_to_ledger_head(
            receipt,
            promotion_input=promotion_input,
            registry=confidence_ledger_session.registry,
            ledger_receipt=final_ledger_receipt,
            ledger_projection=final_ledger_projection,
            ledger_semantic_projection=final_ledger_semantic_projection,
            promotion_evidence_resolver=promotion_evidence_resolver,
        )
        for receipt, promotion_input in receipts_with_inputs
    ]
    certified = tuple(
        receipt.candidate_id
        for receipt in receipts
        if (not verification and receipt.promoted and receipt.consumer_promotable)
    )
    return PromotionPortObservation(
        status="certified_current_valid" if certified else "not_promoted",
        certified_candidate_ids=certified,
        reason=(
            "canonical_n9_sequence_certified_current_valid"
            if certified
            else (
                "verification_n9_sequence_non_consumer"
                if verification
                else "canonical_n9_sequence_returned_shadow"
            )
        ),
        receipts=tuple(receipt.model_dump(mode="json") for receipt in receipts),
        strangle_receipt=LegacyPromotionStrangleReceipt.recompute(repo_root).model_dump(
            mode="json"
        ),
    )


def _normalize_owner_value_for_ledger(value: object) -> object:
    """Project owner content onto ledger-canonical scalars without float ambiguity."""

    if isinstance(value, BaseModel):
        return _normalize_owner_value_for_ledger(value.model_dump(mode="json"))
    if isinstance(value, Mapping):
        return {str(key): _normalize_owner_value_for_ledger(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_normalize_owner_value_for_ledger(item) for item in value]
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    raise TypeError(f"n11_owner_projection_value_invalid:{type(value).__name__}")


def _calibration_owner_projection(
    promotion_input: CanonicalPromotionInput,
) -> object:
    receipt = promotion_input.value_receipt
    if receipt is None:
        return {
            "owner_status": "missing",
            "candidate_id": promotion_input.candidate_summary.candidate_id,
        }
    return _normalize_owner_value_for_ledger(receipt.calibration_receipt)


def _data_trust_owner_projection(
    promotion_input: CanonicalPromotionInput,
) -> object:
    receipt = promotion_input.value_receipt
    if receipt is None:
        return {
            "owner_status": "missing",
            "candidate_id": promotion_input.candidate_summary.candidate_id,
        }
    return _normalize_owner_value_for_ledger(receipt.value_outer_set.data_trust)


def _promotion_offer_claim_scope_ref(
    promotion_input: CanonicalPromotionInput,
    *,
    route: CertificateClassRoute,
    certificate_ref: str,
    data_window_ref: str,
    owner_projection_hash: str,
) -> str:
    """Bind a predictable claim to its candidate, route, owner evidence, and window."""

    binding_hash = gy_content_hash(
        {
            "candidate_id": promotion_input.candidate_summary.candidate_id,
            "candidate_content_hash": promotion_input.candidate_summary.content_hash,
            "certificate_class": route.certificate_class,
            "obligation_class": route.obligation_class,
            "owner_ref": route.owner_ref,
            "verifier_kernel_id": route.verifier_kernel_id,
            "verifier_ref": route.verifier_ref,
            "certificate_ref": certificate_ref,
            "data_window_ref": data_window_ref,
            "owner_projection_hash": owner_projection_hash,
        }
    )
    return f"n9://obligation-binding/{binding_hash}"


def _expected_calibration_check(
    promotion_input: CanonicalPromotionInput,
    *,
    route: CertificateClassRoute,
) -> PromotionCertificateOffer:
    value_receipt = promotion_input.value_receipt
    calibration_ref = (
        value_receipt.calibration_receipt.calibration_record_ref
        if value_receipt is not None
        else None
    ) or f"n8://calibration/{promotion_input.candidate_summary.candidate_id}"
    owner_projection_hash = recompute_confidence_owner_projection_hash(
        _calibration_owner_projection(promotion_input)
    )
    claim_scope_ref = _promotion_offer_claim_scope_ref(
        promotion_input,
        route=route,
        certificate_ref=calibration_ref,
        data_window_ref=calibration_ref,
        owner_projection_hash=owner_projection_hash,
    )
    return PromotionCertificateOffer(
        request_key=(
            f"n9://{promotion_input.candidate_summary.candidate_id}/"
            f"{PromotionObligationClass.CALIBRATION.value}/"
            f"{route.certificate_class}/{calibration_ref}/"
            f"binding/{claim_scope_ref.rsplit('/', maxsplit=1)[-1]}"
        ),
        certificate_class=route.certificate_class,
        certificate_ref=calibration_ref,
        owner_projection_hash=owner_projection_hash,
        claim=PredictableClaimSpec(
            claim_ref=(
                f"n9://candidate/{promotion_input.candidate_summary.candidate_id}/"
                "calibration-promotion"
            ),
            null_ref="n9://null/calibration-claim-not-promotion-valid",
            claim_scope_ref=claim_scope_ref,
            data_window_ref=calibration_ref,
            certificate_role="promotion",
            claim_polarity="false_accept",
        ),
    )


def _expected_data_trust_check(
    promotion_input: CanonicalPromotionInput,
    *,
    route: CertificateClassRoute,
) -> PromotionCertificateOffer:
    value_receipt = promotion_input.value_receipt
    data_ref = (
        value_receipt.value_outer_set.data_trust.authority_ref
        if value_receipt is not None
        else f"n8://data-trust/{promotion_input.candidate_summary.candidate_id}"
    )
    owner_projection_hash = recompute_confidence_owner_projection_hash(
        _data_trust_owner_projection(promotion_input)
    )
    claim_scope_ref = _promotion_offer_claim_scope_ref(
        promotion_input,
        route=route,
        certificate_ref=data_ref,
        data_window_ref=data_ref,
        owner_projection_hash=owner_projection_hash,
    )
    return PromotionCertificateOffer(
        request_key=(
            f"n9://{promotion_input.candidate_summary.candidate_id}/"
            f"{route.obligation_class.value}/{route.certificate_class}/"
            f"{data_ref}/binding/{claim_scope_ref.rsplit('/', maxsplit=1)[-1]}"
        ),
        certificate_class=route.certificate_class,
        certificate_ref=data_ref,
        owner_projection_hash=owner_projection_hash,
        claim=PredictableClaimSpec(
            claim_ref=(
                f"n9://candidate/{promotion_input.candidate_summary.candidate_id}/"
                "data-trust-promotion"
            ),
            null_ref="n9://null/data-trust-claim-not-promotion-valid",
            claim_scope_ref=claim_scope_ref,
            data_window_ref=data_ref,
            certificate_role="promotion",
            claim_polarity="false_accept",
        ),
    )


@dataclass(frozen=True)
class _CodeOwnedPromotionOfferProducer:
    """One N9 owner contract independent of registry-selected instruments."""

    verifier_kernel_id: str
    obligation_class: PromotionObligationClass
    owner_ref: str
    verifier_ref: str
    build_offer: Callable[..., PromotionCertificateOffer]

    def route_matches(self, route: CertificateClassRoute) -> bool:
        """Return whether registry data preserves the code-owned provenance contract."""

        return bool(
            route.obligation_class == self.obligation_class
            and route.owner_ref == self.owner_ref
            and route.verifier_ref == self.verifier_ref
        )


def _code_owned_promotion_offer_producers() -> tuple[
    _CodeOwnedPromotionOfferProducer,
    ...,
]:
    """Return the independent N8 owner census; instruments remain registry data."""

    return (
        _CodeOwnedPromotionOfferProducer(
            verifier_kernel_id="n8_calibration_receipt_recompute_v1",
            obligation_class=PromotionObligationClass.CALIBRATION,
            owner_ref=("polisyos.runtime.quality.generation_cycle.ValueCalibrationReceipt"),
            verifier_ref=("polisyos.runtime.quality.promotion_sequence._calibration_obligation"),
            build_offer=_expected_calibration_check,
        ),
        _CodeOwnedPromotionOfferProducer(
            verifier_kernel_id="n8_data_trust_recompute_v1",
            obligation_class=PromotionObligationClass.DATA,
            owner_ref="polisyos.core.contracts.value_outer_set.DataTrust",
            verifier_ref="polisyos.runtime.quality.promotion_sequence._data_obligation",
            build_offer=_expected_data_trust_check,
        ),
    )


def _owner_offer_for_route(
    promotion_input: CanonicalPromotionInput,
    *,
    route: CertificateClassRoute,
) -> PromotionCertificateOffer | None:
    """Derive current N8 promotion offers from their code-owned owner projections."""

    producer = next(
        (
            item
            for item in _code_owned_promotion_offer_producers()
            if item.verifier_kernel_id == route.verifier_kernel_id
        ),
        None,
    )
    return producer.build_offer(promotion_input, route=route) if producer is not None else None


def _promotion_certificate_offers(
    promotion_input: CanonicalPromotionInput,
    *,
    registry: ConfidenceLedgerRegistry,
) -> tuple[PromotionCertificateOffer, ...]:
    """Recompute the registry routes against an independent code-owned owner census."""

    promotion_routes = tuple(
        route
        for route in registry.certificate_class_routes
        if route.certificate_role == "promotion" and route.claim_polarity == "false_accept"
    )
    for producer in _code_owned_promotion_offer_producers():
        owner_routes = tuple(
            route
            for route in promotion_routes
            if route.verifier_kernel_id == producer.verifier_kernel_id
        )
        if not owner_routes:
            raise ConfidenceLedgerError(
                "promotion_certificate_route_missing_for_owner_producer",
                producer.verifier_kernel_id,
            )
        if any(not producer.route_matches(route) for route in owner_routes):
            raise ConfidenceLedgerError(
                "promotion_certificate_route_owner_contract_mismatch",
                producer.verifier_kernel_id,
            )
    supplied_by_class: dict[str, list[PromotionCertificateOffer]] = {}
    for offer in promotion_input.certificate_offers:
        route = registry.resolve_certificate_route(offer.certificate_class)
        if route not in promotion_routes:
            raise ConfidenceLedgerError(
                "promotion_certificate_offer_route_invalid",
                offer.certificate_class,
            )
        supplied_by_class.setdefault(offer.certificate_class, []).append(offer)
    offers: list[PromotionCertificateOffer] = []
    for route in promotion_routes:
        assertions = list(supplied_by_class.get(route.certificate_class, ()))
        if len(assertions) > 1:
            raise ConfidenceLedgerError(
                "duplicate_promotion_certificate_offer",
                route.certificate_class,
            )
        owner_offer = _owner_offer_for_route(
            promotion_input,
            route=route,
        )
        if owner_offer is None:
            raise ConfidenceLedgerError(
                "promotion_certificate_offer_owner_recomputation_unavailable",
                route.certificate_class,
            )
        if assertions and assertions[0] != owner_offer:
            raise ConfidenceLedgerError(
                "promotion_certificate_offer_assertion_mismatch",
                route.certificate_class,
            )
        offer = owner_offer
        if offer.claim.claim_scope_ref != _promotion_offer_claim_scope_ref(
            promotion_input,
            route=route,
            certificate_ref=offer.certificate_ref,
            data_window_ref=offer.claim.data_window_ref,
            owner_projection_hash=offer.owner_projection_hash,
        ):
            raise ConfidenceLedgerError(
                "promotion_certificate_offer_owner_binding_mismatch",
                route.certificate_class,
            )
        offers.append(offer)
    request_keys = [item.request_key for item in offers]
    if len(request_keys) != len(set(request_keys)):
        raise ConfidenceLedgerError("duplicate_promotion_certificate_offer")
    return tuple(offers)


def _resolve_expected_ledger_check(
    ledger_receipt: ConfidenceLedgerReceipt,
    expected: PromotionCertificateOffer,
) -> ConfidenceLedgerCheck:
    matches = [
        check for check in ledger_receipt.checks if check.request_key == expected.request_key
    ]
    if len(matches) != 1:
        raise ConfidenceLedgerError(
            "promotion_expected_ledger_check_missing",
            expected.request_key,
        )
    check = matches[0]
    claim = expected.claim
    if (
        check.certificate_ref != expected.certificate_ref
        or check.certificate_class != expected.certificate_class
        or check.claim_ref != claim.claim_ref
        or check.null_ref != claim.null_ref
        or check.claim_scope_ref != claim.claim_scope_ref
        or check.data_window_ref != claim.data_window_ref
        or check.certificate_role != claim.certificate_role
        or check.claim_polarity != claim.claim_polarity
    ):
        raise ConfidenceLedgerError("promotion_expected_ledger_check_mismatch")
    return check


def _resolve_expected_ledger_checks(
    ledger_receipt: ConfidenceLedgerReceipt,
    offers: Sequence[PromotionCertificateOffer],
) -> tuple[ConfidenceLedgerCheck, ...]:
    """Resolve all current-candidate rows from the complete ledger receipt."""

    return tuple(_resolve_expected_ledger_check(ledger_receipt, offer) for offer in offers)


def _risk_record_for_check(
    risk_spend: PromotionRiskSpendSummary,
    check: ConfidenceLedgerCheck,
) -> PromotionRiskSpendRecord:
    matches = [
        item
        for item in risk_spend.spend_records
        if item.n11_confidence_ledger_ref == check.check_id
    ]
    if len(matches) != 1:
        raise ConfidenceLedgerError("promotion_risk_record_missing", check.check_id)
    return matches[0]


def _check_binds_compiled_obligation(
    promotion_input: CanonicalPromotionInput,
    *,
    registry: ConfidenceLedgerRegistry,
    obligation: PromotionObligationDraft,
    check: ConfidenceLedgerCheck,
    offers_by_class: Mapping[str, PromotionCertificateOffer],
) -> bool:
    """Recompute the exact owner projection and claim binding for one positive row."""

    certificate_class = check.certificate_class
    if certificate_class is None or check.owner_binding is None:
        return False
    offer = offers_by_class.get(certificate_class)
    if offer is None:
        return False
    route = registry.resolve_certificate_route(certificate_class)
    return bool(
        check.certificate_ref == offer.certificate_ref
        and check.data_window_ref == offer.claim.data_window_ref
        and check.certificate_ref in obligation.evidence_refs
        and check.data_window_ref in obligation.evidence_refs
        and check.owner_binding.owner_projection_hash == offer.owner_projection_hash
        and check.claim_scope_ref
        == _promotion_offer_claim_scope_ref(
            promotion_input,
            route=route,
            certificate_ref=check.certificate_ref,
            data_window_ref=check.data_window_ref,
            owner_projection_hash=offer.owner_projection_hash,
        )
    )


def _bind_certificate_checks_to_obligations(
    promotion_input: CanonicalPromotionInput,
    registry: ConfidenceLedgerRegistry,
    obligations: Sequence[PromotionObligationDraft],
    checks: Sequence[ConfidenceLedgerCheck],
    *,
    risk_spend: PromotionRiskSpendSummary,
) -> tuple[PromotionObligationDraft, ...]:
    """Apply every typed certificate offer through one obligation-class chokepoint."""

    checks_by_class: dict[PromotionObligationClass, list[ConfidenceLedgerCheck]] = {}
    for check in checks:
        checks_by_class.setdefault(check.obligation_class, []).append(check)
    offers_by_class = {
        offer.certificate_class: offer
        for offer in _promotion_certificate_offers(
            promotion_input,
            registry=registry,
        )
    }
    bound: list[PromotionObligationDraft] = []
    for obligation in obligations:
        class_checks = checks_by_class.get(obligation.obligation_class, [])
        if not class_checks or obligation.status != PromotionObligationStatus.SATISFIED:
            bound.append(obligation)
            continue
        supporting = next(
            (
                check
                for check in class_checks
                if check.execution_status == "executed"
                and check.supports_obligation
                and check.eligible_for_promotion
                and _check_binds_compiled_obligation(
                    promotion_input,
                    registry=registry,
                    obligation=obligation,
                    check=check,
                    offers_by_class=offers_by_class,
                )
            ),
            None,
        )
        if supporting is not None:
            bound.append(
                obligation.model_copy(
                    update={
                        "evidence_refs": [*obligation.evidence_refs, supporting.check_id],
                        "risk_spend": _risk_record_for_check(risk_spend, supporting),
                    }
                )
            )
            continue
        refusal = class_checks[-1]
        bound.append(
            _failed_obligation(
                obligation_class=obligation.obligation_class,
                gate_id=obligation.gate_id,
                owner_ref=(
                    "polisyos.runtime.quality.confidence_ledger.validate_confidence_ledger_receipt"
                ),
                detail=(
                    f"{obligation.obligation_class.value} cannot support promotion: "
                    "confidence ledger refusal or owner-claim binding failure "
                    f"{refusal.refusal_code or refusal.outcome}; check does not bind "
                    "the compiled obligation evidence."
                ),
                reason=PromotionFailClosedReason.SINGLE_OBLIGATION_FAIL,
            ).model_copy(
                update={
                    "evidence_refs": [check.check_id for check in class_checks],
                    "risk_spend": _risk_record_for_check(risk_spend, refusal),
                }
            )
        )
    return tuple(bound)


def _build_promotion_receipt_from_owners(
    promotion_input: CanonicalPromotionInput,
    *,
    registry: ConfidenceLedgerRegistry,
    ledger_receipt: ConfidenceLedgerReceipt,
    ledger_projection: N9PromotionCertificateProjection,
    ledger_semantic_projection: N9PromotionSemanticLedgerProjection,
    cg2_attempt: _CG2OwnerPromotabilityAttempt | None = None,
    base_obligations: tuple[PromotionObligationDraft, ...] | None = None,
    evidence_resolutions: Mapping[str, N9PromotionEvidenceResolution] | None = None,
    promotion_safety_resolution: PromotionSafetyResolution | None = None,
) -> CanonicalPromotionReceipt:
    attempt = cg2_attempt or _resolve_cg2_owner_promotability(promotion_input)
    obligations = base_obligations or _compile_obligations(
        promotion_input,
        cg2_attempt=attempt,
        evidence_resolutions=evidence_resolutions,
        promotion_safety_resolution=promotion_safety_resolution,
    )
    expected_checks = _resolve_expected_ledger_checks(
        ledger_receipt,
        _promotion_certificate_offers(
            promotion_input,
            registry=registry,
        ),
    )
    risk_spend = _risk_spend_summary(expected_checks, ledger_projection)
    class_obligations = _bind_certificate_checks_to_obligations(
        promotion_input,
        registry,
        obligations,
        expected_checks,
        risk_spend=risk_spend,
    )
    obligations = _finalize_obligations(
        promotion_input,
        class_obligations,
        evidence_resolutions=evidence_resolutions,
    )
    promotion_lane = _promotion_lane(attempt)
    gate_hash = _gate_outcome_hash(
        obligations,
        open_world_gate=promotion_input.open_world_gate,
        epoch_validity_projection=promotion_input.epoch_validity_projection,
    )
    boundary = _computed_authority_boundary(promotion_input)
    refusal_reasons = _refusal_reasons(
        obligations,
        risk_spend=risk_spend,
        allow_non_authoritative_contract_scope_gaps=(promotion_lane == "contract_testing"),
    )
    if promotion_input.open_world_gate is None and promotion_lane != "contract_testing":
        refusal_reasons.append("open_world_risk:open_world_projection_not_established")
        refusal_reasons = list(dict.fromkeys(refusal_reasons))
    if promotion_input.epoch_validity_projection is None and promotion_lane != "contract_testing":
        refusal_reasons.append("epoch_validity:projection_not_established")
        refusal_reasons = list(dict.fromkeys(refusal_reasons))
    elif (
        promotion_input.open_world_gate is not None
        and promotion_input.open_world_gate.status != "established"
    ):
        refusal_reasons.append("open_world_risk:" + promotion_input.open_world_gate.limitation_code)
        refusal_reasons = list(dict.fromkeys(refusal_reasons))
    promoted = not refusal_reasons
    consumer_promotable = promoted and _cg2_resolution_is_production_promotable(attempt)
    non_promotable_reason = _non_promotable_reason(attempt, promoted=promoted)
    if ledger_projection.authority_provenance == "verification":
        consumer_promotable = False
        non_promotable_reason = _VERIFICATION_NON_PROMOTABLE_REASON
    trace = None
    trace_hash = None
    if promoted:
        trace = _authority_derivation_trace(
            promotion_input,
            obligations=obligations,
            boundary=boundary,
            gate_hash=gate_hash,
            risk_spend=risk_spend,
            confidence_ledger_receipt=ledger_receipt,
            confidence_ledger_projection=ledger_projection,
        )
        trace_hash = recompute_authority_trace_hash(trace)
        trace = trace.model_copy(update={"trace_content_hash": trace_hash})
    return CanonicalPromotionReceipt(
        owner_projection=_owner_projection_from_input(promotion_input),
        candidate_id=promotion_input.candidate_summary.candidate_id,
        status="grounded_partial_admissible" if promoted else "shadow",
        promoted=promoted,
        terminal_kind=(
            SearchTerminalKind.GROUNDED_PARTIAL_ADMISSIBLE
            if promoted
            else SearchTerminalKind.GROUNDED_ABSTENTION
        ),
        obligations=obligations,
        risk_spend=risk_spend,
        confidence_ledger_scope_ref=ledger_projection.scope_id,
        confidence_ledger_head_id=ledger_projection.head_event_id,
        confidence_ledger_head_ref=ledger_projection.head_event_ref,
        confidence_ledger_receipt_id=ledger_projection.ledger_receipt_id,
        confidence_ledger_projection=ledger_projection,
        confidence_ledger_semantic_projection=ledger_semantic_projection,
        computed_authority_boundary=boundary,
        authority_derivation_trace=trace,
        gate_outcome_hash=gate_hash,
        trace_content_hash=trace_hash,
        refusal_reasons=tuple(refusal_reasons),
        value_receipt_ref=(
            promotion_input.value_receipt.value_ref
            if promotion_input.value_receipt is not None
            else None
        ),
        value_method_family=(
            promotion_input.value_receipt.selected_method_fqn
            if promotion_input.value_receipt is not None
            else None
        ),
        promotion_lane=promotion_lane,
        consumer_promotable=consumer_promotable,
        non_promotable_reason=non_promotable_reason,
        cg2_resolution_reason=(
            attempt.resolution.reason if attempt.resolution is not None else None
        ),
    )


def run_canonical_promotion_sequence(
    promotion_input: CanonicalPromotionInput,
    *,
    confidence_ledger_session: ConfidenceLedgerSession,
    promotion_evidence_resolver: N9PromotionEvidenceBridgeRepository | None = None,
) -> CanonicalPromotionReceipt:
    """Run the single canonical N9 sequence over the real owner contracts."""

    if not isinstance(confidence_ledger_session, ConfidenceLedgerSession):
        raise TypeError("confidence_ledger_session_must_be_confidence_ledger_session")
    if not confidence_ledger_session.is_authority_session:
        raise ValueError("confidence_ledger_authority_session_required")
    attempt = _resolve_cg2_owner_promotability(promotion_input)
    if (
        promotion_input.open_world_gate is not None
        and _promotion_lane(attempt) != "contract_testing"
    ):
        raise ValueError("open_world_gate_requires_n9_owner_port")
    return _run_promotion_sequence_with_bound_session(
        promotion_input,
        confidence_ledger_session=confidence_ledger_session,
        promotion_evidence_resolver=promotion_evidence_resolver,
    )


def _run_canonical_promotion_sequence_with_owner_gate(
    promotion_input: CanonicalPromotionInput,
    *,
    confidence_ledger_session: ConfidenceLedgerSession,
    promotion_evidence_resolver: N9PromotionEvidenceBridgeRepository | None = None,
) -> CanonicalPromotionReceipt:
    """Private N9 owner entry after the runtime has independently derived OWR."""

    if not isinstance(confidence_ledger_session, ConfidenceLedgerSession):
        raise TypeError("confidence_ledger_session_must_be_confidence_ledger_session")
    if not confidence_ledger_session.is_authority_session:
        raise ValueError("confidence_ledger_authority_session_required")
    if promotion_input.open_world_gate is None:
        raise ValueError("n9_owner_open_world_gate_missing")
    return _run_promotion_sequence_with_bound_session(
        promotion_input,
        confidence_ledger_session=confidence_ledger_session,
        promotion_evidence_resolver=promotion_evidence_resolver,
    )


def _run_canonical_promotion_sequence_for_verification(
    promotion_input: CanonicalPromotionInput,
    *,
    confidence_ledger_session: ConfidenceLedgerSession,
    promotion_evidence_resolver: N9PromotionEvidenceBridgeRepository | None = None,
) -> CanonicalPromotionReceipt:
    """Replay N9 in an isolated namespace that can never authorize a consumer."""

    if not isinstance(confidence_ledger_session, ConfidenceLedgerSession):
        raise TypeError("confidence_ledger_session_must_be_confidence_ledger_session")
    if (
        confidence_ledger_session.is_authority_session
        or confidence_ledger_session.authority_provenance != "verification"
    ):
        raise ValueError("confidence_ledger_verification_session_required")
    _require_canonical_verification_registry(
        confidence_ledger_session,
        repo_root=Path(__file__).resolve().parents[4],
    )
    return _run_promotion_sequence_with_bound_session(
        promotion_input,
        confidence_ledger_session=confidence_ledger_session,
        promotion_evidence_resolver=promotion_evidence_resolver,
    )


def _execute_promotion_certificate_offers(
    session: ConfidenceLedgerSession,
    offers: Sequence[PromotionCertificateOffer],
) -> tuple[ConfidenceLedgerCheck, ...]:
    """Prepare then close each predictable offer before advancing the ledger head."""

    checks: list[ConfidenceLedgerCheck] = []
    for offer in offers:
        try:
            check = session.prepare_offer(
                history_token=session.observe_history(),
                offer=offer,
            )
        except ConfidenceLedgerError as exc:
            try:
                check = _ledger_check_for_request(
                    session,
                    request_key=offer.request_key,
                )
            except ConfidenceLedgerError:
                raise exc from None
            if check.outcome != "preflight_refusal":
                raise
        if check.outcome == "prepared":
            check = session.execute_check(check)
        checks.append(check)
    return tuple(checks)


def _run_promotion_sequence_with_bound_session(
    promotion_input: CanonicalPromotionInput,
    *,
    confidence_ledger_session: ConfidenceLedgerSession,
    promotion_evidence_resolver: N9PromotionEvidenceBridgeRepository | None = None,
) -> CanonicalPromotionReceipt:
    """Execute one sequence after its authority mode has been checked by a wrapper."""

    expected_scope = confidence_risk_scope_for_problem(promotion_input.design_problem_binding)
    if confidence_ledger_session.risk_scope != expected_scope:
        raise ValueError("confidence_ledger_scope_binding_mismatch")
    _execute_promotion_certificate_offers(
        confidence_ledger_session,
        _promotion_certificate_offers(
            promotion_input,
            registry=confidence_ledger_session.registry,
        ),
    )
    evidence_bundle = _promotion_evidence_resolutions_with_reference(
        promotion_input,
        resolver=promotion_evidence_resolver,
    )
    promotion_input = _input_with_resolved_credal_reference(
        promotion_input,
        evidence_bundle.credal_reference,
    )
    cg2_attempt = _resolve_cg2_owner_promotability(promotion_input)
    evidence_resolutions = evidence_bundle.resolutions
    obligations = _compile_obligations(
        promotion_input,
        cg2_attempt=cg2_attempt,
        evidence_resolutions=evidence_resolutions,
        promotion_safety_resolution=(
            promotion_evidence_resolver.resolve_promotion_safety(promotion_input=promotion_input)
            if promotion_evidence_resolver is not None
            else None
        ),
    )
    ledger_receipt = confidence_ledger_session.receipt()
    ledger_projection = project_n9_promotion_certificate(
        ledger_receipt,
        session=confidence_ledger_session,
    )
    ledger_semantic_projection = project_n9_promotion_semantic_ledger(
        ledger_receipt,
        session=confidence_ledger_session,
    )
    return _build_promotion_receipt_from_owners(
        promotion_input,
        registry=confidence_ledger_session.registry,
        ledger_receipt=ledger_receipt,
        ledger_projection=ledger_projection,
        ledger_semantic_projection=ledger_semantic_projection,
        cg2_attempt=cg2_attempt,
        base_obligations=obligations,
        evidence_resolutions=evidence_resolutions,
    )


def _rebind_promotion_receipt_to_ledger_head(
    receipt: CanonicalPromotionReceipt,
    *,
    promotion_input: CanonicalPromotionInput,
    registry: ConfidenceLedgerRegistry,
    ledger_receipt: ConfidenceLedgerReceipt,
    ledger_projection: N9PromotionCertificateProjection,
    ledger_semantic_projection: N9PromotionSemanticLedgerProjection,
    promotion_evidence_resolver: N9PromotionEvidenceBridgeRepository | None = None,
) -> CanonicalPromotionReceipt:
    """Recompute one candidate decision against the batch's final ledger head."""

    del receipt
    evidence_bundle = _promotion_evidence_resolutions_with_reference(
        promotion_input,
        resolver=promotion_evidence_resolver,
    )
    promotion_input = _input_with_resolved_credal_reference(
        promotion_input,
        evidence_bundle.credal_reference,
    )
    return _build_promotion_receipt_from_owners(
        promotion_input,
        registry=registry,
        ledger_receipt=ledger_receipt,
        ledger_projection=ledger_projection,
        ledger_semantic_projection=ledger_semantic_projection,
        evidence_resolutions=evidence_bundle.resolutions,
        promotion_safety_resolution=(
            promotion_evidence_resolver.resolve_promotion_safety(promotion_input=promotion_input)
            if promotion_evidence_resolver is not None
            else None
        ),
    )


def _ledger_check_for_request(
    session: ConfidenceLedgerSession,
    *,
    request_key: str,
) -> ConfidenceLedgerCheck:
    matches = [check for check in session.receipt().checks if check.request_key == request_key]
    if len(matches) != 1:
        raise ConfidenceLedgerError("ledger_request_resolution_failed", request_key)
    return matches[0]


def _open_projected_confidence_ledger_session(
    projection: N9PromotionCertificateProjection,
    *,
    repo_root: Path | None,
) -> ConfidenceLedgerSession:
    root = (repo_root or Path(__file__).resolve().parents[4]).resolve()
    return ConfidenceLedgerSession.from_repo(
        root,
        risk_scope=projection.risk_scope,
    )


def validate_canonical_promotion_receipt(
    receipt: CanonicalPromotionReceipt | Mapping[str, Any],
    *,
    repo_root: Path | None = None,
    candidate_summary: CandidateSummary | None = None,
    design_problem: DesignProblem | None = None,
    value_receipt: ValueGateReceipt | None = None,
    open_world_resolver: OpenWorldRiskArtifactResolver | None = None,
    epoch_validity_resolver: core_contracts.EpochValidityN9EvidenceResolver | None = None,
    promotion_evidence_resolver: N9PromotionEvidenceBridgeRepository | None = None,
) -> tuple[dict[str, Any], ...]:
    """Recompute an authority-bearing N9 receipt from the canonical deployment."""

    return _validate_promotion_receipt_with_bound_session(
        receipt,
        repo_root=repo_root,
        candidate_summary=candidate_summary,
        design_problem=design_problem,
        value_receipt=value_receipt,
        open_world_resolver=open_world_resolver,
        epoch_validity_resolver=epoch_validity_resolver,
        promotion_evidence_resolver=promotion_evidence_resolver,
        confidence_ledger_session=None,
        expected_authority_provenance="canonical_repo",
    )


def promotion_receipt_allows_decision_front(
    promotion: PromotionPortObservation,
    summary: CandidateSummary,
    *,
    design_problem: DesignProblem | None,
    open_world_resolver: OpenWorldRiskArtifactResolver | None = None,
    epoch_validity_resolver: core_contracts.EpochValidityN9EvidenceResolver | None = None,
    promotion_evidence_resolver: N9PromotionEvidenceBridgeRepository | None = None,
) -> bool:
    """Resolve and validate canonical N9 evidence before decision-front admission."""

    for receipt in promotion.receipts:
        if str(receipt.get("candidate_id") or "") != summary.candidate_id:
            continue
        try:
            parsed = CanonicalPromotionReceipt.model_validate(receipt)
        except ValueError:
            return False
        if type(parsed) is not CanonicalPromotionReceipt:
            return False
        if validate_canonical_promotion_receipt(
            parsed,
            candidate_summary=summary,
            design_problem=design_problem,
            value_receipt=summary.value_receipt,
            open_world_resolver=open_world_resolver,
            epoch_validity_resolver=epoch_validity_resolver,
            promotion_evidence_resolver=promotion_evidence_resolver,
        ):
            return False
        return bool(
            parsed.promoted
            and parsed.consumer_promotable
            and parsed.promotion_lane == "production"
            and not parsed.non_promotable_reason
        )
    return False


def _validate_canonical_promotion_receipt_for_verification(
    receipt: CanonicalPromotionReceipt | Mapping[str, Any],
    *,
    repo_root: Path,
    confidence_ledger_session: ConfidenceLedgerSession,
    candidate_summary: CandidateSummary | None = None,
    design_problem: DesignProblem | None = None,
    value_receipt: ValueGateReceipt | None = None,
    open_world_resolver: OpenWorldRiskArtifactResolver | None = None,
    epoch_validity_resolver: core_contracts.EpochValidityN9EvidenceResolver | None = None,
    promotion_evidence_resolver: N9PromotionEvidenceBridgeRepository | None = None,
) -> tuple[dict[str, Any], ...]:
    """Recompute a non-authority replay receipt against its isolated current head."""

    if repo_root.resolve() != Path(__file__).resolve().parents[4]:
        return ({"code": "verification_owner_repo_root_invalid"},)
    try:
        _require_canonical_verification_registry(
            confidence_ledger_session,
            repo_root=repo_root.resolve(),
        )
    except ValueError:
        return ({"code": "confidence_ledger_verification_registry_invalid"},)
    return _validate_promotion_receipt_with_bound_session(
        receipt,
        repo_root=repo_root,
        candidate_summary=candidate_summary,
        design_problem=design_problem,
        value_receipt=value_receipt,
        open_world_resolver=open_world_resolver,
        epoch_validity_resolver=epoch_validity_resolver,
        promotion_evidence_resolver=promotion_evidence_resolver,
        confidence_ledger_session=confidence_ledger_session,
        expected_authority_provenance="verification",
    )


def admit_canonical_promotion_receipt_for_comparison(
    receipt: CanonicalPromotionReceipt | Mapping[str, Any],
    *,
    repo_root: Path,
    confidence_ledger_session: ConfidenceLedgerSession,
    candidate_summary: CandidateSummary | None = None,
    design_problem: DesignProblem | None = None,
    value_receipt: ValueGateReceipt | None = None,
    open_world_resolver: OpenWorldRiskArtifactResolver | None = None,
    epoch_validity_resolver: core_contracts.EpochValidityN9EvidenceResolver | None = None,
    promotion_evidence_resolver: N9PromotionEvidenceBridgeRepository | None = None,
) -> GyComparisonAdmission:
    """Return a comparison admission after full verification-owner replay.

    The returned value is ephemeral.  It binds one exact live receipt to the
    typed structural projection owned here; it is never serialized into a
    governed artifact and cannot be reconstructed from a provenance string or a
    self-computed projection hash.
    """

    history_code = (
        _historical_promotion_non_admission_code(receipt.get("schema_version"))
        if isinstance(receipt, Mapping)
        else None
    )
    if history_code is not None:
        parse_canonical_promotion_history_receipt(receipt)
        raise ValueError(history_code)
    parsed = (
        receipt
        if type(receipt) is CanonicalPromotionReceipt
        else CanonicalPromotionReceipt.model_validate(receipt)
    )
    if type(parsed) is not CanonicalPromotionReceipt:
        raise ValueError("legacy_open_world_gate_authority_not_admitted")
    issues = _validate_canonical_promotion_receipt_for_verification(
        parsed,
        repo_root=repo_root,
        confidence_ledger_session=confidence_ledger_session,
        candidate_summary=candidate_summary,
        design_problem=design_problem,
        value_receipt=value_receipt,
        open_world_resolver=open_world_resolver,
        epoch_validity_resolver=epoch_validity_resolver,
        promotion_evidence_resolver=promotion_evidence_resolver,
    )
    if issues:
        raise ValueError(
            "promotion_comparison_admission_failed:"
            + json.dumps(issues, sort_keys=True, default=str)
        )
    payload = parsed.model_dump(mode="json")
    # Exercise the projection while the validating session is still live.
    canonical_promotion_receipt_semantic_projection(payload)

    def migrate_legacy(
        previous: Mapping[str, object],
        current: Mapping[str, object],
    ) -> Mapping[str, object]:
        """Admit same-version v8 lineage only; v2/v3/v4/v5/v6/v7 stay history."""

        try:
            current_receipt = CanonicalPromotionReceipt.model_validate(current)
            if current_receipt != parsed:
                raise ValueError("live_receipt_drift")
            previous_schema = previous.get("schema_version")
            if previous_schema == CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION:
                previous_receipt = CanonicalPromotionReceipt.model_validate(previous)
                if previous_receipt.confidence_ledger_semantic_projection is not None:
                    if canonical_promotion_receipt_semantic_projection(
                        previous
                    ) != canonical_promotion_receipt_semantic_projection(current):
                        raise ValueError("current_governing_projection_drift")
                    return previous
                migrated = {str(key): copy.deepcopy(item) for key, item in previous.items()}
                semantic = current_receipt.confidence_ledger_semantic_projection
                if semantic is None:
                    raise ValueError("semantic_projection_missing")
                migrated["confidence_ledger_semantic_projection"] = semantic.model_dump(mode="json")
                migrated_receipt = CanonicalPromotionReceipt.model_validate(migrated)
                migrated_payload = migrated_receipt.model_dump(mode="json")
                if canonical_promotion_receipt_semantic_projection(
                    migrated_payload
                ) != canonical_promotion_receipt_semantic_projection(current):
                    raise ValueError("migrated_semantic_projection_drift")
                return migrated_payload
            # Historical epochs remain structurally readable but cannot be
            # migrated into current authority without a fresh owner replay.
            parse_canonical_promotion_history_receipt(previous)
            raise ValueError(
                _historical_promotion_non_admission_code(previous_schema)
                or "promotion_history_schema_invalid"
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("promotion_legacy_comparison_semantic_mismatch") from exc

    admission = GyComparisonAdmission(
        owner_rule=CANONICAL_PROMOTION_VERIFICATION_COMPARISON_RULE,
        source_content_hash=gy_recorded_content_hash(payload),
        projector=canonical_promotion_receipt_semantic_projection,
        action=CANONICAL_PROMOTION_VERIFICATION_COMPARISON_OWNER_RULE.action,
        predicate_provenance=(
            CANONICAL_PROMOTION_VERIFICATION_COMPARISON_OWNER_RULE.predicate_provenance
        ),
        legacy_migrator=migrate_legacy,
    )
    proof = _issue_canonical_promotion_comparison_proof(admission)
    return replace(admission, producer_proof=proof)


def prove_canonical_promotion_receipt_for_comparison(
    receipt: CanonicalPromotionReceipt | Mapping[str, Any],
    *,
    repo_root: Path,
    confidence_ledger_session: ConfidenceLedgerSession,
    candidate_summary: CandidateSummary | None = None,
    design_problem: DesignProblem | None = None,
    value_receipt: ValueGateReceipt | None = None,
    open_world_resolver: OpenWorldRiskArtifactResolver | None = None,
    epoch_validity_resolver: core_contracts.EpochValidityN9EvidenceResolver | None = None,
    promotion_evidence_resolver: N9PromotionEvidenceBridgeRepository | None = None,
) -> object:
    """Issue an opaque proof after the canonical live comparison admission.

    The proof is process-local and cannot be reconstructed from public
    ``GyComparisonAdmission`` fields. Consumers must return it to this module
    for unwrapping, preserving the live session/candidate validation boundary.
    """

    admission = admit_canonical_promotion_receipt_for_comparison(
        receipt,
        repo_root=repo_root,
        confidence_ledger_session=confidence_ledger_session,
        candidate_summary=candidate_summary,
        design_problem=design_problem,
        value_receipt=value_receipt,
        open_world_resolver=open_world_resolver,
        epoch_validity_resolver=epoch_validity_resolver,
        promotion_evidence_resolver=promotion_evidence_resolver,
    )
    proof = admission.producer_proof
    if proof is None:  # pragma: no cover - owner admission always issues this capability
        raise ValueError("canonical_promotion_comparison_proof_invalid")
    return proof


def canonical_promotion_comparison_admission_from_proof(
    proof: object,
) -> GyComparisonAdmission:
    """Resolve one owner-issued proof to its exact comparison admission."""

    if type(proof) is not _CanonicalPromotionComparisonProof:
        raise ValueError("canonical_promotion_comparison_proof_invalid")
    admission = _ISSUED_CANONICAL_PROMOTION_COMPARISON_PROOFS.get(proof)
    if admission is None:
        raise ValueError("canonical_promotion_comparison_proof_invalid")
    return admission


def _require_verification_confidence_ledger_session(
    session: ConfidenceLedgerSession,
    *,
    repo_root: Path,
) -> None:
    """Require a non-authority verification session from the current owner registry."""

    if session.is_authority_session or session.authority_provenance != "verification":
        raise ValueError("confidence_ledger_verification_session_required")
    _require_canonical_verification_registry(session, repo_root=repo_root)


def _require_canonical_verification_registry(
    session: ConfidenceLedgerSession,
    *,
    repo_root: Path,
) -> None:
    """Bind private replay to the registry owned by the loaded checkout."""

    canonical = load_confidence_ledger_registry(repo_root / DEFAULT_REGISTRY_RELATIVE_PATH)
    if (
        session.registry.content_hash != canonical.content_hash
        or session.registry.source_payload() != canonical.source_payload()
    ):
        raise ValueError("confidence_ledger_verification_registry_invalid")


def _validate_promotion_receipt_with_bound_session(
    receipt: CanonicalPromotionReceipt | Mapping[str, Any],
    *,
    repo_root: Path | None,
    candidate_summary: CandidateSummary | None,
    design_problem: DesignProblem | None,
    value_receipt: ValueGateReceipt | None,
    open_world_resolver: OpenWorldRiskArtifactResolver | None,
    epoch_validity_resolver: core_contracts.EpochValidityN9EvidenceResolver | None,
    promotion_evidence_resolver: N9PromotionEvidenceBridgeRepository | None,
    confidence_ledger_session: ConfidenceLedgerSession | None,
    expected_authority_provenance: Literal["canonical_repo", "verification"],
) -> tuple[dict[str, Any], ...]:
    """Recompute one receipt after its authority mode is fixed by a wrapper."""

    history_code = (
        _historical_promotion_non_admission_code(receipt.get("schema_version"))
        if isinstance(receipt, Mapping)
        else None
    )
    if history_code is not None:
        try:
            parse_canonical_promotion_history_receipt(receipt)
        except ValueError as exc:
            return ({"code": "promotion_receipt_invalid", "error": str(exc)},)
        return ({"code": history_code},)
    if type(receipt) is not CanonicalPromotionReceipt:
        try:
            receipt = CanonicalPromotionReceipt.model_validate(receipt)
        except ValueError as exc:
            return ({"code": "promotion_receipt_invalid", "error": str(exc)},)
    if type(receipt) is not CanonicalPromotionReceipt:
        return ({"code": "legacy_open_world_gate_authority_not_admitted"},)
    if receipt.confidence_ledger_projection.authority_provenance != expected_authority_provenance:
        return ({"code": "confidence_ledger_authority_provenance_invalid"},)
    if expected_authority_provenance == "verification" and (
        confidence_ledger_session is None
        or confidence_ledger_session.is_authority_session
        or confidence_ledger_session.authority_provenance != "verification"
    ):
        return ({"code": "confidence_ledger_verification_session_required"},)
    issues: list[dict[str, Any]] = []
    if candidate_summary is not None and (
        candidate_summary.model_dump(mode="json")
        != receipt.owner_projection.candidate_summary.model_dump(mode="json")
    ):
        issues.append({"code": "promotion_candidate_owner_binding_invalid"})
    try:
        replay_input = _input_from_owner_projection(
            receipt.owner_projection,
            repo_root=repo_root,
        )
    except ValueError as exc:
        issues.append(
            {
                "code": "promotion_owner_projection_invalid",
                "error": str(exc),
            }
        )
        return tuple(issues)
    open_world_gate = replay_input.open_world_gate
    if open_world_gate is not None:
        if open_world_resolver is None:
            issues.append({"code": "open_world_resolver_not_established"})
        else:
            resolved_open_world = open_world_resolver.resolve_verified(
                vector_artifact_ref=open_world_gate.vector_artifact_ref,
                expected_raw_cas_hash=open_world_gate.raw_cas_hash,
                expected_semantic_hash=open_world_gate.semantic_hash,
                requested_query_context_ref=(open_world_gate.requested_query_context_ref),
                expected_aggregate_context_ref=open_world_gate.aggregate_context_ref,
                expected_bound_member_ref=open_world_gate.bound_member_ref,
                expected_candidate_occurrence_ref=(open_world_gate.candidate_occurrence_ref),
                expected_verifier_provenance_ref=(open_world_gate.verifier_provenance_ref),
            )
            if isinstance(resolved_open_world, OpenWorldRiskResolutionNonReceipt):
                issues.append(
                    {
                        "code": resolved_open_world.code,
                        "status": resolved_open_world.status,
                    }
                )
            elif not isinstance(resolved_open_world, VerifiedOpenWorldRiskVector) or (
                resolved_open_world.vector.status != open_world_gate.status
                or resolved_open_world.vector.limitation_code != open_world_gate.limitation_code
                or resolved_open_world.vector.aggregate_context_content_hash
                != open_world_gate.aggregate_context_content_hash
                or resolved_open_world.vector.bound_member_content_hash
                != open_world_gate.bound_member_content_hash
                or resolved_open_world.vector.candidate_occurrence_content_hash
                != open_world_gate.candidate_occurrence_content_hash
                or resolved_open_world.candidate.candidate_id
                != replay_input.candidate_summary.candidate_id
                or resolved_open_world.candidate.candidate_content_hash
                != replay_input.candidate_summary.content_hash
                or resolved_open_world.candidate.candidate_summary_content_hash
                != promotion_candidate_summary_content_hash(replay_input.candidate_summary)
            ):
                issues.append({"code": "open_world_projection_binding_mismatch"})
    epoch_projection = replay_input.epoch_validity_projection
    if epoch_projection is not None:
        if epoch_validity_resolver is None:
            issues.append({"code": "epoch_validity_resolver_not_established"})
        else:
            resolved_epoch = epoch_validity_resolver.resolve_projection_verified(
                projection=epoch_projection,
                expected_problem_content_hash=(
                    replay_input.design_problem_binding.problem_content_hash
                ),
            )
            if isinstance(resolved_epoch, core_contracts.EpochValidityGateNonReceipt):
                issues.append(
                    {
                        "code": resolved_epoch.code,
                        "status": resolved_epoch.status,
                    }
                )
            elif resolved_epoch != epoch_projection:
                issues.append({"code": "epoch_validity_projection_binding_mismatch"})
    evidence_bundle = _promotion_evidence_resolutions_with_reference(
        replay_input,
        resolver=promotion_evidence_resolver,
    )
    replay_input = _input_with_resolved_credal_reference(
        replay_input,
        evidence_bundle.credal_reference,
    )
    replay_cg2_attempt = _resolve_cg2_owner_promotability(replay_input)
    evidence_resolutions = evidence_bundle.resolutions
    replay_base_obligations = _compile_obligations(
        replay_input,
        cg2_attempt=replay_cg2_attempt,
        evidence_resolutions=evidence_resolutions,
        promotion_safety_resolution=(
            promotion_evidence_resolver.resolve_promotion_safety(promotion_input=replay_input)
            if promotion_evidence_resolver is not None
            else None
        ),
    )
    issues.extend(
        _obligation_instance_issues(
            receipt.obligations,
            replay_input=replay_input,
            evidence_resolutions=evidence_resolutions,
        )
    )
    expected_scope = confidence_risk_scope_for_problem(replay_input.design_problem_binding)
    if receipt.confidence_ledger_projection.risk_scope != expected_scope:
        issues.append({"code": "confidence_ledger_scope_binding_mismatch"})
    if design_problem is not None and (
        N9DesignProblemBinding.from_problem(design_problem) != replay_input.design_problem_binding
    ):
        issues.append({"code": "promotion_problem_owner_binding_invalid"})
    if value_receipt is not None and (
        receipt.value_receipt_ref != value_receipt.value_ref
        or replay_input.value_receipt != value_receipt
    ):
        issues.append({"code": "promotion_value_owner_binding_invalid"})
    session = confidence_ledger_session
    validated_ledger: ConfidenceLedgerReceipt | None = None
    expected_semantic_projection: N9PromotionSemanticLedgerProjection | None = None
    try:
        if session is None:
            session = _open_projected_confidence_ledger_session(
                receipt.confidence_ledger_projection,
                repo_root=repo_root,
            )
        if session.risk_scope != expected_scope:
            raise ConfidenceLedgerError("confidence_ledger_scope_binding_mismatch")
        validated_ledger = validate_confidence_ledger_receipt(
            session.receipt(),
            session=session,
        )
        expected_projection = project_n9_promotion_certificate(
            validated_ledger,
            session=session,
        )
        expected_semantic_projection = project_n9_promotion_semantic_ledger(
            validated_ledger,
            session=session,
        )
    except (ConfidenceLedgerError, OSError, ValueError) as exc:
        issues.append(
            {
                "code": "confidence_ledger_recomputation_failed",
                "reason": getattr(exc, "code", type(exc).__name__),
                "detail": getattr(exc, "detail", str(exc)),
            }
        )
        expected_projection = None
    if (
        expected_projection is not None
        and receipt.confidence_ledger_projection != expected_projection
    ):
        issues.append({"code": "confidence_ledger_projection_drift"})
    if (
        expected_semantic_projection is not None
        and receipt.confidence_ledger_semantic_projection != expected_semantic_projection
    ):
        issues.append({"code": "confidence_ledger_semantic_projection_drift"})
    if (
        receipt.risk_spend.total_declared_delta
        != float(receipt.confidence_ledger_projection.total_spend.fraction)
        or receipt.risk_spend.budget_delta
        != float(receipt.confidence_ledger_projection.budget_delta.fraction)
        or receipt.risk_spend.within_budget
        is not receipt.confidence_ledger_projection.within_budget
    ):
        issues.append({"code": "risk_spend_not_derived_from_confidence_ledger"})
    ledger_checks = (
        {item.check_id: item for item in validated_ledger.checks}
        if expected_projection is not None
        else {}
    )
    expected_checks_by_class: dict[PromotionObligationClass, list[ConfidenceLedgerCheck]] = {}
    expected_offers_by_class: dict[str, PromotionCertificateOffer] = {}
    if validated_ledger is not None and session is not None:
        try:
            expected_offers = _promotion_certificate_offers(
                replay_input,
                registry=session.registry,
            )
            expected_checks = _resolve_expected_ledger_checks(
                validated_ledger,
                expected_offers,
            )
        except ConfidenceLedgerError as exc:
            issues.append(
                {
                    "code": "promotion_expected_ledger_check_invalid",
                    "reason": exc.code,
                    "detail": exc.detail,
                }
            )
        else:
            expected_offers_by_class = {offer.certificate_class: offer for offer in expected_offers}
            for check in expected_checks:
                expected_checks_by_class.setdefault(check.obligation_class, []).append(check)
    class_gate_obligations = _class_gate_obligations(receipt.obligations)
    classes = tuple(item.obligation_class for item in class_gate_obligations)
    expected = tuple(PromotionObligationClass)
    denominator_complete = classes == expected
    if not denominator_complete:
        issues.append(
            {
                "code": "promotion_obligation_denominator_mismatch",
                "expected": [item.value for item in expected],
                "actual": [item.value for item in classes],
            }
        )
    for obligation in class_gate_obligations:
        spend = obligation.risk_spend
        if spend is not None:
            check_ref = spend.n11_confidence_ledger_ref
            check = ledger_checks.get(check_ref or "")
            if (
                check is None
                or check.obligation_class != obligation.obligation_class
                or check.certificate_ref != spend.certificate_ref
                or check.instrument_id != spend.instrument
                or float(check.spend.fraction) != spend.declared_delta_spend
            ):
                issues.append(
                    {
                        "code": "obligation_confidence_ledger_binding_invalid",
                        "obligation_class": obligation.obligation_class.value,
                    }
                )
        class_checks = expected_checks_by_class.get(obligation.obligation_class, [])
        ledger_required = bool(class_checks)
        if (
            obligation.status == PromotionObligationStatus.SATISFIED
            and ledger_required
            and not any(
                check.execution_status == "executed"
                and check.supports_obligation
                and check.eligible_for_promotion
                and session is not None
                and _check_binds_compiled_obligation(
                    replay_input,
                    registry=session.registry,
                    obligation=obligation,
                    check=check,
                    offers_by_class=expected_offers_by_class,
                )
                and spend is not None
                and spend.n11_confidence_ledger_ref == check.check_id
                for check in class_checks
            )
        ):
            issues.append(
                {
                    "code": "probabilistic_certificate_bypassed_confidence_ledger",
                    "obligation_class": obligation.obligation_class.value,
                }
            )
        if (
            obligation.status == PromotionObligationStatus.SATISFIED
            and obligation.semantic_scope == "scope_insufficient"
        ):
            issues.append(
                {
                    "code": "obligation_class_vacuously_passed",
                    "obligation_class": obligation.obligation_class.value,
                }
            )
        if (
            obligation.status == PromotionObligationStatus.SCOPE_INSUFFICIENT
            and obligation.semantic_scope != "scope_insufficient"
        ):
            issues.append(
                {
                    "code": "scope_insufficient_semantic_scope_mismatch",
                    "obligation_class": obligation.obligation_class.value,
                }
            )
    decision_risk_spend = receipt.risk_spend.model_copy(
        update={
            "total_declared_delta": (
                float(expected_projection.total_spend.fraction)
                if expected_projection is not None
                else receipt.risk_spend.total_declared_delta
            ),
            "budget_delta": (
                float(expected_projection.budget_delta.fraction)
                if expected_projection is not None
                else receipt.risk_spend.budget_delta
            ),
            "within_budget": (
                expected_projection.within_budget if expected_projection is not None else False
            ),
        }
    )
    expected_refusal_reasons = _refusal_reasons(
        receipt.obligations,
        risk_spend=decision_risk_spend,
        allow_non_authoritative_contract_scope_gaps=(receipt.promotion_lane == "contract_testing"),
    )
    if (
        receipt.owner_projection.open_world_gate is None
        and receipt.promotion_lane != "contract_testing"
    ):
        expected_refusal_reasons.append("open_world_risk:open_world_projection_not_established")
    elif (
        receipt.owner_projection.open_world_gate is not None
        and receipt.owner_projection.open_world_gate.status != "established"
    ):
        expected_refusal_reasons.append(
            "open_world_risk:" + receipt.owner_projection.open_world_gate.limitation_code
        )
    if (
        receipt.owner_projection.epoch_validity_projection is None
        and receipt.promotion_lane != "contract_testing"
    ):
        expected_refusal_reasons.append("epoch_validity:projection_not_established")
    if not denominator_complete:
        expected_refusal_reasons.append("promotion_obligation_denominator_mismatch")
    if expected_projection is None:
        expected_refusal_reasons.append("confidence_ledger_recomputation_failed")
    expected_refusal_reasons = list(dict.fromkeys(expected_refusal_reasons))
    expected_promoted = not expected_refusal_reasons
    expected_status = "grounded_partial_admissible" if expected_promoted else "shadow"
    expected_terminal_kind = (
        SearchTerminalKind.GROUNDED_PARTIAL_ADMISSIBLE
        if expected_promoted
        else SearchTerminalKind.GROUNDED_ABSTENTION
    )
    expected_consumer_promotable = bool(
        expected_promoted
        and receipt.promotion_lane == "production"
        and receipt.non_promotable_reason is None
    )
    if receipt.refusal_reasons != tuple(expected_refusal_reasons):
        issues.append(
            {
                "code": "promotion_refusal_reasons_drift",
                "expected": expected_refusal_reasons,
                "actual": list(receipt.refusal_reasons),
            }
        )
    if receipt.promoted is not expected_promoted:
        issues.append(
            {
                "code": "promotion_promoted_drift",
                "expected": expected_promoted,
                "actual": receipt.promoted,
            }
        )
    if receipt.status != expected_status:
        issues.append(
            {
                "code": "promotion_status_drift",
                "expected": expected_status,
                "actual": receipt.status,
            }
        )
    if receipt.terminal_kind != expected_terminal_kind:
        issues.append(
            {
                "code": "promotion_terminal_kind_drift",
                "expected": expected_terminal_kind.value,
                "actual": receipt.terminal_kind.value,
            }
        )
    if receipt.consumer_promotable is not expected_consumer_promotable:
        issues.append(
            {
                "code": "promotion_consumer_promotable_drift",
                "expected": expected_consumer_promotable,
                "actual": receipt.consumer_promotable,
            }
        )
    trace_present = receipt.authority_derivation_trace is not None
    trace_hash_present = receipt.trace_content_hash is not None
    if trace_present is not expected_promoted or trace_hash_present is not expected_promoted:
        issues.append(
            {
                "code": "promotion_trace_presence_drift",
                "expected": expected_promoted,
                "trace_present": trace_present,
                "trace_hash_present": trace_hash_present,
            }
        )
    scope_gaps = [
        obligation
        for obligation in receipt.obligations
        if obligation.status == PromotionObligationStatus.SCOPE_INSUFFICIENT
    ]
    if (
        receipt.promoted
        and scope_gaps
        and (receipt.promotion_lane != "contract_testing" or receipt.consumer_promotable)
    ):
        issues.append(
            {
                "code": "scope_insufficient_authority_laundering",
                "obligation_classes": [item.obligation_class.value for item in scope_gaps],
            }
        )
    expected_gate_hash = _gate_outcome_hash(
        receipt.obligations,
        open_world_gate=receipt.owner_projection.open_world_gate,
        epoch_validity_projection=(receipt.owner_projection.epoch_validity_projection),
    )
    if receipt.gate_outcome_hash != expected_gate_hash:
        issues.append(
            {
                "code": "gate_outcome_hash_drift",
                "expected": expected_gate_hash,
                "actual": receipt.gate_outcome_hash,
            }
        )
    trace = receipt.authority_derivation_trace
    if receipt.promoted and trace is None:
        issues.append({"code": "promoted_receipt_missing_trace"})
    if trace is not None:
        expected_hash = recompute_authority_trace_hash(trace)
        if trace.trace_content_hash != expected_hash or receipt.trace_content_hash != expected_hash:
            issues.append(
                {
                    "code": "authority_derivation_trace_hash_drift",
                    "expected": expected_hash,
                    "actual": trace.trace_content_hash,
                }
            )
        if trace.gate_outcome_hash != receipt.gate_outcome_hash:
            issues.append({"code": "authority_trace_gate_hash_mismatch"})
        if (
            trace.confidence_ledger_receipt_id != receipt.confidence_ledger_receipt_id
            or trace.confidence_ledger_projection_hash
            != receipt.confidence_ledger_projection.projection_hash
        ):
            issues.append({"code": "authority_trace_confidence_ledger_mismatch"})
    expected_receipt: CanonicalPromotionReceipt | None = None
    if (
        validated_ledger is not None
        and expected_projection is not None
        and expected_semantic_projection is not None
        and session is not None
    ):
        try:
            expected_receipt = _build_promotion_receipt_from_owners(
                replay_input,
                registry=session.registry,
                ledger_receipt=validated_ledger,
                ledger_projection=expected_projection,
                ledger_semantic_projection=expected_semantic_projection,
                cg2_attempt=replay_cg2_attempt,
                base_obligations=replay_base_obligations,
                evidence_resolutions=evidence_resolutions,
            )
        except ConfidenceLedgerError as exc:
            if exc.code in {
                "promotion_expected_ledger_check_missing",
                "promotion_expected_ledger_check_mismatch",
            }:
                if not any(
                    issue["code"] == "probabilistic_certificate_bypassed_confidence_ledger"
                    for issue in issues
                ):
                    issues.append(
                        {
                            "code": ("probabilistic_certificate_bypassed_confidence_ledger"),
                            "reason": exc.code,
                        }
                    )
            else:
                issues.append(
                    {
                        "code": "promotion_owner_recomputation_failed",
                        "reason": exc.code,
                    }
                )
    owner_fields = (
        "owner_projection",
        "candidate_id",
        "status",
        "promoted",
        "terminal_kind",
        "obligations",
        "risk_spend",
        "computed_authority_boundary",
        "authority_derivation_trace",
        "gate_outcome_hash",
        "trace_content_hash",
        "refusal_reasons",
        "value_receipt_ref",
        "value_method_family",
        "promotion_lane",
        "consumer_promotable",
        "non_promotable_reason",
        "cg2_resolution_reason",
        "sequence_ref",
    )
    if expected_receipt is not None and not issues:
        changed = [
            field
            for field in owner_fields
            if getattr(receipt, field) != getattr(expected_receipt, field)
        ]
        if changed:
            issues.append(
                {
                    "code": "promotion_owner_recomputation_drift",
                    "fields": changed,
                }
            )
    return tuple(issues)


def recompute_authority_trace_hash(trace: AuthorityDerivationTrace) -> str:
    """Return the content hash for a trace excluding its self hash field."""

    return gy_content_hash(trace.model_dump(mode="json", exclude={"trace_content_hash"}))


def _resolve_cg2_owner_promotability(
    promotion_input: CanonicalPromotionInput,
) -> _CG2OwnerPromotabilityAttempt:
    owner_ref = "polisyos.runtime.quality.grounding_bind.resolve_grounding_decision_promotability"
    certificate = promotion_input.grounding_decision_certificate
    reference = promotion_input.credal_reference
    if certificate is None or reference is None:
        return _CG2OwnerPromotabilityAttempt(resolution=None, owner_ref=owner_ref)
    if not isinstance(reference, CredalReference):
        return _CG2OwnerPromotabilityAttempt(resolution=None, owner_ref=owner_ref)
    resolver = resolve_grounding_decision_promotability
    if certificate.authority_scope == "contract_testing":
        resolver = resolve_grounding_decision_promotability_for_contract_testing
        owner_ref = (
            "polisyos.runtime.quality.grounding_bind."
            "resolve_grounding_decision_promotability_for_contract_testing"
        )
    try:
        resolution = resolver(certificate, reference)
    except Exception as exc:  # pragma: no cover - reported as typed refusal.
        return _CG2OwnerPromotabilityAttempt(
            resolution=None,
            owner_ref=owner_ref,
            error=repr(exc),
        )
    return _CG2OwnerPromotabilityAttempt(resolution=resolution, owner_ref=owner_ref)


def _cg2_resolution_is_contract_lane_bind(
    resolution: GroundingPromotabilityResolution,
) -> bool:
    return (
        resolution.decision == "bind"
        and resolution.authority_scope == "contract_testing"
        and resolution.store_authority_scope == "contract_testing"
        and resolution.reason
        in {"non_production_anchor_scope", "synthetic_input_cannot_grant_authority"}
        and resolution.content_hash_valid
        and resolution.reference_epoch_match
        and not resolution.promotable
        and not resolution.certificate_promotable_claim
        and resolution.owned_anchor_id is not None
        and resolution.certificate_anchor_content_hash is not None
        and resolution.certificate_anchor_content_hash == resolution.store_anchor_content_hash
    )


def _cg2_resolution_is_production_promotable(
    attempt: _CG2OwnerPromotabilityAttempt,
) -> bool:
    resolution = attempt.resolution
    return bool(
        resolution is not None
        and resolution.promotable
        and resolution.authority_scope == "production"
        and resolution.store_authority_scope == "production"
    )


def _promotion_lane(
    attempt: _CG2OwnerPromotabilityAttempt,
) -> Literal["production", "contract_testing", "unresolved"]:
    resolution = attempt.resolution
    if resolution is None:
        return "unresolved"
    if (
        resolution.authority_scope == "contract_testing"
        or resolution.store_authority_scope == "contract_testing"
    ):
        return "contract_testing"
    return "production"


def _non_promotable_reason(
    attempt: _CG2OwnerPromotabilityAttempt,
    *,
    promoted: bool,
) -> str | None:
    resolution = attempt.resolution
    del promoted
    if resolution is None or _cg2_resolution_is_production_promotable(attempt):
        return None
    return resolution.reason


def _compile_obligations(
    promotion_input: CanonicalPromotionInput,
    *,
    cg2_attempt: _CG2OwnerPromotabilityAttempt,
    evidence_resolutions: Mapping[str, N9PromotionEvidenceResolution] | None = None,
    promotion_safety_resolution: PromotionSafetyResolution | None = None,
) -> tuple[PromotionObligationDraft, ...]:
    receipt = promotion_input.value_receipt
    summary = promotion_input.candidate_summary
    obligations = [
        _syntax_obligation(promotion_input),
        _type_obligation(receipt),
        _slot_obligation(promotion_input),
        _param_obligation(promotion_input),
        _coupling_obligation(summary),
        _effect_obligation(_evidence_resolution(evidence_resolutions, "effect_obligation")),
        _identification_obligation(promotion_input, cg2_attempt=cg2_attempt),
        _calibration_obligation(receipt),
        _measurement_obligation(_evidence_resolution(evidence_resolutions, "measurement_root")),
        _data_obligation(receipt),
        _implementation_obligation(promotion_input.s6_blind_spot_posture),
        _equilibrium_obligation(receipt),
        evaluate_s7_mandate_delegation_promotion_gate(
            promotion_input.s7_delegation_posture,
            blind_spot_posture=promotion_input.s6_blind_spot_posture,
        ),
        _eval_safety_obligation(receipt, resolution=promotion_safety_resolution),
        _value_obligation(promotion_input),
    ]
    if tuple(item.obligation_class for item in obligations) != tuple(PromotionObligationClass):
        raise ValueError("promotion_obligation_denominator_not_total")
    return tuple(obligations)


def _evidence_resolution(
    evidence_resolutions: Mapping[str, N9PromotionEvidenceResolution] | None,
    evidence_kind: _PromotionEvidenceKind,
) -> N9PromotionEvidenceResolution:
    if evidence_resolutions is not None:
        resolved = evidence_resolutions.get(evidence_kind)
        if isinstance(resolved, N9PromotionEvidenceResolution):
            return resolved
    owner_ref = _promotion_evidence_owner_ref(evidence_kind)
    return N9PromotionEvidenceResolution(
        evidence_kind=evidence_kind,
        status="not_established",
        owner_ref=owner_ref,
        limitation_code=f"{evidence_kind}_evidence_not_established",
        predicate_class="not_established",
    )


def _effective_independence_obligation(
    resolution: N9PromotionEvidenceResolution,
) -> PromotionObligationDraft:
    if resolution.status == "established":
        return _satisfied_obligation(
            obligation_class=PromotionObligationClass.DATA,
            gate_id=PromotionGateId.RING2_WAIST,
            owner_ref=resolution.owner_ref,
            detail=(
                "The persisted effective-independence graph was recomputed and bound "
                "to this candidate and design problem."
            ),
            evidence_refs=list(resolution.evidence_refs),
        )
    if resolution.status == "refused":
        return _failed_obligation(
            obligation_class=PromotionObligationClass.DATA,
            gate_id=PromotionGateId.RING2_WAIST,
            owner_ref=resolution.owner_ref,
            detail=(
                f"Effective-independence owner refused promotion: {resolution.limitation_code}."
            ),
            reason=PromotionFailClosedReason.SINGLE_OBLIGATION_FAIL,
        ).model_copy(update={"evidence_refs": list(resolution.evidence_refs)})
    return _scope_insufficient_obligation(
        obligation_class=PromotionObligationClass.DATA,
        gate_id=PromotionGateId.RING2_WAIST,
        owner_ref=resolution.owner_ref,
        detail=(
            "evidence_not_established: the effective-independence calculus is "
            "implemented but not production-orchestrated into N9; no resolved, "
            "candidate/problem-bound bridge is present."
        ),
    )


def _obligation_instance_scope_content_hash(
    promotion_input: CanonicalPromotionInput,
) -> str:
    binding = promotion_input.design_problem_binding
    summary = promotion_input.candidate_summary
    return gy_content_hash(
        {
            "rule_version": _PROMOTION_OBLIGATION_SCOPE_RULE_VERSION,
            "promotion_rule_version": promotion_input.schema_version,
            "design_problem_id": binding.design_problem_id,
            "problem_content_hash": binding.problem_content_hash,
            "candidate_id": summary.candidate_id,
            "candidate_content_hash": summary.content_hash,
            "operation_invocation_id": promotion_input.operation_invocation_id,
        }
    )


def _class_gate_source(
    draft: PromotionObligationDraft,
) -> tuple[str, str]:
    source_ref = f"{PROMOTION_SEQUENCE_REF}#class_gate/{draft.obligation_class.value}"
    source_content_hash = gy_content_hash(
        {
            "rule_version": _PROMOTION_CLASS_GATE_SOURCE_RULE_VERSION,
            "source_obligation_ref": source_ref,
            "obligation_class": draft.obligation_class.value,
            "gate_id": draft.gate_id.value,
            "owner_ref": draft.owner_ref,
        }
    )
    return source_ref, source_content_hash


def _decisive_predicate_obligations(
    promotion_input: CanonicalPromotionInput,
    *,
    instance_scope_content_hash: str,
    evidence_resolutions: Mapping[str, N9PromotionEvidenceResolution] | None = None,
) -> tuple[PromotionObligationRecord, ...]:
    records: list[PromotionObligationRecord] = []
    independence_source_ref = f"{PROMOTION_SEQUENCE_REF}#effective_independence"
    independence_resolution = _evidence_resolution(
        evidence_resolutions,
        "effective_independence",
    )
    independence_draft = _effective_independence_obligation(independence_resolution)
    records.append(
        PromotionObligationRecord.from_draft(
            independence_draft,
            obligation_role="decisive_predicate",
            source_obligation_ref=independence_source_ref,
            source_obligation_content_hash=gy_content_hash(
                {
                    "rule_version": _PROMOTION_OBLIGATION_SCOPE_RULE_VERSION,
                    "source_obligation_ref": independence_source_ref,
                    "predicate_provenance": independence_resolution.predicate_class,
                    "capability_state": independence_resolution.status,
                    "owner_ref": independence_draft.owner_ref,
                }
            ),
            instance_scope_content_hash=instance_scope_content_hash,
        )
    )
    receipt = promotion_input.value_receipt
    if receipt is None:
        return tuple(records)
    for predicate in receipt.decisive_consistency_predicates():
        if not predicate.satisfied:
            raise ValueError("decisive_value_receipt_predicate_not_satisfied")
        source_ref = (
            f"polisyos.runtime.quality.generation_cycle.ValueGateReceipt#{predicate.predicate_id}"
        )
        draft = PromotionObligationDraft(
            obligation_class=PromotionObligationClass.SLOT,
            gate_id=PromotionGateId.N8_TRANSPORT,
            status=PromotionObligationStatus.SATISFIED,
            owner_ref=(
                "polisyos.runtime.quality.generation_cycle."
                "ValueGateReceipt.decisive_consistency_predicates"
            ),
            detail=(
                f"Generation owner recomputed {predicate.predicate_id}; this establishes "
                "receipt-internal consistency only."
            ),
            evidence_refs=list(
                dict.fromkeys(
                    (
                        predicate.content_hash,
                        predicate.observed_ref,
                        predicate.expected_ref,
                    )
                )
            ),
        )
        records.append(
            PromotionObligationRecord.from_draft(
                draft,
                obligation_role="decisive_predicate",
                source_obligation_ref=source_ref,
                source_obligation_content_hash=predicate.content_hash,
                instance_scope_content_hash=instance_scope_content_hash,
            )
        )
    return tuple(records)


def _finalize_obligations(
    promotion_input: CanonicalPromotionInput,
    class_obligations: Sequence[PromotionObligationDraft],
    *,
    evidence_resolutions: Mapping[str, N9PromotionEvidenceResolution] | None = None,
) -> tuple[PromotionObligationRecord, ...]:
    """Add run-scoped identity only after all class-level owner mutations."""

    if tuple(item.obligation_class for item in class_obligations) != tuple(
        PromotionObligationClass
    ):
        raise ValueError("promotion_obligation_denominator_not_total")
    scope_hash = _obligation_instance_scope_content_hash(promotion_input)
    finalized: list[PromotionObligationRecord] = []
    for draft in class_obligations:
        source_ref, source_content_hash = _class_gate_source(draft)
        finalized.append(
            PromotionObligationRecord.from_draft(
                draft,
                obligation_role="class_gate",
                source_obligation_ref=source_ref,
                source_obligation_content_hash=source_content_hash,
                instance_scope_content_hash=scope_hash,
            )
        )
    finalized.extend(
        _decisive_predicate_obligations(
            promotion_input,
            instance_scope_content_hash=scope_hash,
            evidence_resolutions=evidence_resolutions,
        )
    )
    instance_ids = [item.obligation_instance_id for item in finalized]
    if len(instance_ids) != len(set(instance_ids)):
        raise ValueError("promotion_obligation_instance_identity_collision")
    return tuple(finalized)


def _class_gate_obligations(
    obligations: Sequence[PromotionObligationRecord],
) -> tuple[PromotionObligationRecord, ...]:
    return tuple(item for item in obligations if item.obligation_role == "class_gate")


def _decisive_obligations(
    obligations: Sequence[PromotionObligationRecord],
) -> tuple[PromotionObligationRecord, ...]:
    return tuple(item for item in obligations if item.obligation_role == "decisive_predicate")


def _obligation_instance_issues(
    obligations: Sequence[PromotionObligationRecord],
    *,
    replay_input: CanonicalPromotionInput,
    evidence_resolutions: Mapping[str, N9PromotionEvidenceResolution] | None = None,
) -> tuple[dict[str, Any], ...]:
    issues: list[dict[str, Any]] = []
    scope_hash = _obligation_instance_scope_content_hash(replay_input)
    ids = [item.obligation_instance_id for item in obligations]
    duplicate_ids = sorted({item for item in ids if ids.count(item) > 1})
    for instance_id in duplicate_ids:
        issues.append(
            {
                "code": "duplicate_obligation_instance_id",
                "obligation_instance_id": instance_id,
            }
        )
    for obligation in obligations:
        if obligation.instance_scope_content_hash != scope_hash:
            issues.append(
                {
                    "code": "obligation_instance_scope_mismatch",
                    "obligation_instance_id": obligation.obligation_instance_id,
                    "expected_scope_content_hash": scope_hash,
                    "actual_scope_content_hash": obligation.instance_scope_content_hash,
                }
            )
        expected_id = promotion_obligation_instance_id(
            obligation_role=obligation.obligation_role,
            obligation_class=obligation.obligation_class,
            gate_id=obligation.gate_id,
            source_obligation_ref=obligation.source_obligation_ref,
            source_obligation_content_hash=obligation.source_obligation_content_hash,
            instance_scope_content_hash=obligation.instance_scope_content_hash,
        )
        if obligation.obligation_instance_id != expected_id:
            issues.append(
                {
                    "code": "obligation_instance_identity_mismatch",
                    "obligation_instance_id": obligation.obligation_instance_id,
                }
            )
    if any(issue["code"] == "obligation_instance_scope_mismatch" for issue in issues):
        return tuple(issues)
    expected_decisive = _decisive_predicate_obligations(
        replay_input,
        instance_scope_content_hash=scope_hash,
        evidence_resolutions=evidence_resolutions,
    )
    expected_by_id = {item.obligation_instance_id: item for item in expected_decisive}
    actual_decisive = _decisive_obligations(obligations)
    actual_by_id = {item.obligation_instance_id: item for item in actual_decisive}
    for instance_id in expected_by_id.keys() - actual_by_id.keys():
        issues.append(
            {
                "code": "decisive_obligation_omitted",
                "obligation_instance_id": instance_id,
            }
        )
    for instance_id in actual_by_id.keys() - expected_by_id.keys():
        issues.append(
            {
                "code": "unexpected_decisive_obligation_instance",
                "obligation_instance_id": instance_id,
            }
        )
    for instance_id in expected_by_id.keys() & actual_by_id.keys():
        if actual_by_id[instance_id] != expected_by_id[instance_id]:
            issues.append(
                {
                    "code": "decisive_obligation_substituted",
                    "obligation_instance_id": instance_id,
                }
            )
    return tuple(issues)


def _syntax_obligation(promotion_input: CanonicalPromotionInput) -> PromotionObligationDraft:
    roots = {item.strip().lower() for item in promotion_input.producer_root_classes}
    if roots & _SELF_PROMOTION_ROOTS:
        return _failed_obligation(
            obligation_class=PromotionObligationClass.SYNTAX,
            gate_id=PromotionGateId.RING2_WAIST,
            owner_ref="polisyos.pdc._impl.gy_waist.AuthorityDerivationTrace",
            detail="Candidate, LLM, surrogate score, or evidence count attempted self-promotion.",
        )
    return _satisfied_obligation(
        obligation_class=PromotionObligationClass.SYNTAX,
        gate_id=PromotionGateId.GY_WAIST,
        owner_ref="polisyos.pdc._impl.gy_waist.PromotionObligationRecord",
        detail="Strict N9 input model validated with extra fields forbidden.",
    )


def _type_obligation(receipt: ValueGateReceipt | None) -> PromotionObligationDraft:
    if receipt is None:
        return _failed_obligation(
            obligation_class=PromotionObligationClass.TYPE,
            gate_id=PromotionGateId.N8_VALUE,
            owner_ref="polisyos.runtime.quality.generation_cycle.ValueGateReceipt",
            detail="N8 value receipt is missing.",
        )
    _assert_generic_value_receipt(receipt)
    return _satisfied_obligation(
        obligation_class=PromotionObligationClass.TYPE,
        gate_id=PromotionGateId.N8_VALUE,
        owner_ref="polisyos.runtime.quality.generation_cycle.ValueGateReceipt",
        detail="N8 value receipt validated as its typed contract.",
        evidence_refs=[receipt.value_ref],
    )


def _slot_obligation(promotion_input: CanonicalPromotionInput) -> PromotionObligationDraft:
    receipt = promotion_input.value_receipt
    world = promotion_input.world_model_record
    if receipt is None:
        return _failed_obligation(
            obligation_class=PromotionObligationClass.SLOT,
            gate_id=PromotionGateId.N8_TRANSPORT,
            owner_ref="polisyos.runtime.quality.generation_cycle.ValueGateReceipt",
            detail="Slot/world binding cannot be checked without the N8 receipt.",
        )
    if world is not None and receipt.world_model_record_content_hash != world.content_hash:
        return _failed_obligation(
            obligation_class=PromotionObligationClass.SLOT,
            gate_id=PromotionGateId.N8_TRANSPORT,
            owner_ref="polisyos.runtime.quality.world_model_record.WorldModelRecord",
            detail="Value receipt names a different world-model version than the resolved WMR.",
        )
    if receipt.transport_receipt.status == "blocked":
        return _failed_obligation(
            obligation_class=PromotionObligationClass.SLOT,
            gate_id=PromotionGateId.N8_TRANSPORT,
            owner_ref="polisyos.runtime.quality.generation_cycle.ValueTransportReceipt",
            detail=(
                "N8 transport owner refused the current world: "
                f"{receipt.transport_receipt.transport_status}."
            ),
        )
    return _satisfied_obligation(
        obligation_class=PromotionObligationClass.SLOT,
        gate_id=PromotionGateId.N8_TRANSPORT,
        owner_ref="polisyos.runtime.quality.generation_cycle.ValueGateReceipt",
        detail="Value receipt, transport receipt, and WMR content hash agree.",
        evidence_refs=[receipt.world_model_record_content_hash],
    )


def _param_obligation(promotion_input: CanonicalPromotionInput) -> PromotionObligationDraft:
    if promotion_input.declared_authority_transform.get("force_promote") is True:
        return _failed_obligation(
            obligation_class=PromotionObligationClass.PARAM,
            gate_id=PromotionGateId.GY_WAIST,
            owner_ref="polisyos.pdc._impl.gy_waist.AuthorityDerivationTrace",
            detail="Forced promotion knob was declared by the caller.",
        )
    record_ref = promotion_input.g4_governed_promotion_ref
    if not record_ref:
        return _scope_insufficient_obligation(
            obligation_class=PromotionObligationClass.PARAM,
            gate_id=PromotionGateId.G4_GOVERNED_PROMOTION,
            owner_ref=_G4_PROMOTION_RECORDS_PATH.as_posix(),
            detail="G4 governed-promotion record is not resolved for this candidate.",
        )
    record, issue = _resolve_g4_governed_promotion_record(
        record_ref,
        repo_root=promotion_input.repo_root,
    )
    if record is None:
        return _failed_obligation(
            obligation_class=PromotionObligationClass.PARAM,
            gate_id=PromotionGateId.G4_GOVERNED_PROMOTION,
            owner_ref=_G4_PROMOTION_RECORDS_PATH.as_posix(),
            detail=f"G4 owner refused governed-promotion record resolution: {issue}.",
        )
    return _satisfied_obligation(
        obligation_class=PromotionObligationClass.PARAM,
        gate_id=PromotionGateId.G4_GOVERNED_PROMOTION,
        owner_ref=_G4_PROMOTION_RECORDS_PATH.as_posix(),
        detail=(
            "G4 owner record resolved through the persisted artifact; G4 minting is "
            f"not authoritative for N9 (state={record.get('promotion_state') or 'unknown'})."
        ),
        evidence_refs=[str(record["promotion_record_id"])],
    )


def _coupling_obligation(summary: CandidateSummary) -> PromotionObligationDraft:
    blocker = "n5_coupling_blocked"
    if blocker in summary.value_blockers:
        return _failed_obligation(
            obligation_class=PromotionObligationClass.COUPLING,
            gate_id=PromotionGateId.N5_COUPLING,
            owner_ref=(
                "polisyos.runtime.quality.generation_cycle."
                "SimulationPortObservation.authority_blockers"
            ),
            detail=(
                "N5 classified the selected design's joint-simulation coupling as "
                "unsupported; COUPLING refuses."
            ),
        ).model_copy(update={"evidence_refs": [blocker]})
    return _satisfied_obligation(
        obligation_class=PromotionObligationClass.COUPLING,
        gate_id=PromotionGateId.N5_COUPLING,
        owner_ref=(
            "polisyos.runtime.quality.generation_cycle.SimulationPortObservation.authority_blockers"
        ),
        detail=(
            "The production N5 projection carries no unsupported coupling classification "
            "for the selected design."
        ),
    )


def _effect_obligation(
    resolution: N9PromotionEvidenceResolution,
) -> PromotionObligationDraft:
    if resolution.status == "established":
        return _satisfied_obligation(
            obligation_class=PromotionObligationClass.EFFECT,
            gate_id=PromotionGateId.GYK_ENTAILMENT,
            owner_ref=resolution.owner_ref,
            detail=(
                "RACE O_effect resolved all three conjuncts through real owner "
                f"evidence: {resolution.limitation_code}."
            ),
            evidence_refs=resolution.evidence_refs,
        )
    if resolution.status == "refused":
        return _failed_obligation(
            obligation_class=PromotionObligationClass.EFFECT,
            gate_id=PromotionGateId.GYK_ENTAILMENT,
            owner_ref=resolution.owner_ref,
            detail=(f"RACE O_effect producer refused promotion: {resolution.limitation_code}."),
        ).model_copy(update={"evidence_refs": list(resolution.evidence_refs)})
    return PromotionObligationDraft(
        obligation_class=PromotionObligationClass.EFFECT,
        gate_id=PromotionGateId.GYK_ENTAILMENT,
        status=PromotionObligationStatus.UNKNOWN,
        reason=PromotionFailClosedReason.UNKNOWN,
        owner_ref=resolution.owner_ref,
        detail=(
            "effect_obligation_evidence_not_established: RACE O_effect applies, "
            "but no resolved candidate/problem-bound producer artifact exists."
        ),
        semantic_scope="real_semantics",
    )


def _identification_obligation(
    promotion_input: CanonicalPromotionInput,
    *,
    cg2_attempt: _CG2OwnerPromotabilityAttempt,
) -> PromotionObligationDraft:
    summary = promotion_input.candidate_summary
    if not summary.current_valid or summary.grounding_status != "current_valid":
        return _failed_obligation(
            obligation_class=PromotionObligationClass.IDENTIFICATION,
            gate_id=PromotionGateId.CGF_GROUNDING,
            owner_ref="polisyos.runtime.quality.generation_cycle.PolicyGroundingPort",
            detail=(
                f"CGF grounding did not produce current_valid (status={summary.grounding_status})."
            ),
        )
    if cg2_attempt.error is not None:
        return _failed_obligation(
            obligation_class=PromotionObligationClass.IDENTIFICATION,
            gate_id=PromotionGateId.CG2_BIND_PROMOTABILITY,
            owner_ref=cg2_attempt.owner_ref,
            detail=f"CG2 owner resolution raised: {cg2_attempt.error}.",
        )
    resolution = cg2_attempt.resolution
    if resolution is None:
        return _failed_obligation(
            obligation_class=PromotionObligationClass.IDENTIFICATION,
            gate_id=PromotionGateId.CG2_BIND_PROMOTABILITY,
            owner_ref=cg2_attempt.owner_ref,
            detail=(
                "CG2 owner-store resolution could not run because the CG2 decision "
                "certificate or validated full credal reference is missing."
            ),
        )
    if not resolution.promotable and not _cg2_resolution_is_contract_lane_bind(resolution):
        return _failed_obligation(
            obligation_class=PromotionObligationClass.IDENTIFICATION,
            gate_id=PromotionGateId.CG2_BIND_PROMOTABILITY,
            owner_ref=cg2_attempt.owner_ref,
            detail=f"CG2 owner-store refused bind promotability: {resolution.reason}.",
        )
    detail = (
        "CGF current_valid and CG2 production owner-store promotability both resolved."
        if resolution.promotable
        else "CGF current_valid and CG2 contract-test bind resolved with a non-promotable stamp."
    )
    return _satisfied_obligation(
        obligation_class=PromotionObligationClass.IDENTIFICATION,
        gate_id=PromotionGateId.CG2_BIND_PROMOTABILITY,
        owner_ref=cg2_attempt.owner_ref,
        detail=detail,
        evidence_refs=[resolution.certificate_id],
    )


def _calibration_obligation(receipt: ValueGateReceipt | None) -> PromotionObligationDraft:
    if receipt is None:
        return _failed_obligation(
            obligation_class=PromotionObligationClass.CALIBRATION,
            gate_id=PromotionGateId.N8_CALIBRATION,
            owner_ref="polisyos.runtime.quality.generation_cycle.ValueCalibrationReceipt",
            detail="N8 calibration receipt is missing.",
        )
    if receipt.calibration_receipt.status != "pass":
        return _failed_obligation(
            obligation_class=PromotionObligationClass.CALIBRATION,
            gate_id=PromotionGateId.N8_CALIBRATION,
            owner_ref="polisyos.runtime.quality.generation_cycle.ValueCalibrationReceipt",
            detail=(
                "N8/S10 calibration owner refused value authority: "
                + ",".join(receipt.calibration_receipt.issue_codes or ("blocked",))
            ),
        )
    return _satisfied_obligation(
        obligation_class=PromotionObligationClass.CALIBRATION,
        gate_id=PromotionGateId.N8_CALIBRATION,
        owner_ref="polisyos.runtime.quality.generation_cycle.ValueCalibrationReceipt",
        detail="N8/S10 calibration receipt passed.",
        evidence_refs=(
            [receipt.calibration_receipt.calibration_record_ref]
            if receipt.calibration_receipt.calibration_record_ref
            else []
        ),
    )


def _measurement_obligation(
    resolution: N9PromotionEvidenceResolution,
) -> PromotionObligationDraft:
    if resolution.status == "established":
        return _satisfied_obligation(
            obligation_class=PromotionObligationClass.MEASUREMENT,
            gate_id=PromotionGateId.N8_VALUE,
            owner_ref=resolution.owner_ref,
            detail=(
                "The CAS-backed MeasurementRoot was independently resolved and bound "
                "to this candidate and design problem."
            ),
            evidence_refs=resolution.evidence_refs,
        )
    if resolution.status == "refused":
        return _failed_obligation(
            obligation_class=PromotionObligationClass.MEASUREMENT,
            gate_id=PromotionGateId.N8_VALUE,
            owner_ref=resolution.owner_ref,
            detail=f"MeasurementRoot owner refused promotion: {resolution.limitation_code}.",
        ).model_copy(update={"evidence_refs": list(resolution.evidence_refs)})
    return _scope_insufficient_obligation(
        obligation_class=PromotionObligationClass.MEASUREMENT,
        gate_id=PromotionGateId.N8_VALUE,
        owner_ref=resolution.owner_ref,
        detail=(
            "evidence_not_established: the CAS-backed MeasurementRoot producer runs, but "
            "no resolved, candidate/problem-bound bridge is present in N9."
        ),
    )


def _data_obligation(receipt: ValueGateReceipt | None) -> PromotionObligationDraft:
    if receipt is None:
        return _failed_obligation(
            obligation_class=PromotionObligationClass.DATA,
            gate_id=PromotionGateId.N8_VALUE,
            owner_ref="polisyos.core.contracts.value_outer_set.DataTrust",
            detail="Data-trust record is missing.",
        )
    trust = receipt.value_outer_set.data_trust
    if trust.effective_score < trust.resolved_promotion_floor:
        return _failed_obligation(
            obligation_class=PromotionObligationClass.DATA,
            gate_id=PromotionGateId.N8_VALUE,
            owner_ref="polisyos.core.contracts.value_outer_set.DataTrust",
            detail="Data trust is below the value promotion floor.",
        )
    return _satisfied_obligation(
        obligation_class=PromotionObligationClass.DATA,
        gate_id=PromotionGateId.N8_VALUE,
        owner_ref="polisyos.core.contracts.value_outer_set.DataTrust",
        detail="Data trust meets the value promotion floor.",
        evidence_refs=[trust.authority_ref],
    )


def _implementation_obligation(
    blind_spot_posture: Layer2S6BlindSpotPostureInput | None,
) -> PromotionObligationDraft:
    return evaluate_s6_blind_spot_promotion_gate(blind_spot_posture)


def _resolve_g4_governed_promotion_record(
    record_ref: str,
    *,
    repo_root: Path | None,
) -> tuple[Mapping[str, Any] | None, str | None]:
    path = (repo_root or Path.cwd()) / _G4_PROMOTION_RECORDS_PATH
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, f"owner_artifact_missing:{_G4_PROMOTION_RECORDS_PATH.as_posix()}"
    except json.JSONDecodeError as exc:
        return None, f"owner_artifact_invalid_json:{exc}"
    records = payload.get("promotion_records") if isinstance(payload, Mapping) else None
    if not isinstance(records, Sequence) or isinstance(records, (str, bytes)):
        return None, "owner_artifact_records_missing"
    wanted = record_ref.rsplit("#", 1)[-1]
    for item in records:
        if not isinstance(item, Mapping):
            continue
        record_id = str(item.get("promotion_record_id") or "")
        if record_ref == record_id or wanted == record_id:
            return item, None
    return None, "governed_promotion_record_not_found"


def _equilibrium_obligation(receipt: ValueGateReceipt | None) -> PromotionObligationDraft:
    if receipt is not None and receipt.value_outer_set.assumption_status == "violated":
        return _failed_obligation(
            obligation_class=PromotionObligationClass.EQUILIBRIUM,
            gate_id=PromotionGateId.N5_COUPLING,
            owner_ref="polisyos.core.contracts.value_outer_set.ValueOuterSet",
            detail="Value assumptions are violated; equilibrium/response cannot be promoted.",
        )
    return _satisfied_obligation(
        obligation_class=PromotionObligationClass.EQUILIBRIUM,
        gate_id=PromotionGateId.N5_COUPLING,
        owner_ref="polisyos.core.contracts.value_outer_set.ValueOuterSet",
        detail="No violated equilibrium or strategic-response assumption is present.",
    )


def _eval_safety_obligation(
    receipt: ValueGateReceipt | None,
    *,
    resolution: PromotionSafetyResolution | None = None,
) -> PromotionObligationDraft:
    mode = receipt.evaluation_mode if receipt is not None else None
    if mode in {"sandbox_pilot", "field_pilot", "deployment"}:
        return _scope_insufficient_obligation(
            obligation_class=PromotionObligationClass.EVAL_SAFETY,
            gate_id=PromotionGateId.GY_O0_EVAL_SAFETY,
            owner_ref="absent/unallocated",
            detail=(
                "producer_missing: attempted-evaluation safety is implemented and "
                "orchestrated, but its certificate expressly forbids promotion use; no "
                "promotion-authoritative pilot/deployment predicate is allocated."
                + (f" Request custody: {resolution.limitation_code}." if resolution else "")
            ),
        ).model_copy(
            update={
                "evidence_refs": [resolution.request_ref]
                if resolution is not None and resolution.request_ref is not None
                else []
            }
        )
    return PromotionObligationDraft(
        obligation_class=PromotionObligationClass.EVAL_SAFETY,
        gate_id=PromotionGateId.GY_O0_EVAL_SAFETY,
        status=PromotionObligationStatus.NOT_APPLICABLE_DATA_ONLY,
        owner_ref="polisyos.runtime.quality.promotion_sequence._eval_safety_obligation",
        detail=(
            "No pilot/deployment action is attempted; the promotion-specific predicate is "
            "not applicable to this data-only attempt."
        ),
        semantic_scope="data_only_not_required",
    )


def _value_obligation(promotion_input: CanonicalPromotionInput) -> PromotionObligationDraft:
    receipt = promotion_input.value_receipt
    if receipt is None:
        return _failed_obligation(
            obligation_class=PromotionObligationClass.VALUE,
            gate_id=PromotionGateId.N8_VALUE,
            owner_ref="polisyos.runtime.quality.generation_cycle.ValueGateReceipt",
            detail="N8 value receipt is missing.",
        )
    decision = receipt.value_outer_set.promotion_decision()
    if not decision.promotable:
        return _failed_obligation(
            obligation_class=PromotionObligationClass.VALUE,
            gate_id=PromotionGateId.N8_VALUE,
            owner_ref="polisyos.core.contracts.value_outer_set.ValueOuterSet.promotion_decision",
            detail="Value owner refused promotion: " + ",".join(decision.reasons),
        )
    s8 = evaluate_s8_value_posture_promotion_gate(promotion_input.s8_value_posture)
    if s8.status != PromotionObligationStatus.SATISFIED:
        return s8
    return _satisfied_obligation(
        obligation_class=PromotionObligationClass.VALUE,
        gate_id=PromotionGateId.S8_VALUE_POSTURE,
        owner_ref=s8.owner_ref,
        detail="N8 value receipt and S8 value-posture owner both accepted.",
        evidence_refs=[*s8.evidence_refs, receipt.value_ref],
    )


def _satisfied_obligation(
    *,
    obligation_class: PromotionObligationClass,
    gate_id: PromotionGateId,
    owner_ref: str,
    detail: str,
    evidence_refs: Sequence[str] = (),
) -> PromotionObligationDraft:
    return PromotionObligationDraft(
        obligation_class=obligation_class,
        gate_id=gate_id,
        status=PromotionObligationStatus.SATISFIED,
        owner_ref=owner_ref,
        detail=detail,
        evidence_refs=[str(item) for item in evidence_refs if item],
    )


def _failed_obligation(
    *,
    obligation_class: PromotionObligationClass,
    gate_id: PromotionGateId,
    owner_ref: str,
    detail: str,
    reason: PromotionFailClosedReason = PromotionFailClosedReason.SINGLE_OBLIGATION_FAIL,
) -> PromotionObligationDraft:
    return PromotionObligationDraft(
        obligation_class=obligation_class,
        gate_id=gate_id,
        status=PromotionObligationStatus.FAILED,
        reason=reason,
        owner_ref=owner_ref,
        detail=detail,
    )


def _scope_insufficient_obligation(
    *,
    obligation_class: PromotionObligationClass,
    gate_id: PromotionGateId,
    owner_ref: str,
    detail: str,
) -> PromotionObligationDraft:
    return PromotionObligationDraft(
        obligation_class=obligation_class,
        gate_id=gate_id,
        status=PromotionObligationStatus.SCOPE_INSUFFICIENT,
        reason=PromotionFailClosedReason.SCOPE_INSUFFICIENT,
        owner_ref=owner_ref,
        detail=detail,
        semantic_scope="scope_insufficient",
    )


def _risk_spend_summary(
    checks: Sequence[ConfidenceLedgerCheck],
    projection: N9PromotionCertificateProjection,
) -> PromotionRiskSpendSummary:
    records = [
        PromotionRiskSpendRecord(
            obligation_class=check.obligation_class,
            certificate_ref=check.certificate_ref,
            instrument=check.instrument_id,
            certificate_role=check.certificate_role,
            claim_polarity=check.claim_polarity,
            declared_delta_spend=float(check.spend.fraction),
            deterministic_proof=check.deterministic_proof,
            n11_confidence_ledger_ref=check.check_id,
        )
        for check in checks
    ]
    return PromotionRiskSpendSummary(
        total_declared_delta=float(projection.total_spend.fraction),
        budget_delta=float(projection.budget_delta.fraction),
        within_budget=projection.within_budget,
        spend_records=records,
        caveat=PROMOTION_RISK_CONDITIONALITY_CAVEAT,
    )


def _gate_outcome_hash(
    obligations: Sequence[PromotionObligationRecord],
    *,
    open_world_gate: OpenWorldRiskPromotionGate | None = None,
    epoch_validity_projection: core_contracts.EpochValidityN9Projection | None = None,
) -> str:
    obligation_rows = [item.model_dump(mode="json") for item in obligations]
    if open_world_gate is None and epoch_validity_projection is None:
        return gy_content_hash(obligation_rows)
    return gy_content_hash(
        {
            "obligations": obligation_rows,
            "open_world_gate": (
                open_world_gate.model_dump(mode="json") if open_world_gate is not None else None
            ),
            "epoch_validity_projection": (
                epoch_validity_projection.model_dump(mode="json")
                if epoch_validity_projection is not None
                else None
            ),
        }
    )


def _computed_authority_boundary(promotion_input: CanonicalPromotionInput) -> AuthorityBoundary:
    receipt = promotion_input.value_receipt
    value_grade = "unsupported"
    if receipt is not None:
        decision = receipt.value_outer_set.promotion_decision()
        value_grade = "advisory_admissible" if decision.promotable else "unsupported"
    boundary = AuthorityBoundary(
        boundary_id=f"n9.{_slug(promotion_input.candidate_summary.candidate_id)}.base",
        authoritative_for=["grounded_partial_admissible_policy_design"],
        may_not_use_for=["production_deployment", "unguarded_champion_promotion"],
        source_authority="deterministic_producer",
        posture="governed",
        rule_version_refs=[CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION],
        evidence_kind="transport",
        decision_grade=value_grade,  # type: ignore[arg-type]
        evidence_basis=EvidenceBasis(
            producer_roots=[
                item.model_dump(mode="json") for item in promotion_input.producer_root_refs
            ],
            method_refs=[
                receipt.selected_method_fqn if receipt is not None else "n8_value_receipt_missing"
            ],
            calibration_refs=(
                [receipt.calibration_receipt.calibration_record_ref]
                if receipt is not None and receipt.calibration_receipt.calibration_record_ref
                else []
            ),
        ),
    )
    for posture in (promotion_input.s7_delegation_posture, promotion_input.s8_value_posture):
        posture_boundary = getattr(posture, "authority_boundary", None)
        if isinstance(posture_boundary, AuthorityBoundary):
            boundary = boundary.meet(
                posture_boundary,
                boundary_id=f"n9.{_slug(promotion_input.candidate_summary.candidate_id)}.meet",
            )
    return boundary


def _refusal_reasons(
    obligations: Sequence[PromotionObligationRecord],
    *,
    risk_spend: PromotionRiskSpendSummary,
    allow_non_authoritative_contract_scope_gaps: bool = False,
) -> list[str]:
    reasons: list[str] = []
    for obligation in obligations:
        if obligation.status in {
            PromotionObligationStatus.FAILED,
            PromotionObligationStatus.UNKNOWN,
        } or (
            obligation.status == PromotionObligationStatus.SCOPE_INSUFFICIENT
            and not allow_non_authoritative_contract_scope_gaps
        ):
            reason = obligation.reason.value if obligation.reason else "unknown"
            reasons.append(f"{obligation.obligation_class.value}:{reason}")
    if not risk_spend.within_budget:
        reasons.append("risk_budget_delta_exceeded")
    return list(dict.fromkeys(reasons))


def _authority_derivation_trace(
    promotion_input: CanonicalPromotionInput,
    *,
    obligations: Sequence[PromotionObligationRecord],
    boundary: AuthorityBoundary,
    gate_hash: str,
    risk_spend: PromotionRiskSpendSummary,
    confidence_ledger_receipt: ConfidenceLedgerReceipt,
    confidence_ledger_projection: N9PromotionCertificateProjection,
) -> AuthorityDerivationTrace:
    declared = dict(promotion_input.declared_authority_transform)
    requested_grade = declared.get("requested_decision_grade")
    computed_grade = boundary.decision_grade or "unsupported"
    disposition: Literal["matched", "downgraded", "rejected", "upgraded"] = "matched"
    if isinstance(requested_grade, str) and _requested_grade_exceeds_boundary(
        requested_grade,
        boundary,
    ):
        disposition = "downgraded"
    output_ref = ArtifactRef(
        artifact_id=f"n9.{_slug(promotion_input.candidate_summary.candidate_id)}",
        artifact_type="runtime.quality.n9_promotion_receipt",
        content_hash=promotion_input.candidate_summary.content_hash,
        schema_ref=CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION,
        uri=f"pdc://n9/{promotion_input.candidate_summary.candidate_id}",
        version="v1",
    )
    return AuthorityDerivationTrace(
        operation_invocation_id=_slug(promotion_input.operation_invocation_id),
        output_artifact_ref=output_ref,
        declared_authority_transform=declared,
        computed_evidence_kind=boundary.evidence_kind or "transport",
        computed_decision_grade=computed_grade,  # type: ignore[arg-type]
        producer_root_classes=list(promotion_input.producer_root_classes),
        method_classification="canonical_n9_owner_sequence",
        applicability_result_ref=("n9://obligations/" + gate_hash.removeprefix("sha256:")[:16]),
        calibration_refs=[
            ref
            for obligation in obligations
            if obligation.obligation_role == "class_gate"
            and obligation.obligation_class == PromotionObligationClass.CALIBRATION
            for ref in obligation.evidence_refs
        ],
        counterexamples_closed=[],
        certified_envelope_ref=None,
        unresolved_blockers=[],
        resulting_authority_boundary_ref=boundary.boundary_id
        or f"n9.{_slug(promotion_input.candidate_summary.candidate_id)}.boundary",
        transform_mismatch_disposition=disposition,
        promotion_sequence_ref=PROMOTION_SEQUENCE_REF,
        gate_outcome_hash=gate_hash,
        confidence_ledger_scope_ref=confidence_ledger_projection.scope_id,
        confidence_ledger_head_id=confidence_ledger_projection.head_event_id,
        confidence_ledger_receipt_id=confidence_ledger_receipt.receipt_id,
        confidence_ledger_projection_hash=confidence_ledger_projection.projection_hash,
        risk_spend_total=risk_spend.total_declared_delta,
        risk_budget_delta=risk_spend.budget_delta,
    )


def _requested_grade_exceeds_boundary(
    requested_grade: str,
    boundary: AuthorityBoundary,
) -> bool:
    try:
        requested_boundary = boundary.model_copy(update={"decision_grade": requested_grade})
    except ValueError:
        return False
    return boundary.permits_at_most(requested_boundary) and not requested_boundary.permits_at_most(
        boundary
    )


def _assert_generic_value_receipt(receipt: ValueGateReceipt) -> None:
    if not receipt.selected_method_fqn:
        raise ValueError("value_receipt_method_family_missing")


def _assert_panel_specific_value_receipt(receipt: ValueGateReceipt) -> None:
    if "did" not in receipt.selected_method_fqn.lower():
        raise ValueError("promotion_coupled_to_first_vertical_shape")


def _legacy_policy_promotion_callers(repo_root: Path) -> tuple[str, ...]:
    roots = [repo_root / "src" / "polisyos"]
    callers: list[str] = []
    for root in roots:
        if not root.is_dir():
            continue
        for path in root.rglob("*.py"):
            relative = path.relative_to(repo_root).as_posix()
            if (
                "autotune" in relative
                or "tests/" in relative
                or relative == "src/polisyos/runtime/quality/promotion_sequence.py"
                or relative.endswith("/proving_ground/governed_promotion_gate.py")
            ):
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                if _call_name(node.func) in {
                    "consider_promotion",
                    "build_g4_promotion_records",
                }:
                    callers.append(f"{relative}:{node.lineno}")
    return tuple(sorted(dict.fromkeys(callers)))


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return ""


def _slug(value: str) -> str:
    chars = [char.lower() if char.isalnum() else "." for char in str(value)]
    slug = "".join(chars).strip(".")
    while ".." in slug:
        slug = slug.replace("..", ".")
    if not slug or not slug[0].isalpha():
        slug = f"n9.{slug or 'candidate'}"
    return slug[:80]


__all__ = [
    "PROMOTION_SEQUENCE_REF",
    "PROMOTION_STRANGLE_REF",
    "CanonicalN9PromotionPort",
    "CanonicalPromotionInput",
    "CanonicalPromotionOwnerProjection",
    "CanonicalPromotionReceipt",
    "CredalReferencePromotabilityProjection",
    "LegacyPromotionStrangleReceipt",
    "N9DesignProblemBinding",
    "N9PromotionEvidenceBridgeRecord",
    "N9PromotionEvidenceBridgeRepository",
    "N9PromotionEvidenceResolution",
    "PromotionCertificateOffer",
    "canonical_promotion_comparison_admission_from_proof",
    "confidence_risk_scope_for_problem",
    "prove_canonical_promotion_receipt_for_comparison",
    "recompute_authority_trace_hash",
    "run_canonical_promotion_sequence",
    "validate_canonical_promotion_receipt",
]
