"""Continuous governance and reissue loop for Scientist decision artifacts."""

from __future__ import annotations

import importlib

__all__ = [
    "GovernedPublicCustodyBinding",
    "GovernedPublicIssuanceRefusal",
    "GovernedPublicSignatureObservation",
    "GovernedPublicRecord",
    "GovernedPublicRecordDraft",
    "GovernedPublicRecordError",
    "GovernedPublicRecordOwner",
    "GovernedPublicRecordProjection",
    "GovernedPublicRecordVerificationResponse",
    "LocalDataOnlyPublication",
    "LocalDataOnlyPublicationObservation",
    "PublicationLegalApplicabilityCheck",
    "PublicationLegalApplicabilityEvidence",
    "PublicationMandateStatement",
    "PublicationSigningSlot",
    "PublicationTrustedKey",
    "publication_trust_epoch",
    "CONTINUOUS_GOVERNANCE_FLAG",
    "ENABLE_REISSUE_WORKFLOW_FLAG",
    "ENABLE_WITHDRAWAL_STATUS_FLAG",
    "GOVERNANCE_MONITOR_EVENT_KIND",
    "AppealPerturbation",
    "CorrectionPerturbation",
    "ContinuousInvalidationResult",
    "DecisionValidityReport",
    "DecisionValidityStatus",
    "DetectorConfig",
    "DriftDetectionResult",
    "DiscoveredBiasPerturbation",
    "FairnessDriftSignal",
    "GovernanceMonitorEvent",
    "GovernanceMonitorRecommendation",
    "IncidentReport",
    "IncidentSeverity",
    "IncidentPerturbation",
    "LegalChangePerturbation",
    "LifecycleBridgeBlocker",
    "LifecycleBridgeResult",
    "PartialPublicationState",
    "PolicyContextSignal",
    "PersistedGovernanceMonitorEvent",
    "PersistedPublicSignaturePopulation",
    "PersistedPublishedSignatureCustodyScan",
    "PublicSignaturePopulationMember",
    "PublicSignaturePopulationNonReceipt",
    "PublicSignaturePopulationProvider",
    "PublicSignaturePopulationSnapshot",
    "PublicRecordPopulationInspection",
    "PublicVerificationRecordObservation",
    "PublicVerificationRecordPopulationProvider",
    "PublicVerificationRecordSource",
    "PublishedSignatureCustodyResult",
    "PublishedSignatureCustodyScan",
    "PublishedSignatureCustodyWatcher",
    "PublicRevisionDiff",
    "ReissuePacket",
    "RetractionPerturbation",
    "SparseHistoryPolicy",
    "WithdrawalRecord",
    "aggregate_validity_status",
    "build_drift_monitor_event",
    "bridge_governance_events_to_claim_lifecycle",
    "build_partial_scope_reissue_packet",
    "build_reissue_packet",
    "build_validity_report",
    "build_withdrawal_record",
    "detect_calibration_drift",
    "detect_fairness_drift",
    "detect_policy_context_drift",
    "detect_source_invalidation",
    "export_public_validity_report",
    "governance_event_from_source_invalidation",
    "incident_monitor_event",
    "load_incident_report",
    "load_lifecycle_bridge_result",
    "load_reissue_packet",
    "load_validity_report",
    "load_withdrawal_record",
    "mark_dependent_claims_stale",
    "monitor_event_id",
    "persist_incident_report",
    "persist_lifecycle_bridge_result",
    "persist_reissue_packet",
    "persist_validity_report",
    "persist_withdrawal_record",
    "recommend_validity_action",
    "reissue_scope_from_monitor_events",
    "persist_governance_monitor_event",
    "resolve_governance_monitor_event",
    "resolve_public_signature_population",
    "StaticPublicSignaturePopulationProvider",
    "UnappointedPublicSignaturePopulationProvider",
    "persist_public_signature_population",
    "persist_published_signature_custody_scan",
]

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "GovernedPublicCustodyBinding": (
        "polisyos.scientist.governance.continuous.governed_public_record",
        "GovernedPublicCustodyBinding",
    ),
    "GovernedPublicSignatureObservation": (
        "polisyos.scientist.governance.continuous.governed_public_record_contracts",
        "GovernedPublicSignatureObservation",
    ),
    "GovernedPublicIssuanceRefusal": (
        "polisyos.scientist.governance.continuous.governed_public_record_contracts",
        "GovernedPublicIssuanceRefusal",
    ),
    "GovernedPublicRecord": (
        "polisyos.scientist.governance.continuous.governed_public_record",
        "GovernedPublicRecord",
    ),
    "GovernedPublicRecordDraft": (
        "polisyos.scientist.governance.continuous.governed_public_record",
        "GovernedPublicRecordDraft",
    ),
    "GovernedPublicRecordError": (
        "polisyos.scientist.governance.continuous.governed_public_record",
        "GovernedPublicRecordError",
    ),
    "GovernedPublicRecordOwner": (
        "polisyos.scientist.governance.continuous.governed_public_record",
        "GovernedPublicRecordOwner",
    ),
    "GovernedPublicRecordProjection": (
        "polisyos.scientist.governance.continuous.governed_public_record",
        "GovernedPublicRecordProjection",
    ),
    "GovernedPublicRecordVerificationResponse": (
        "polisyos.scientist.governance.continuous.governed_public_record",
        "GovernedPublicRecordVerificationResponse",
    ),
    "LocalDataOnlyPublication": (
        "polisyos.scientist.governance.continuous.governed_public_record_contracts",
        "LocalDataOnlyPublication",
    ),
    "LocalDataOnlyPublicationObservation": (
        "polisyos.scientist.governance.continuous.governed_public_record_contracts",
        "LocalDataOnlyPublicationObservation",
    ),
    "PublicationLegalApplicabilityCheck": (
        "polisyos.scientist.governance.continuous.governed_public_record_contracts",
        "PublicationLegalApplicabilityCheck",
    ),
    "PublicationLegalApplicabilityEvidence": (
        "polisyos.scientist.governance.continuous.governed_public_record_contracts",
        "PublicationLegalApplicabilityEvidence",
    ),
    "PublicationMandateStatement": (
        "polisyos.scientist.governance.continuous.governed_public_record",
        "PublicationMandateStatement",
    ),
    "PublicationSigningSlot": (
        "polisyos.scientist.governance.continuous.governed_public_record",
        "PublicationSigningSlot",
    ),
    "PublicationTrustedKey": (
        "polisyos.scientist.governance.continuous.governed_public_record",
        "PublicationTrustedKey",
    ),
    "publication_trust_epoch": (
        "polisyos.scientist.governance.continuous.governed_public_record",
        "publication_trust_epoch",
    ),
    "PublicRecordPopulationInspection": (
        "polisyos.scientist.governance.continuous.published_signature_custody",
        "PublicRecordPopulationInspection",
    ),
    "PublicVerificationRecordObservation": (
        "polisyos.scientist.governance.continuous.published_signature_custody",
        "PublicVerificationRecordObservation",
    ),
    "PublicVerificationRecordPopulationProvider": (
        "polisyos.scientist.governance.continuous.published_signature_custody",
        "PublicVerificationRecordPopulationProvider",
    ),
    "PublicVerificationRecordSource": (
        "polisyos.scientist.governance.continuous.published_signature_custody",
        "PublicVerificationRecordSource",
    ),
    "CONTINUOUS_GOVERNANCE_FLAG": (
        "polisyos.scientist.governance.continuous.monitors",
        "CONTINUOUS_GOVERNANCE_FLAG",
    ),
    "ENABLE_REISSUE_WORKFLOW_FLAG": (
        "polisyos.scientist.governance.continuous.monitors",
        "ENABLE_REISSUE_WORKFLOW_FLAG",
    ),
    "ENABLE_WITHDRAWAL_STATUS_FLAG": (
        "polisyos.scientist.governance.continuous.monitors",
        "ENABLE_WITHDRAWAL_STATUS_FLAG",
    ),
    "GOVERNANCE_MONITOR_EVENT_KIND": (
        "polisyos.scientist.governance.continuous.monitors",
        "GOVERNANCE_MONITOR_EVENT_KIND",
    ),
    "AppealPerturbation": (
        "polisyos.scientist.governance.continuous.monitors",
        "AppealPerturbation",
    ),
    "CorrectionPerturbation": (
        "polisyos.scientist.governance.continuous.monitors",
        "CorrectionPerturbation",
    ),
    "DiscoveredBiasPerturbation": (
        "polisyos.scientist.governance.continuous.monitors",
        "DiscoveredBiasPerturbation",
    ),
    "DecisionValidityStatus": (
        "polisyos.scientist.governance.continuous.monitors",
        "DecisionValidityStatus",
    ),
    "DetectorConfig": (
        "polisyos.scientist.governance.continuous.detectors",
        "DetectorConfig",
    ),
    "DriftDetectionResult": (
        "polisyos.scientist.governance.continuous.detectors",
        "DriftDetectionResult",
    ),
    "FairnessDriftSignal": (
        "polisyos.scientist.governance.continuous.detectors",
        "FairnessDriftSignal",
    ),
    "GovernanceMonitorEvent": (
        "polisyos.scientist.governance.continuous.monitors",
        "GovernanceMonitorEvent",
    ),
    "GovernanceMonitorRecommendation": (
        "polisyos.scientist.governance.continuous.monitors",
        "GovernanceMonitorRecommendation",
    ),
    "IncidentPerturbation": (
        "polisyos.scientist.governance.continuous.monitors",
        "IncidentPerturbation",
    ),
    "LegalChangePerturbation": (
        "polisyos.scientist.governance.continuous.monitors",
        "LegalChangePerturbation",
    ),
    "PersistedGovernanceMonitorEvent": (
        "polisyos.scientist.governance.continuous.monitors",
        "PersistedGovernanceMonitorEvent",
    ),
    "PersistedPublicSignaturePopulation": (
        "polisyos.scientist.governance.continuous.published_signature_custody",
        "PersistedPublicSignaturePopulation",
    ),
    "PersistedPublishedSignatureCustodyScan": (
        "polisyos.scientist.governance.continuous.published_signature_custody",
        "PersistedPublishedSignatureCustodyScan",
    ),
    "PublicSignaturePopulationMember": (
        "polisyos.scientist.governance.continuous.published_signature_custody",
        "PublicSignaturePopulationMember",
    ),
    "PublicSignaturePopulationNonReceipt": (
        "polisyos.scientist.governance.continuous.published_signature_custody",
        "PublicSignaturePopulationNonReceipt",
    ),
    "PublicSignaturePopulationProvider": (
        "polisyos.scientist.governance.continuous.published_signature_custody",
        "PublicSignaturePopulationProvider",
    ),
    "PublicSignaturePopulationSnapshot": (
        "polisyos.scientist.governance.continuous.published_signature_custody",
        "PublicSignaturePopulationSnapshot",
    ),
    "PublishedSignatureCustodyResult": (
        "polisyos.scientist.governance.continuous.published_signature_custody",
        "PublishedSignatureCustodyResult",
    ),
    "PublishedSignatureCustodyScan": (
        "polisyos.scientist.governance.continuous.published_signature_custody",
        "PublishedSignatureCustodyScan",
    ),
    "PublishedSignatureCustodyWatcher": (
        "polisyos.scientist.governance.continuous.published_signature_custody",
        "PublishedSignatureCustodyWatcher",
    ),
    "RetractionPerturbation": (
        "polisyos.scientist.governance.continuous.monitors",
        "RetractionPerturbation",
    ),
    "LifecycleBridgeBlocker": (
        "polisyos.scientist.governance.continuous.lifecycle_bridge",
        "LifecycleBridgeBlocker",
    ),
    "LifecycleBridgeResult": (
        "polisyos.scientist.governance.continuous.lifecycle_bridge",
        "LifecycleBridgeResult",
    ),
    "PolicyContextSignal": (
        "polisyos.scientist.governance.continuous.detectors",
        "PolicyContextSignal",
    ),
    "SparseHistoryPolicy": (
        "polisyos.scientist.governance.continuous.detectors",
        "SparseHistoryPolicy",
    ),
    "aggregate_validity_status": (
        "polisyos.scientist.governance.continuous.monitors",
        "aggregate_validity_status",
    ),
    "build_drift_monitor_event": (
        "polisyos.scientist.governance.continuous.monitors",
        "build_drift_monitor_event",
    ),
    "bridge_governance_events_to_claim_lifecycle": (
        "polisyos.scientist.governance.continuous.lifecycle_bridge",
        "bridge_governance_events_to_claim_lifecycle",
    ),
    "monitor_event_id": (
        "polisyos.scientist.governance.continuous.monitors",
        "monitor_event_id",
    ),
    "detect_calibration_drift": (
        "polisyos.scientist.governance.continuous.detectors",
        "detect_calibration_drift",
    ),
    "detect_fairness_drift": (
        "polisyos.scientist.governance.continuous.detectors",
        "detect_fairness_drift",
    ),
    "detect_policy_context_drift": (
        "polisyos.scientist.governance.continuous.detectors",
        "detect_policy_context_drift",
    ),
    "detect_source_invalidation": (
        "polisyos.scientist.governance.continuous.detectors",
        "detect_source_invalidation",
    ),
    "recommend_validity_action": (
        "polisyos.scientist.governance.continuous.monitors",
        "recommend_validity_action",
    ),
    "persist_governance_monitor_event": (
        "polisyos.scientist.governance.continuous.monitors",
        "persist_governance_monitor_event",
    ),
    "resolve_governance_monitor_event": (
        "polisyos.scientist.governance.continuous.monitors",
        "resolve_governance_monitor_event",
    ),
    "resolve_public_signature_population": (
        "polisyos.scientist.governance.continuous.published_signature_custody",
        "resolve_public_signature_population",
    ),
    "StaticPublicSignaturePopulationProvider": (
        "polisyos.scientist.governance.continuous.published_signature_custody",
        "StaticPublicSignaturePopulationProvider",
    ),
    "UnappointedPublicSignaturePopulationProvider": (
        "polisyos.scientist.governance.continuous.published_signature_custody",
        "UnappointedPublicSignaturePopulationProvider",
    ),
    "persist_public_signature_population": (
        "polisyos.scientist.governance.continuous.published_signature_custody",
        "persist_public_signature_population",
    ),
    "persist_published_signature_custody_scan": (
        "polisyos.scientist.governance.continuous.published_signature_custody",
        "persist_published_signature_custody_scan",
    ),
    "IncidentReport": (
        "polisyos.scientist.governance.continuous.incident",
        "IncidentReport",
    ),
    "IncidentSeverity": (
        "polisyos.scientist.governance.continuous.incident",
        "IncidentSeverity",
    ),
    "WithdrawalRecord": (
        "polisyos.scientist.governance.continuous.incident",
        "WithdrawalRecord",
    ),
    "build_withdrawal_record": (
        "polisyos.scientist.governance.continuous.incident",
        "build_withdrawal_record",
    ),
    "incident_monitor_event": (
        "polisyos.scientist.governance.continuous.incident",
        "incident_monitor_event",
    ),
    "load_incident_report": (
        "polisyos.scientist.governance.continuous.incident",
        "load_incident_report",
    ),
    "load_lifecycle_bridge_result": (
        "polisyos.scientist.governance.continuous.lifecycle_bridge",
        "load_lifecycle_bridge_result",
    ),
    "load_withdrawal_record": (
        "polisyos.scientist.governance.continuous.incident",
        "load_withdrawal_record",
    ),
    "persist_incident_report": (
        "polisyos.scientist.governance.continuous.incident",
        "persist_incident_report",
    ),
    "persist_lifecycle_bridge_result": (
        "polisyos.scientist.governance.continuous.lifecycle_bridge",
        "persist_lifecycle_bridge_result",
    ),
    "persist_withdrawal_record": (
        "polisyos.scientist.governance.continuous.incident",
        "persist_withdrawal_record",
    ),
    "ContinuousInvalidationResult": (
        "polisyos.scientist.governance.continuous.invalidation",
        "ContinuousInvalidationResult",
    ),
    "governance_event_from_source_invalidation": (
        "polisyos.scientist.governance.continuous.invalidation",
        "governance_event_from_source_invalidation",
    ),
    "mark_dependent_claims_stale": (
        "polisyos.scientist.governance.continuous.invalidation",
        "mark_dependent_claims_stale",
    ),
    "ReissuePacket": (
        "polisyos.scientist.governance.continuous.reissue",
        "ReissuePacket",
    ),
    "PartialPublicationState": (
        "polisyos.scientist.governance.continuous.reissue",
        "PartialPublicationState",
    ),
    "PublicRevisionDiff": (
        "polisyos.scientist.governance.continuous.reissue",
        "PublicRevisionDiff",
    ),
    "build_reissue_packet": (
        "polisyos.scientist.governance.continuous.reissue",
        "build_reissue_packet",
    ),
    "build_partial_scope_reissue_packet": (
        "polisyos.scientist.governance.continuous.reissue",
        "build_partial_scope_reissue_packet",
    ),
    "load_reissue_packet": (
        "polisyos.scientist.governance.continuous.reissue",
        "load_reissue_packet",
    ),
    "persist_reissue_packet": (
        "polisyos.scientist.governance.continuous.reissue",
        "persist_reissue_packet",
    ),
    "reissue_scope_from_monitor_events": (
        "polisyos.scientist.governance.continuous.reissue",
        "reissue_scope_from_monitor_events",
    ),
    "DecisionValidityReport": (
        "polisyos.scientist.governance.continuous.reports",
        "DecisionValidityReport",
    ),
    "build_validity_report": (
        "polisyos.scientist.governance.continuous.reports",
        "build_validity_report",
    ),
    "export_public_validity_report": (
        "polisyos.scientist.governance.continuous.reports",
        "export_public_validity_report",
    ),
    "load_validity_report": (
        "polisyos.scientist.governance.continuous.reports",
        "load_validity_report",
    ),
    "persist_validity_report": (
        "polisyos.scientist.governance.continuous.reports",
        "persist_validity_report",
    ),
}


def __getattr__(name: str) -> object:
    if name not in _LAZY_IMPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = _LAZY_IMPORTS[name]
    value = getattr(importlib.import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
