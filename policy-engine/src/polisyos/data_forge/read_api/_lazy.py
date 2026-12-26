"""Source-owned lazy export routes for Data Forge read APIs."""

from __future__ import annotations

ACADEMIC_EXPORTS: dict[str, tuple[str, str]] = {
    "ACADEMIC_ASSET_GROUP": ("polisyos.data_forge.domains.academic", "ACADEMIC_ASSET_GROUP"),
    "ACADEMIC_ASSET_SCHEMA_CONTRACTS": (
        "polisyos.data_forge.domains.academic",
        "ACADEMIC_ASSET_SCHEMA_CONTRACTS",
    ),
    "ACADEMIC_BATCH_SCHEMA_CONTRACTS": (
        "polisyos.data_forge.domains.academic",
        "ACADEMIC_BATCH_SCHEMA_CONTRACTS",
    ),
    "ACADEMIC_BATCH_STAGE_DEPENDENCIES": (
        "polisyos.data_forge.domains.academic",
        "ACADEMIC_BATCH_STAGE_DEPENDENCIES",
    ),
    "ACADEMIC_BATCH_STAGE_ID_PATTERN": (
        "polisyos.data_forge.domains.academic",
        "ACADEMIC_BATCH_STAGE_ID_PATTERN",
    ),
    "ACADEMIC_BATCH_STAGE_ORDER": (
        "polisyos.data_forge.domains.academic",
        "ACADEMIC_BATCH_STAGE_ORDER",
    ),
    "ACADEMIC_CLAIMS_KEY": ("polisyos.data_forge.domains.academic", "ACADEMIC_CLAIMS_KEY"),
    "ACADEMIC_EXTRACTED_CLAIMS_KEY": (
        "polisyos.data_forge.domains.academic",
        "ACADEMIC_EXTRACTED_CLAIMS_KEY",
    ),
    "ACADEMIC_FULLTEXT_KEY": ("polisyos.data_forge.domains.academic", "ACADEMIC_FULLTEXT_KEY"),
    "ACADEMIC_NORMALIZED_WORKS_KEY": (
        "polisyos.data_forge.domains.academic",
        "ACADEMIC_NORMALIZED_WORKS_KEY",
    ),
    "ACADEMIC_PUBLISHED_CLAIMS_KEY": (
        "polisyos.data_forge.domains.academic",
        "ACADEMIC_PUBLISHED_CLAIMS_KEY",
    ),
    "ACADEMIC_RAW_WORKS_KEY": ("polisyos.data_forge.domains.academic", "ACADEMIC_RAW_WORKS_KEY"),
    "ACADEMIC_READINESS_KEY": ("polisyos.data_forge.domains.academic", "ACADEMIC_READINESS_KEY"),
    "ACADEMIC_SCHEMA_CONTRACTS": (
        "polisyos.data_forge.domains.academic",
        "ACADEMIC_SCHEMA_CONTRACTS",
    ),
    "ACADEMIC_SKG_KEY": ("polisyos.data_forge.domains.academic", "ACADEMIC_SKG_KEY"),
    "CORE_ACADEMIC_BATCH_STAGES": (
        "polisyos.data_forge.domains.academic",
        "CORE_ACADEMIC_BATCH_STAGES",
    ),
    "AcademicBatchRunProfile": ("polisyos.data_forge.domains.academic", "AcademicBatchRunProfile"),
    "AcademicBatchStagePlan": ("polisyos.data_forge.domains.academic", "AcademicBatchStagePlan"),
    "AcademicBatchStageSpec": ("polisyos.data_forge.domains.academic", "AcademicBatchStageSpec"),
    "AcademicBenchmarkReport": ("polisyos.data_forge.domains.academic", "AcademicBenchmarkReport"),
    "AcademicQCReport": ("polisyos.data_forge.domains.academic", "AcademicQCReport"),
    "AcademicReadinessSummary": (
        "polisyos.data_forge.domains.academic",
        "AcademicReadinessSummary",
    ),
    "AcademicReadinessPackage": (
        "polisyos.data_forge.domains.academic",
        "AcademicReadinessPackage",
    ),
    "AcademicSKGSummary": ("polisyos.data_forge.domains.academic", "AcademicSKGSummary"),
    "AcademicSKGTableSummary": ("polisyos.data_forge.domains.academic", "AcademicSKGTableSummary"),
    "AcademicShadowArtifact": ("polisyos.data_forge.domains.academic", "AcademicShadowArtifact"),
    "AcademicShadowBundle": ("polisyos.data_forge.domains.academic", "AcademicShadowBundle"),
    "AcademicShadowDiff": ("polisyos.data_forge.domains.academic", "AcademicShadowDiff"),
    "AcademicStageManifest": ("polisyos.data_forge.domains.academic", "AcademicStageManifest"),
    "AcademicBatchConfig": (
        "polisyos.data_forge.domains.academic.batch.config",
        "AcademicBatchConfig",
    ),
    "CANONICAL_VARIABLES": (
        "polisyos.data_forge.domains.academic.knowledge.canonical_seed",
        "CANONICAL_VARIABLES",
    ),
    "CanonicalVariableResolver": (
        "polisyos.data_forge.domains.academic.knowledge.canonical_resolver",
        "CanonicalVariableResolver",
    ),
    "CausalClaimResult": (
        "polisyos.data_forge.domains.academic.knowledge.types",
        "CausalClaimResult",
    ),
    "CausalClaimResultV1": (
        "polisyos.data_forge.domains.academic.knowledge.types",
        "CausalClaimResultV1",
    ),
    "CausalClaimResultV2": (
        "polisyos.data_forge.domains.academic.knowledge.types",
        "CausalClaimResultV2",
    ),
    "ClaimLineageAuditPage": (
        "polisyos.data_forge.domains.academic.knowledge.types",
        "ClaimLineageAuditPage",
    ),
    "ClaimLineageAuditRecord": (
        "polisyos.data_forge.domains.academic.knowledge.types",
        "ClaimLineageAuditRecord",
    ),
    "ClaimLineageCursorError": (
        "polisyos.data_forge.domains.academic.knowledge.types",
        "ClaimLineageCursorError",
    ),
    "ClaimTableSchemaError": (
        "polisyos.data_forge.domains.academic.knowledge.types",
        "ClaimTableSchemaError",
    ),
    "ClaimVocabularyLimitation": (
        "polisyos.data_forge.domains.academic.knowledge.types",
        "ClaimVocabularyLimitation",
    ),
    "ClaimVocabularyProjectionBinding": (
        "polisyos.data_forge.domains.academic.knowledge.types",
        "ClaimVocabularyProjectionBinding",
    ),
    "ClaimVocabularySourceRowBinding": (
        "polisyos.data_forge.domains.academic.knowledge.types",
        "ClaimVocabularySourceRowBinding",
    ),
    "EstimateCandidate": (
        "polisyos.data_forge.domains.academic.knowledge.types",
        "EstimateCandidate",
    ),
    "ParameterCandidate": (
        "polisyos.data_forge.domains.academic.knowledge.skg_query",
        "ParameterCandidate",
    ),
    "PreparedSKGRead": (
        "polisyos.data_forge.domains.academic.knowledge.skg_query",
        "PreparedSKGRead",
    ),
    "PreparedSKGReadReceipt": (
        "polisyos.data_forge.domains.academic.knowledge.skg_query",
        "PreparedSKGReadReceipt",
    ),
    "PreparedSKGCredalSourceRows": (
        "polisyos.data_forge.domains.academic.knowledge.skg_query",
        "PreparedSKGCredalSourceRows",
    ),
    "RetainedSKGSnapshot": (
        "polisyos.data_forge.domains.academic.knowledge.skg_snapshot",
        "RetainedSKGSnapshot",
    ),
    "RetainedSKGSnapshotChunk": (
        "polisyos.data_forge.domains.academic.knowledge.skg_snapshot",
        "RetainedSKGSnapshotChunk",
    ),
    "RetainedSKGSnapshotError": (
        "polisyos.data_forge.domains.academic.knowledge.skg_snapshot",
        "RetainedSKGSnapshotError",
    ),
    "RetainedSKGSnapshotRecord": (
        "polisyos.data_forge.domains.academic.knowledge.skg_snapshot",
        "RetainedSKGSnapshotRecord",
    ),
    "RetainedSKGSnapshotV10": (
        "polisyos.data_forge.domains.academic.knowledge.skg_snapshot",
        "RetainedSKGSnapshotV10",
    ),
    "RetainedSKGSnapshotV11": (
        "polisyos.data_forge.domains.academic.knowledge.skg_snapshot",
        "RetainedSKGSnapshotV11",
    ),
    "RetainedSKGSourceBinding": (
        "polisyos.data_forge.domains.academic.knowledge.skg_snapshot",
        "RetainedSKGSourceBinding",
    ),
    "load_retained_skg_snapshot": (
        "polisyos.data_forge.domains.academic.knowledge.skg_snapshot",
        "load_retained_skg_snapshot",
    ),
    "retained_skg_source_binding": (
        "polisyos.data_forge.domains.academic.knowledge.skg_snapshot",
        "retained_skg_source_binding",
    ),
    "ParameterPrior": ("polisyos.data_forge.domains.academic.knowledge.types", "ParameterPrior"),
    "ParameterSelector": (
        "polisyos.data_forge.domains.academic.knowledge.parameter_selector",
        "ParameterSelector",
    ),
    "RUNTIME_CANONICAL_REGISTRY": (
        "polisyos.data_forge.domains.academic.knowledge.runtime_canonical_registry",
        "RUNTIME_CANONICAL_REGISTRY",
    ),
    "RUNTIME_CANONICAL_REGISTRY_VERSION": (
        "polisyos.data_forge.domains.academic.knowledge.runtime_canonical_registry",
        "RUNTIME_CANONICAL_REGISTRY_VERSION",
    ),
    "SKGQuery": ("polisyos.data_forge.domains.academic.knowledge.skg_query", "SKGQuery"),
    "ScholarKnowledgeGraph": (
        "polisyos.data_forge.domains.academic.knowledge.search",
        "ScholarKnowledgeGraph",
    ),
    "WorkRecord": ("polisyos.data_forge.domains.academic.knowledge.types", "WorkRecord"),
    "WorkSearchResult": (
        "polisyos.data_forge.domains.academic.knowledge.types",
        "WorkSearchResult",
    ),
    "GonkaMultiKeyPool": (
        "polisyos.data_forge.domains.academic.batch._resolve_extract_providers",
        "GonkaMultiKeyPool",
    ),
    "OpenAlexClient": ("polisyos.data_forge.domains.academic.openalex.client", "OpenAlexClient"),
    "OpenAlexRequest": ("polisyos.data_forge.domains.academic.openalex.client", "OpenAlexRequest"),
    "build_academic_batch_asset_group": (
        "polisyos.data_forge.domains.academic",
        "build_academic_batch_asset_group",
    ),
    "build_academic_schema_registry": (
        "polisyos.data_forge.domains.academic",
        "build_academic_schema_registry",
    ),
    "compare_academic_shadow_bundles": (
        "polisyos.data_forge.domains.academic",
        "compare_academic_shadow_bundles",
    ),
    "load_academic_benchmark_report": (
        "polisyos.data_forge.domains.academic",
        "load_academic_benchmark_report",
    ),
    "load_academic_qc_report": ("polisyos.data_forge.domains.academic", "load_academic_qc_report"),
    "load_academic_readiness_package": (
        "polisyos.data_forge.domains.academic",
        "load_academic_readiness_package",
    ),
    "load_academic_skg_summary": (
        "polisyos.data_forge.domains.academic",
        "load_academic_skg_summary",
    ),
    "AcademicVectorSearchSelection": (
        "polisyos.data_forge.domains.academic.knowledge.store",
        "AcademicVectorSearchSelection",
    ),
    "ScholarKnowledgeStore": (
        "polisyos.data_forge.domains.academic.knowledge.store",
        "ScholarKnowledgeStore",
    ),
    "load_academic_vector_search_selection": (
        "polisyos.data_forge.domains.academic.knowledge.store",
        "load_academic_vector_search_selection",
    ),
    "load_causal_claim_results_v2": (
        "polisyos.data_forge.domains.academic.knowledge.store",
        "load_causal_claim_results_v2",
    ),
    "iter_causal_claim_results_v2": (
        "polisyos.data_forge.domains.academic.knowledge.store",
        "iter_causal_claim_results_v2",
    ),
    "audit_academic_claim_lineage": (
        "polisyos.data_forge.domains.academic.knowledge.store",
        "audit_academic_claim_lineage",
    ),
    "load_academic_shadow_bundle": (
        "polisyos.data_forge.domains.academic",
        "load_academic_shadow_bundle",
    ),
    "plan_academic_batch_stages": (
        "polisyos.data_forge.domains.academic",
        "plan_academic_batch_stages",
    ),
    "materialize_claim_adjudication_result": (
        "polisyos.data_forge.domains.academic.batch.claim_adjudicator",
        "materialize_claim_adjudication_result",
    ),
    "produce_claim_adjudication_input": (
        "polisyos.data_forge.domains.academic.batch.claim_adjudicator",
        "produce_claim_adjudication_input",
    ),
    "validate_claim_adjudication_input_batch": (
        "polisyos.data_forge.domains.academic.batch.claim_adjudicator",
        "validate_claim_adjudication_input_batch",
    ),
    "require_selected_artifact_ref": (
        "polisyos.data_forge.domains.academic.batch.claim_adjudication_verifier",
        "require_selected_artifact_ref",
    ),
    "same_selected_artifact_ref": (
        "polisyos.data_forge.domains.academic.batch.claim_adjudication_verifier",
        "same_selected_artifact_ref",
    ),
    "selected_artifact_ref_for_input": (
        "polisyos.data_forge.domains.academic.batch.claim_adjudication_verifier",
        "selected_artifact_ref_for_input",
    ),
    "ConfidenceLayerVintage": (
        "polisyos.data_forge.domains.academic.knowledge.skg_versioning",
        "ConfidenceLayerVintage",
    ),
    "confidence_layer_vintage_for_snapshot_digest": (
        "polisyos.data_forge.domains.academic.knowledge.skg_versioning",
        "confidence_layer_vintage_for_snapshot_digest",
    ),
    "run_edge_synthesize": (
        "polisyos.data_forge.domains.academic.batch.edge_synthesize",
        "run_edge_synthesize",
    ),
    "runtime_approved_synonyms": (
        "polisyos.data_forge.domains.academic.knowledge.runtime_canonical_registry",
        "runtime_approved_synonyms",
    ),
    "runtime_canonical_entries": (
        "polisyos.data_forge.domains.academic.knowledge.runtime_canonical_registry",
        "runtime_canonical_entries",
    ),
    "runtime_canonical_names": (
        "polisyos.data_forge.domains.academic.knowledge.runtime_canonical_registry",
        "runtime_canonical_names",
    ),
    "select_academic_batch_stages": (
        "polisyos.data_forge.domains.academic",
        "select_academic_batch_stages",
    ),
    "ClaimAdjudicationRules": (
        "polisyos.data_forge.domains.academic.batch.claim_adjudication_policy",
        "ClaimAdjudicationRules",
    ),
    "ClaimConsensusRule": (
        "polisyos.data_forge.domains.academic.batch.claim_adjudication_policy",
        "ClaimConsensusRule",
    ),
    "STRONG_DESIGN_FAMILIES": (
        "polisyos.data_forge.domains.academic.batch.claim_adjudication_policy",
        "STRONG_DESIGN_FAMILIES",
    ),
    "aggregate_claim_rows": (
        "polisyos.data_forge.domains.academic.batch.claim_adjudication_policy",
        "aggregate_claim_rows",
    ),
    "claim_metrics": (
        "polisyos.data_forge.domains.academic.batch.claim_adjudication_policy",
        "claim_metrics",
    ),
    "claim_guardrails": (
        "polisyos.data_forge.domains.academic.batch.claim_adjudication_policy",
        "claim_guardrails",
    ),
    "claim_promotion_policy": (
        "polisyos.data_forge.domains.academic.batch.claim_adjudication_policy",
        "claim_promotion_policy",
    ),
    "metric_is_improved": (
        "polisyos.data_forge.domains.academic.batch.claim_adjudication_policy",
        "metric_is_improved",
    ),
    "claim_policy_publishable": (
        "polisyos.data_forge.domains.academic.batch.claim_adjudication_policy",
        "claim_policy_publishable",
    ),
    "ClaimAdjudicationVerifier": (
        "polisyos.data_forge.domains.academic.batch.claim_adjudication_verifier",
        "ClaimAdjudicationVerifier",
    ),
    "read_claim_promotion_predecessor": (
        "polisyos.data_forge.domains.academic.batch.claim_adjudication_verifier",
        "read_claim_promotion_predecessor",
    ),
    "SourceSnapshot": (
        "polisyos.data_forge.domains.academic.knowledge.skg_identity_bridge",
        "SourceSnapshot",
    ),
    "SourceIdentitySelection": (
        "polisyos.data_forge.domains.academic.knowledge.skg_identity_bridge",
        "SourceIdentitySelection",
    ),
    "SourceIdentityBundle": (
        "polisyos.data_forge.domains.academic.knowledge.skg_identity_bridge",
        "SourceIdentityBundle",
    ),
    "produce_source_identity_bundle": (
        "polisyos.data_forge.domains.academic.knowledge.skg_identity_bridge",
        "produce_source_identity_bundle",
    ),
    "replay_source_identity_bundle": (
        "polisyos.data_forge.domains.academic.knowledge.skg_identity_bridge",
        "replay_source_identity_bundle",
    ),
    "SourceReferencePopulation": (
        "polisyos.data_forge.domains.academic.knowledge.skg_source_population",
        "SourceReferencePopulation",
    ),
    "read_source_reference_population": (
        "polisyos.data_forge.domains.academic.knowledge.skg_source_population",
        "read_source_reference_population",
    ),
}

LEGAL_EXPORTS: dict[str, tuple[str, str]] = {
    "CURRENT_LEGAL_SOURCE_RELATION_DISPOSITION": (
        "polisyos.data_forge.domains.legal.source_relation",
        "CURRENT_LEGAL_SOURCE_RELATION_DISPOSITION",
    ),
    "LEGAL_SOURCE_RELATION_REFUSAL": (
        "polisyos.data_forge.domains.legal.source_relation",
        "LEGAL_SOURCE_RELATION_REFUSAL",
    ),
    "LEGAL_SOURCE_RELATION_REFUSAL_CODE": (
        "polisyos.data_forge.domains.legal.source_relation",
        "LEGAL_SOURCE_RELATION_REFUSAL_CODE",
    ),
    "LegalCandidateTrustTier": (
        "polisyos.data_forge.domains.legal.source_relation",
        "LegalCandidateTrustTier",
    ),
    "LegalSourceRelationDisposition": (
        "polisyos.data_forge.domains.legal.source_relation",
        "LegalSourceRelationDisposition",
    ),
    "LegalSourceRelationRefusal": (
        "polisyos.data_forge.domains.legal.source_relation",
        "LegalSourceRelationRefusal",
    ),
    "LegalSourceRelationRefusalCode": (
        "polisyos.data_forge.domains.legal.source_relation",
        "LegalSourceRelationRefusalCode",
    ),
    "LegalSourceRelationStatus": (
        "polisyos.data_forge.domains.legal.source_relation",
        "LegalSourceRelationStatus",
    ),
    "LegalSourceRelationVerificationMissingError": (
        "polisyos.data_forge.domains.legal.source_relation",
        "LegalSourceRelationVerificationMissingError",
    ),
    "current_legal_source_relation_disposition": (
        "polisyos.data_forge.domains.legal.source_relation",
        "current_legal_source_relation_disposition",
    ),
    "require_legal_source_relation_verification": (
        "polisyos.data_forge.domains.legal.source_relation",
        "require_legal_source_relation_verification",
    ),
    "LegalCitationTarget": (
        "polisyos.data_forge.domains.legal.source_relation",
        "LegalCitationTarget",
    ),
    "LegalSourceHolderKey": (
        "polisyos.data_forge.domains.legal.source_relation",
        "LegalSourceHolderKey",
    ),
    "LegalSourceLevel": (
        "polisyos.data_forge.domains.legal.source_relation",
        "LegalSourceLevel",
    ),
    "LegalSourcePublisher": (
        "polisyos.data_forge.domains.legal.source_relation",
        "LegalSourcePublisher",
    ),
    "LegalSourceRelationAttestation": (
        "polisyos.data_forge.domains.legal.source_relation",
        "LegalSourceRelationAttestation",
    ),
    "LegalSourceRelationReceipt": (
        "polisyos.data_forge.domains.legal.source_relation",
        "LegalSourceRelationReceipt",
    ),
    "LegalSourceRelationRequest": (
        "polisyos.data_forge.domains.legal.source_relation",
        "LegalSourceRelationRequest",
    ),
    "LegalSourceScope": (
        "polisyos.data_forge.domains.legal.source_relation",
        "LegalSourceScope",
    ),
    "LegalSourceTrust": (
        "polisyos.data_forge.domains.legal.source_relation",
        "LegalSourceTrust",
    ),
    "persist_legal_source_attestation": (
        "polisyos.data_forge.domains.legal.source_relation",
        "persist_legal_source_attestation",
    ),
    "persist_legal_source_relation": (
        "polisyos.data_forge.domains.legal.source_relation",
        "persist_legal_source_relation",
    ),
    "read_legal_source_relation": (
        "polisyos.data_forge.domains.legal.source_relation",
        "read_legal_source_relation",
    ),
    "BatchConfig": ("polisyos.data_forge.domains.legal.batch.config", "BatchConfig"),
    "EmbeddingGenerationRef": ("polisyos.data_forge.kernel.embeddings", "EmbeddingGenerationRef"),
    "LEGAL_EMBEDDING_PROJECTION_RULE_VERSION": (
        "polisyos.data_forge.domains.legal.embedding_projection",
        "LEGAL_EMBEDDING_PROJECTION_RULE_VERSION",
    ),
    "GenerationIdentity": ("polisyos.data_forge.kernel.io.generation_basis", "GenerationIdentity"),
    "LegalSearchBenchmarkCase": (
        "polisyos.data_forge.domains.legal.batch.benchmark_fixtures",
        "LegalSearchBenchmarkCase",
    ),
    "LEGAL_RUNTIME_MATERIAL_RULE_VERSION": (
        "polisyos.data_forge.domains.legal.runtime_material",
        "LEGAL_RUNTIME_MATERIAL_RULE_VERSION",
    ),
    "LegalRuntimeMaterialError": (
        "polisyos.data_forge.domains.legal.runtime_material",
        "LegalRuntimeMaterialError",
    ),
    "LegalRuntimeMaterialHandle": (
        "polisyos.data_forge.domains.legal.runtime_material",
        "LegalRuntimeMaterialHandle",
    ),
    "LegalRuntimeMaterialOwner": (
        "polisyos.data_forge.domains.legal.runtime_material",
        "LegalRuntimeMaterialOwner",
    ),
    "DocSourcePropsV1": ("polisyos.data_forge.domains.legal.corpus.index", "DocSourcePropsV1"),
    "GonkaClientPool": ("polisyos.data_forge.domains.legal.batch.spo_client", "GonkaClientPool"),
    "LEGAL_BATCH_RUNTIME_MODULE": (
        "polisyos.data_forge.domains.legal",
        "LEGAL_BATCH_RUNTIME_MODULE",
    ),
    "ThresholdAtom": ("polisyos.data_forge.domains.legal.contracts", "ThresholdAtom"),
    "LegalShadowArtifact": ("polisyos.data_forge.domains.legal", "LegalShadowArtifact"),
    "LegalShadowBundle": ("polisyos.data_forge.domains.legal", "LegalShadowBundle"),
    "LegalShadowDiff": ("polisyos.data_forge.domains.legal", "LegalShadowDiff"),
    "LegalStageManifest": ("polisyos.data_forge.domains.legal", "LegalStageManifest"),
    "NPADocument": ("polisyos.data_forge.domains.legal.batch.xml_parser", "NPADocument"),
    "ProgressTracker": ("polisyos.data_forge.domains.legal.batch.progress", "ProgressTracker"),
    "ProvisionEntryV1": ("polisyos.data_forge.domains.legal.corpus.index", "ProvisionEntryV1"),
    "ProvisionIndexV1": ("polisyos.data_forge.domains.legal.corpus.index", "ProvisionIndexV1"),
    "SPO_LIGHT_BATCH_SYSTEM_PROMPT": (
        "polisyos.data_forge.domains.legal.batch.spo_prompts",
        "SPO_LIGHT_BATCH_SYSTEM_PROMPT",
    ),
    "SPO_LIGHT_SYSTEM_PROMPT": (
        "polisyos.data_forge.domains.legal.batch.spo_prompts",
        "SPO_LIGHT_SYSTEM_PROMPT",
    ),
    "VersionEntryV1": ("polisyos.data_forge.domains.legal.corpus.index", "VersionEntryV1"),
    "VersionIndexV1": ("polisyos.data_forge.domains.legal.corpus.index", "VersionIndexV1"),
    "VersionEntryV2": ("polisyos.data_forge.domains.legal.corpus.index", "VersionEntryV2"),
    "VersionIndexV2": ("polisyos.data_forge.domains.legal.corpus.index", "VersionIndexV2"),
    "_group_items_by_request_budget": (
        "polisyos.data_forge.domains.legal.batch.spo_utils",
        "_group_items_by_request_budget",
    ),
    "build_spo_light_batch_user_prompt": (
        "polisyos.data_forge.domains.legal.batch.spo_prompts",
        "build_spo_light_batch_user_prompt",
    ),
    "build_spo_light_user_prompt": (
        "polisyos.data_forge.domains.legal.batch.spo_prompts",
        "build_spo_light_user_prompt",
    ),
    "compare_lex_shadow_bundles": (
        "polisyos.data_forge.domains.legal",
        "compare_lex_shadow_bundles",
    ),
    "collect_amendment_quality_metrics": (
        "polisyos.data_forge.domains.legal.batch.amendment_metrics",
        "collect_amendment_quality_metrics",
    ),
    "derive_encoder_identity": ("polisyos.data_forge.kernel.embeddings", "derive_encoder_identity"),
    "embedding_generation_matches_encoder": (
        "polisyos.data_forge.kernel.embeddings",
        "embedding_generation_matches_encoder",
    ),
    "generation_basis_matches_members": (
        "polisyos.data_forge.kernel.io.generation_basis",
        "generation_basis_matches_members",
    ),
    "entity_embedding_text": (
        "polisyos.data_forge.domains.legal.embedding_projection",
        "entity_embedding_text",
    ),
    "fact_embedding_text": (
        "polisyos.data_forge.domains.legal.embedding_projection",
        "fact_embedding_text",
    ),
    "export_normative_claim_sets": (
        "polisyos.data_forge.domains.legal.batch.claim_bridge",
        "export_normative_claim_sets",
    ),
    "iter_documents": ("polisyos.data_forge.domains.legal.batch.xml_parser", "iter_documents"),
    "legal_search_benchmark_cases": (
        "polisyos.data_forge.domains.legal.batch.benchmark_fixtures",
        "legal_search_benchmark_cases",
    ),
    "load_doc_source_props": (
        "polisyos.data_forge.domains.legal.corpus.index",
        "load_doc_source_props",
    ),
    "load_lex_shadow_bundle": ("polisyos.data_forge.domains.legal", "load_lex_shadow_bundle"),
    "load_provision_index": (
        "polisyos.data_forge.domains.legal.corpus.index",
        "load_provision_index",
    ),
    "load_version_index": ("polisyos.data_forge.domains.legal.corpus.index", "load_version_index"),
    "hnsw_index_matches_vectors": (
        "polisyos.data_forge.kernel.embeddings",
        "hnsw_index_matches_vectors",
    ),
    "legal_embedding_generator_rule_version": (
        "polisyos.data_forge.kernel.embeddings",
        "legal_embedding_generator_rule_version",
    ),
    "provision_embedding_text": (
        "polisyos.data_forge.domains.legal.embedding_projection",
        "provision_embedding_text",
    ),
    "resolve_embedding_generation": (
        "polisyos.data_forge.kernel.embeddings",
        "resolve_embedding_generation",
    ),
    "parse_version_date": (
        "polisyos.data_forge.domains.legal.corpus.versioning",
        "parse_version_date",
    ),
    "resolve_active_version": (
        "polisyos.data_forge.domains.legal.corpus.versioning",
        "resolve_active_version",
    ),
    "run_batch_pipeline": (
        "polisyos.data_forge.domains.legal.batch.pipeline",
        "run_batch_pipeline",
    ),
}

PROVENANCE_EXPORTS: dict[str, tuple[str, str]] = {
    "OfficialSnapshotAnswer": (
        "polisyos.data_forge._impl.provenance_manifest",
        "OfficialSnapshotAnswer",
    ),
}

UKRAINE_EXPORTS: dict[str, tuple[str, str]] = {
    "UKRAINE_ASSET_GROUP": ("polisyos.data_forge.domains.ukraine", "UKRAINE_ASSET_GROUP"),
    "UKRAINE_DEMOGRAPHY_DONOR_POOL_KEY": (
        "polisyos.data_forge.domains.ukraine",
        "UKRAINE_DEMOGRAPHY_DONOR_POOL_KEY",
    ),
    "UKRAINE_DEMOGRAPHY_PRIORS_KEY": (
        "polisyos.data_forge.domains.ukraine",
        "UKRAINE_DEMOGRAPHY_PRIORS_KEY",
    ),
    "UKRAINE_DEMOGRAPHY_SOURCE_INVENTORY_KEY": (
        "polisyos.data_forge.domains.ukraine",
        "UKRAINE_DEMOGRAPHY_SOURCE_INVENTORY_KEY",
    ),
    "UKRAINE_DEMOGRAPHY_TARGETS_KEY": (
        "polisyos.data_forge.domains.ukraine",
        "UKRAINE_DEMOGRAPHY_TARGETS_KEY",
    ),
    "UKRAINE_NORMALIZED_SOURCES_KEY": (
        "polisyos.data_forge.domains.ukraine",
        "UKRAINE_NORMALIZED_SOURCES_KEY",
    ),
    "UKRAINE_RAW_SOURCES_KEY": ("polisyos.data_forge.domains.ukraine", "UKRAINE_RAW_SOURCES_KEY"),
    "UKRAINE_READINESS_KEY": ("polisyos.data_forge.domains.ukraine", "UKRAINE_READINESS_KEY"),
    "UKRAINE_SOURCE_CONFIG_KEY": (
        "polisyos.data_forge.domains.ukraine",
        "UKRAINE_SOURCE_CONFIG_KEY",
    ),
    "UKRAINE_STATIC_AGING_INPUTS_KEY": (
        "polisyos.data_forge.domains.ukraine",
        "UKRAINE_STATIC_AGING_INPUTS_KEY",
    ),
    "UKRAINE_PERIOD_PROJECTION_VERSION": (
        "polisyos.data_forge.domains.ukraine.builders.observation",
        "UKRAINE_PERIOD_PROJECTION_VERSION",
    ),
    "project_ukraine_observation_periods": (
        "polisyos.data_forge.domains.ukraine.builders.observation",
        "project_ukraine_observation_periods",
    ),
    "DemographyRoleProjection": ("polisyos.data_forge.domains.ukraine", "DemographyRoleProjection"),
    "DemographySourceEvidence": (
        "polisyos.data_forge.domains.ukraine.demography.source_inventory",
        "DemographySourceEvidence",
    ),
    "DemographySourceRequest": ("polisyos.data_forge.domains.ukraine", "DemographySourceRequest"),
    "HistoricalLayoutRequest": ("polisyos.data_forge.domains.ukraine", "HistoricalLayoutRequest"),
    "InventorySourceRequest": ("polisyos.data_forge.domains.ukraine", "InventorySourceRequest"),
    "SourceResolutionRefusalError": (
        "polisyos.data_forge.domains.ukraine",
        "SourceResolutionRefusalError",
    ),
    "UkraineDemographyArtifacts": (
        "polisyos.data_forge.domains.ukraine",
        "UkraineDemographyArtifacts",
    ),
    "UkraineLexPreShardDiff": ("polisyos.data_forge.domains.ukraine", "UkraineLexPreShardDiff"),
    "UkraineLexPreShardSummary": (
        "polisyos.data_forge.domains.ukraine",
        "UkraineLexPreShardSummary",
    ),
    "UkraineLexShardEntry": ("polisyos.data_forge.domains.ukraine", "UkraineLexShardEntry"),
    "UkraineLexShardPassSummary": (
        "polisyos.data_forge.domains.ukraine",
        "UkraineLexShardPassSummary",
    ),
    "UkraineReadinessSummary": ("polisyos.data_forge.domains.ukraine", "UkraineReadinessSummary"),
    "UkraineShadowArtifact": ("polisyos.data_forge.domains.ukraine", "UkraineShadowArtifact"),
    "UkraineShadowBundle": ("polisyos.data_forge.domains.ukraine", "UkraineShadowBundle"),
    "UkraineShadowDiff": ("polisyos.data_forge.domains.ukraine", "UkraineShadowDiff"),
    "UkraineSourceSummary": ("polisyos.data_forge.domains.ukraine", "UkraineSourceSummary"),
    "CalibrationBundleManifest": (
        "polisyos.data_forge.domains.ukraine.manifests",
        "CalibrationBundleManifest",
    ),
    "ReleaseManifest": ("polisyos.data_forge.domains.ukraine.manifests", "ReleaseManifest"),
    "ArtifactRecord": ("polisyos.data_forge.domains.ukraine.manifests", "ArtifactRecord"),
    "D5ReleaseHandoffRequest": (
        "polisyos.data_forge._ukraine_release_contracts",
        "D5ReleaseHandoffRequest",
    ),
    "HouseholdDiagnosticPanelBasis": (
        "polisyos.data_forge.domains.ukraine.manifests",
        "HouseholdDiagnosticPanelBasis",
    ),
    "NormalizedArtifactManifest": (
        "polisyos.data_forge.domains.ukraine.manifests",
        "NormalizedArtifactManifest",
    ),
    "SourceSnapshotManifest": (
        "polisyos.data_forge.domains.ukraine.manifests",
        "SourceSnapshotManifest",
    ),
    "directory_tree_entries": (
        "polisyos.data_forge.domains.ukraine.manifests",
        "directory_tree_entries",
    ),
    "build_household_diagnostic_panel": (
        "polisyos.data_forge.domains.ukraine.builders.demography",
        "build_household_diagnostic_panel",
    ),
    "RealBacktestBundleContract": (
        "polisyos.data_forge.domains.ukraine.contracts",
        "RealBacktestBundleContract",
    ),
    "compare_lex_pre_shard_summaries": (
        "polisyos.data_forge.domains.ukraine",
        "compare_lex_pre_shard_summaries",
    ),
    "compare_ukraine_shadow_bundles": (
        "polisyos.data_forge.domains.ukraine",
        "compare_ukraine_shadow_bundles",
    ),
    "infer_lex_snapshot_label": ("polisyos.data_forge.domains.ukraine", "infer_lex_snapshot_label"),
    "lex_pre_shard_index": ("polisyos.data_forge.domains.ukraine", "lex_pre_shard_index"),
    "lex_pre_shard_pass_name": ("polisyos.data_forge.domains.ukraine", "lex_pre_shard_pass_name"),
    "load_demography_artifacts": (
        "polisyos.data_forge.domains.ukraine",
        "load_demography_artifacts",
    ),
    "load_donor_pool": ("polisyos.data_forge.domains.ukraine", "load_donor_pool"),
    "load_lex_pre_shard_summary": (
        "polisyos.data_forge.domains.ukraine",
        "load_lex_pre_shard_summary",
    ),
    "load_manifest": ("polisyos.data_forge.domains.ukraine.manifests", "load_manifest"),
    "load_reconciled_targets": ("polisyos.data_forge.domains.ukraine", "load_reconciled_targets"),
    "load_transition_priors": ("polisyos.data_forge.domains.ukraine", "load_transition_priors"),
    "load_ukraine_shadow_bundle": (
        "polisyos.data_forge.domains.ukraine",
        "load_ukraine_shadow_bundle",
    ),
}

__all__ = ["ACADEMIC_EXPORTS", "LEGAL_EXPORTS", "PROVENANCE_EXPORTS", "UKRAINE_EXPORTS"]
