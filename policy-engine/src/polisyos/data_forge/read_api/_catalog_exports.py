"""Lazy owner routes for the public Catalog read surface."""

from __future__ import annotations

CATALOG_EXPORTS: dict[str, tuple[str, str]] = {
    "normalize_country_code": (
        "polisyos.data_forge.domains.catalog.knowledge.country_codes",
        "normalize_country_code",
    ),
    "iso2_to_iso3": ("polisyos.data_forge.domains.catalog.knowledge.country_codes", "iso2_to_iso3"),
    "validate_catalog_run_profile": (
        "polisyos.data_forge.domains.catalog.selection",
        "validate_catalog_run_profile",
    ),
    "parse_profile_input_coverage": (
        "polisyos.data_forge.domains.catalog.batch.config",
        "parse_profile_input_coverage",
    ),
    "profile_input_coverage_currentness": (
        "polisyos.data_forge.domains.catalog.batch.config",
        "profile_input_coverage_currentness",
    ),
    "confidence_layer_vintage_for_snapshot_digest": (
        "polisyos.data_forge.domains.academic.knowledge.skg_versioning",
        "confidence_layer_vintage_for_snapshot_digest",
    ),
    "GENERATION_SELECTOR_FILENAME": (
        "polisyos.data_forge.kernel.embeddings",
        "GENERATION_SELECTOR_FILENAME",
    ),
    "embedding_generation_manifest": (
        "polisyos.data_forge.kernel.embeddings",
        "embedding_generation_manifest",
    ),
    "LEGACY_ADMISSION_PASSPORT_SCHEMA_VERSION": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "LEGACY_ADMISSION_PASSPORT_SCHEMA_VERSION",
    ),
    "LegacyAdmissionPassport": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "LegacyAdmissionPassport",
    ),
    "CATALOG_BASE_SCHEMA_CONTRACTS": (
        "polisyos.data_forge.domains.catalog",
        "CATALOG_BASE_SCHEMA_CONTRACTS",
    ),
    "CATALOG_BASE_SCHEMA_IDS": ("polisyos.data_forge.domains.catalog", "CATALOG_BASE_SCHEMA_IDS"),
    "CATALOG_ASSET_GROUP": ("polisyos.data_forge.domains.catalog", "CATALOG_ASSET_GROUP"),
    "CATALOG_INDEX_KEY": ("polisyos.data_forge.domains.catalog", "CATALOG_INDEX_KEY"),
    "CATALOG_NORMALIZED_DATASETS_KEY": (
        "polisyos.data_forge.domains.catalog",
        "CATALOG_NORMALIZED_DATASETS_KEY",
    ),
    "CATALOG_OBSERVATIONS_KEY": ("polisyos.data_forge.domains.catalog", "CATALOG_OBSERVATIONS_KEY"),
    "CATALOG_RAW_SOURCES_KEY": ("polisyos.data_forge.domains.catalog", "CATALOG_RAW_SOURCES_KEY"),
    "CATALOG_READINESS_KEY": ("polisyos.data_forge.domains.catalog", "CATALOG_READINESS_KEY"),
    "CATALOG_SCHEMA_CONTRACTS": ("polisyos.data_forge.domains.catalog", "CATALOG_SCHEMA_CONTRACTS"),
    "CATALOG_SOURCE_SCHEMA_CONTRACTS": (
        "polisyos.data_forge.domains.catalog",
        "CATALOG_SOURCE_SCHEMA_CONTRACTS",
    ),
    "CATALOG_SOURCE_MODULES_KEY": (
        "polisyos.data_forge.domains.catalog",
        "CATALOG_SOURCE_MODULES_KEY",
    ),
    "CATALOG_SOURCE_PREFLIGHT_KEY": (
        "polisyos.data_forge.domains.catalog",
        "CATALOG_SOURCE_PREFLIGHT_KEY",
    ),
    "CORE_CATALOG_SOURCE_MODULES": (
        "polisyos.data_forge.domains.catalog",
        "CORE_CATALOG_SOURCE_MODULES",
    ),
    "CatalogBenchmarkReport": ("polisyos.data_forge.domains.catalog", "CatalogBenchmarkReport"),
    "CatalogExecutionTier": ("polisyos.data_forge.domains.catalog", "CatalogExecutionTier"),
    "CatalogHistoryPolicy": ("polisyos.data_forge.domains.catalog", "CatalogHistoryPolicy"),
    "CatalogQCReport": ("polisyos.data_forge.domains.catalog", "CatalogQCReport"),
    "CatalogReadinessSummary": ("polisyos.data_forge.domains.catalog", "CatalogReadinessSummary"),
    "CatalogReadinessPackage": ("polisyos.data_forge.domains.catalog", "CatalogReadinessPackage"),
    "CatalogRunLane": ("polisyos.data_forge.domains.catalog", "CatalogRunLane"),
    "CatalogRunProfile": ("polisyos.data_forge.domains.catalog", "CatalogRunProfile"),
    "CatalogShadowArtifact": ("polisyos.data_forge.domains.catalog", "CatalogShadowArtifact"),
    "CatalogShadowBundle": ("polisyos.data_forge.domains.catalog", "CatalogShadowBundle"),
    "CatalogShadowDiff": ("polisyos.data_forge.domains.catalog", "CatalogShadowDiff"),
    "CatalogSourceAssetKeys": ("polisyos.data_forge.domains.catalog", "CatalogSourceAssetKeys"),
    "CatalogSourceModulePlan": ("polisyos.data_forge.domains.catalog", "CatalogSourceModulePlan"),
    "CatalogSourceModuleSpec": ("polisyos.data_forge.domains.catalog", "CatalogSourceModuleSpec"),
    "CatalogSourceRegistryEntry": (
        "polisyos.data_forge.domains.catalog",
        "CatalogSourceRegistryEntry",
    ),
    "CatalogSourceRegistrySpec": (
        "polisyos.data_forge.domains.catalog",
        "CatalogSourceRegistrySpec",
    ),
    "CatalogSourceStage": ("polisyos.data_forge.domains.catalog", "CatalogSourceStage"),
    "CatalogSourceStageContract": (
        "polisyos.data_forge.domains.catalog",
        "CatalogSourceStageContract",
    ),
    "CatalogSourceSummary": ("polisyos.data_forge.domains.catalog", "CatalogSourceSummary"),
    "CatalogSelectionCandidateEvaluation": (
        "polisyos.data_forge.domains.catalog.knowledge.derivation_catalog_selection",
        "CatalogSelectionCandidateEvaluation",
    ),
    "CatalogSelectionCandidateEvidence": (
        "polisyos.data_forge.domains.catalog.knowledge.derivation_catalog_selection",
        "CatalogSelectionCandidateEvidence",
    ),
    "CatalogReadSourceError": (
        "polisyos.data_forge.domains.catalog.knowledge.derivation_catalog_selection",
        "CatalogReadSourceError",
    ),
    "CatalogSelectionError": (
        "polisyos.data_forge.domains.catalog.knowledge.derivation_catalog_selection",
        "CatalogSelectionError",
    ),
    "CatalogSelectionPolicyConfig": (
        "polisyos.data_forge.domains.catalog.knowledge.derivation_catalog_selection",
        "CatalogSelectionPolicyConfig",
    ),
    "CatalogSelectionRejectionCode": (
        "polisyos.data_forge.domains.catalog.knowledge.derivation_catalog_selection",
        "CatalogSelectionRejectionCode",
    ),
    "CatalogSelectionRoleConfig": (
        "polisyos.data_forge.domains.catalog.knowledge.derivation_catalog_selection",
        "CatalogSelectionRoleConfig",
    ),
    "CatalogStageManifest": ("polisyos.data_forge.domains.catalog", "CatalogStageManifest"),
    "DatasetCatalogGraph": (
        "polisyos.data_forge.domains.catalog.knowledge.search",
        "DatasetCatalogGraph",
    ),
    "EmbeddingGenerationRef": ("polisyos.data_forge.kernel.embeddings", "EmbeddingGenerationRef"),
    "DerivationCatalogSelectionOwner": (
        "polisyos.data_forge.domains.catalog.knowledge.derivation_catalog_selection",
        "DerivationCatalogSelectionOwner",
    ),
    "DatasetCatalogStore": (
        "polisyos.data_forge.domains.catalog.knowledge.store",
        "DatasetCatalogStore",
    ),
    "DEFAULT_ACQUISITION_OVERLAY_PATH": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "DEFAULT_ACQUISITION_OVERLAY_PATH",
    ),
    "DEFAULT_ACQUISITION_AUTHORITY_PROVISION": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "DEFAULT_ACQUISITION_AUTHORITY_PROVISION",
    ),
    "DEFAULT_LOCAL_RIGHTS_TRUST_REGISTRY": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "DEFAULT_LOCAL_RIGHTS_TRUST_REGISTRY",
    ),
    "DatasetRegistry": (
        "polisyos.data_forge.domains.catalog.knowledge.registry",
        "DatasetRegistry",
    ),
    "DatasetSearchResponse": (
        "polisyos.data_forge.domains.catalog.knowledge.types",
        "DatasetSearchResponse",
    ),
    "DatasetSearchResult": (
        "polisyos.data_forge.domains.catalog.knowledge.types",
        "DatasetSearchResult",
    ),
    "CatalogEmbeddingProfile": (
        "polisyos.data_forge.domains.catalog.knowledge.types",
        "CatalogEmbeddingProfile",
    ),
    "CatalogQueryGenerationContext": (
        "polisyos.data_forge.domains.catalog.knowledge.types",
        "CatalogQueryGenerationContext",
    ),
    "MetricBindingMatch": (
        "polisyos.data_forge.domains.catalog.knowledge.types",
        "MetricBindingMatch",
    ),
    "CatalogContentIdentity": (
        "polisyos.data_forge.domains.catalog.knowledge.types",
        "CatalogContentIdentity",
    ),
    "CatalogFetchBinding": (
        "polisyos.data_forge.domains.catalog.knowledge.types",
        "CatalogFetchBinding",
    ),
    "CatalogFetchRequest": (
        "polisyos.data_forge.domains.catalog.knowledge.types",
        "CatalogFetchRequest",
    ),
    "CatalogFetchResolution": (
        "polisyos.data_forge.domains.catalog.knowledge.types",
        "CatalogFetchResolution",
    ),
    "AcquisitionDatasetRegistration": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "AcquisitionDatasetRegistration",
    ),
    "ActivatedAcquisitionPassport": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "ActivatedAcquisitionPassport",
    ),
    "BaselineIdentity": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "BaselineIdentity",
    ),
    "BaselineMutationError": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "BaselineMutationError",
    ),
    "derive_canonical_observations": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "derive_canonical_observations",
    ),
    "normalized_acquisition_source_body": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "normalized_acquisition_source_body",
    ),
    "verify_declared_source_geography": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "verify_declared_source_geography",
    ),
    "CanonicalAcquisitionObservation": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "CanonicalAcquisitionObservation",
    ),
    "CatalogAcquisitionOverlay": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "CatalogAcquisitionOverlay",
    ),
    "acquisition_overlay_admission_fence": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "acquisition_overlay_admission_fence",
    ),
    "acquisition_overlay_admission_lock_path": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "acquisition_overlay_admission_lock_path",
    ),
    "CatalogAcquisitionEpochProjection": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "CatalogAcquisitionEpochProjection",
    ),
    "CatalogAcquisitionEventProjection": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "CatalogAcquisitionEventProjection",
    ),
    "ActivatedAcquisitionObservationProjection": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "ActivatedAcquisitionObservationProjection",
    ),
    "CatalogAcquisitionPassportProjection": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "CatalogAcquisitionPassportProjection",
    ),
    "CatalogAcquisitionStateProjection": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "CatalogAcquisitionStateProjection",
    ),
    "AcquisitionAuthorityEntry": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "AcquisitionAuthorityEntry",
    ),
    "AcquisitionSourceMeasureScope": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "AcquisitionSourceMeasureScope",
    ),
    "AcquisitionAuthorityProvision": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "AcquisitionAuthorityProvision",
    ),
    "AcquisitionAuthorityError": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "AcquisitionAuthorityError",
    ),
    "AcquisitionAuthorityRegistry": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "AcquisitionAuthorityRegistry",
    ),
    "AcquisitionSupplierDeclaration": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "AcquisitionSupplierDeclaration",
    ),
    "AcquisitionSupplierDeclarationRef": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "AcquisitionSupplierDeclarationRef",
    ),
    "AuthoritySchemaColumn": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "AuthoritySchemaColumn",
    ),
    "CanonicalAcquisitionAuthority": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "CanonicalAcquisitionAuthority",
    ),
    "ModelInputSourceDescriptorCandidate": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "ModelInputSourceDescriptorCandidate",
    ),
    "ModelInputSourceQueryEnvelope": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "ModelInputSourceQueryEnvelope",
    ),
    "assess_measurement_to_model_candidate": (
        "polisyos.data_forge.domains.catalog.knowledge.measurement_binding",
        "assess_measurement_to_model_candidate",
    ),
    "assess_selected_measurement_to_model_candidate": (
        "polisyos.data_forge.domains.catalog.knowledge.measurement_binding",
        "assess_selected_measurement_to_model_candidate",
    ),
    "assess_entity_vector_to_model_candidate": (
        "polisyos.data_forge.domains.catalog.knowledge.measurement_binding",
        "assess_entity_vector_to_model_candidate",
    ),
    "ActivatedMeasurementScopeSelection": (
        "polisyos.data_forge.domains.catalog.knowledge.measurement_binding",
        "ActivatedMeasurementScopeSelection",
    ),
    "materialize_activated_measurement_occurrence": (
        "polisyos.data_forge.domains.catalog.knowledge.measurement_binding",
        "materialize_activated_measurement_occurrence",
    ),
    "materialize_fabric_measurement_occurrence": (
        "polisyos.data_forge.domains.catalog.knowledge.measurement_binding",
        "materialize_fabric_measurement_occurrence",
    ),
    "materialize_registered_sql_measurement_occurrence": (
        "polisyos.data_forge.domains.catalog.knowledge.measurement_binding",
        "materialize_registered_sql_measurement_occurrence",
    ),
    "prepare_registered_entity_vector_input_steps": (
        "polisyos.data_forge.domains.catalog.knowledge.measurement_binding",
        "prepare_registered_entity_vector_input_steps",
    ),
    "replay_selected_scoped_measurement_facts": (
        "polisyos.data_forge.domains.catalog.knowledge.measurement_binding",
        "replay_selected_scoped_measurement_facts",
    ),
    "select_activated_measurement_scope": (
        "polisyos.data_forge.domains.catalog.knowledge.measurement_binding",
        "select_activated_measurement_scope",
    ),
    "read_scoped_measurement_source_body": (
        "polisyos.data_forge.domains.catalog.knowledge.measurement_binding",
        "read_scoped_measurement_source_body",
    ),
    "LiveSourceExecutionEvidence": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "LiveSourceExecutionEvidence",
    ),
    "SELECTED_LIVE_SOURCE_EXECUTION_EVIDENCE_SCHEMA_VERSION": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "SELECTED_LIVE_SOURCE_EXECUTION_EVIDENCE_SCHEMA_VERSION",
    ),
    "LiveHarnessReceiptProvisionEntry": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "LiveHarnessReceiptProvisionEntry",
    ),
    "LocalSourceRightsDeclaration": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "LocalSourceRightsDeclaration",
    ),
    "LocalSourceRightsReceipt": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "LocalSourceRightsReceipt",
    ),
    "LocalRightsTrustedAuthority": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "LocalRightsTrustedAuthority",
    ),
    "LocalRightsTrustRegistry": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "LocalRightsTrustRegistry",
    ),
    "ResolvedAcquisitionAuthority": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "ResolvedAcquisitionAuthority",
    ),
    "ResolvedL5Trust": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "ResolvedL5Trust",
    ),
    "ResolvedLiveHarnessReceipt": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "ResolvedLiveHarnessReceipt",
    ),
    "MetricFieldBinding": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "MetricFieldBinding",
    ),
    "ObservationProvenanceClass": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "ObservationProvenanceClass",
    ),
    "OverlayAdmissionError": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "OverlayAdmissionError",
    ),
    "OverlayAdmissionReceipt": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "OverlayAdmissionReceipt",
    ),
    "PStarZResult": ("polisyos.data_forge.domains.catalog.knowledge.types", "PStarZResult"),
    "ProxyCandidate": (
        "polisyos.data_forge.domains.catalog.knowledge.proxy_resolver",
        "ProxyCandidate",
    ),
    "ProxyChain": ("polisyos.data_forge.domains.catalog.knowledge.proxy_resolver", "ProxyChain"),
    "ResolvedFetchTarget": (
        "polisyos.data_forge.domains.catalog.knowledge.types",
        "ResolvedFetchTarget",
    ),
    "SearchFilters": ("polisyos.data_forge.domains.catalog.knowledge.search", "SearchFilters"),
    "VariableAlignment": (
        "polisyos.data_forge.domains.catalog.knowledge.variable_alignment",
        "VariableAlignment",
    ),
    "build_catalog_source_asset_group": (
        "polisyos.data_forge.domains.catalog",
        "build_catalog_source_asset_group",
    ),
    "build_authority_entry": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "build_authority_entry",
    ),
    "build_acquisition_authority_provision": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "build_acquisition_authority_provision",
    ),
    "build_authority_registry": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "build_authority_registry",
    ),
    "acquisition_supplier_declaration_scope_refusal": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "acquisition_supplier_declaration_scope_refusal",
    ),
    "load_acquisition_supplier_declaration": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "load_acquisition_supplier_declaration",
    ),
    "persist_acquisition_supplier_declaration": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "persist_acquisition_supplier_declaration",
    ),
    "build_live_source_execution_evidence": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "build_live_source_execution_evidence",
    ),
    "build_local_source_rights_declaration": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "build_local_source_rights_declaration",
    ),
    "build_local_rights_trust_registry": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "build_local_rights_trust_registry",
    ),
    "build_metric_field_binding": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "build_metric_field_binding",
    ),
    "default_acquisition_overlay_path": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "default_acquisition_overlay_path",
    ),
    "derive_catalog_unit_from_text": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "derive_catalog_unit_from_text",
    ),
    "derive_license_disposition": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "derive_license_disposition",
    ),
    "build_catalog_schema_registry": (
        "polisyos.data_forge.domains.catalog",
        "build_catalog_schema_registry",
    ),
    "catalog_source_modules_from_registry": (
        "polisyos.data_forge.domains.catalog",
        "catalog_source_modules_from_registry",
    ),
    "catalog_selection_candidate_rank": (
        "polisyos.data_forge.domains.catalog.knowledge.derivation_catalog_selection",
        "catalog_selection_candidate_rank",
    ),
    "catalog_selection_policies_for_purpose": (
        "polisyos.data_forge.domains.catalog.knowledge.derivation_catalog_selection",
        "catalog_selection_policies_for_purpose",
    ),
    "compose_confidence_chain": (
        "polisyos.data_forge.domains.catalog.knowledge.proxy_resolver",
        "compose_confidence_chain",
    ),
    "compose_confidence_harmonic": (
        "polisyos.data_forge.domains.catalog.knowledge.proxy_resolver",
        "compose_confidence_harmonic",
    ),
    "compare_catalog_shadow_bundles": (
        "polisyos.data_forge.domains.catalog",
        "compare_catalog_shadow_bundles",
    ),
    "default_catalog_source_registry_path": (
        "polisyos.data_forge.domains.catalog",
        "default_catalog_source_registry_path",
    ),
    "catalog_default_resource_path": (
        "polisyos.data_forge.domains.catalog._resources",
        "catalog_default_resource_path",
    ),
    "WVSIndicatorRegistryError": (
        "polisyos.data_forge.domains.catalog.batch.material_inputs",
        "WVSIndicatorRegistryError",
    ),
    "default_seed_alignments_path": (
        "polisyos.data_forge.domains.catalog.knowledge.variable_alignment",
        "default_seed_alignments_path",
    ),
    "embedding_generation_matches_encoder": (
        "polisyos.data_forge.kernel.embeddings",
        "embedding_generation_matches_encoder",
    ),
    "generation_basis_matches_members": (
        "polisyos.data_forge.kernel.io.generation_basis",
        "generation_basis_matches_members",
    ),
    "load_catalog_benchmark_report": (
        "polisyos.data_forge.domains.catalog",
        "load_catalog_benchmark_report",
    ),
    "load_catalog_qc_report": ("polisyos.data_forge.domains.catalog", "load_catalog_qc_report"),
    "load_catalog_readiness_package": (
        "polisyos.data_forge.domains.catalog",
        "load_catalog_readiness_package",
    ),
    "load_catalog_shadow_bundle": (
        "polisyos.data_forge.domains.catalog",
        "load_catalog_shadow_bundle",
    ),
    "load_catalog_source_registry": (
        "polisyos.data_forge.domains.catalog",
        "load_catalog_source_registry",
    ),
    "load_derivation_catalog_selection": (
        "polisyos.data_forge.domains.catalog.knowledge.derivation_catalog_selection",
        "load_derivation_catalog_selection",
    ),
    "load_seed_alignments": (
        "polisyos.data_forge.domains.catalog.knowledge.variable_alignment",
        "load_seed_alignments",
    ),
    "normalize_acquisition_unit": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "normalize_acquisition_unit",
    ),
    "open_catalog_read_session": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "open_catalog_read_session",
    ),
    "project_catalog_acquisition_state": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "project_catalog_acquisition_state",
    ),
    "validate_overlay_admission_receipt": (
        "polisyos.data_forge.domains.catalog.knowledge.overlay",
        "validate_overlay_admission_receipt",
    ),
    "plan_catalog_source_stage_contracts": (
        "polisyos.data_forge.domains.catalog",
        "plan_catalog_source_stage_contracts",
    ),
    "plan_catalog_source_modules": (
        "polisyos.data_forge.domains.catalog",
        "plan_catalog_source_modules",
    ),
    "resolve_proxy": (
        "polisyos.data_forge.domains.catalog.knowledge.proxy_resolver",
        "resolve_proxy",
    ),
    "resolve_embedding_generation": (
        "polisyos.data_forge.kernel.embeddings",
        "resolve_embedding_generation",
    ),
    "resolve_live_temporal_bounds": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "resolve_live_temporal_bounds",
    ),
    "resolve_source_observation_class": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "resolve_source_observation_class",
    ),
    "read_selected_live_raw_source": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "read_selected_live_raw_source",
    ),
    "resolve_catalog_selection_policy": (
        "polisyos.data_forge.domains.catalog.knowledge.derivation_catalog_selection",
        "resolve_catalog_selection_policy",
    ),
    "score_variable_pair": (
        "polisyos.data_forge.domains.catalog.knowledge.variable_alignment",
        "score_variable_pair",
    ),
    "evaluate_catalog_selection_candidate": (
        "polisyos.data_forge.domains.catalog.knowledge.derivation_catalog_selection",
        "evaluate_catalog_selection_candidate",
    ),
    "select_catalog_source_modules": (
        "polisyos.data_forge.domains.catalog",
        "select_catalog_source_modules",
    ),
    "validate_proxy": (
        "polisyos.data_forge.domains.catalog.knowledge.proxy_resolver",
        "validate_proxy",
    ),
    "verify_local_source_rights": (
        "polisyos.data_forge.domains.catalog.knowledge.acquisition_authority",
        "verify_local_source_rights",
    ),
}
