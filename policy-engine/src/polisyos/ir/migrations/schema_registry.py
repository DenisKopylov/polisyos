"""Declared IR schema compatibility registry.

This module is intentionally side-effectful on import: it registers the
contract-level compatibility rules used by migration and release-review code.
"""

from __future__ import annotations

from polisyos.ir.migrations.base import (
    CompatibilityMode,
    register_schema_version,
)


def register_default_schema_rules() -> None:
    """Register built-in IR schema compatibility declarations."""

    register_schema_version(
        "ir.causal_evidence_bundle",
        "1.0",
        compatibility=CompatibilityMode.NONE,
        writable_versions=("1.1",),
        notes=("Strict EvidenceBundle 1.0 readers do not accept the Twin result reference field.",),
    )
    register_schema_version(
        "ir.causal_evidence_bundle",
        "1.1",
        compatibility=CompatibilityMode.BACKWARD,
        readable_versions=("1.0",),
        additive_optional_fields=("twin_network_result_ref",),
        notes=("Current readers accept strict legacy 1.0 and typed Twin-result 1.1 payloads.",),
    )
    register_schema_version(
        "structural_causal_model_spec",
        "1.0",
        compatibility=CompatibilityMode.NONE,
        notes=("Historical/manual SCM baseline; no selected worker authority is inherited.",),
    )
    register_schema_version(
        "structural_causal_model_spec",
        "1.1",
        compatibility=CompatibilityMode.BACKWARD,
        readable_versions=("1.0",),
        additive_optional_fields=("training_rows", "fit_provenance"),
        notes=(
            "Current reader preserves legacy 1.0 payload versions without a new backend claim.",
            "Selected GCM 1.1 requires source-bound training rows and observed worker provenance.",
        ),
    )
    register_schema_version(
        "structural_causal_model_spec",
        "1.2",
        compatibility=CompatibilityMode.BACKWARD,
        readable_versions=("1.0", "1.1"),
        additive_optional_fields=(
            "source_graph",
            "source_graph_ref",
            "graph_projection",
        ),
        notes=(
            (
                "The 1.2 reader accepts and preserves exact historical 1.0/1.1 payload "
                "versions without rewriting or upgrading their fit provenance."
            ),
            (
                "Schema 1.2 fitted GCM/native_hybrid artifacts require a typed source-graph "
                "disposition; older strict readers do not declare compatibility with 1.2."
            ),
        ),
    )
    register_schema_version(
        "trinity_bundle",
        "1.0",
        compatibility=CompatibilityMode.FULL,
        notes=("Canonical Trinity bundle baseline.",),
    )
    register_schema_version(
        "hte_result",
        "1.0",
        compatibility=CompatibilityMode.FULL,
        notes=("HTE 1.0 has no declared schema successors yet.",),
    )
    for hte_schema, label in (
        ("hte_point_result", "Source-bound HTE point result"),
        ("ate_inference_basis", "ATE native inference basis"),
        ("hte_outcome", "Discriminated HTE outcome"),
        ("hte_refusal_diagnostic", "HTE method refusal diagnostic"),
    ):
        register_schema_version(
            hte_schema,
            "1.0",
            compatibility=CompatibilityMode.NONE,
            notes=(
                f"{label} 1.0 is a distinct profile-bound artifact; it does not "
                "migrate or reinterpret legacy HTE result 1.0.",
            ),
        )
    register_schema_version(
        "ate_inference_basis",
        "1.1",
        compatibility=CompatibilityMode.NONE,
        notes=(
            "ATE inference basis 1.1 adds exact platform-wheel and RECORD identity; "
            "it preserves 1.0 as a separately validated legacy profile.",
        ),
    )
    register_schema_version(
        "policy_recommendation",
        "1.0",
        compatibility=CompatibilityMode.FULL,
        notes=("Policy recommendation 1.0 has no declared schema successors yet.",),
    )
    register_schema_version(
        "regime_shift_forecast_bundle",
        "1.0",
        compatibility=CompatibilityMode.FULL,
        notes=("Regime-shift forecast bundle 1.0 has no declared schema successors yet.",),
    )
    for abi_key, label in (
        ("abm_result", "Phase-4 ABM result"),
        ("phase4_temporal_policy_gate_verdict", "Phase-4 temporal policy gate verdict"),
        ("dynamic_microsim_validation_report", "Dynamic microsim validation report"),
        ("temporal_graph_causal_certificate", "Temporal graph causal certificate"),
        ("space_time_causal_certificate", "Space-time causal certificate"),
    ):
        register_schema_version(
            abi_key,
            "1.0",
            compatibility=CompatibilityMode.FULL,
            notes=(f"{label} 1.0 has no declared schema successors yet.",),
        )
    register_schema_version(
        "literature_causal_prior",
        "1.0",
        compatibility=CompatibilityMode.FULL,
        notes=("Literature causal prior 1.0 has no declared schema successors yet.",),
    )
    register_schema_version(
        "article_extraction_result",
        "1.0",
        compatibility=CompatibilityMode.FORWARD,
        writable_versions=("1.5",),
        notes=("Legacy article extraction payload with publication_year alias.",),
    )
    register_schema_version(
        "article_extraction_result",
        "1.5",
        compatibility=CompatibilityMode.BACKWARD,
        readable_versions=("1.0",),
        additive_optional_fields=(
            "paper_kind",
            "heterogeneity_results",
            "external_validity_assessment",
            "context_attributes",
            "moderation_edges",
            "reconciliation_diagnostics",
        ),
        renamed_fields=(("publication_year", "year"),),
        canonical_defaults=(("schema_version", "1.5"),),
        notes=("New readers normalize v1.0 aliases before model construction.",),
    )
    register_schema_version(
        "transportability_result",
        "1.0",
        compatibility=CompatibilityMode.FORWARD,
        writable_versions=("2.0",),
        notes=("Legacy Phase 8A transportability result.",),
    )
    register_schema_version(
        "transportability_result",
        "2.0",
        compatibility=CompatibilityMode.BACKWARD,
        readable_versions=("1.0",),
        additive_optional_fields=(
            "transport_mode",
            "identification_engine",
            "partial_identification_result",
            "pag_identification_policy",
            "outer_search_truncated",
            "search_events",
        ),
        renamed_fields=(("formula", "transport_formula"),),
        canonical_defaults=(("schema_version", "2.0"),),
        notes=("v2.0 dual-reads v1.0 payloads through explicit normalizers.",),
    )
    register_schema_version(
        "transportability_result",
        "2.2",
        compatibility=CompatibilityMode.NONE,
        notes=("TransportabilityResult 2.2 is the current owner-bound JSON representation.",),
    )


register_default_schema_rules()


__all__ = [
    "register_default_schema_rules",
]
