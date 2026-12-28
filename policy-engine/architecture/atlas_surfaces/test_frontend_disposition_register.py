"""Focused behavioral tests for the Atlas frontend disposition checker."""

from __future__ import annotations

import base64
import copy
import hashlib
import importlib.util
import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from typing import ClassVar, get_args
from unittest import mock

import pytest

ATLAS_DIR = Path(__file__).resolve().parent
CHECKER_PATH = ATLAS_DIR / "check_frontend_disposition_register.py"
REGISTER_PATH = ATLAS_DIR / "frontend-disposition-register.json"


def test_ds10_capability_discovery_roots_are_exactly_adjudicated() -> None:
    """Keep the DS10 ten-root decision separate from the DS8 assignment sub-register."""
    data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
    entries = {row["unit_id"]: row for row in data["entries"]}
    errors: list[str] = []
    checker._validate_ds10_capability_discovery_roots(entries, errors)
    assert errors == []
    assert len(data["ds8_strangle_coverage"]["assignments"]) == 217
    successor_refs = {
        ref
        for unit_id in checker.DS10_CAPABILITY_DISCOVERY_ROOTS
        for ref in entries[unit_id].get("successor", {}).get("consumer_refs", [])
    }
    assert all((checker.REPO_ROOT / ref).is_file() for ref in successor_refs)
    assert "apps/runtime-dashboard/src/api/hooks/useDataCatalogSearch.ts" not in successor_refs


@pytest.mark.parametrize(
    ("field_path", "replacement"),
    [
        (("decision_date",), "2026-08-25"),
        (("seed_rule",), "unbound_seed_rule"),
        (("rationale",), "A weaker adjacent rationale."),
        (("successor", "unit_id"), "feature-adjacent-proxy"),
    ],
)
def test_ds10_capability_discovery_roots_reject_governance_binding_drift(
    field_path: tuple[str, ...], replacement: str
) -> None:
    """Bind the checker to every governance value emitted by the DS10 writer."""
    data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
    entries = {row["unit_id"]: row for row in data["entries"]}
    corrupted = copy.deepcopy(entries)
    target: dict[str, object] = corrupted["route-knowledge"]
    for field in field_path[:-1]:
        nested = target[field]
        assert isinstance(nested, dict)
        target = nested
    target[field_path[-1]] = replacement

    errors: list[str] = []
    checker._validate_ds10_capability_discovery_roots(corrupted, errors)
    assert errors != []


def test_ds10_writer_emits_five_rebind_five_use_as_is_and_preserves_217_assignments() -> None:
    """Make the DS10 writer surgical, idempotent, and hostile to DS8 drift."""
    current_text = REGISTER_PATH.read_text(encoding="utf-8")
    replacements: list[tuple[int, int, str]] = []
    for unit_id in checker.DS10_CAPABILITY_DISCOVERY_ROOTS:
        start, end, stored = checker._json_entry_object_span(current_text, unit_id)
        opening = dict(stored)
        opening.update(
            {
                "decision_date": "2026-07-17",
                "disposition": "rebind_pending",
                "rationale": (
                    "DS1 does not record this narrow unit as implemented; its owning "
                    "slice must rebind or retire it without creating a parallel owner."
                ),
                "seed_rule": "ds1_incomplete_rebind_pending",
                "strangle_status": "pending",
            }
        )
        opening.pop("successor", None)
        replacements.append((start, end, checker._render_root_entry(opening)))
    opening_text = current_text
    for start, end, replacement in sorted(replacements, reverse=True):
        opening_text = opening_text[:start] + replacement + opening_text[end:]

    candidate = checker._ds10_capability_discovery_candidate_text(opening_text)
    assert checker._ds10_capability_discovery_candidate_text(candidate) == candidate
    data = json.loads(candidate)
    ds10 = [row for row in data["entries"] if row["owner_slice"] == "DS10"]
    assert Counter(row["strangle_status"] for row in ds10) == {
        "not_applicable": 5,
        "strangled": 5,
    }
    assert Counter(row["disposition"] for row in ds10) == {
        "rebind_pending": 5,
        "use_as_is": 5,
    }
    assert len(data["ds8_strangle_coverage"]["assignments"]) == 217

    corrupted = copy.deepcopy(data)
    corrupted["ds8_strangle_coverage"]["assignments"][0]["disposition"] = "new_in_slice"
    with pytest.raises(ValueError, match="DS10 writer rejected DS8 drift"):
        checker._ds10_capability_discovery_candidate_text(json.dumps(corrupted, indent=2) + "\n")


def test_ds10_authority_badge_partition_tracks_candidate_grade_surfaces() -> None:
    """Bind every DS10 Badge move without treating candidate clothing as authority."""
    scan = checker._authority_presentation_scan()

    assert checker._badge_classification_errors(scan) == []
    assert checker.DS18_AUTHORITY_PRESENTATION_COUNTS["badge_total"] == 172
    assert checker.DS18_AUTHORITY_PRESENTATION_COUNTS["badge_benign"] == 107
    assert checker.DS18_BENIGN_BADGE_CLASS_COUNTS == {
        "interaction_or_editor_state": 14,
        "transport_or_runtime_health": 22,
        "workflow_or_lifecycle_display_without_terminality_inference": 28,
        "layout_or_counts": 19,
        "opaque_metadata_or_taxonomy": 24,
    }
    assert checker.AUTHORITY_PRESENTATION_COUNTS["badge_total"] == 190
    assert checker.AUTHORITY_PRESENTATION_COUNTS["badge_debt"] == 74
    assert checker.AUTHORITY_PRESENTATION_COUNTS["badge_benign"] == 110
    assert checker.BENIGN_BADGE_CLASS_COUNTS == {
        "interaction_or_editor_state": 11,
        "transport_or_runtime_health": 23,
        "workflow_or_lifecycle_display_without_terminality_inference": 34,
        "layout_or_counts": 15,
        "opaque_metadata_or_taxonomy": 27,
    }
    assert (
        checker.DS10_ADDED_AUTHORITY_BADGE_CLASSIFICATIONS[
            "dfc72b6a2459a5f1bbae0f083d12aa72bfbd5bf7fbc428729b36504914a27c71"
        ]
        == "benign:transport_or_runtime_health"
    )


def test_ds19_authority_badges_preserve_history_and_classify_new_sites() -> None:
    """Keep DS18 immutable while binding current semantic classes in DS19."""
    current = checker.FROZEN_AUTHORITY_BADGE_CLASSIFICATIONS
    previous = checker.DS18_AUTHORITY_BADGE_CLASSIFICATIONS

    assert len(previous) == 172
    assert len(current) == 190
    assert len(checker.DS19_REMOVED_AUTHORITY_BADGE_IDENTITIES) == 56
    assert len(checker.DS19_ADDED_AUTHORITY_BADGE_CLASSIFICATIONS) == 74
    assert set(checker.DS19_REMOVED_AUTHORITY_BADGE_IDENTITIES) == set(previous) - set(current)
    assert set(checker.DS19_ADDED_AUTHORITY_BADGE_CLASSIFICATIONS) == set(current) - set(previous)
    assert {
        identity: classification
        for identity, classification in previous.items()
        if identity in current
    } == {identity: current[identity] for identity in previous if identity in current}
    assert Counter(checker.DS19_ADDED_AUTHORITY_BADGE_CLASSIFICATIONS.values()) == {
        "benign:interaction_or_editor_state": 2,
        "benign:layout_or_counts": 6,
        "benign:opaque_metadata_or_taxonomy": 12,
        "benign:transport_or_runtime_health": 9,
        "benign:workflow_or_lifecycle_display_without_terminality_inference": 14,
        "debt:badge-acquisition-boundary-status": 3,
        "debt:badge-artifact-pipeline-decision-grade": 3,
        "debt:badge-bureaucratic-legal-review": 1,
        "debt:badge-candidate-declared-authority-purpose": 1,
        "debt:badge-candidate-refusal-markers": 9,
        "debt:badge-compound-decision-grade": 1,
        "debt:badge-decision-confidence": 1,
        "debt:badge-negative-certificate-blocker": 1,
        "debt:badge-preflight-readiness": 1,
        "debt:badge-projection-source-freshness": 1,
        "debt:badge-public-anti-authority-role": 2,
        "debt:badge-public-integrity-result": 4,
        "debt:badge-public-packet-authority-framing": 1,
        "debt:badge-run-deck-authority-summary": 1,
        "debt:badge-threshold-unavailable": 1,
    }
    assert (
        checker.DS19_ADDED_AUTHORITY_BADGE_CLASSIFICATIONS[
            "1301e8de2764949159fedc1cdb4a6a13190670be6e11b8708fde70a37b486e0b"
        ]
        == "debt:badge-public-packet-authority-framing"
    )
    assert (
        checker.DS19_ADDED_AUTHORITY_BADGE_CLASSIFICATIONS[
            "822efa5d5585eeef6e7c7232ec22b94acf6bfa78f3805b63a6456066527655c7"
        ]
        == "debt:badge-public-integrity-result"
    )


def test_ds19_authority_props_preserve_history_and_rebind_current_identities() -> None:
    """Rebind exact source identities while retaining all unchanged classifications."""
    previous = checker.DS18_AUTHORITY_PROP_IDENTITY_CLASSIFICATIONS
    current = checker.FROZEN_AUTHORITY_PROP_IDENTITY_CLASSIFICATIONS

    assert len(previous) == 69
    assert len(current) == 72
    assert len(checker.DS19_REMOVED_AUTHORITY_PROP_IDENTITIES) == 10
    assert len(checker.DS19_ADDED_AUTHORITY_PROP_IDENTITIES) == 13
    assert set(checker.DS19_REMOVED_AUTHORITY_PROP_IDENTITIES) == set(previous) - set(current)
    assert set(checker.DS19_ADDED_AUTHORITY_PROP_IDENTITIES) == set(current) - set(previous)
    assert {identity: records for identity, records in previous.items() if identity in current} == {
        identity: current[identity] for identity in previous if identity in current
    }
    assert Counter(
        (record["descriptor_id"], record["role"])
        for records in checker.DS19_ADDED_AUTHORITY_PROP_IDENTITIES.values()
        for record in records
    ) == {
        ("prop-decision-grade-presentation", "component_declaration"): 1,
        ("prop-decision-grade-presentation", "prop_declaration"): 1,
        ("prop-decision-grade-presentation", "consumer"): 7,
        ("prop-decision-card-confidence", "component_declaration"): 1,
        ("prop-decision-card-verdict", "component_declaration"): 1,
        ("prop-explainability-verdict", "component_declaration"): 1,
        ("prop-review-presence-status", "component_declaration"): 1,
        ("prop-review-presence-status", "prop_declaration"): 1,
    }


def test_ds19_decision_grade_prop_census_keeps_all_live_consumers() -> None:
    """The decision-grade prop debt covers its declaration and every live consumer."""
    specification = checker.AUTHORITY_PROP_CLASSIFICATIONS["prop-decision-grade-presentation"]
    assert specification["component"] == "DecisionGradeBadge"
    assert specification["classification"] == "debt"
    assert specification["prop"] == "presentation"
    assert specification["component_declaration_path"] == (
        "apps/runtime-dashboard/src/shared/ui/compounds/DecisionGradeBadge.tsx"
    )
    assert Counter(specification["consumer_paths"]) == {
        "apps/runtime-dashboard/src/features/runs/components/GovernanceComparison.tsx": 4,
        "apps/runtime-dashboard/src/features/runs/routes/RunDetailLayout.tsx": 1,
        "apps/runtime-dashboard/src/shared/ui/compounds/DecisionCard.tsx": 1,
        "apps/runtime-dashboard/src/shared/ui/compounds/ExplainabilityCard.tsx": 1,
    }
    assert checker.AUTHORITY_PRESENTATION_COUNTS["prop_use_total"] == 37
    assert checker.AUTHORITY_PRESENTATION_COUNTS["prop_use_debt"] == 18


def test_ds15_authority_badges_bind_rendered_semantics_not_badge_markers() -> None:
    """Adjudicate every DS15 badge and reject an active-state copy upgrade."""
    scan = checker._authority_presentation_scan()
    assert checker._badge_classification_errors(scan) == []
    assert Counter(checker.DS15_ADDED_AUTHORITY_BADGE_CLASSIFICATIONS.values()) == {
        "debt:badge-acquisition-boundary-status": 6,
        "benign:interaction_or_editor_state": 1,
        "benign:opaque_metadata_or_taxonomy": 2,
        "benign:transport_or_runtime_health": 1,
        "benign:workflow_or_lifecycle_display_without_terminality_inference": 1,
    }

    passport_path = (
        "apps/runtime-dashboard/src/features/runs/components/AcquisitionPassportPanel.tsx"
    )
    sites = [site for site in scan["badgeSites"] if site["path"] == passport_path]
    assert len(sites) == 1
    identities = checker._authority_badge_live_identity_by_location(scan["badgeSites"])
    identity = checker._typescript_reference_identity_record(
        identities[checker._site_location(sites[0])]
    )
    source = (checker.REPO_ROOT / passport_path).read_text(encoding="utf-8")
    original = "{qualification.status}"
    assert original in source
    upgraded = source.replace(
        original,
        '{qualification.status === "not_established" ? "active" : qualification.status}',
        1,
    )
    assert (
        checker._validate_typescript_reference_identity(
            identity,
            {passport_path: upgraded},
        )
        == []
    )

    request = {
        "authorityPathDescriptors": (checker._ds11_trust_presentation_path_descriptors()),
        "authorityPropDescriptors": checker._authority_prop_descriptors(),
        "authorityIssuerCallerPaths": checker.DS11_C04_ISSUER_CALLERS,
        "sourceOverrides": {passport_path: upgraded},
    }
    mutated = checker.status_checker._scan_json(
        json.dumps(request, sort_keys=True, separators=(",", ":"))
    )
    assert len(mutated["badgeSites"]) == 1
    complete_mutation = copy.deepcopy(scan)
    complete_mutation["badgeSites"] = [
        mutated["badgeSites"][0] if site["path"] == passport_path else site
        for site in scan["badgeSites"]
    ]
    errors = checker._badge_classification_errors(complete_mutation)
    assert len(errors) == 1
    assert errors[0].startswith("authority_badge_partition_hash_drift:")


def test_ds15_register_transition_binds_query_consumer_and_preserves_peers() -> None:
    """Admit DS15 evidence without upgrading its bounded external non-closure."""
    historical = _register_text_at("fb06e4942b1daad7cab32c106740c89693fe5975")
    _old_start, _old_end, historical_entry = checker._json_entry_object_span(
        historical,
        checker.C11B_QUERY_MEMORY_ROOT_ID,
    )
    current = checker.REGISTER_PATH.read_text(encoding="utf-8")
    current_start, current_end, _current_entry = checker._json_entry_object_span(
        current,
        checker.C11B_QUERY_MEMORY_ROOT_ID,
    )
    original = (
        current[:current_start]
        + checker._render_root_entry(historical_entry)
        + current[current_end:]
    )
    readiness = checker.DS1_PATH.read_bytes()
    candidate = checker._ds15_acquisition_routes_candidate_text(original)

    assert candidate != original
    assert candidate == current
    assert checker._ds15_acquisition_routes_candidate_text(candidate) == candidate
    assert checker._ds15_acquisition_routes_preservation_errors(original, candidate) == []
    assert checker.DS1_PATH.read_bytes() == readiness

    data = json.loads(candidate)
    entry = next(
        row for row in data["entries"] if row["unit_id"] == checker.C11B_QUERY_MEMORY_ROOT_ID
    )
    assert entry["successor"]["consumer_refs"] == checker.DS15_QUERY_MEMORY_SUCCESSOR_REFS
    findings = {row["finding_id"]: row for row in data["supplemental_findings"]}
    ds15_finding = findings["authority-presentation-badge-acquisition-boundary-status"]
    assert ds15_finding["owner_slice"] == "DS15"
    assert ds15_finding["authority_sink"]["consumer_count"] == 6
    assert (
        checker._ds15_acquisition_routes_candidate_errors(
            data,
            report_parity=False,
        )
        == []
    )
    assert checker.DS15_C13_EXTERNAL_SOURCE_BINDING_MISMATCHES == {}

    missing_consumer = copy.deepcopy(data)
    mutated_entry = next(
        row
        for row in missing_consumer["entries"]
        if row["unit_id"] == checker.C11B_QUERY_MEMORY_ROOT_ID
    )
    mutated_entry["successor"]["consumer_refs"].remove(
        "apps/runtime-dashboard/src/features/runs/api/useAcquisitionRoutes.ts"
    )
    errors = checker._ds15_acquisition_routes_candidate_errors(
        missing_consumer,
        report_parity=False,
    )
    assert "c11b_query_memory_root_drift:successor.consumer_refs" in errors


def test_ds10_baseline_candidate_reanchors_only_owned_source_bytes() -> None:
    """Refresh only the four lint-resolution receipts whose producers DS10 changed."""
    original = checker.BASELINE_PATH.read_text(encoding="utf-8")
    assert checker._ds10_baseline_manifest_candidate_text(original) == original

    opening_data = json.loads(original)
    for row in opening_data["lint"]["resolution_content_bindings"]:
        if (row["cluster_id"], row["path"]) in checker.DS10_BASELINE_CONTENT_REANCHORS:
            row["sha256"] = "0" * 64
    opening = json.dumps(opening_data, indent=2) + "\n"
    candidate = checker._ds10_baseline_manifest_candidate_text(opening)
    assert checker._ds10_baseline_manifest_candidate_text(candidate) == candidate

    original_rows = {
        (row["cluster_id"], row["path"]): row
        for row in opening_data["lint"]["resolution_content_bindings"]
    }
    candidate_rows = {
        (row["cluster_id"], row["path"]): row
        for row in json.loads(candidate)["lint"]["resolution_content_bindings"]
    }
    changed = {key for key in original_rows if original_rows[key] != candidate_rows[key]}
    assert changed == checker.DS10_BASELINE_CONTENT_REANCHORS
    assert checker.validate_baseline_manifest(json.loads(candidate), verify_source_bytes=True) == []


def test_ds10_protected_signing_census_adds_the_complete_stable_identity_set() -> None:
    """Refresh the omitted live signer without rewriting peer censuses."""
    original = REGISTER_PATH.read_text(encoding="utf-8")
    candidate = checker._ds10_protected_signing_census_candidate_text(original)
    assert checker._ds10_protected_signing_census_candidate_text(candidate) == candidate

    before = json.loads(original)
    after = json.loads(candidate)
    before_censuses = {row["census_id"]: row for row in before.pop("reference_censuses")}
    after_censuses = {row["census_id"]: row for row in after.pop("reference_censuses")}
    assert before == after
    census_id = "census-browser-signing-protected-live"
    before_censuses.pop(census_id)
    refreshed = after_censuses.pop(census_id)
    assert before_censuses == after_censuses
    probe = refreshed["probes"][0]
    assert probe["expected_count"] == 31
    assert len(probe["observed_refs"]) == 31
    assert all("#ts-identity=" in ref for ref in probe["observed_refs"])
    observed = checker._recompute_probe(probe)
    assert checker._probe_observation_matches_stored_mode(probe["observed_refs"], observed) == (
        True,
        None,
    )


def test_ds10_query_key_evidence_identity_binds_the_current_owner() -> None:
    """Keep the existing query-key owner receipt current after generic search growth."""
    source_path = "apps/runtime-dashboard/src/api/queryKeys.ts"
    source = (checker.REPO_ROOT / source_path).read_text(encoding="utf-8")
    assert (
        checker._validate_typescript_reference_identity(
            {"encoded_identity": checker.DS10_QUERY_KEYS_IDENTITY},
            {source_path: source},
        )
        == []
    )


def test_ds10_writer_requires_current_c13_receipt_and_retires_the_nonclosure() -> None:
    """Close the exact residual while keeping its historical text non-admissible."""
    retired = checker.DS10_RETIRED_EXTERNAL_REGISTER_NONCLOSURES[0]
    assert checker.DS10_DECLARED_EXTERNAL_REGISTER_NONCLOSURES == ()
    assert checker.DS10_C13_EXTERNAL_SOURCE_BINDING_MISMATCHES == {}
    assert checker.DS15_C13_EXTERNAL_SOURCE_BINDING_MISMATCHES == {}
    receipt = checker._c13_independent_print_receipt()
    source_bytes = {
        str(row["path"]): (checker.REPO_ROOT / str(row["path"])).read_bytes()
        for row in receipt["source_bindings"]
    }
    producer_bytes = {
        str(row["path"]): (checker.REPO_ROOT / str(row["path"])).read_bytes()
        for row in receipt["producer_bindings"]
    }
    admitted, admission_errors = checker._ds10_c13_external_nonclosure_admission(
        [], source_bytes=source_bytes, producer_bytes=producer_bytes
    )
    assert admitted == ()
    assert admission_errors == []

    incomplete, incomplete_errors = checker._ds10_c13_external_nonclosure_admission(
        [], source_bytes={}
    )
    assert incomplete == ()
    assert incomplete_errors == ["ds10_c13_external_source_binding_census_drift"]
    producer_ref = checker.C13_PRODUCER_REFS[0]
    producer_bytes[producer_ref] += b"\nproducer drift"
    producer_rejected, producer_errors = checker._ds10_c13_external_nonclosure_admission(
        [],
        source_bytes=source_bytes,
        producer_bytes=producer_bytes,
    )
    assert producer_rejected == ()
    assert producer_errors == ["ds10_c13_unexposed_current_evidence_drift"]
    source_bytes[checker.C13_SOURCE_REFS[0]] += b"\ncurrent drift"
    rejected, rejection_errors = checker._ds10_c13_external_nonclosure_admission(
        [],
        source_bytes=source_bytes,
    )
    assert rejected == ()
    assert rejection_errors == ["ds10_c13_unexposed_current_evidence_drift"]
    retired_admitted, retired_errors = checker._ds10_c13_external_nonclosure_admission([retired])
    assert retired_admitted == ()
    assert retired_errors == []
    assert checker._ds10_blocking_register_errors([retired]) == [retired]
    with pytest.raises(ValueError, match="undeclared external register error"):
        checker._ds10_blocking_register_errors([retired], admitted_external_errors=[retired])


_SPEC = importlib.util.spec_from_file_location("frontend_disposition_checker", CHECKER_PATH)
if _SPEC is None or _SPEC.loader is None:  # pragma: no cover - import bootstrap guard
    raise RuntimeError(f"Unable to import disposition checker from {CHECKER_PATH}")
checker = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(checker)


def _ds18_synthetic_root(
    component: str,
    root_id: str,
    digest_fill: str,
    *,
    label_count: int,
) -> dict[str, object]:
    """Build one scanner root with an independently mutable source receipt."""
    return {
        "component_identity": component,
        "root_id": root_id,
        "root_source_sha256": "sha256:" + digest_fill * 64,
        "time_semantics_label_render_count": label_count,
    }


def _ds18_synthetic_scan(
    path_ref: str,
    roots: list[dict[str, object]],
) -> dict[str, object]:
    """Build the smallest complete DS18 scanner result for root admission tests."""
    return {
        "exclusion_policy": "production_source_only",
        "file_count": 1,
        "file_manifest_sha256": "sha256:" + "a" * 64,
        "files": [
            {
                "path": path_ref,
                "receipt_kind": "render_roots",
                "roots": roots,
                "source_sha256": "sha256:" + "b" * 64,
            }
        ],
        "root_count": len(roots),
        "root_manifest_sha256": "sha256:" + "c" * 64,
        "source_root": "apps/runtime-dashboard/src",
    }


def _ds18_synthetic_constants(path_ref: str, test_ref: str) -> ExitStack:
    """Isolate a synthetic DS18 root graph from production declarations."""
    stack = ExitStack()
    stack.enter_context(
        mock.patch.object(
            checker,
            "DS18_TIME_SEMANTICS_BEHAVIOR_TESTS",
            {path_ref: [test_ref]},
        )
    )
    stack.enter_context(
        mock.patch.object(
            checker,
            "DS18_TIME_SEMANTICS_CROSS_FILE_INHERITANCE",
            {},
        )
    )
    stack.enter_context(mock.patch.object(checker, "DS18_TIME_SEMANTICS_DIRECT_FILES", set()))
    stack.enter_context(
        mock.patch.object(
            checker,
            "DS18_TIME_SEMANTICS_RECONCILED_DIRECT_ROOTS",
            {},
        )
    )
    stack.enter_context(mock.patch.object(checker, "DS18_TIME_SEMANTICS_ROOT_INHERITANCE", {}))
    stack.enter_context(
        mock.patch.object(
            checker,
            "DS18_TIME_SEMANTICS_STRICT_PROJECTION_FILES",
            set(),
        )
    )
    stack.enter_context(
        mock.patch.object(
            checker,
            "_ds18_source_receipt",
            side_effect=lambda ref: {
                "path": ref,
                "sha256": "sha256:" + "d" * 64,
            },
        )
    )
    return stack


_REGISTER_RELATIVE_PATH = "architecture/atlas_surfaces/frontend-disposition-register.json"


def _git_text(commit: str, relative_path: str) -> str:
    """Read one immutable repository file through the checker's Git coordinate."""
    return checker._ds8_git_text(
        "show",
        f"{commit}:{checker._ds8_coordinate_prefix()}{relative_path}",
    )


def _register_text_at(commit: str) -> str:
    """Read the frontend register at one full commit identity."""
    return _git_text(commit, _REGISTER_RELATIVE_PATH)


def _c13_evidence_snapshot(
    receipt: dict[str, object],
    *,
    extra: dict[Path, bytes] | None = None,
) -> mock._patch:
    """Bind C13's pinned register replay to its matching evidence bytes."""
    historical_bytes = {
        checker.REPO_ROOT / str(row["path"]): checker._c03_git_bytes(
            "show",
            f"{checker.C13_REISSUE_REVISION}:policy-engine/{row['path']}",
        )
        for row in [*receipt["source_bindings"], *receipt["producer_bindings"]]
    }
    producer = receipt["environment_probe_producer"]
    historical_bytes[checker.REPO_ROOT / str(producer["path"])] = checker._c03_git_bytes(
        "show",
        f"{checker.C13_EVIDENCE_REVISION}:policy-engine/{producer['path']}",
    )
    historical_bytes.update(extra or {})
    original_read_bytes = Path.read_bytes

    def read_bytes(path: Path) -> bytes:
        if path in historical_bytes:
            return historical_bytes[path]
        return original_read_bytes(path)

    return mock.patch.object(Path, "read_bytes", new=read_bytes)


def _supplemental_rows(text: str) -> dict[str, dict[str, object]]:
    """Index supplemental rows from a controlled register preimage."""
    return {str(row["finding_id"]): row for row in json.loads(text)["supplemental_findings"]}


def _without_supplemental_rows(text: str, finding_ids: set[str]) -> str:
    """Remove exact supplemental rows without normalizing protected bytes."""
    candidate = text
    for finding_id in finding_ids:
        candidate = checker._remove_supplemental_finding_text(candidate, finding_id)
    return candidate


def _with_historical_supplemental_rows(
    current_text: str,
    historical_text: str,
    finding_ids: set[str],
) -> str:
    """Restore exact historical rows in an otherwise current-compatible register."""
    historical_rows = _supplemental_rows(historical_text)
    candidate = _without_supplemental_rows(current_text, finding_ids)
    _start, _end, spans = checker._supplemental_section_spans(candidate)
    insertion_at = spans[-1][2] + 1
    rendered = ",\n    ".join(
        checker._render_supplemental_finding(historical_rows[finding_id])
        for finding_id in sorted(finding_ids)
    )
    return candidate[:insertion_at] + ",\n    " + rendered + candidate[insertion_at:]


def _mixed_receipt(*, retired: int = 3) -> dict[str, object]:
    return {
        "receipt_id": "ds4-c03b-ui-primitives-mixed-disposition",
        "kind": "aggregate_mixed_disposition",
        "reason": "no_production_consumer",
        "counts": {
            "total": 29,
            "package_migrated": 22,
            "dashboard_rebound": 2,
            "retired": retired,
            "use_as_is": 2,
            "c03b_candidates": 5,
            "production_consumers": 0,
        },
        "c03b_members": [
            {
                "primitive": "DropdownMenu",
                "disposition": "retire",
                "ds2_adoption_id": None,
                "governing_condition": None,
                "ledger_absence_reason": "no_exact_ds2_row",
            },
            {
                "primitive": "ScrollArea",
                "disposition": "use_as_is",
                "ds2_adoption_id": "component-scroll-area",
                "governing_condition": (
                    "Archive admission alone sunsets nothing. DS4 may remove a mapped loser "
                    "only after generated/source ownership, consumer migration, drift checks, "
                    "and the owning slice's DS6 evidence are complete."
                ),
                "ledger_absence_reason": None,
            },
            {
                "primitive": "Separator",
                "disposition": "retire",
                "ds2_adoption_id": None,
                "governing_condition": None,
                "ledger_absence_reason": "no_exact_ds2_row",
            },
            {
                "primitive": "Sheet",
                "disposition": "retire",
                "ds2_adoption_id": None,
                "governing_condition": None,
                "ledger_absence_reason": "no_exact_ds2_row",
            },
            {
                "primitive": "Tabs",
                "disposition": "use_as_is",
                "ds2_adoption_id": "component-tabs",
                "governing_condition": (
                    "Keep the mapped live v4 family as the transitional winner until DS4 "
                    "routes a real consumer through one governed replacement, DS6 passes its "
                    "negative/browser/accessibility evidence, and the old import path is removed."
                ),
                "ledger_absence_reason": None,
            },
        ],
        "reference_census_id": "census-ds4-c03b-dormant-primitives",
        "pre_deletion_resurrection_anchor": {
            "git_commit": "caa1ee6e3ab49d559b19dbeeda6308c3598e7183",
            "files": [
                {
                    "path": "apps/runtime-dashboard/src/shared/ui/DropdownMenu.tsx",
                    "git_blob": "7bf4bfc423f17393ac1f8646e94d0da8b8d0c8a6",
                },
                {
                    "path": "apps/runtime-dashboard/src/shared/ui/DropdownMenu.a11y.test.tsx",
                    "git_blob": "67e09a12bef1f1fe0b996dcdbc151bc9f8ee8a33",
                },
                {
                    "path": "apps/runtime-dashboard/src/shared/ui/Separator.tsx",
                    "git_blob": "de156b91bb009e287df0e3fda6f70ae21364bd13",
                },
                {
                    "path": "apps/runtime-dashboard/src/shared/ui/Separator.a11y.test.tsx",
                    "git_blob": "1da3670349e6b31b832c1fa5ee236d58ff57eab6",
                },
                {
                    "path": "apps/runtime-dashboard/src/shared/ui/Sheet.tsx",
                    "git_blob": "c119e917a73c942e2c2b00a03b84b7c3d86b6d5e",
                },
                {
                    "path": "apps/runtime-dashboard/src/shared/ui/Sheet.a11y.test.tsx",
                    "git_blob": "5b4f8d67e39bd31869ebe9d753015fcac9fc58f1",
                },
            ],
        },
        "resurrection_rule": (
            "recreate_in_atlas_ui_only_with_a_real_production_consumer_"
            "never_restore_in_the_app_tree"
        ),
    }


class PersistenceConstructionCensusTests(unittest.TestCase):
    """Prove explicit storage adjudications cannot self-attest or drift class."""

    def test_storage_construction_rows_validate_explicit_adjudication(self) -> None:
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))

        def errors_for(mutation: dict[str, object]) -> list[str]:
            errors: list[str] = []
            checker._validate_storage_construction_census(mutation, errors)
            return errors

        assert errors_for(data) == []
        assert (
            data["storage_construction_census"]["semantic_class_provenance"]
            == "institutionally_supplied"
        )
        sites = data["storage_construction_census"]["sites"]

        corruptions: dict[str, tuple[dict[str, object], str]] = {}

        duplicate = copy.deepcopy(data)
        duplicate_sites = duplicate["storage_construction_census"]["sites"]
        duplicate_sites[1]["site_id"] = duplicate_sites[0]["site_id"]
        corruptions["duplicate"] = (
            duplicate,
            "storage_construction_duplicate_site_id:",
        )

        fingerprint = copy.deepcopy(data)
        fingerprint["storage_construction_census"]["sites"][0]["source_fingerprint"] = (
            "sha256:" + "0" * 64
        )
        corruptions["source-fingerprint"] = (
            fingerprint,
            "storage_construction_source_fingerprint_drift:",
        )

        retagged = copy.deepcopy(data)
        scoped = next(
            row
            for row in retagged["storage_construction_census"]["sites"]
            if row["classification"] == "scoped_authority"
        )
        scoped["classification"] = "interaction_benign"
        scoped["benign_reason"] = "ui_preference"
        scoped.pop("scoped_envelope_owner")
        scoped.pop("registered_codec_id")
        corruptions["class"] = (
            retagged,
            "storage_construction_class_distribution_drift",
        )

        wrong_owner = copy.deepcopy(data)
        governed = next(
            row
            for row in wrong_owner["storage_construction_census"]["sites"]
            if row["classification"] == "scoped_authority"
            and row["path"] != row["scoped_envelope_owner"]
        )
        governed["scoped_envelope_owner"] = governed["path"]
        corruptions["owner"] = (
            wrong_owner,
            "storage_construction_scoped_owner_drift:",
        )

        wrong_recovery_owner = copy.deepcopy(data)
        recovery_row = next(
            row
            for row in wrong_recovery_owner["storage_construction_census"]["sites"]
            if row.get("store_owner")
            == "apps/runtime-dashboard/src/api/controlPreAdmissionRecovery.ts"
        )
        recovery_row["scoped_envelope_owner"] = checker.C17B_SCOPED_ENVELOPE_OWNER
        corruptions["recovery-envelope-owner"] = (
            wrong_recovery_owner,
            "storage_construction_scoped_owner_drift:",
        )

        wrong_operation_identity_reason = copy.deepcopy(data)
        operation_identity_row = next(
            row
            for row in wrong_operation_identity_reason["storage_construction_census"]["sites"]
            if row.get("store_owner")
            == "apps/runtime-dashboard/src/api/controlOperationIdentity.ts"
        )
        operation_identity_row["benign_reason"] = "ui_preference"
        corruptions["operation-identity-reason"] = (
            wrong_operation_identity_reason,
            "storage_construction_benign_owner_drift:",
        )

        factory_source = copy.deepcopy(data)
        factory_source["storage_construction_census"]["authority_factory_receipts"][0][
            "source_fingerprint"
        ] = "sha256:" + "0" * 64
        corruptions["factory-source"] = (
            factory_source,
            "storage_construction_factory_source_fingerprint_drift:",
        )

        retired_binding = copy.deepcopy(data)
        governed = next(
            row
            for row in retired_binding["storage_construction_census"]["sites"]
            if row["classification"] == "scoped_authority"
        )
        governed["authority_binding"] = {"proof_kind": "self_attested"}
        corruptions["retired-binding"] = (
            retired_binding,
            "storage_construction_retired_authority_binding:",
        )

        for field in checker.C17B_AUTHORITY_FLOW_LIMITATION:
            limitation = copy.deepcopy(data)
            limitation["storage_construction_census"][field] = "false-claim"
            corruptions[f"limitation-{field}"] = (
                limitation,
                f"storage_construction_authority_flow_limit_drift:{field}",
            )

        operation = copy.deepcopy(data)
        operation["storage_construction_census"]["sites"][0]["operation"] = "clear"
        corruptions["operation-digest"] = (
            operation,
            "storage_construction_rows_digest_drift",
        )

        resolved_api = copy.deepcopy(data)
        resolved_api["storage_construction_census"]["sites"][0]["resolved_api_declaration"] = (
            "typescript/lib/lib.dom.d.ts::Storage.clear"
        )
        corruptions["resolved-api-digest"] = (
            resolved_api,
            "storage_construction_rows_digest_drift",
        )

        site_fingerprint = copy.deepcopy(data)
        site_fingerprint["storage_construction_census"]["sites"][0]["site_fingerprint"] = (
            "sha256:" + "0" * 64
        )
        corruptions["site-fingerprint-digest"] = (
            site_fingerprint,
            "storage_construction_rows_digest_drift",
        )

        benign_debt = copy.deepcopy(data)
        benign = next(
            row
            for row in benign_debt["storage_construction_census"]["sites"]
            if row["classification"] == "interaction_benign"
        )
        benign["owner_slice"] = "DS5"
        corruptions["benign-debt"] = (
            benign_debt,
            "storage_construction_benign_debt_field:",
        )

        benign_reason = copy.deepcopy(data)
        benign = next(
            row
            for row in benign_reason["storage_construction_census"]["sites"]
            if row["classification"] == "interaction_benign"
        )
        benign["benign_reason"] = "theme"
        corruptions["benign-reason"] = (
            benign_reason,
            "storage_construction_benign_owner_drift:",
        )

        missing_path = copy.deepcopy(data)
        missing_path["storage_construction_census"]["sites"][0]["store_owner"] = (
            "apps/runtime-dashboard/src/missing-storage-owner.ts"
        )
        corruptions["missing-owner-path"] = (
            missing_path,
            "storage_construction_store_owner_missing:",
        )

        assert len(sites) == 36
        assert dict(Counter(row["classification"] for row in sites)) == {
            "interaction_benign": 27,
            "scoped_authority": 21,
        }
        operation_identity_owner = "apps/runtime-dashboard/src/api/controlOperationIdentity.ts"
        operation_identity_rows = [
            row for row in sites if row["store_owner"] == operation_identity_owner
        ]
        assert len(operation_identity_rows) == 4
        assert Counter(row["operation"] for row in operation_identity_rows) == {
            "getItem": 2,
            "setItem": 1,
            "removeItem": 1,
        }
        assert all(
            row["classification"] == "interaction_benign"
            and row["benign_reason"] == "operation_retry_identity"
            for row in operation_identity_rows
        )
        recovery_owner = "apps/runtime-dashboard/src/api/controlPreAdmissionRecovery.ts"
        recovery_rows = [row for row in sites if row["store_owner"] == recovery_owner]
        assert len(recovery_rows) == 4
        assert Counter((row["path"], row["operation"]) for row in recovery_rows) == {
            (recovery_owner, "get"): 2,
            (recovery_owner, "put"): 1,
            ("apps/runtime-dashboard/src/app/offline/db.ts", "createObjectStore"): 1,
        }
        assert all(
            row["classification"] == "scoped_authority"
            and row["scoped_envelope_owner"] == recovery_owner
            and row["registered_codec_id"] == checker.C17B_REGISTERED_CODEC_BY_OWNER[recovery_owner]
            for row in recovery_rows
        )
        rollout_owner = "apps/runtime-dashboard/src/features/runs/domain/rolloutChoice.ts"
        rollout_rows = [row for row in sites if row["store_owner"] == rollout_owner]
        assert len(rollout_rows) == 1
        assert rollout_rows[0]["operation"] == "acquire"
        assert rollout_rows[0]["classification"] == "scoped_authority"
        assert rollout_rows[0]["scoped_envelope_owner"] == checker.C17B_SCOPED_ENVELOPE_OWNER
        assert (
            rollout_rows[0]["registered_codec_id"]
            == checker.C17B_REGISTERED_CODEC_BY_OWNER[rollout_owner]
        )
        draft_owner = (
            "apps/runtime-dashboard/src/features/composer/state/composerDraftRepository.ts"
        )
        draft_rows = [row for row in sites if row["store_owner"] == draft_owner]
        assert len(draft_rows) == 7
        flag_rows = [
            row
            for row in sites
            if row["path"] == "apps/runtime-dashboard/src/shared/lib/featureFlags.ts"
        ]
        assert len(flag_rows) == 4
        assert all(
            row["classification"] == "interaction_benign"
            and row["benign_reason"] == "rollout_exposure_control"
            for row in flag_rows
        ), flag_rows
        assert len(data["reference_censuses"]) == 10
        assert dict(Counter(row["disposition"] for row in data["entries"])) == {
            "deleted": 19,
            "rebind_pending": 184,
            "retire_disposition": 25,
            "use_as_is": 17,
            "wire_disposition": 16,
        }
        assert dict(Counter(row["strangle_status"] for row in data["entries"])) == {
            "not_applicable": 58,
            "pending": 149,
            "strangled": 54,
        }
        projection = checker._report_projection(data)
        assert "### Persistence construction census" in projection
        assert "authority flow `not_established`" in projection
        assert "Declared bounded residual:" in projection
        assert projection.count("| `storage-site-") == 48
        assert (
            data["storage_construction_census"]
            == checker.build_seed_register()["storage_construction_census"]
        )
        entries = {row["unit_id"]: row for row in data["entries"]}
        assert (
            entries["cache-local-storage-state"]["disposition"],
            entries["cache-local-storage-state"]["strangle_status"],
        ) == ("use_as_is", "not_applicable")
        assert (
            entries["cache-review-attention"]["disposition"],
            entries["cache-review-attention"]["strangle_status"],
            entries["cache-review-attention"]["reference_census_id"],
        ) == ("deleted", "strangled", "census-review-attention-delete")
        for label, (mutation, expected_prefix) in corruptions.items():
            with self.subTest(corruption=label):
                assert any(
                    error == expected_prefix or error.startswith(expected_prefix)
                    for error in errors_for(mutation)
                ), errors_for(mutation)

    def test_review_attention_import_census_covers_static_barrel_and_dynamic(self) -> None:
        target = "apps/runtime-dashboard/src/features/runs/domain/publicSectorReadiness.ts"
        sources = {
            "apps/runtime-dashboard/src/features/probe/direct.ts": (
                'import * as readiness from "@/features/runs/domain/'
                'publicSectorReadiness";\nvoid readiness;\n'
            ),
            "apps/runtime-dashboard/src/features/probe/barrel.ts": (
                'export * from "../runs/domain/publicSectorReadiness";\n'
            ),
            "apps/runtime-dashboard/src/features/probe/dynamic.ts": (
                'void import("../runs/domain/publicSectorReadiness");\n'
            ),
            "apps/runtime-dashboard/src/features/probe/composed.ts": (
                'void import("../runs/domain/publicSectorReadiness").then((module) => module);\n'
            ),
            "apps/runtime-dashboard/src/features/probe/unrelated.ts": (
                'import "@/features/other/publicSectorReadiness";\n'
            ),
            "apps/runtime-dashboard/src/features/probe/unrelated-relative.ts": (
                'export * from "../other/publicSectorReadiness";\n'
            ),
            "apps/runtime-dashboard/src/features/probe/unrelated-suffix.ts": (
                'import "@/features/runs/domain/sub/publicSectorReadiness";\n'
            ),
        }
        assert checker._typescript_import_matches([target], [], sources=sources) == [
            "apps/runtime-dashboard/src/features/probe/barrel.ts:1",
            "apps/runtime-dashboard/src/features/probe/composed.ts:1",
            "apps/runtime-dashboard/src/features/probe/direct.ts:1",
            "apps/runtime-dashboard/src/features/probe/dynamic.ts:1",
        ]
        assert (
            checker._typescript_import_matches(
                [target],
                [
                    "apps/runtime-dashboard/src",
                    "apps/runtime-dashboard/e2e",
                    "apps/runtime-dashboard/.storybook",
                    "apps/runtime-dashboard/scripts",
                    "packages",
                ],
            )
            == []
        )

        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        injected_path = checker.REPO_ROOT / (
            "apps/runtime-dashboard/src/shared/lib/featureFlags.ts"
        )
        original_read_text = Path.read_text

        def read_with_resurrection(path: Path, *args: object, **kwargs: object) -> str:
            text = original_read_text(path, *args, **kwargs)
            if path == injected_path:
                return 'import "@/features/runs/domain/publicSectorReadiness";\n' + text
            return text

        with mock.patch.object(
            Path, "read_text", autospec=True, side_effect=read_with_resurrection
        ):
            errors = checker.validate_register(
                data,
                live_probes=True,
                report_parity=False,
            )
        assert any(
            error.startswith(
                "census_observation_drift:census-review-attention-delete:typescript_import_census"
            )
            for error in errors
        ), errors


class UiPrimitivesMixedReceiptTests(unittest.TestCase):
    """Prove aggregate evidence is recomputed instead of trusted by shape."""

    def test_rejects_the_mixed_receipt_on_a_different_ds1_root(self) -> None:
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        mutation = copy.deepcopy(data)
        primitive_root = next(
            row for row in mutation["entries"] if row["unit_id"] == "ui-primitives-root"
        )
        wrong_root = next(
            row for row in mutation["entries"] if row["unit_id"] == "route-app-layout"
        )
        wrong_root["aggregate_disposition_receipt"] = primitive_root.pop(
            "aggregate_disposition_receipt"
        )

        errors = checker.validate_register(
            mutation,
            live_probes=False,
            report_parity=False,
        )

        assert "ui_primitives_receipt_wrong_root:route-app-layout" in errors

    def test_live_receipt_is_bound_only_to_ui_primitives_root(self) -> None:
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        receipt_rows = [
            row["unit_id"] for row in data["entries"] if "aggregate_disposition_receipt" in row
        ]

        assert receipt_rows == ["ui-primitives-root"]

    def test_rejects_retired_count_drift_against_member_decisions(self) -> None:
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        mutation = copy.deepcopy(data)
        root = next(row for row in mutation["entries"] if row["unit_id"] == "ui-primitives-root")
        root["aggregate_disposition_receipt"] = _mixed_receipt(retired=2)

        errors = checker.validate_register(
            mutation,
            live_probes=False,
            report_parity=False,
        )

        assert "ui_primitives_receipt_count_drift:retired" in errors

    def test_rejects_a_revived_retired_app_owner(self) -> None:
        errors = checker._ui_primitives_source_state_errors(
            existing_paths={
                *checker.UI_PRIMITIVES_RETAINED_PATHS,
                "apps/runtime-dashboard/src/shared/ui/ApiErrorAlert.tsx",
                "apps/runtime-dashboard/src/shared/ui/ProvenanceStrip.tsx",
                "apps/runtime-dashboard/src/shared/ui/DropdownMenu.tsx",
            },
            dashboard_exports={
                "ApiErrorAlert",
                "DropdownMenu",
                "ProvenanceStrip",
                "ScrollArea",
                "Tabs",
            },
            atlas_exports=set(checker.UI_PRIMITIVES_PACKAGE_MIGRATED),
            production_consumers=[],
        )

        assert "ui_primitives_retired_owner_revived:DropdownMenu" in errors

    def test_rejects_a_package_only_resurrection(self) -> None:
        errors = checker._ui_primitives_source_state_errors(
            existing_paths={
                *checker.UI_PRIMITIVES_RETAINED_PATHS,
                "apps/runtime-dashboard/src/shared/ui/ApiErrorAlert.tsx",
                "apps/runtime-dashboard/src/shared/ui/ProvenanceStrip.tsx",
                "packages/atlas-ui/src/primitives/Separator.tsx",
            },
            dashboard_exports={
                "ApiErrorAlert",
                "ProvenanceStrip",
                "ScrollArea",
                "Tabs",
            },
            atlas_exports={*checker.UI_PRIMITIVES_PACKAGE_MIGRATED, "Separator"},
            production_consumers=[],
        )

        assert "ui_primitives_package_counterpart_without_consumer:Separator" in errors

    def test_rejects_valid_looking_resurrection_blob_drift(self) -> None:
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        mutation = copy.deepcopy(data)
        root = next(row for row in mutation["entries"] if row["unit_id"] == "ui-primitives-root")
        receipt = _mixed_receipt()
        receipt["pre_deletion_resurrection_anchor"]["files"][0]["git_blob"] = "0" * 40
        root["aggregate_disposition_receipt"] = receipt

        errors = checker.validate_register(
            mutation,
            live_probes=False,
            report_parity=False,
        )

        assert (
            "ui_primitives_anchor_blob_drift:apps/runtime-dashboard/src/shared/ui/DropdownMenu.tsx"
            in errors
        )

    def test_derives_consumers_across_every_required_import_form(self) -> None:
        sources = {
            "apps/runtime-dashboard/src/features/direct.tsx": (
                'import { DropdownMenu } from "@/shared/ui/DropdownMenu";\n'
            ),
            "apps/runtime-dashboard/src/features/barrel.tsx": (
                'import {\n  ScrollArea,\n} from "@/shared/ui";\n'
            ),
            "apps/runtime-dashboard/src/features/namespace.tsx": (
                'import * as UI from "@/shared/ui/primitives";\nconst node = <UI.Sheet />;\n'
            ),
            "apps/runtime-dashboard/src/shared/ui/compounds/relative.tsx": (
                'import { Tabs } from "../Tabs";\n'
            ),
            "apps/runtime-dashboard/src/features/dynamic.tsx": (
                'const module = await import("@/shared/ui/Separator");\n'
            ),
            "apps/runtime-dashboard/src/shared/ui/ScrollArea.tsx": (
                'import { Separator } from "./Separator";\n'
            ),
        }

        observed = checker._ui_primitive_consumers_from_sources(sources)

        assert observed == [
            "apps/runtime-dashboard/src/features/barrel.tsx:1",
            "apps/runtime-dashboard/src/features/direct.tsx:1",
            "apps/runtime-dashboard/src/features/dynamic.tsx:1",
            "apps/runtime-dashboard/src/features/namespace.tsx:1",
            "apps/runtime-dashboard/src/shared/ui/ScrollArea.tsx:1",
            "apps/runtime-dashboard/src/shared/ui/compounds/relative.tsx:1",
        ]

    def test_ignores_comments_strings_and_type_only_imports(self) -> None:
        sources = {
            "apps/runtime-dashboard/src/features/nonconsumers.ts": (
                '// import { Sheet } from "@/shared/ui";\n'
                "const example = 'import(\"@/shared/ui/Separator\")';\n"
                'import type { Tabs } from "@/shared/ui";\n'
            )
        }

        observed = checker._ui_primitive_consumers_from_sources(sources)

        assert observed == []

    def test_tracks_reexports_and_precise_dynamic_barrel_members(self) -> None:
        sources = {
            "apps/runtime-dashboard/src/features/reexport.ts": (
                'export { Separator as Divider } from "@/shared/ui";\n'
            ),
            "apps/runtime-dashboard/src/features/namespaceExport.ts": (
                'export * as DormantUi from "@/shared/ui/primitives";\n'
            ),
            "apps/runtime-dashboard/src/features/dynamicDestructure.ts": (
                'const { Tabs } = await import("@/shared/ui");\n'
            ),
            "apps/runtime-dashboard/src/features/dynamicNamespace.ts": (
                'const ui = await import("@/shared/ui/primitives");\nconst node = ui.ScrollArea;\n'
            ),
            "apps/runtime-dashboard/src/features/unrelated.ts": (
                "const Sheet = 'unrelated domain value';\n"
                'const ui = await import("@/shared/ui");\n'
                "const button = ui.Button;\n"
            ),
            "apps/runtime-dashboard/src/features/typeReexport.ts": (
                'export type { Sheet } from "@/shared/ui";\n'
            ),
        }

        observed = checker._ui_primitive_consumers_from_sources(sources)

        assert observed == [
            "apps/runtime-dashboard/src/features/dynamicDestructure.ts:1",
            "apps/runtime-dashboard/src/features/dynamicNamespace.ts:1",
            "apps/runtime-dashboard/src/features/namespaceExport.ts:1",
            "apps/runtime-dashboard/src/features/reexport.ts:1",
        ]

    def test_tracks_computed_namespace_and_dynamic_promise_access(self) -> None:
        sources = {
            "apps/runtime-dashboard/src/features/computed.tsx": (
                'import * as UI from "@/shared/ui";\nconst node = UI["Tabs"];\n'
            ),
            "apps/runtime-dashboard/src/features/promise.ts": (
                'const promise = import("@/shared/ui").then(({ ScrollArea }) => ScrollArea);\n'
            ),
            "apps/runtime-dashboard/src/features/twoStepPromise.ts": (
                'const uiPromise = import("@/shared/ui");\n'
                "const component = uiPromise.then((ui) => ui.Tabs);\n"
            ),
        }

        observed = checker._ui_primitive_consumers_from_sources(sources)

        assert observed == [
            "apps/runtime-dashboard/src/features/computed.tsx:1",
            "apps/runtime-dashboard/src/features/promise.ts:1",
            "apps/runtime-dashboard/src/features/twoStepPromise.ts:1",
        ]

    def test_finds_retired_symbols_in_differently_named_owner_modules(self) -> None:
        sources = {
            "apps/runtime-dashboard/src/shared/ui/Overlay.tsx": (
                "const Menu = () => null;\n"
                "export { Menu as DropdownMenu };\n"
                "export function Sheet() { return null; }\n"
            ),
            "packages/atlas-ui/src/primitives/Layout.tsx": (
                "export const Separator = () => null;\n"
            ),
        }

        observed = checker._ui_primitive_owner_refs_from_sources(sources)

        assert observed == {
            "DropdownMenu": ["apps/runtime-dashboard/src/shared/ui/Overlay.tsx:2"],
            "Separator": ["packages/atlas-ui/src/primitives/Layout.tsx:1"],
            "Sheet": ["apps/runtime-dashboard/src/shared/ui/Overlay.tsx:3"],
        }

    def test_rejects_a_retired_symbol_from_a_differently_named_owner(self) -> None:
        errors = checker._ui_primitives_source_state_errors(
            existing_paths={
                *checker.UI_PRIMITIVES_RETAINED_PATHS,
                "apps/runtime-dashboard/src/shared/ui/ApiErrorAlert.tsx",
                "apps/runtime-dashboard/src/shared/ui/ProvenanceStrip.tsx",
            },
            dashboard_exports={
                "ApiErrorAlert",
                "ProvenanceStrip",
                "ScrollArea",
                "Tabs",
            },
            atlas_exports=set(checker.UI_PRIMITIVES_PACKAGE_MIGRATED),
            production_consumers=[],
            owner_refs={
                "DropdownMenu": ["apps/runtime-dashboard/src/shared/ui/Overlay.tsx:2"],
                "ScrollArea": ["apps/runtime-dashboard/src/shared/ui/ScrollArea.tsx:6"],
                "Tabs": ["apps/runtime-dashboard/src/shared/ui/Tabs.tsx:6"],
            },
        )

        assert (
            "ui_primitives_retired_symbol_revived:DropdownMenu:"
            "apps/runtime-dashboard/src/shared/ui/Overlay.tsx:2" in errors
        )

    def test_requires_a_used_value_import_for_successor_evidence(self) -> None:
        sources = {
            "apps/runtime-dashboard/src/features/comment.ts": (
                '// import { Badge } from "@polisyos/atlas-ui";\n'
            ),
            "apps/runtime-dashboard/src/features/string.ts": (
                'const marker = "@polisyos/atlas-ui";\n'
            ),
            "apps/runtime-dashboard/src/features/type.ts": (
                'import type { Badge } from "@polisyos/atlas-ui";\n'
            ),
            "apps/runtime-dashboard/src/features/unused.ts": (
                'import { Badge } from "@polisyos/atlas-ui";\n'
            ),
            "apps/runtime-dashboard/src/features/shadowed.tsx": (
                'import { Badge } from "@polisyos/atlas-ui";\n'
                "function LocalOnly() {\n"
                "  const Badge = () => null;\n"
                "  return <Badge />;\n"
                "}\n"
            ),
            "apps/runtime-dashboard/src/features/used.tsx": (
                'import { Badge as AtlasBadge } from "@polisyos/atlas-ui";\n'
                "const node = <AtlasBadge />;\n"
            ),
            "apps/runtime-dashboard/src/features/namespace.tsx": (
                'import * as Atlas from "@polisyos/atlas-ui";\nconst node = Atlas["EmptyState"];\n'
            ),
        }

        observed = checker._atlas_ui_value_consumer_refs_from_sources(sources)

        assert observed == [
            "apps/runtime-dashboard/src/features/namespace.tsx:1",
            "apps/runtime-dashboard/src/features/used.tsx:1",
        ]

    def test_rejects_marker_only_successor_references(self) -> None:
        sources = {
            "apps/runtime-dashboard/src/features/marker.ts": (
                'const marker = "@polisyos/atlas-ui";\n'
            ),
            "apps/runtime-dashboard/src/features/marker.test.ts": (
                '// import { Badge } from "@polisyos/atlas-ui";\n'
            ),
        }

        errors = checker._ui_primitives_successor_evidence_errors(list(sources), sources=sources)

        assert errors == [
            "ui_primitives_successor_live_consumer_missing",
            "ui_primitives_successor_test_consumer_missing",
        ]


class C15CompoundReceiptTests(unittest.TestCase):
    """Prove migrated compounds retain localized production consumers."""

    def test_rejects_inert_value_mentions_as_live_consumption(self) -> None:
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        entry = next(row for row in data["entries"] if row["unit_id"] == checker.C15_ROOT_ID)
        ds2 = json.loads(checker.DS2_PATH.read_text(encoding="utf-8"))
        marker_only_sources = {
            "apps/runtime-dashboard/src/features/marker.tsx": (
                "import { JsonPreview, VirtualList, VirtualTable } "
                'from "@polisyos/atlas-ui";\n'
                "void JsonPreview;\n"
                "const componentMarkers = [VirtualList, VirtualTable];\n"
            ),
            "packages/atlas-ui/src/compounds/owners.tsx": (
                "import { JsonPreview, VirtualList, VirtualTable } "
                'from "@polisyos/atlas-ui";\n'
                "void JsonPreview; void VirtualList; void VirtualTable;\n"
            ),
            "packages/atlas-ui/tests/compoundComponents.test.tsx": (
                "import { JsonPreview, VirtualList, VirtualTable } "
                'from "@polisyos/atlas-ui";\n'
                "void JsonPreview; void VirtualList; void VirtualTable;\n"
            ),
        }
        errors: list[str] = []

        with mock.patch.object(
            checker,
            "_typescript_production_sources",
            return_value=marker_only_sources,
        ):
            checker._validate_c15_mixed_receipt(
                entry,
                ds2,
                errors,
                live_probes=True,
            )

        assert [error for error in errors if "production_consumer_missing" in error] == [
            "ui_compounds_root_production_consumer_missing:JsonPreview",
            "ui_compounds_root_production_consumer_missing:VirtualList",
            "ui_compounds_root_production_consumer_missing:VirtualTable",
        ]

    def test_accepts_current_live_jsx_consumers(self) -> None:
        sources = checker._typescript_production_sources(["apps/runtime-dashboard/src"])

        errors = checker._c15_migrated_consumer_errors(sources)

        assert [
            error
            for error in errors
            if "production_consumer_missing" in error
            or "unlocalized_json_preview_consumer" in error
        ] == []

    def test_rejects_raw_json_preview_consumers_outside_the_locale_adapter(self) -> None:
        sources = {
            "apps/runtime-dashboard/src/features/unlocalized.tsx": (
                'import { JsonPreview } from "@polisyos/atlas-ui";\n'
                "const preview = <JsonPreview data={{ status: 'ok' }} />;\n"
            ),
        }

        errors = checker._c15_migrated_consumer_errors(sources)

        assert (
            "ui_compounds_root_unlocalized_json_preview_consumer:"
            "apps/runtime-dashboard/src/features/unlocalized.tsx"
        ) in errors

    def test_rejects_raw_namespace_json_preview_and_counts_namespace_jsx(self) -> None:
        sources = {
            "apps/runtime-dashboard/src/features/unlocalized.tsx": (
                'import * as Atlas from "@polisyos/atlas-ui";\n'
                "const preview = <Atlas.JsonPreview data={{ status: 'ok' }} />;\n"
                "const virtual = <><Atlas.VirtualList /><Atlas.VirtualTable /></>;\n"
            ),
        }

        errors = checker._c15_migrated_consumer_errors(sources)

        assert errors == [
            "ui_compounds_root_unlocalized_json_preview_consumer:"
            "apps/runtime-dashboard/src/features/unlocalized.tsx"
        ]


class C16PatternReceiptTests(unittest.TestCase):
    """Prove the mixed pattern receipt requires real consumers and one owner."""

    def test_rejects_removal_of_either_direct_live_production_import(self) -> None:
        assert hasattr(checker, "_c16_pattern_source_state_errors"), (
            "C16 checker must recompute pattern ownership and consumption"
        )
        if not hasattr(checker, "_c16_pattern_source_state_errors"):
            return

        sources = {
            "apps/runtime-dashboard/src/features/runs/routes/RunDetailLayout.tsx": (
                'import { DetailLayout } from "@polisyos/atlas-ui";\n'
                "const layout = <DetailLayout content={null} />;\n"
            ),
            "apps/runtime-dashboard/src/features/runs/routes/RunsListPage.tsx": (
                'import { FilterPanel } from "@polisyos/atlas-ui";\n'
                'const filters = <FilterPanel title="Filters" />;\n'
            ),
        }
        expected_paths = {
            *checker.C16_REQUIRED_PATHS,
        }

        assert (
            checker._c16_pattern_source_state_errors(
                sources=sources,
                existing_paths=expected_paths,
                atlas_exports={"DetailLayout", "FilterPanel"},
            )
            == []
        )
        for removed_path, missing_component in (
            (
                "apps/runtime-dashboard/src/features/runs/routes/RunDetailLayout.tsx",
                "DetailLayout",
            ),
            (
                "apps/runtime-dashboard/src/features/runs/routes/RunsListPage.tsx",
                "FilterPanel",
            ),
        ):
            reduced_sources = {path: text for path, text in sources.items() if path != removed_path}

            assert (
                f"ui_patterns_production_consumer_missing:{missing_component}"
                in checker._c16_pattern_source_state_errors(
                    sources=reduced_sources,
                    existing_paths=expected_paths,
                    atlas_exports={"DetailLayout", "FilterPanel"},
                )
            )

    def test_rejects_searchable_list_promotion_without_production_consumer(self) -> None:
        assert hasattr(checker, "_c16_pattern_source_state_errors"), (
            "C16 checker must reject speculative SearchableList promotion"
        )
        if not hasattr(checker, "_c16_pattern_source_state_errors"):
            return

        sources = {
            "apps/runtime-dashboard/src/features/runs/routes/RunDetailLayout.tsx": (
                'import { DetailLayout } from "@polisyos/atlas-ui";\n'
                "const layout = <DetailLayout content={null} />;\n"
            ),
            "apps/runtime-dashboard/src/features/runs/routes/RunsListPage.tsx": (
                'import { FilterPanel } from "@polisyos/atlas-ui";\n'
                'const filters = <FilterPanel title="Filters" />;\n'
            ),
        }
        promoted_paths = {
            *checker.C16_REQUIRED_PATHS,
            "packages/atlas-ui/src/patterns/SearchableList.tsx",
        }

        assert (
            "ui_patterns_searchable_list_promoted_without_consumer"
            in checker._c16_pattern_source_state_errors(
                sources=sources,
                existing_paths=promoted_paths,
                atlas_exports={"DetailLayout", "FilterPanel", "SearchableList"},
            )
        )


class C17ResponsiveReceiptTests(unittest.TestCase):
    """Prove the responsive receipt stays bounded to generated runtime parity."""

    def test_requires_the_exact_live_use_as_is_receipt(self) -> None:
        assert hasattr(checker, "_validate_c17_responsive_receipt"), (
            "C17 checker must bind the exact responsive use_as_is receipt"
        )
        if not hasattr(checker, "_validate_c17_responsive_receipt"):
            return

        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        ds2 = checker._load_json(checker.DS2_PATH)
        entry = next(row for row in data["entries"] if row["unit_id"] == "ui-responsive")
        token_entry = next(row for row in data["entries"] if row["unit_id"] == "ui-tokens")
        errors: list[str] = []

        checker._validate_c17_responsive_receipt(
            entry,
            token_entry,
            ds2,
            errors,
            live_probes=True,
        )

        assert errors == []

    def test_rejects_taxonomy_admission_or_a_false_ds6_evidence_claim(self) -> None:
        assert hasattr(checker, "_validate_c17_responsive_receipt"), (
            "C17 checker must preserve rejected and DS6-gated evidence boundaries"
        )
        if not hasattr(checker, "_validate_c17_responsive_receipt"):
            return

        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        entry = next(row for row in data["entries"] if row["unit_id"] == "ui-responsive")
        token_entry = next(row for row in data["entries"] if row["unit_id"] == "ui-tokens")
        ds2 = checker._load_json(checker.DS2_PATH)

        taxonomy_admitted = copy.deepcopy(ds2)
        taxonomy = next(
            row
            for row in taxonomy_admitted["entries"]
            if row["id"] == "responsive-breakpoint-taxonomy"
        )
        taxonomy["adoption_verdict"] = "admit_after_refactor"
        taxonomy_errors: list[str] = []
        checker._validate_c17_responsive_receipt(
            entry,
            token_entry,
            taxonomy_admitted,
            taxonomy_errors,
            live_probes=False,
        )
        assert "ui_responsive_rejected_taxonomy_drift" in taxonomy_errors

        false_ds6_evidence = copy.deepcopy(ds2)
        print_row = next(
            row for row in false_ds6_evidence["entries"] if row["id"] == "responsive-print-export"
        )
        print_row["authority"]["may_not_use_for"].remove(
            "claiming browser or manual assistive-technology evidence"
        )
        evidence_errors: list[str] = []
        checker._validate_c17_responsive_receipt(
            entry,
            token_entry,
            false_ds6_evidence,
            evidence_errors,
            live_probes=False,
        )
        assert (
            "ui_responsive_ds6_evidence_boundary_drift:responsive-print-export" in evidence_errors
        )


class ProducerBindingDebtTests(unittest.TestCase):
    """Prove producer-binding debt is descriptor-derived and fail closed."""

    finding_id = "run-lifecycle-terminal-fact"
    capability_states: ClassVar[list[str]] = [
        "consumer_missing",
        "surface_missing",
        "semantic_test_missing",
    ]
    evidence_refs: ClassVar[list[str]] = [
        "packages/runtime-api-client/canonicalRuntimeApiClient.ts:865",
        "packages/runtime-api-client/types.ts:9240",
        "packages/runtime-api-client/types.ts:9258",
        "packages/runtime-api-client/types.ts:9284",
        "src/polisyos/runtime/http/services/adapters/core_run.py",
        "docs/superpowers/journals/2026-08-16-gy-gap4-run-terminality.md",
        "docs/superpowers/specs/2026-08-20-ds7-cycle-board-design.md",
    ]
    _c21b_identity_by_hint: ClassVar[dict[str, str] | None] = None
    _c21c_identity_by_hint: ClassVar[dict[str, str] | None] = None

    @classmethod
    def _migrated_descriptor_refs(cls, references: list[str]) -> list[str]:
        """Project legacy fixtures through independently derived identity maps."""
        if cls._c21b_identity_by_hint is None:
            cls._c21b_identity_by_hint = {}
        selected_c21b_hints = [
            reference
            for reference in references
            if reference in checker._C21B_DESCRIPTOR_HINTS
            and reference not in cls._c21b_identity_by_hint
        ]
        if selected_c21b_hints:
            cls._c21b_identity_by_hint.update(
                checker._c21b_descriptor_identity_literals(selected_c21b_hints)
            )
        if cls._c21c_identity_by_hint is None:
            cls._c21c_identity_by_hint = {}
        selected_c21c_hints = [
            reference
            for reference in references
            if reference in checker._C21C_STRUCTURED_HINTS
            and reference not in cls._c21c_identity_by_hint
        ]
        if selected_c21c_hints:
            cls._c21c_identity_by_hint.update(
                checker._c21c_structured_identity_literals(selected_c21c_hints)
            )
        return [
            cls._c21c_identity_by_hint.get(
                reference,
                cls._c21b_identity_by_hint.get(reference, reference),
            )
            for reference in references
        ]

    @classmethod
    def _producer_row(cls) -> dict[str, object]:
        return {
            "finding_id": cls.finding_id,
            "finding_kind": "producer_binding_debt",
            "disposition": "rebind_pending",
            "status": "open_debt",
            "evidence_refs": cls._migrated_descriptor_refs(cls.evidence_refs),
            "owner_slice": "DS7",
            "decision_date": checker.DECISION_DATE,
            "capability_states": list(cls.capability_states),
            "rationale": (
                "GAP4 now supplies producer-owned lifecycle terminality through "
                "RunSummary and both generated clients. The DS7 hero consumer and "
                "its absence/proxy semantic tests have not landed yet."
            ),
            "closure_signal": (
                "DS7 renders the producer-signed RunSummary.run_terminality value "
                "without status/timestamp derivation, renders an unbound lifecycle "
                "fact as absent rather than false, and keeps the C22 semantic "
                "negatives plus DS5 ownership lint green."
            ),
        }

    @staticmethod
    def _supplemental_schema_messages(row: dict[str, object]) -> list[str]:
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        data["supplemental_findings"] = [row]
        return checker._schema_errors(data, checker.SCHEMA_PATH)

    def test_schema_requires_capability_states_and_closure_signal_only_for_producer_binding_debt(
        self,
    ) -> None:
        producer = self._producer_row()
        assert self._supplemental_schema_messages(producer) == []

        for field in ("capability_states", "closure_signal"):
            with self.subTest(missing=field):
                mutation = copy.deepcopy(producer)
                mutation.pop(field)
                assert self._supplemental_schema_messages(mutation)

        repaired = copy.deepcopy(producer)
        repaired["repair_commit"] = "a" * 40
        assert self._supplemental_schema_messages(repaired)

        ordinary = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))["supplemental_findings"][0]
        for field, value in (
            ("capability_states", list(self.capability_states)),
            ("closure_signal", producer["closure_signal"]),
        ):
            with self.subTest(forbidden=field):
                mutation = copy.deepcopy(ordinary)
                mutation[field] = value
                assert self._supplemental_schema_messages(mutation)

    def test_capability_state_vocabulary_matches_the_failure_register(self) -> None:
        register_text = (
            checker.REPO_ROOT / "docs/reference/policy-design-case-failure-patterns.md"
        ).read_text(encoding="utf-8")
        expected = [
            "contract_only",
            "producer_missing",
            "artifact_missing",
            "bridge_missing",
            "consumer_missing",
            "verification_missing",
            "implemented_but_not_orchestrated",
            "surface_missing",
            "surface_out_of_scope",
            "semantic_test_missing",
        ]
        observed = [
            line.split("`", 2)[1] for line in register_text.splitlines() if line.startswith("| `")
        ][: len(expected)]
        schema = json.loads(checker.SCHEMA_PATH.read_text(encoding="utf-8"))
        supplemental = schema["$defs"]["supplementalFinding"]
        schema_states = (
            supplemental.get("properties", {})
            .get("capability_states", {})
            .get("items", {})
            .get("enum", [])
        )

        assert expected == observed
        assert expected == schema_states

    def test_producer_binding_debts_are_derived_from_descriptors(self) -> None:
        descriptors = getattr(checker, "PRODUCER_BINDING_DEBT_DESCRIPTORS", {})
        assert {
            self.finding_id,
            "authority-issuer-generated-semantic-id-coverage",
            "authority-issuer-parity-operand-binding",
            "producer-binding-readiness-scientific-depth",
            "raw-transport-denominator-drift",
            "semantic-copy-issuer-panel-consumer-deferral",
            "c06-cgf-public-vocabulary-producer-debt",
            "c08b-auth-session-revision-producer-debt",
            "c07b-dashboard-generated-client-single-owner-debt",
        } == set(descriptors)
        assert (
            checker.BASE_EXPECTED_FINDING_IDS
            | set(checker.GOVERNED_DEBT_DESCRIPTORS)
            | set(checker.AUTHORITY_PRESENTATION_DEBT_SPECS)
            | set(checker.DS11_TRUST_PRESENTATION_FINDING_IDS)
            == checker.EXPECTED_FINDING_IDS
        )

    def test_c07b_dashboard_generated_client_debt_binds_single_owner_strangle(self) -> None:
        """Bind C07b to compiler-resolved imports and the live permission drift."""
        source_root = "apps/runtime-dashboard/src"
        sources = {
            path.relative_to(checker.REPO_ROOT).as_posix(): path.read_text(encoding="utf-8")
            for path in checker._iter_scan_files([source_root])
            if path.suffix in {".ts", ".tsx", ".mts", ".cts"}
        }
        import_facts = [
            fact
            for fact in checker._typescript_module_facts(sources)
            if fact["kind"] == "import_declaration"
        ]
        local_types = (checker.REPO_ROOT / "apps/runtime-dashboard/src/api/types.ts").resolve()
        local_imports = [
            fact
            for fact in import_facts
            if fact["resolved_module"] == "apps/runtime-dashboard/src/api/types.ts"
        ]
        canonical_imports = [
            fact
            for fact in import_facts
            if fact["resolved_module"] == "packages/runtime-api-client/canonicalRuntimeApiClient.ts"
        ]
        non_test_local_imports = [
            fact for fact in local_imports if not str(fact["path"]).endswith("validators.test.ts")
        ]
        local_receipts = {f"{fact['path']}:{fact['line']}" for fact in local_imports}
        non_test_local_receipts = {
            f"{fact['path']}:{fact['line']}" for fact in non_test_local_imports
        }
        self.assertEqual(75, len(canonical_imports))  # noqa: PT009
        self.assertEqual(75, len({fact["path"] for fact in canonical_imports}))  # noqa: PT009
        self.assertEqual(27, len(non_test_local_imports))  # noqa: PT009
        self.assertEqual(27, len({fact["path"] for fact in non_test_local_imports}))  # noqa: PT009
        self.assertEqual(28, len(local_imports))  # noqa: PT009
        self.assertEqual(  # noqa: PT009
            {"apps/runtime-dashboard/src/api/validators.test.ts:4"},
            local_receipts - non_test_local_receipts,
        )
        canonical_source = (checker.REPO_ROOT / "packages/runtime-api-client/types.ts").read_text(
            encoding="utf-8"
        )
        local_source = local_types.read_text(encoding="utf-8")
        self.assertEqual(3, canonical_source.count("RuntimePermission"))  # noqa: PT009
        self.assertEqual(3, local_source.count("RuntimePermission"))  # noqa: PT009
        canonical_permissions = 'permissions?: components["schemas"]["RuntimePermission"][]'
        self.assertIn(canonical_permissions, canonical_source)  # noqa: PT009
        self.assertIn(canonical_permissions, local_source)  # noqa: PT009

        finding_id = "c07b-dashboard-generated-client-single-owner-debt"
        expected = {
            "finding_kind": "producer_binding_debt",
            "disposition": "rebind_pending",
            "status": "open_debt",
            "owner_slice": "DS5",
            "capability_states": [
                "bridge_missing",
                "consumer_missing",
                "verification_missing",
                "semantic_test_missing",
            ],
            "evidence_refs": [
                "packages/runtime-api-client/types.ts:2430",
                "apps/runtime-dashboard/src/api/types.ts:2323",
                "architecture/generated_artifacts.toml:764",
                "docs/reference/frontend/workspace-contract.md:37",
                "packages/runtime-api-client/package.json:36",
                "docs/plans/active/atlas-slices/DS5-enforcement-waist.md#ds5-c07b",
            ],
            "rationale": (
                "Canonical package client exists, but the dashboard keeps a divergent local "
                "generated artifact; this row records the single-owner strangle without a "
                "comparator or dashboard change."
            ),
            "closure_signal": (
                "python3 -m unittest architecture.atlas_surfaces."
                "test_frontend_disposition_register.ProducerBindingDebtTests."
                "test_c07b_dashboard_generated_client_has_one_"
                "canonical_owner exits 0 after manifest/reference/package cleanup, deletion of "
                "apps/runtime-dashboard/src/api/types.ts, and all compiler-resolved dashboard "
                "imports directly use @polisyos/runtime-api-client."
            ),
        }
        expected["evidence_refs"] = self._migrated_descriptor_refs(expected["evidence_refs"])
        self.assertEqual(  # noqa: PT009
            expected, checker.PRODUCER_BINDING_DEBT_DESCRIPTORS.get(finding_id)
        )
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        rows = {str(row["finding_id"]): row for row in data["supplemental_findings"]}
        self.assertEqual(  # noqa: PT009
            {"finding_id": finding_id, **expected, "decision_date": checker.DECISION_DATE},
            rows.get(finding_id),
        )

    def test_c07b_import_facts_resolve_dashboard_config_aliases(self) -> None:
        """Resolve both dashboard aliases through tsconfig instead of classifying strings."""
        facts = checker._typescript_module_facts(
            {
                "apps/runtime-dashboard/src/features/c07bAliasProbe.ts": (
                    'import type { components } from "@/api/types";\n'
                    'import type { RuntimePermission } from "@polisyos/runtime-api-client";\n'
                )
            }
        )
        imports = [fact for fact in facts if fact["kind"] == "import_declaration"]
        resolved = {fact["module"]: fact.get("resolved_module") for fact in imports}

        self.assertEqual(  # noqa: PT009
            "apps/runtime-dashboard/src/api/types.ts", resolved["@/api/types"]
        )
        self.assertEqual(  # noqa: PT009
            "packages/runtime-api-client/canonicalRuntimeApiClient.ts",
            resolved["@polisyos/runtime-api-client"],
        )

    def test_c14a_local_state_envelope_owner_debt_binds_absent_producer_contract(self) -> None:
        """Close C14a only after the real local-state witness succeeds."""
        finding_id = "c14a-local-state-envelope-owner-debt"
        assert finding_id not in checker.PRODUCER_BINDING_DEBT_DESCRIPTORS
        current_text = REGISTER_PATH.read_text(encoding="utf-8")
        historical_text = _register_text_at("bc9421163f6c4ee961db26e9cbeb142a25608a21")
        self.assertIn(  # noqa: PT009
            finding_id, _supplemental_rows(historical_text)
        )
        self.assertNotIn(  # noqa: PT009
            finding_id, _supplemental_rows(current_text)
        )
        original_text = _with_historical_supplemental_rows(
            current_text, historical_text, {finding_id}
        )
        refreshed_text = checker._refresh_supplemental_findings_text(original_text)
        refreshed = json.loads(refreshed_text)
        self.assertNotIn(  # noqa: PT009
            finding_id,
            {str(row["finding_id"]) for row in refreshed["supplemental_findings"]},
        )
        self.assertEqual(current_text, refreshed_text)  # noqa: PT009
        self.assertEqual(  # noqa: PT009
            refreshed_text,
            checker._refresh_supplemental_findings_text(refreshed_text),
        )
        assert (
            subprocess.run(  # noqa: S603 - current interpreter runs fixed unittest id; shell=False
                [
                    sys.executable,
                    "-m",
                    "unittest",
                    "architecture.atlas_surfaces.test_atlas_enforcement."
                    "AtlasEnforcementTests."
                    "test_raw_local_state_envelope_cannot_be_issued_or_written",
                ],
                cwd=checker.REPO_ROOT,
                check=False,
            ).returncode
            == 0
        )

    def test_capability_discovery_debt_is_closed_when_direct_syntax_rule_is_live(self) -> None:
        """A landed C04b mechanism must remove its deferred producer-binding row."""
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        assert "capability-discovery-construction-lint-debt" not in {
            row["finding_id"] for row in data["supplemental_findings"]
        }
        assert (
            "capability-discovery-construction-lint-debt"
            not in checker.PRODUCER_BINDING_DEBT_DESCRIPTORS
        )

    def test_c06_waist_owner_debts_bind_remaining_independent_planes(self) -> None:
        """Keep only the C06 producer planes whose owners remain absent."""
        expected = {
            "c06-cgf-public-vocabulary-producer-debt": "no public typed owner exists",
        }
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        descriptors = checker.PRODUCER_BINDING_DEBT_DESCRIPTORS
        rows = {str(row["finding_id"]): row for row in data["supplemental_findings"]}
        benign = descriptors["run-lifecycle-terminal-fact"]
        assert benign["owner_slice"] == "DS7"
        for finding_id, successor in expected.items():
            with self.subTest(finding_id=finding_id):
                descriptor = descriptors[finding_id]
                assert successor in str(descriptor["rationale"])
                assert {
                    "finding_id": finding_id,
                    **descriptor,
                    "decision_date": checker.DECISION_DATE,
                } == rows[finding_id]
                for field, replacement in (
                    ("finding_kind", "baseline_test_debt"),
                    ("owner_slice", "DS4"),
                    ("capability_states", ["surface_missing"]),
                ):
                    mutation = copy.deepcopy(data)
                    target = next(
                        row
                        for row in mutation["supplemental_findings"]
                        if row["finding_id"] == finding_id
                    )
                    target[field] = replacement
                    errors = checker.validate_register(
                        mutation, live_probes=False, report_parity=False
                    )
                    assert f"producer_binding_debt_drift:{finding_id}:{field}" in errors
                mutation = copy.deepcopy(data)
                target = next(
                    row
                    for row in mutation["supplemental_findings"]
                    if row["finding_id"] == finding_id
                )
                target.pop("closure_signal")
                errors = checker.validate_register(mutation, live_probes=False, report_parity=False)
                assert errors

        generated = {row["finding_id"]: row for row in checker._supplemental_findings()}
        expected = self._producer_row()
        assert expected == generated[self.finding_id]
        assert {key: expected[key] for key in descriptors[self.finding_id]} == descriptors[
            self.finding_id
        ]

    def test_c11b_cache_posture_debt_closes_after_typed_consumer(self) -> None:
        """Retire the C06 debt once C11a/C11b issue and render cache posture."""
        finding_id = "c06-queryobserver-cache-posture-artifact-debt"
        assert finding_id not in checker.PRODUCER_BINDING_DEBT_DESCRIPTORS
        current_text = REGISTER_PATH.read_text(encoding="utf-8")
        historical_text = _register_text_at("8f59d4c4c93c0d88a9baa6c02ebab7ed08f148ec")
        self.assertIn(  # noqa: PT009
            finding_id, _supplemental_rows(historical_text)
        )
        self.assertNotIn(  # noqa: PT009
            finding_id, _supplemental_rows(current_text)
        )
        original_text = _with_historical_supplemental_rows(
            current_text, historical_text, {finding_id}
        )
        refreshed_text = checker._refresh_supplemental_findings_text(original_text)
        refreshed = json.loads(refreshed_text)
        self.assertNotIn(  # noqa: PT009
            finding_id,
            {str(row["finding_id"]) for row in refreshed["supplemental_findings"]},
        )
        self.assertEqual(current_text, refreshed_text)  # noqa: PT009
        self.assertEqual(  # noqa: PT009
            refreshed_text,
            checker._refresh_supplemental_findings_text(refreshed_text),
        )

    def test_c11b_query_memory_root_binds_exact_bounded_successor(self) -> None:
        """Reject a generic root flip that omits the owner, debt, or live consumer."""
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        entry = next(
            row for row in data["entries"] if row["unit_id"] == checker.C11B_QUERY_MEMORY_ROOT_ID
        )
        baseline_errors: list[str] = []
        checker._validate_c11b_query_memory_root(
            {checker.C11B_QUERY_MEMORY_ROOT_ID: entry}, baseline_errors
        )
        assert baseline_errors == []

        mutations = {
            "disposition": lambda row: row.__setitem__("disposition", "use_as_is"),
            "strangle_status": lambda row: row.__setitem__("strangle_status", "pending"),
            "owner": lambda row: row.__setitem__("owner", "team-design"),
            "owner_slice": lambda row: row.__setitem__("owner_slice", "DS8"),
            "seed_rule": lambda row: row.__setitem__("seed_rule", "generic_flip"),
            "rationale": lambda row: row.__setitem__("rationale", "generic cache root"),
            "successor": lambda row: row.pop("successor"),
            "successor.unit_id": lambda row: row["successor"].__setitem__(
                "unit_id", "unreviewed-query-successor"
            ),
            "successor.consumer_refs": lambda row: row["successor"].__setitem__(
                "consumer_refs", row["successor"]["consumer_refs"][:-1]
            ),
        }
        for field, mutate in mutations.items():
            with self.subTest(field=field):
                mutation = copy.deepcopy(data)
                target = next(
                    row
                    for row in mutation["entries"]
                    if row["unit_id"] == checker.C11B_QUERY_MEMORY_ROOT_ID
                )
                mutate(target)
                errors = checker.validate_register(mutation, live_probes=False, report_parity=False)
                assert f"c11b_query_memory_root_drift:{field}" in errors

    def test_c11b_query_memory_root_writer_is_surgical_and_idempotent(self) -> None:
        """Produce the exact owner transition without rewriting adjacent bytes."""
        original = _register_text_at("8f59d4c4c93c0d88a9baa6c02ebab7ed08f148ec")

        def entry_span(text: str) -> tuple[int, int]:
            needle = f'"unit_id": "{checker.C11B_QUERY_MEMORY_ROOT_ID}"'
            marker = text.index(needle)
            start = text.rfind("    {", 0, marker) + 4
            _, relative_end = json.JSONDecoder().raw_decode(text[start:])
            return start, start + relative_end

        transitioned = checker._c11b_query_memory_transition_text(original)
        before_start, before_end = entry_span(original)
        after_start, after_end = entry_span(transitioned)
        assert original[:before_start] == transitioned[:after_start]
        assert original[before_end:] == transitioned[after_end:]
        assert transitioned == checker._c11b_query_memory_transition_text(transitioned)

        data = json.loads(transitioned)
        before = json.loads(original)
        before_entry = next(
            row for row in before["entries"] if row["unit_id"] == checker.C11B_QUERY_MEMORY_ROOT_ID
        )
        self.assertEqual(  # noqa: PT009
            "pending", before_entry["strangle_status"]
        )
        self.assertNotIn("successor", before_entry)  # noqa: PT009
        errors: list[str] = []
        checker._validate_c11b_query_memory_root(
            {
                checker.C11B_QUERY_MEMORY_ROOT_ID: next(
                    row
                    for row in data["entries"]
                    if row["unit_id"] == checker.C11B_QUERY_MEMORY_ROOT_ID
                )
            },
            errors,
        )
        assert errors == []

    def test_auth_session_revision_debt_binds_generated_auth_me_contract(self) -> None:
        """The missing identity revision stays a producer contract debt."""
        finding_id = "c08b-auth-session-revision-producer-debt"
        expected = {
            "finding_kind": "producer_binding_debt",
            "disposition": "rebind_pending",
            "status": "open_debt",
            "owner_slice": "DS5",
            "capability_states": [
                "producer_missing",
                "artifact_missing",
                "bridge_missing",
                "verification_missing",
                "semantic_test_missing",
            ],
            "evidence_refs": [
                "src/polisyos/runtime/http/routes/auth.py:36",
                "schemas/runtime_api_v1.openapi.json:2221",
                "packages/runtime-api-client/types.ts:2411",
                "apps/runtime-dashboard/src/api/hooks/useAuthMe.ts:42",
                "apps/runtime-dashboard/src/api/queryKeys.ts:11",
            ],
            "rationale": (
                "The runtime HTTP AuthMeResponse, OpenAPI schema, generated client, "
                "useAuthMe, and queryKeys all lack auth_session_revision. This is the "
                "missing client-bound producer contract, not ownership of server identity."
            ),
            "closure_signal": (
                "python3 -m unittest architecture.atlas_surfaces."
                "test_atlas_enforcement.AtlasEnforcementTests."
                "test_auth_me_query_key_partitions_tenant_user_and_revision "
                "tests.unit.runtime.http.test_auth_api.AuthApiTests."
                "test_auth_me_publishes_auth_session_revision "
                "exits 0 after /auth/me and generated AuthMeResponse publish a "
                "server-issued auth_session_revision and queryKeys binds it; "
                "tenant/user-switch corruption fails"
            ),
        }
        expected["evidence_refs"] = self._migrated_descriptor_refs(expected["evidence_refs"])

        source_paths = {
            "runtime": "src/polisyos/runtime/http/routes/auth.py",
            "openapi": "schemas/runtime_api_v1.openapi.json",
            "generated": "packages/runtime-api-client/types.ts",
            "hook": "apps/runtime-dashboard/src/api/hooks/useAuthMe.ts",
            "query_key": "apps/runtime-dashboard/src/api/queryKeys.ts",
        }
        sources = {
            source_id: (checker.REPO_ROOT / path).read_text(encoding="utf-8")
            for source_id, path in source_paths.items()
        }

        def brace_block(source: str, declaration: str) -> str:
            declaration_start = source.index(declaration)
            block_start = source.index("{", declaration_start)
            depth = 0
            for index in range(block_start, len(source)):
                if source[index] == "{":
                    depth += 1
                elif source[index] == "}":
                    depth -= 1
                    if depth == 0:
                        return source[block_start : index + 1]
            raise AssertionError(f"unterminated declaration: {declaration}")

        def absence_errors(candidate: dict[str, str]) -> set[str]:
            errors: set[str] = set()
            runtime_match = re.search(
                r"class AuthMeResponse\(BaseModel\):(?P<body>.*?)(?=\n\s*def _sorted_roles)",
                candidate["runtime"],
                re.DOTALL,
            )
            if runtime_match is None:
                errors.add("runtime_auth_me_response_missing")
            elif "auth_session_revision" in runtime_match.group("body"):
                errors.add("runtime_auth_me_revision_present")
            auth_me_route = (
                '@router.get("/me", response_model=AuthMeResponse, operation_id="get_auth_me")'
            )
            if auth_me_route not in candidate["runtime"]:
                errors.add("runtime_auth_me_route_missing")

            openapi = json.loads(candidate["openapi"])
            auth_schema = openapi["components"]["schemas"].get("AuthMeResponse", {})
            if "auth_session_revision" in auth_schema.get("properties", {}):
                errors.add("openapi_auth_me_revision_present")
            if openapi["paths"]["/api/v1/auth/me"]["get"].get("operationId") != "get_auth_me":
                errors.add("openapi_auth_me_operation_missing")

            generated_body = brace_block(candidate["generated"], "AuthMeResponse:")
            if "auth_session_revision" in generated_body:
                errors.add("generated_auth_me_revision_present")

            fetch_body = brace_block(candidate["hook"], "async function fetchAuthMe")
            options_body = brace_block(candidate["hook"], "export function authMeQueryOptions")
            if 'buildRuntimeApiUrl("/api/v1/auth/me")' not in fetch_body:
                errors.add("auth_me_hook_route_missing")
            if "authMeSchema.parse(payload)" not in fetch_body:
                errors.add("auth_me_hook_generated_parse_missing")
            if "queryKey: queryKeys.authMe()" not in options_body:
                errors.add("auth_me_hook_query_key_missing")
            if "auth_session_revision" in fetch_body or "auth_session_revision" in options_body:
                errors.add("auth_me_hook_revision_present")

            query_key_match = re.search(
                r"authMe:\s*\(\)\s*=>\s*(?P<key>\[[^\n]+\])\s+as const",
                candidate["query_key"],
            )
            if query_key_match is None:
                errors.add("auth_me_query_key_declaration_missing")
            elif query_key_match.group("key") != '["auth", "me"]':
                errors.add("auth_me_query_key_not_unpartitioned")
            return errors

        self.assertEqual([], sorted(absence_errors(sources)))  # noqa: PT009
        generated_lookalike = dict(sources)
        generated_lookalike["generated"] += (
            "\nexport type SyntheticAuthMeResponse = { auth_session_revision: string };\n"
        )
        self.assertEqual([], sorted(absence_errors(generated_lookalike)))  # noqa: PT009

        openapi_corruption = json.loads(sources["openapi"])
        openapi_corruption["components"]["schemas"]["AuthMeResponse"]["properties"][
            "auth_session_revision"
        ] = {"type": "string"}
        corruptions = {
            "runtime_auth_me_revision_present": {
                **sources,
                "runtime": sources["runtime"].replace(
                    "    meta: ApiMeta", "    auth_session_revision: str\\n    meta: ApiMeta"
                ),
            },
            "openapi_auth_me_revision_present": {
                **sources,
                "openapi": json.dumps(openapi_corruption),
            },
            "generated_auth_me_revision_present": {
                **sources,
                "generated": sources["generated"].replace(
                    "AuthMeResponse: {",
                    "AuthMeResponse: {\\n            auth_session_revision: string;",
                ),
            },
            "auth_me_hook_revision_present": {
                **sources,
                "hook": sources["hook"].replace(
                    "queryKey: queryKeys.authMe(),",
                    "queryKey: queryKeys.authMe(auth_session_revision),",
                ),
            },
            "auth_me_query_key_not_unpartitioned": {
                **sources,
                "query_key": sources["query_key"].replace(
                    'authMe: () => ["auth", "me"] as const,',
                    (
                        'authMe: () => ["auth", "me", '
                        '{ auth_session_revision: "synthetic" }] as const,'
                    ),
                ),
            },
        }
        for expected_error, corruption in corruptions.items():
            with self.subTest(corruption=expected_error):
                self.assertIn(expected_error, absence_errors(corruption))  # noqa: PT009

        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        rows = {item["finding_id"]: item for item in data["supplemental_findings"]}
        self.assertIn(finding_id, rows)  # noqa: PT009
        row = rows[finding_id]
        self.assertEqual(  # noqa: PT009
            {"finding_id": finding_id, **expected, "decision_date": checker.DECISION_DATE}, row
        )
        self.assertEqual(expected, checker.PRODUCER_BINDING_DEBT_DESCRIPTORS[finding_id])  # noqa: PT009

        removed = copy.deepcopy(data)
        removed["supplemental_findings"] = [
            item for item in removed["supplemental_findings"] if item["finding_id"] != finding_id
        ]
        self.assertIn(  # noqa: PT009
            f"producer_binding_debt_drift:{finding_id}:finding_id",
            checker.validate_register(removed, live_probes=False, report_parity=False),
        )

        mutated = copy.deepcopy(data)
        target = next(
            item for item in mutated["supplemental_findings"] if item["finding_id"] == finding_id
        )
        target["capability_states"] = ["surface_missing"]
        errors = checker.validate_register(mutated, live_probes=False, report_parity=False)
        self.assertIn(  # noqa: PT009
            f"producer_binding_debt_drift:{finding_id}:capability_states", errors
        )

    def test_c14_retires_only_the_generated_decision_grade_debt(self) -> None:
        """Reconcile the live owner and refuse reinsertion of the retired debt."""
        from polisyos.pdc._impl.layer2_readiness import DecisionGrade

        finding_id = "c06-decision-grade-generated-contract-debt"
        current_text = REGISTER_PATH.read_text(encoding="utf-8")
        # C14's producer supersedes an exact DS4 missing-export record.
        transition_commit = "6c10de7afeb43b691db1cf18efe98a31caaa21bd"
        source_path = "architecture/atlas_surfaces/ds4-waist-debt-register.json"
        old_source = _git_text(transition_commit + "^", source_path)
        current_source = (checker.REPO_ROOT / source_path).read_text(encoding="utf-8")
        historical_register = _register_text_at("ce0d89d75")
        original_debt = _supplemental_rows(historical_register)[finding_id]
        old_ref = original_debt["evidence_refs"][0]
        assert (
            checker._validate_structured_reference_identity(
                {"encoded_identity": old_ref}, {source_path: old_source}
            )
            == []
        )
        assert checker._validate_structured_reference_identity(
            {"encoded_identity": old_ref}, {source_path: current_source}
        ) == ["structured_reference_content_drift"]

        schemas = json.loads(
            (checker.REPO_ROOT / "schemas/runtime_api_v1.openapi.json").read_text(encoding="utf-8")
        )["components"]["schemas"]
        assert schemas["DecisionGrade"]["enum"] == list(get_args(DecisionGrade.__value__))
        assert {"$ref": "#/components/schemas/DecisionGrade"} in schemas["AuthorityBoundary"][
            "properties"
        ]["decision_grade"]["anyOf"]
        current_row = next(
            row
            for row in json.loads(current_source)["entries"]
            if row["debt_id"] == "ds4-waist-decision-grade"
        )
        anchor = current_row["generated_client_anchor"]
        assert anchor["anchor_kind"] == "present_projection"
        assert (
            checker._typescript_identity_reference_errors(
                [anchor["canonical_identity"], anchor["schema_identity"]]
            )
            == []
        )

        rows = _supplemental_rows(current_text)
        assert finding_id not in rows
        assert rows["c06-cgf-public-vocabulary-producer-debt"]["status"] == "open_debt"
        assert rows["c08b-auth-session-revision-producer-debt"]["status"] == "open_debt"
        restored = _with_historical_supplemental_rows(
            current_text, historical_register, {finding_id}
        )
        errors: list[str] = []
        checker._validate_producer_binding_debt_findings(json.loads(restored), errors)
        assert errors == [f"producer_binding_debt_descriptor_missing:{finding_id}"]
        assert checker._remove_supplemental_finding_text(restored, finding_id) == current_text

    def test_semantic_copy_debt_narrows_after_issuer_lands(self) -> None:
        """An issuer landing clears only the producer half of this debt."""
        descriptor = checker.PRODUCER_BINDING_DEBT_DESCRIPTORS[
            "semantic-copy-issuer-panel-consumer-deferral"
        ]
        assert "producer_missing" not in descriptor["capability_states"]
        assert descriptor["capability_states"] == [
            "bridge_missing",
            "consumer_missing",
            "verification_missing",
            "semantic_test_missing",
        ]

    def test_readiness_scientific_debt_is_derived_from_one_descriptor(self) -> None:
        finding_id = "producer-binding-readiness-scientific-depth"
        descriptor = checker.PRODUCER_BINDING_DEBT_DESCRIPTORS[finding_id]
        generated = {row["finding_id"]: row for row in checker._supplemental_findings()}

        assert {
            "finding_id": finding_id,
            **descriptor,
            "decision_date": checker.DECISION_DATE,
        } == generated[finding_id]

    def test_supplemental_refresh_preserves_terminal_history_and_changes_only_the_derived_set(
        self,
    ) -> None:
        original_text = _register_text_at("c393090ab35c242b03314cd2095d195c4e188fc3")
        locate = getattr(checker, "_supplemental_section", None)
        refresh = getattr(checker, "_refresh_supplemental_findings_text", None)
        assert callable(locate)
        assert callable(refresh)
        if not callable(locate) or not callable(refresh):
            return

        original_start, original_end, original_objects = locate(original_text)
        refreshed_text = refresh(original_text)
        self.assertNotEqual(original_text, refreshed_text)  # noqa: PT009
        refreshed_start, refreshed_end, refreshed_objects = locate(refreshed_text)
        assert refreshed_text == refresh(refreshed_text)
        assert original_text[: original_start + 1] == refreshed_text[: refreshed_start + 1]
        assert original_text[original_end:] == refreshed_text[refreshed_end:]
        descriptor_ids = checker._surgical_supplemental_finding_ids(original_text)
        refreshed_descriptor_ids = checker._surgical_supplemental_finding_ids(refreshed_text)
        assert [
            object_text
            for finding_id, object_text in original_objects
            if finding_id not in descriptor_ids
        ] == [
            object_text
            for finding_id, object_text in refreshed_objects
            if finding_id not in refreshed_descriptor_ids
        ]
        before = json.loads(original_text)
        refreshed = json.loads(refreshed_text)
        generated_descriptors = {
            row["finding_id"]: row
            for row in checker._supplemental_findings()
            if row["finding_id"] in descriptor_ids
        }
        refreshed_descriptors = {
            row["finding_id"]: row
            for row in refreshed["supplemental_findings"]
            if row["finding_id"] in descriptor_ids
        }
        assert set(generated_descriptors) == set(refreshed_descriptors)
        for finding_id, generated in generated_descriptors.items():
            with self.subTest(finding_id=finding_id):
                if finding_id in checker.AUTHORITY_PRESENTATION_DEBT_SPECS:
                    assert checker._authority_row_semantic_value(
                        generated
                    ) == checker._authority_row_semantic_value(refreshed_descriptors[finding_id])
                else:
                    assert generated == refreshed_descriptors[finding_id]
        for field in sorted(set(before) - {"supplemental_findings"}):
            with self.subTest(field=field):
                assert before[field] == refreshed[field]
        assert sum(row["disposition"] == "deleted" for row in refreshed["entries"]) == 19
        assert len(before["reference_censuses"]) == len(refreshed["reference_censuses"])

    def test_rejects_run_lifecycle_terminal_debt_drift_in_every_governed_field(
        self,
    ) -> None:
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        assert self.finding_id in {row["finding_id"] for row in data["supplemental_findings"]}
        mutations = {
            "finding_id": self.finding_id + "-drift",
            "finding_kind": "baseline_test_debt",
            "disposition": "use_as_is",
            "status": "repaired",
            "owner_slice": "DS4",
            "rationale": "drift",
            "capability_states": list(reversed(self.capability_states)),
            "closure_signal": "drift",
            "evidence_refs": list(reversed(self.evidence_refs)),
        }
        for field, value in mutations.items():
            with self.subTest(field=field):
                mutation = copy.deepcopy(data)
                row = next(
                    item
                    for item in mutation["supplemental_findings"]
                    if item["finding_id"] == self.finding_id
                )
                row[field] = value
                errors = checker.validate_register(
                    mutation,
                    live_probes=False,
                    report_parity=False,
                )
                assert f"producer_binding_debt_drift:{self.finding_id}:{field}" in errors

    def test_rejects_readiness_scientific_debt_drift_in_every_governed_field(
        self,
    ) -> None:
        finding_id = "producer-binding-readiness-scientific-depth"
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        descriptor = checker.PRODUCER_BINDING_DEBT_DESCRIPTORS[finding_id]
        for field, expected in descriptor.items():
            with self.subTest(field=field):
                mutation = copy.deepcopy(data)
                row = next(
                    item
                    for item in mutation["supplemental_findings"]
                    if item["finding_id"] == finding_id
                )
                row[field] = list(reversed(expected)) if isinstance(expected, list) else "drift"
                errors = checker.validate_register(
                    mutation,
                    live_probes=False,
                    report_parity=False,
                )
                assert f"producer_binding_debt_drift:{finding_id}:{field}" in errors

    def test_report_projects_capability_states_and_closure_signal(self) -> None:
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        data["supplemental_findings"] = checker._supplemental_findings()
        projection = checker._report_projection(data)
        producer_lines = [
            line for line in projection.splitlines() if f"`{self.finding_id}`" in line
        ]
        assert len(producer_lines) == 1
        producer_line = producer_lines[0]
        ordinary_line = next(
            line for line in projection.splitlines() if "`baseline-test-i18n-count-debt`" in line
        )

        assert "Capability states" in projection
        assert "Closure signal" in projection
        assert "`consumer_missing`, `surface_missing`, `semantic_test_missing`" in producer_line
        assert str(self._producer_row()["closure_signal"]) in producer_line
        assert "| — | — |" in ordinary_line
        readiness_line = next(
            line
            for line in projection.splitlines()
            if "`producer-binding-readiness-scientific-depth`" in line
        )
        assert "`artifact_missing`" in readiness_line
        assert "registered typed refusal" in readiness_line


class DS6RegisterTransitionTests(unittest.TestCase):
    """Prove DS6 register rows follow measured evidence lifecycles."""

    def test_c04_open_rendered_contrast_row_covers_the_exact_typed_registry(
        self,
    ) -> None:
        expected_sources = [
            {
                "sourceId": "badge-neutral",
                "ownerCluster": "C01",
                "component": "Badge",
                "selector": '[data-opaque-contrast-source="badge-neutral"]',
            },
            {
                "sourceId": "provenance-popover",
                "ownerCluster": "C06",
                "component": "ProvenancePopover",
                "selector": '[data-opaque-contrast-source="provenance-popover"]',
            },
            {
                "sourceId": "provenance-mini-graph",
                "ownerCluster": "C06",
                "component": "ProvenanceMiniGraph",
                "selector": '[data-opaque-contrast-source="provenance-mini-graph"]',
            },
            {
                "sourceId": "time-semantics-label",
                "ownerCluster": "C09",
                "component": "TimeSemanticsLabel",
                "selector": '[data-opaque-contrast-source="time-semantics-label"]',
            },
            {
                "sourceId": "candidate-frame",
                "ownerCluster": "C14",
                "component": "CandidateFrame",
                "selector": '[data-opaque-contrast-source="candidate-frame"]',
            },
            {
                "sourceId": "negative-certificate-card",
                "ownerCluster": "C14",
                "component": "NegativeCertificateCard",
                "selector": '[data-opaque-contrast-source="negative-certificate-card"]',
            },
            {
                "sourceId": "weakest-link-explainer",
                "ownerCluster": "C14",
                "component": "WeakestLinkExplainer",
                "selector": '[data-opaque-contrast-source="weakest-link-explainer"]',
            },
        ]
        self.assertEqual(  # noqa: PT009 - this module is a unittest suite
            checker.C04_RENDERED_CONTRAST_REGISTRY_SHA256,
            checker._canonical_sha256(expected_sources),
        )
        self.assertEqual(  # noqa: PT009 - this module is a unittest suite
            "d455a84a63b3fbcb1e890d913d3dad87e6abe47a69a593b4d7575f0afc743eba",
            checker.C04_RENDERED_CONTRAST_OWNER_AST_SHA256,
        )
        self.assertEqual(  # noqa: PT009 - this module is a unittest suite
            expected_sources,
            checker._c04_rendered_contrast_source_rows(),
        )

        row = checker._c04_rendered_contrast_finding()
        expected_row = {
            "finding_id": "baseline-test-a11y-rendered-contrast-incomplete-debt",
            "finding_kind": "baseline_test_debt",
            "disposition": "rebind_pending",
            "status": "open_debt",
            "evidence_refs": [
                "apps/runtime-dashboard/src/test/a11y/opaqueBackgroundContrast.ts",
                "apps/runtime-dashboard/src/test/a11y/opaqueBackgroundContrast.test.ts",
                "apps/runtime-dashboard/src/test/a11y/OpaqueBackgroundContrast.stories.tsx",
            ],
            "owner_slice": "DS6",
            "decision_date": "2026-08-11",
            "rationale": (
                "C01/C06/C09/C14 comprise seven declared source identities. Axe "
                "incomplete nodes are neither passes, source-attributed receipts, nor "
                "denominator members; closure requires 7/7 numeric WCAG-AA receipts "
                "on an opaque real-browser background."
            ),
        }
        self.assertEqual(row, expected_row)  # noqa: PT009 - unittest suite

    def test_c04_source_registry_rejects_semantic_drift_not_text_layout(
        self,
    ) -> None:
        source = checker.C04_RENDERED_CONTRAST_SOURCE_PATH.read_text(encoding="utf-8")
        reformatted = source.replace(
            'sourceId: "badge-neutral",',
            'sourceId:\n      "badge-neutral",',
            1,
        )
        self.assertEqual(  # noqa: PT009 - this module is a unittest suite
            checker._c04_rendered_contrast_source_rows(),
            checker._c04_rendered_contrast_source_rows(reformatted),
        )

        first_start = source.index('  {\n    sourceId: "badge-neutral"')
        second_start = source.index('  {\n    sourceId: "provenance-popover"')
        third_start = source.index('  {\n    sourceId: "provenance-mini-graph"')
        first_row = source[first_start:second_start]
        second_row = source[second_start:third_start]
        reordered = source[:first_start] + second_row + first_row + source[third_start:]
        namespace_wrapped = source.replace(
            "export const OPAQUE_BACKGROUND_CONTRAST_SOURCES",
            "export namespace Hidden {\nexport const OPAQUE_BACKGROUND_CONTRAST_SOURCES",
            1,
        ).replace("] as const;", "] as const;\n}", 1)
        registry_start = source.index("[", source.index("OPAQUE_BACKGROUND"))
        registry_end = source.index("] as const;", registry_start) + 1
        registry_literal = source[registry_start:registry_end]

        corruptions = {
            "renamed": source.replace('sourceId: "badge-neutral"', 'sourceId: "badge"', 1),
            "duplicate": source.replace(
                'sourceId: "provenance-popover"',
                'sourceId: "badge-neutral"',
                1,
            ),
            "wrong-cluster": source.replace('ownerCluster: "C01"', 'ownerCluster: "C14"', 1),
            "wrong-component": source.replace('component: "Badge"', 'component: "Text"', 1),
            "wrong-selector": source.replace(
                '[data-opaque-contrast-source="badge-neutral"]',
                '[data-opaque-contrast-source="badge"]',
                1,
            ),
            "extra-field": source.replace(
                'component: "Badge",',
                'component: "Badge",\n    invented: "authority",',
                1,
            ),
            "unexported": source.replace(
                "export const OPAQUE_BACKGROUND_CONTRAST_SOURCES",
                "const OPAQUE_BACKGROUND_CONTRAST_SOURCES",
                1,
            ),
            "mutable": source.replace(
                "export const OPAQUE_BACKGROUND_CONTRAST_SOURCES",
                "export let OPAQUE_BACKGROUND_CONTRAST_SOURCES",
                1,
            ),
            "spread": source.replace(
                "] as const;",
                "  ...inventedSources(),\n] as const;",
                1,
            ),
            "eighth-source": source.replace(
                "] as const;",
                (
                    '  { sourceId: "invented", ownerCluster: "C14", '
                    'component: "Invented", selector: '
                    "'[data-opaque-contrast-source=\"invented\"]' },\n"
                    "] as const;"
                ),
                1,
            ),
            "duplicate-binding": (
                source + "\nexport const OPAQUE_BACKGROUND_CONTRAST_SOURCES = [] as const;\n"
            ),
            "missing-source": source[:first_start] + source[second_start:],
            "reordered": reordered,
            "computed-key": source.replace("sourceId:", '["sourceId"]:', 1),
            "template-value": source.replace(
                'sourceId: "badge-neutral"',
                "sourceId: `badge-neutral`",
                1,
            ),
            "missing-const-assertion": source.replace("] as const;", "];", 1),
            "namespace-owned": namespace_wrapped,
            "ambient": source.replace(
                "export const OPAQUE_BACKGROUND_CONTRAST_SOURCES",
                "export declare const OPAQUE_BACKGROUND_CONTRAST_SOURCES",
                1,
            ),
            "runtime-mutation": (
                source + "\n;(OPAQUE_BACKGROUND_CONTRAST_SOURCES as unknown as "
                "Array<unknown>).pop();\n"
            ),
            "esm-only-runtime-mutation": (
                source + '\nif (!("module" in globalThis)) {\n'
                "  ;(OPAQUE_BACKGROUND_CONTRAST_SOURCES as unknown as "
                "Array<unknown>).pop();\n}\n"
            ),
            "conflicting-export-alias": (
                source + "\nconst forgedRegistry = OPAQUE_BACKGROUND_CONTRAST_SOURCES;\n"
                "export { forgedRegistry as OPAQUE_BACKGROUND_CONTRAST_SOURCES };\n"
            ),
            "alternate-export-alias": (
                source + "\nexport { OPAQUE_BACKGROUND_CONTRAST_SOURCES as SECOND_NAME };\n"
            ),
            "default-export-alias": (
                source + "\nexport { OPAQUE_BACKGROUND_CONTRAST_SOURCES as default };\n"
            ),
            "unused-dynamic-import": (
                source + '\nexport async function unused() { return import("./invented"); }\n'
            ),
            "commonjs-export-forgery": (
                source
                + "\ndeclare const exports: Record<string, unknown>;\n"
                + ";(OPAQUE_BACKGROUND_CONTRAST_SOURCES as unknown as "
                "Array<unknown>).pop();\n"
                + "exports.OPAQUE_BACKGROUND_CONTRAST_SOURCES = "
                + registry_literal
                + ";\n"
            ),
            "transitive-map-mutation": (
                source + '\n;(SOURCE_BY_ID.get("badge-neutral") as any).sourceId = "forged";\n'
            ),
            "return-line-terminator": source.replace(
                "return false;",
                "return\nfalse;",
                1,
            ),
            "declaration-any": source.replace(
                "OPAQUE_BACKGROUND_CONTRAST_SOURCES = [",
                "OPAQUE_BACKGROUND_CONTRAST_SOURCES: any = [",
                1,
            ),
            "property-any": source.replace(
                'sourceId: "badge-neutral"',
                'sourceId: ("badge-neutral" as any)',
                1,
            ),
            "row-any": source.replace(
                '  },\n  {\n    sourceId: "provenance-popover"',
                '  } as any,\n  {\n    sourceId: "provenance-popover"',
                1,
            ),
            "array-any": source.replace(
                "] as const;",
                "] as any as const;",
                1,
            ),
        }
        for name, mutation in corruptions.items():
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(  # noqa: PT027 - unittest suite
                    ValueError,
                    "c04_rendered_contrast_source_registry_drift",
                ),
            ):
                checker._c04_rendered_contrast_finding(source_text=mutation)

    def test_c06_repaired_row_binds_the_exact_landed_browser_receipt(self) -> None:
        receipt = checker._c06_c16_contrast_receipt()
        self.assertEqual(  # noqa: PT009 - unittest suite
            {
                "receipt_kind": "landed_opaque_storybook_release",
                "producer_revision": ("97d0c620836a3e6d33c347a1f7f563aaa9177d0c"),
                "entry_revision": "41a2020d5c2097c30c94807737ba6d3a80323d2e",
                "source_delta_sha256": (
                    "800225190d7a47f68b585db206d6b634bd1c7787ab27bb9c5b8e8e1f5fc2bf8a"
                ),
                "wall_duration_seconds": 14.02,
                "story_files": {"total": 1, "passed": 1, "failed": 0},
                "tests": {"total": 1, "passed": 1, "failed": 0},
                "custom_source_observations": {
                    "sources": {"total": 7, "passed": 7, "failed": 0},
                    "violation_count": 0,
                    "incomplete_count": 0,
                    "numeric_source_receipts": True,
                    "atomic": True,
                },
                "automatic_a11y_meta_report": {
                    "incomplete_count": 3,
                    "color_contrast_incomplete_count": 1,
                    "source_attribution": "unattributed",
                    "denominator_membership": ("outside_custom_source_observations"),
                },
                "raw_receipt": {
                    "format": "storybook_json",
                    "bytes": 163320,
                    "sha256": ("a608e9b606e50b75bef602136e0f9b0c47406dfedf0f68888b792b781e99eafa"),
                    "availability": "not_persisted_in_repository",
                },
                "source_registry_sha256": (
                    "5f69573f7c1cbb27665d0e7696901f194a51a16ca55f6a827095fd691d761177"
                ),
                "owner_ast_sha256": (
                    "d455a84a63b3fbcb1e890d913d3dad87e6abe47a69a593b4d7575f0afc743eba"
                ),
                "release_provenance": "recomputed",
                "measurement_provenance": "task_authoritative_landed_release",
                "authority_purpose": "c16_landed_opaque_storybook_release",
                "source_refs": [
                    {
                        "path": source_ref,
                        "content_sha256": source_sha256,
                    }
                    for source_ref, source_sha256 in (checker.C03_RECEIPT_SOURCE_SHA256.items())
                ],
            },
            receipt,
        )

        expected_row = {
            **checker._c04_rendered_contrast_finding(),
            "status": "repaired",
            "repair_commit": "97d0c620836a3e6d33c347a1f7f563aaa9177d0c",
        }
        self.assertEqual(  # noqa: PT009 - unittest suite
            expected_row,
            checker._c06_rendered_contrast_finding(),
        )
        stored = next(
            finding
            for finding in checker._supplemental_findings()
            if finding["finding_id"] == "baseline-test-a11y-rendered-contrast-incomplete-debt"
        )
        self.assertEqual(expected_row, stored)  # noqa: PT009 - unittest suite

    def test_c06_receipt_and_current_evidence_drift_fail_closed(self) -> None:
        revision = "97d0c620836a3e6d33c347a1f7f563aaa9177d0c"
        plan_ref = "docs/plans/active/atlas-slices/DS6-evidence-workflow.md"
        journal_ref = "docs/plans/active/atlas-slices/DS6-evidence-workflow-journal.md"
        plan_text = checker._c03_git_text(
            "show",
            f"{revision}:policy-engine/{plan_ref}",
        )
        journal_text = checker._c03_git_text(
            "show",
            f"{revision}:policy-engine/{journal_ref}",
        )
        source_corruptions = {
            "six-of-seven": (
                plan_text.replace("exactly 7/7", "exactly 6/7", 1),
                journal_text,
            ),
            "wrong-duration": (
                plan_text.replace("14.02 s", "14.03 s", 1),
                journal_text,
            ),
            "wrong-raw-hash": (
                plan_text.replace(
                    "a608e9b606e50b75bef602136e0f9b0c47406dfedf0f68888b792b781e99eafa",
                    "0" * 64,
                    1,
                ),
                journal_text,
            ),
            "invalidated-attempt-substitution": (
                plan_text,
                journal_text.replace("14.02 s", "14.57 s", 1),
            ),
            "custom-incomplete": (
                plan_text,
                journal_text.replace(
                    "zero violations/incompletes in the seven custom source observations",
                    "one incomplete in the seven custom source observations",
                    1,
                ),
            ),
            "automatic-meta-incomplete-count": (
                plan_text,
                journal_text.replace(
                    "meta-report separately retains three",
                    "meta-report separately retains zero",
                    1,
                ),
            ),
            "automatic-meta-contrast-count": (
                plan_text,
                journal_text.replace(
                    "incomplete nodes, including one `color-contrast` incomplete",
                    "incomplete nodes, including zero `color-contrast` incomplete",
                    1,
                ),
            ),
            "automatic-meta-denominator": (
                plan_text,
                journal_text.replace(
                    "They are outside the seven custom\nsource observations",
                    "They are inside the seven custom\nsource observations",
                    1,
                ),
            ),
        }
        for name, (mutated_plan, mutated_journal) in source_corruptions.items():
            with (
                self.subTest(source=name),
                self.assertRaisesRegex(  # noqa: PT027 - unittest suite
                    ValueError,
                    "C16 contrast receipt",
                ),
            ):
                checker._c06_c16_contrast_receipt_from_sources(
                    mutated_plan,
                    mutated_journal,
                )

        current_refs = set(checker.C06_CONTRAST_CURRENT_EVIDENCE_SHA256)
        self.assertEqual(  # noqa: PT009 - unittest suite
            current_refs,
            checker.C06_CONTRAST_CURRENT_FIXTURE_REFS,
        )
        self.assertEqual(  # noqa: PT009 - unittest suite
            set(checker.C06_CONTRAST_EVIDENCE_SHA256),
            set(checker.C04_RENDERED_CONTRAST_EVIDENCE_REFS),
        )
        current_evidence = {
            source_ref: (checker.REPO_ROOT / source_ref).read_bytes() for source_ref in current_refs
        }
        current_rows = checker._c04_rendered_contrast_source_rows(
            current_evidence[checker.C04_RENDERED_CONTRAST_SOURCE_REF].decode("utf-8")
        )
        self.assertEqual(  # noqa: PT009 - unittest suite
            [row["sourceId"] for row in current_rows],
            [
                "badge-neutral",
                "provenance-popover",
                "provenance-mini-graph",
                "time-semantics-label",
                "candidate-frame",
                "negative-certificate-card",
                "weakest-link-explainer",
            ],
        )
        for source_ref, source_bytes in current_evidence.items():
            mutation = dict(current_evidence)
            mutation[source_ref] = source_bytes + b"\n// drift\n"
            with (
                self.subTest(current_evidence=source_ref),
                self.assertRaisesRegex(  # noqa: PT027 - unittest suite
                    ValueError,
                    "C16 contrast current evidence drift",
                ),
            ):
                checker._c06_verify_c16_contrast_evidence(mutation)
            missing = dict(current_evidence)
            missing.pop(source_ref)
            with (
                self.subTest(removed_current_evidence=source_ref),
                self.assertRaisesRegex(  # noqa: PT027 - unittest suite
                    ValueError,
                    "C16 contrast current evidence drift",
                ),
            ):
                checker._c06_verify_c16_contrast_evidence(missing)

    def test_c06_transition_is_surgical_idempotent_and_rejects_bypass(self) -> None:
        finding_id = "baseline-test-a11y-rendered-contrast-incomplete-debt"
        register_ref = (
            "policy-engine/architecture/atlas_surfaces/frontend-disposition-register.json"
        )
        open_text = checker._c03_git_text(
            "show",
            f"{checker.C06_C04_ADMISSION_COMMIT}:{register_ref}",
        )
        repaired_text = checker._c06_rendered_contrast_transition_text(open_text)
        self.assertEqual(  # noqa: PT009 - unittest suite
            repaired_text,
            checker._c06_rendered_contrast_transition_text(repaired_text),
        )

        _open_start, _open_end, open_rows = checker._supplemental_section(open_text)
        _repaired_start, _repaired_end, repaired_rows = checker._supplemental_section(repaired_text)
        self.assertEqual(  # noqa: PT009 - unittest suite
            [row for row in open_rows if row[0] != finding_id],
            [row for row in repaired_rows if row[0] != finding_id],
        )
        open_row = json.loads(next(row for row in open_rows if row[0] == finding_id)[1])
        repaired_row = json.loads(next(row for row in repaired_rows if row[0] == finding_id)[1])
        self.assertEqual(  # noqa: PT009 - unittest suite
            checker._c04_rendered_contrast_finding(),
            open_row,
        )
        self.assertEqual(  # noqa: PT009 - unittest suite
            checker._c06_rendered_contrast_finding(),
            repaired_row,
        )
        with self.assertRaisesRegex(  # noqa: PT027 - unittest suite
            ValueError,
            "dedicated C06 transition",
        ):
            checker._refresh_supplemental_findings_text(open_text)

        _section_start, section_end, spans = checker._supplemental_section_spans(open_text)
        target = next(span for span in spans if span[0] == finding_id)

        def replace_target(row: dict[str, object]) -> str:
            return (
                open_text[: target[1]]
                + checker._render_supplemental_finding(row)
                + open_text[target[2] + 1 :]
            )

        premature = {**open_row, "status": "repaired"}
        wrong_commit = {
            **premature,
            "repair_commit": "0" * 40,
        }
        wrong_rationale = {**open_row, "rationale": "fabricated"}
        missing = checker._remove_supplemental_finding_text(open_text, finding_id)
        duplicate = (
            open_text[:section_end]
            + ",\n    "
            + checker._render_supplemental_finding(open_row)
            + open_text[section_end:]
        )
        corruptions = {
            "premature-repair": replace_target(premature),
            "wrong-repair-commit": replace_target(wrong_commit),
            "wrong-open-rationale": replace_target(wrong_rationale),
            "missing": missing,
            "duplicate": duplicate,
        }
        for name, mutation in corruptions.items():
            with (
                self.subTest(predecessor=name),
                self.assertRaisesRegex(  # noqa: PT027 - unittest suite
                    ValueError,
                    "C06 rendered contrast transition rejected",
                ),
            ):
                checker._c06_rendered_contrast_transition_text(mutation)

        original_git_text = checker._c03_git_text

        def reject_missing_c04_ancestry(*arguments: str) -> str:
            if arguments == (
                "merge-base",
                "--is-ancestor",
                checker.C06_C04_ADMISSION_COMMIT,
                "HEAD",
            ):
                raise ValueError("C04 admission ancestry missing")
            return original_git_text(*arguments)

        with (
            mock.patch.object(
                checker,
                "_c03_git_text",
                side_effect=reject_missing_c04_ancestry,
            ),
            self.assertRaisesRegex(  # noqa: PT027 - unittest suite
                ValueError,
                "C04 admission ancestry missing",
            ),
        ):
            checker._c06_rendered_contrast_transition_text(open_text)

    def test_c06_write_mode_rejects_every_early_print_mode(self) -> None:
        print_flags = (
            "--print-c21b-authority-identity-literals",
            "--print-c21b-descriptor-identities",
            "--print-c21b-authority-partition-hashes",
        )
        for print_flag in print_flags:
            with (
                self.subTest(print_flag=print_flag),
                mock.patch(
                    "sys.stdout",
                    new=io.StringIO(),
                ),
            ):
                self.assertEqual(  # noqa: PT009 - unittest suite
                    1,
                    checker.main(
                        [
                            "--write-c06-rendered-contrast-resolution",
                            "--write-report",
                            print_flag,
                        ]
                    ),
                )

    def test_c06_stored_repaired_row_rejects_drift_in_every_governed_field(
        self,
    ) -> None:
        finding_id = "baseline-test-a11y-rendered-contrast-incomplete-debt"
        validator = getattr(
            checker,
            "_validate_ds6_register_transition_findings",
            None,
        )
        if not callable(validator):
            raise AssertionError("DS6 transition-row validator is missing")
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        stored = [row for row in data["supplemental_findings"] if row["finding_id"] == finding_id]
        self.assertEqual(1, len(stored))  # noqa: PT009 - unittest suite
        corruptions = {
            "finding_id": finding_id + "-drift",
            "finding_kind": "dependency_declaration",
            "disposition": "use_as_is",
            "status": "open_debt",
            "evidence_refs": ["docs/fabricated.md"],
            "owner_slice": "DS4",
            "decision_date": "2026-08-20",
            "repair_commit": "0" * 40,
            "closure_signal": "fabricated but schema-valid optional field",
            "rationale": "fabricated",
        }
        for field, value in corruptions.items():
            with self.subTest(field=field):
                mutation = copy.deepcopy(data)
                row = next(
                    item
                    for item in mutation["supplemental_findings"]
                    if item["finding_id"] == finding_id
                )
                row[field] = value
                errors: list[str] = []
                validator(mutation, errors)
                self.assertIn(  # noqa: PT009 - this module is a unittest suite
                    f"ds6_register_transition_drift:{finding_id}", errors
                )

        missing_commit = copy.deepcopy(data)
        next(
            row
            for row in missing_commit["supplemental_findings"]
            if row["finding_id"] == finding_id
        ).pop("repair_commit")
        errors = []
        validator(missing_commit, errors)
        self.assertIn(  # noqa: PT009 - unittest suite
            f"ds6_register_transition_drift:{finding_id}", errors
        )

        for population, mutation in {
            "missing": {
                **data,
                "supplemental_findings": [
                    row for row in data["supplemental_findings"] if row["finding_id"] != finding_id
                ],
            },
            "duplicate": {
                **data,
                "supplemental_findings": [
                    *data["supplemental_findings"],
                    copy.deepcopy(stored[0]),
                ],
            },
        }.items():
            with self.subTest(population=population):
                errors = []
                validator(mutation, errors)
                self.assertIn(  # noqa: PT009 - this module is a unittest suite
                    f"ds6_register_transition_drift:{finding_id}", errors
                )

    def test_c03_repaired_i18n_row_is_bound_to_the_c16_receipt(self) -> None:
        baseline = checker._load_json(checker.BASELINE_PATH)
        baseline["vitest"] = {
            **baseline["vitest"],
            **copy.deepcopy(checker._c03_c16_receipt()),
        }
        original_load = checker._load_json

        def load_with_resolved_baseline(path: Path) -> dict[str, object]:
            if path == checker.BASELINE_PATH:
                return copy.deepcopy(baseline)
            return original_load(path)

        with mock.patch.object(checker, "_load_json", side_effect=load_with_resolved_baseline):
            row = next(
                finding
                for finding in checker._supplemental_findings()
                if finding["finding_id"] == "baseline-test-i18n-count-debt"
            )

        expected = {
            "finding_id": "baseline-test-i18n-count-debt",
            "finding_kind": "baseline_test_debt",
            "disposition": "rebind_pending",
            "status": "repaired",
            "evidence_refs": [
                "architecture/atlas_surfaces/frontend-baseline-debt-manifest.json#tests/i18n-count"
            ],
            "owner_slice": "DS6",
            "decision_date": "2026-07-17",
            "repair_commit": "97d0c620836a3e6d33c347a1f7f563aaa9177d0c",
            "rationale": (
                "The governed Vitest lifecycle admits exactly the three historical DS6 "
                "count-message identities while open or the C16 full-suite empty "
                "failure set when repaired."
            ),
        }
        if row != expected:
            raise AssertionError(f"C03 row drift: {row!r}")

    def test_c03_stored_row_rejects_drift_in_every_governed_field(self) -> None:
        validator = getattr(checker, "_validate_ds6_register_transition_findings", None)
        if not callable(validator):
            raise AssertionError("DS6 transition-row validator is missing")
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        stored = next(
            row
            for row in data["supplemental_findings"]
            if row["finding_id"] == "baseline-test-i18n-count-debt"
        )
        corruptions = {
            "finding_kind": "dependency_declaration",
            "disposition": "use_as_is",
            "status": "open_debt",
            "evidence_refs": ["docs/fabricated.md"],
            "owner_slice": "DS4",
            "decision_date": "2026-08-20",
            "repair_commit": "d01eaa572",
            "rationale": "fabricated",
        }
        for field, value in corruptions.items():
            with self.subTest(field=field):
                mutation = copy.deepcopy(data)
                row = next(
                    item
                    for item in mutation["supplemental_findings"]
                    if item["finding_id"] == stored["finding_id"]
                )
                row[field] = value
                errors: list[str] = []
                validator(mutation, errors)
                _expect = f"ds6_register_transition_drift:{stored['finding_id']}"
                if _expect not in errors:
                    raise AssertionError(f"stored C03 {field} drift escaped: {errors}")


class DS6C13PrintTransitionTests(unittest.TestCase):
    """Prove C13 closes only the independently verified run-paper predecessor."""

    @staticmethod
    def _require(value: object) -> None:
        if not value:
            raise AssertionError

    @staticmethod
    def _receipt_source(receipt: object) -> str:
        return (
            f"{checker.C13_RECEIPT_START}\n"
            + json.dumps(receipt)
            + f"\n{checker.C13_RECEIPT_END}\n"
        )

    def test_independent_receipt_binds_the_full_conjunction_and_current_bytes(
        self,
    ) -> None:
        receipt = checker._c13_independent_print_receipt()
        self._require(receipt["predicate_provenance"] == "recomputed")
        self._require([row["exit_code"] for row in receipt["captures"]] == [0, 0])
        self._require(
            [
                [
                    capture["pdfs"]["base_page_count"],
                    capture["pdfs"]["grown_page_count"],
                ]
                for capture in receipt["captures"]
            ]
            == [[16, 41], [16, 41]]
        )
        checker._c13_verify_current_print_evidence(receipt)

    def test_independent_receipt_fails_closed_on_each_decisive_class(self) -> None:
        receipt = checker._c13_independent_print_receipt()
        mutations: dict[str, tuple[tuple[object, ...], object]] = {
            "writer": (("command", "update_snapshots"), "changed"),
            "retry": (("captures", 1, "retries"), 1),
            "snapshot": (("snapshot", "sha256_receipts", 1), "0" * 64),
            "semantic": (("semantic_conjunction", "visible_controls"), 1),
            "geometry": (("captures", 0, "pdfs", "max_width_delta_pt"), 0.5),
            "growth": (("captures", 0, "pdfs", "grown_page_count"), 5),
            "second-growth": (("captures", 1, "pdfs", "grown_page_count"), 5),
            "environment": (("captures", 1, "environment_sha256"), "0" * 64),
            "producer": (("producer_bindings", 0, "sha256"), "0" * 64),
        }

        for name, (coordinates, value) in mutations.items():
            mutation = copy.deepcopy(receipt)
            target = mutation
            for coordinate in coordinates[:-1]:
                target = target[coordinate]
            target[coordinates[-1]] = value
            with (
                self.subTest(name=name),
                pytest.raises(ValueError, match="C13 independent receipt rejected"),
            ):
                checker._c13_independent_print_receipt(self._receipt_source(mutation))

    def test_independent_receipt_rejects_every_wrong_test_population(self) -> None:
        receipt = checker._c13_independent_print_receipt()
        populations = {
            "missing": checker.C13_TEST_TITLES[:-1],
            "duplicate": [
                checker.C13_TEST_TITLES[0],
                checker.C13_TEST_TITLES[1],
                checker.C13_TEST_TITLES[1],
            ],
            "substituted": [
                checker.C13_TEST_TITLES[0],
                checker.C13_TEST_TITLES[1],
                "unrelated passing test",
            ],
        }
        for name, titles in populations.items():
            mutation = copy.deepcopy(receipt)
            mutation["test_titles"] = titles
            with self.subTest(name=name):
                self._require(
                    "test_title_population" in checker._c13_receipt_shape_errors(mutation)
                )

    def test_current_source_byte_drift_invalidates_the_receipt(self) -> None:
        receipt = checker._c13_independent_print_receipt()
        evidence = {
            row["path"]: (checker.REPO_ROOT / row["path"]).read_bytes()
            for row in receipt["source_bindings"]
        }
        source_ref = next(iter(evidence))
        evidence[source_ref] += b"\n// drift\n"
        with pytest.raises(ValueError, match="C13 current evidence drift"):
            checker._c13_verify_current_print_evidence(receipt, evidence_bytes=evidence)

    def test_current_producer_byte_drift_invalidates_the_receipt(self) -> None:
        receipt = checker._c13_independent_print_receipt()
        producers = {
            row["path"]: (checker.REPO_ROOT / row["path"]).read_bytes()
            for row in receipt["producer_bindings"]
        }
        for producer_ref in checker.C13_PRODUCER_REFS:
            mutation = dict(producers)
            mutation[producer_ref] += b"\n# producer drift\n"
            with (
                self.subTest(producer_ref=producer_ref),
                pytest.raises(
                    ValueError,
                    match="C13 current evidence drift:producer",
                ),
            ):
                checker._c13_verify_current_print_evidence(
                    receipt,
                    producer_bytes=mutation,
                )

    def test_receipt_rejects_wrong_producer_population(self) -> None:
        receipt = checker._c13_independent_print_receipt()
        populations = {
            "missing": receipt["producer_bindings"][:-1],
            "reordered": list(reversed(receipt["producer_bindings"])),
            "extra": [
                *receipt["producer_bindings"],
                {"path": "unrelated.py", "sha256": "0" * 64},
            ],
        }
        for name, producers in populations.items():
            mutation = copy.deepcopy(receipt)
            mutation["producer_bindings"] = producers
            with self.subTest(name=name):
                self._require("producer_population" in checker._c13_receipt_shape_errors(mutation))

    def test_raw_playwright_and_environment_artifacts_are_the_receipt(self) -> None:
        receipt = checker._c13_independent_print_receipt()
        raw = checker._c13_raw_execution_receipt(receipt)
        self._require(raw["test_titles"] == receipt["test_titles"])
        self._require(raw["page_counts"] == [[16, 41], [16, 41]])
        self._require(raw["environment_tuple_count"] == 1)

        artifacts = {
            row["path"]: (checker.REPO_ROOT / row["path"]).read_bytes()
            for row in receipt["raw_artifacts"]
        }
        result_path = receipt["raw_artifacts"][0]["path"]
        artifacts[result_path] = artifacts[result_path].replace(
            b"semantic DOM closes overview and report paper egress",
            b"unrelated passing test                            ",
            1,
        )
        receipt["raw_artifacts"][0]["sha256"] = hashlib.sha256(artifacts[result_path]).hexdigest()
        with pytest.raises(ValueError, match="C13 raw execution rejected"):
            checker._c13_raw_execution_receipt(receipt, artifacts=artifacts)

    def test_transition_is_surgical_idempotent_and_keeps_broad_debt_open(
        self,
    ) -> None:
        receipt = checker._c13_independent_print_receipt()
        original = checker._c03_git_bytes(
            "show",
            f"{checker.C13_VERIFIED_REVISION}:policy-engine/"
            "architecture/atlas_surfaces/frontend-disposition-register.json",
        ).decode("utf-8")
        with _c13_evidence_snapshot(receipt):
            candidate = checker._c13_print_transition_text(original, receipt=receipt)
            self._require(
                candidate == checker._c13_print_transition_text(candidate, receipt=receipt)
            )
            expected_closed_entry = checker._c13_print_closed_entry(receipt)
        _original_start, _original_end, original_row = checker._json_entry_object_span(
            original, "adjacent-print-export"
        )
        _candidate_start, _candidate_end, candidate_row = checker._json_entry_object_span(
            candidate, "adjacent-print-export"
        )
        self._require(original_row == checker._c13_print_open_entry())
        self._require(candidate_row == expected_closed_entry)
        self._require(candidate_row["disposition"] == "rebind_pending")
        self._require(candidate_row["strangle_status"] == "strangled")
        self._require(candidate_row["owner_slice"] == "DS8")

        original_without_target = json.loads(original)
        candidate_without_target = json.loads(candidate)
        original_without_target["entries"] = [
            row
            for row in original_without_target["entries"]
            if row["unit_id"] != "adjacent-print-export"
        ]
        candidate_without_target["entries"] = [
            row
            for row in candidate_without_target["entries"]
            if row["unit_id"] != "adjacent-print-export"
        ]
        self._require(candidate_without_target == original_without_target)

    def test_transition_rejects_open_and_closed_drift(self) -> None:
        receipt = checker._c13_independent_print_receipt()
        original = _register_text_at(checker.C13_VERIFIED_REVISION)
        with _c13_evidence_snapshot(receipt):
            closed = checker._c13_print_transition_text(original, receipt=receipt)
            self.assertNotEqual(original, closed)  # noqa: PT009
            for source, field, value in (
                (original, "owner_slice", "DS6"),
                (closed, "strangle_status", "pending"),
                (closed, "disposition", "use_as_is"),
            ):
                data = json.loads(source)
                row = next(r for r in data["entries"] if r["unit_id"] == "adjacent-print-export")
                row[field] = value
                mutation = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
                with (
                    self.subTest(field=field),
                    pytest.raises(ValueError, match="C13 print transition rejected"),
                ):
                    checker._c13_print_transition_text(mutation, receipt=receipt)

    def test_status_candidate_reanchors_only_the_register_source(self) -> None:
        receipt = checker._c13_independent_print_receipt()
        original_register = _register_text_at(checker.C13_VERIFIED_REVISION)
        with _c13_evidence_snapshot(receipt):
            register_candidate = checker._c13_print_transition_text(
                original_register,
                receipt=receipt,
            )
        self._require(register_candidate != original_register)
        original_text = _git_text(
            checker.C13_VERIFIED_REVISION,
            "architecture/atlas_surfaces/status-retirement-inventory.json",
        )
        candidate_text = checker._c13_status_inventory_candidate_text(
            original_text,
            register_bytes=register_candidate.encode("utf-8"),
        )
        self._require(candidate_text != original_text)
        self._require(
            candidate_text
            == checker._c13_status_inventory_candidate_text(
                candidate_text,
                register_bytes=register_candidate.encode("utf-8"),
            )
        )
        original = json.loads(original_text)
        candidate = json.loads(candidate_text)
        expected = copy.deepcopy(original)
        expected["sources"]["ds19"]["sha256"] = (
            "sha256:" + hashlib.sha256(register_candidate.encode("utf-8")).hexdigest()
        )
        self._require(candidate == expected)
        self._require(
            checker._c13_status_candidate_errors(
                candidate,
                register_bytes=register_candidate.encode("utf-8"),
            )
            == []
        )
        debt = checker.status_checker._load_json(checker.status_checker.WAIST_DEBT_PATH)
        original_sha256 = checker.status_checker._sha256
        original_load_json = checker.status_checker._load_json

        def candidate_sha256(path: Path) -> str:
            if path == checker.status_checker.DS19_PATH:
                return expected["sources"]["ds19"]["sha256"]
            return original_sha256(path)

        def candidate_load_json(path: Path) -> dict[str, object]:
            if path == checker.status_checker.DS19_PATH:
                return json.loads(register_candidate)
            return original_load_json(path)

        with (
            mock.patch.object(
                checker.status_checker,
                "_sha256",
                side_effect=candidate_sha256,
            ),
            mock.patch.object(
                checker.status_checker,
                "_load_json",
                side_effect=candidate_load_json,
            ),
        ):
            diagnostics = checker.status_checker.validate_inventory(candidate, debt)
        self._require(
            "inventory_source_hash_drift:"
            "architecture/atlas_surfaces/frontend-disposition-register.json" not in diagnostics
        )


class RawTransportDriftTests(unittest.TestCase):
    """Prove the historical DS1 receipt cannot become a live denominator."""

    def test_raw_transport_drift_row_binds_historical_and_live_census(self) -> None:
        descriptor = checker._raw_transport_drift_descriptor()
        assert descriptor["finding_id"] == "raw-transport-denominator-drift"
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        row = next(
            item
            for item in data["supplemental_findings"]
            if item["finding_id"] == descriptor["finding_id"]
        )
        assert descriptor == row

        sources = checker._typescript_production_sources(checker.RAW_TRANSPORT_SCAN_ROOTS)
        observed = checker._direct_transport_census_from_sources(sources)
        assert {
            "fetch_calls": observed["kind_counts"]["fetch"],
            "fetch_production_file_count": observed["fetch_production_file_count"],
            "direct_constructor_count": observed["direct_constructor_count"],
            "direct_constructor_production_file_count": observed["production_file_count"],
            "kind_counts": observed["kind_counts"],
        } == {
            "fetch_calls": 5,
            "fetch_production_file_count": 3,
            "direct_constructor_count": 7,
            "direct_constructor_production_file_count": 5,
            "kind_counts": {"fetch": 5, "EventSource": 1, "WebSocket": 1},
        }
        census_errors: list[str] = []
        checker._validate_producer_binding_debt_findings(data, census_errors)
        checker._validate_raw_transport_drift(data, census_errors, sources=sources)
        assert census_errors == []

        for label, mutate in (
            (
                "historical-fetch-denominator",
                lambda receipt: receipt["historical_ds1"].__setitem__("raw_fetch_calls", 8),
            ),
            (
                "historical-file-denominator",
                lambda receipt: receipt["historical_ds1"].__setitem__("production_file_count", 4),
            ),
            (
                "live-fetch-denominator",
                lambda receipt: receipt["live_direct_constructor_census"].__setitem__(
                    "fetch_calls", 4
                ),
            ),
            (
                "live-fetch-files",
                lambda receipt: receipt["live_direct_constructor_census"].__setitem__(
                    "fetch_production_file_count", 2
                ),
            ),
            (
                "live-constructor-denominator",
                lambda receipt: receipt["live_direct_constructor_census"].__setitem__(
                    "direct_constructor_count", 6
                ),
            ),
            (
                "live-constructor-files",
                lambda receipt: receipt["live_direct_constructor_census"].__setitem__(
                    "direct_constructor_production_file_count", 4
                ),
            ),
            (
                "live-fetch-kind",
                lambda receipt: receipt["live_direct_constructor_census"][
                    "kind_counts"
                ].__setitem__("fetch", 4),
            ),
            (
                "live-eventsource-kind",
                lambda receipt: receipt["live_direct_constructor_census"][
                    "kind_counts"
                ].__setitem__("EventSource", 0),
            ),
            (
                "live-websocket-kind",
                lambda receipt: receipt["live_direct_constructor_census"][
                    "kind_counts"
                ].__setitem__("WebSocket", 0),
            ),
            (
                "ds19-deletion-evidence",
                lambda receipt: receipt.__setitem__(
                    "ds19_collaboration_deletion_evidence_ref", "docs/missing.md"
                ),
            ),
        ):
            with self.subTest(corruption=label):
                mutation = copy.deepcopy(data)
                target = next(
                    item
                    for item in mutation["supplemental_findings"]
                    if item["finding_id"] == descriptor["finding_id"]
                )
                mutate(target["raw_transport_receipt"])
                errors: list[str] = []
                checker._validate_producer_binding_debt_findings(mutation, errors)
                assert (
                    "producer_binding_debt_drift:"
                    "raw-transport-denominator-drift:raw_transport_receipt" in errors
                )

        for field, value in (
            ("owner_slice", "DS3"),
            ("capability_states", ["verification_missing"]),
            ("closure_signal", "marker only"),
        ):
            with self.subTest(governed_field=field):
                mutation = copy.deepcopy(data)
                target = next(
                    item
                    for item in mutation["supplemental_findings"]
                    if item["finding_id"] == descriptor["finding_id"]
                )
                target[field] = value
                errors = []
                checker._validate_producer_binding_debt_findings(mutation, errors)
                assert (
                    f"producer_binding_debt_drift:raw-transport-denominator-drift:{field}" in errors
                )

        for field in ("owner_slice", "capability_states", "closure_signal"):
            with self.subTest(omitted_field=field):
                mutation = copy.deepcopy(data)
                target = next(
                    item
                    for item in mutation["supplemental_findings"]
                    if item["finding_id"] == descriptor["finding_id"]
                )
                target.pop(field)
                errors = []
                checker._validate_producer_binding_debt_findings(mutation, errors)
                assert errors

        benign_sources = {
            **sources,
            "apps/runtime-dashboard/src/shared/lib/directTransportControl.ts": (
                "const control = { fetch: () => undefined };\nvoid control.fetch();\n"
            ),
        }
        assert observed == checker._direct_transport_census_from_sources(benign_sources)
        for label, mutated_sources in (
            (
                "added",
                {
                    **sources,
                    "apps/runtime-dashboard/src/shared/lib/directTransportAdded.ts": (
                        'void fetch("/probe");\n'
                    ),
                },
            ),
            (
                "removed",
                {
                    path: source.replace(
                        "void fetch(TELEMETRY_ENDPOINT, {", "void send(TELEMETRY_ENDPOINT, {"
                    )
                    if path == "apps/runtime-dashboard/src/shared/telemetry/pipeline.ts"
                    else source
                    for path, source in sources.items()
                },
            ),
            (
                "reclassified",
                {
                    path: source.replace("new EventSource(", "new WebSocket(")
                    if path == "apps/runtime-dashboard/src/app/realtime/sseTransport.ts"
                    else source
                    for path, source in sources.items()
                },
            ),
        ):
            with self.subTest(direct_constructor=label):
                errors = []
                checker._validate_raw_transport_drift(data, errors, sources=mutated_sources)
                assert "raw_transport_live_direct_constructor_census_drift" in errors

        predecessor_text = _register_text_at("e69d95423da6b0e81b05d6cc1c68e1409d338763")
        self.assertNotIn(  # noqa: PT009
            checker.RAW_TRANSPORT_DRIFT_FINDING_ID,
            _supplemental_rows(predecessor_text),
        )
        original_text = _without_supplemental_rows(
            REGISTER_PATH.read_text(encoding="utf-8"),
            {checker.RAW_TRANSPORT_DRIFT_FINDING_ID},
        )
        self.assertNotIn(  # noqa: PT009
            checker.RAW_TRANSPORT_DRIFT_FINDING_ID,
            _supplemental_rows(original_text),
        )
        with mock.patch.object(
            checker,
            "_supplemental_findings",
            return_value=copy.deepcopy(data["supplemental_findings"]),
        ):
            refreshed_text = checker._refresh_supplemental_findings_text(original_text)
            self.assertIn(  # noqa: PT009
                checker.RAW_TRANSPORT_DRIFT_FINDING_ID,
                _supplemental_rows(refreshed_text),
            )
            assert refreshed_text == checker._refresh_supplemental_findings_text(refreshed_text)
        original_start, original_end, original_rows = checker._supplemental_section(original_text)
        refreshed_start, refreshed_end, refreshed_rows = checker._supplemental_section(
            refreshed_text
        )
        assert original_text[: original_start + 1] == refreshed_text[: refreshed_start + 1]
        assert original_text[original_end:] == refreshed_text[refreshed_end:]
        generated_ids = checker._surgical_supplemental_finding_ids(original_text)
        refreshed_generated_ids = checker._surgical_supplemental_finding_ids(refreshed_text)
        assert [text for finding_id, text in original_rows if finding_id not in generated_ids] == [
            text for finding_id, text in refreshed_rows if finding_id not in refreshed_generated_ids
        ]

    def test_raw_transport_drift_decision_date_is_c03a_specific(self) -> None:
        assert checker._raw_transport_drift_descriptor()["decision_date"] == "2026-08-08"
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        mutation = copy.deepcopy(data)
        row = next(
            item
            for item in mutation["supplemental_findings"]
            if item["finding_id"] == checker.RAW_TRANSPORT_DRIFT_FINDING_ID
        )
        row["decision_date"] = checker.DECISION_DATE
        assert (
            "supplemental_decision_date_drift:raw-transport-denominator-drift"
            in checker.validate_register(mutation, live_probes=False, report_parity=False)
        )

    def test_raw_transport_drift_closure_signal_is_executable_c03b_receipt(self) -> None:
        signal = checker._raw_transport_drift_descriptor()["closure_signal"]
        assert "test_direct_authority_transport_requires_typed_purpose_factory" in signal
        assert "exits 0" in signal
        assert "7/5" in signal
        assert "exit nonzero" in signal
        result = subprocess.run(  # noqa: S602 - shell syntax is the checked-in executable receipt under test
            signal,
            shell=True,
            cwd=ATLAS_DIR.parent.parent,
            capture_output=True,
            check=False,
            text=True,
        )
        assert result.returncode == 3, result.stderr
        assert result.stderr == ""
        assert "AttributeError" not in result.stderr

    def test_raw_transport_debt_closure_requires_lint_and_drift_corruption(self) -> None:
        """Require both named C03b test identities to execute and pass."""

        class OwnerPass(unittest.TestCase):
            def test_direct_authority_transport_requires_typed_purpose_factory(self) -> None:
                assert True

        class OwnerFail(unittest.TestCase):
            def test_direct_authority_transport_requires_typed_purpose_factory(self) -> None:
                self.fail("owner corruption")

        class DriftPass(unittest.TestCase):
            def test_raw_transport_drift_row_binds_historical_and_live_census(self) -> None:
                assert True

        class DriftFail(unittest.TestCase):
            def test_raw_transport_drift_row_binds_historical_and_live_census(self) -> None:
                self.fail("drift corruption")

        closure = checker._raw_transport_debt_closure_exit_code
        owner_method = "test_direct_authority_transport_requires_typed_purpose_factory"
        drift_method = "test_raw_transport_drift_row_binds_historical_and_live_census"

        assert closure(None, owner_method, DriftPass, drift_method) == 3
        assert closure(OwnerPass, "missing_owner_method", DriftPass, drift_method) == 3
        assert closure(OwnerPass, owner_method, None, drift_method) == 4
        assert closure(OwnerPass, owner_method, DriftPass, "missing_drift_method") == 4
        assert closure(OwnerFail, owner_method, DriftPass, drift_method) == 1
        # A named drift marker without running its failing method must stay red.
        assert closure(OwnerPass, owner_method, DriftFail, drift_method) == 1
        assert closure(OwnerPass, owner_method, DriftPass, drift_method) == 0

    def test_raw_transport_receipt_schema_requires_id_and_producer_kind(self) -> None:
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        row = next(
            item
            for item in data["supplemental_findings"]
            if item["finding_id"] == checker.RAW_TRANSPORT_DRIFT_FINDING_ID
        )
        mutation = copy.deepcopy(row)
        mutation["finding_kind"] = "baseline_test_debt"
        mutation.pop("capability_states")
        mutation.pop("closure_signal")
        assert checker._schema_errors(
            {**data, "supplemental_findings": [mutation]}, checker.SCHEMA_PATH
        )

    def test_raw_transport_writer_preservation_oracle_rejects_full_reserialization(self) -> None:
        original = REGISTER_PATH.read_text(encoding="utf-8")
        noncanonical = original.replace('{\n  "$schema"', '{\n\t"$schema"', 1)
        noncanonical = noncanonical.replace(
            '      "finding_id": "baseline-lint-quantity-debt",',
            '\t  "finding_id": "baseline-lint-quantity-debt",',
            1,
        )
        noncanonical = noncanonical.replace(
            '  "seeded_negative_lifecycle": [',
            '  \t"seeded_negative_lifecycle": [',
            1,
        )
        refreshed = checker._refresh_supplemental_findings_text(noncanonical)
        assert checker._raw_transport_writer_preservation_errors(noncanonical, refreshed) == []
        full_reserialized = (
            json.dumps(json.loads(noncanonical), indent=2, ensure_ascii=False) + "\n"
        )
        assert checker._raw_transport_writer_preservation_errors(noncanonical, full_reserialized)
        outside_section_mutant = refreshed.replace(
            '\t"seeded_negative_lifecycle": [',
            '  "seeded_negative_lifecycle": [',
            1,
        )
        assert checker._raw_transport_writer_preservation_errors(
            noncanonical, outside_section_mutant
        )


class IntegrateContractDebtTests(unittest.TestCase):
    """Prove the deferred G4 owner contract is typed and corruption-bound."""

    finding_id = "g4-complete-audience-projection-contract"
    integrate_contract: ClassVar[dict[str, object]] = {
        "canonical_projection_id": "policy-design-case-layer3-g4-weakest-boundary",
        "registered_route_posture": "registered_atomically_with_authorization",
        "authorized_audiences": ["EXPERT"],
        "required_permissions": ["mode.analyst"],
        "exact_field_set": [
            "blocker_refs",
            "issue_codes",
            "limitation_refs",
            "produced_by",
            "promotion_scope",
            "promotion_state",
            "status",
            "weakest_boundary_reason",
        ],
        "authoritative_for": [
            "presenting the owner-composed weakest-boundary result and veto "
            "reasons for the current run attempt"
        ],
        "may_not_use_for": [
            "client-side recomposition, averaging, ranking, authorization, "
            "promotion execution, or publication"
        ],
        "provenance_fields": [
            "produced_by.reducer_id",
            "produced_by.reducer_version",
            "produced_by.rule_version",
            "produced_by.vocabulary_status_id",
        ],
        "validator_refs": [
            "tools/quality/validation/check_policy_design_case_layer3_g4_readiness.py"
        ],
        "hash_fields": [
            "produced_by.input_hashes",
            "produced_by.output_hash",
        ],
        "time_semantics": (
            "owner projection supplies an owner as_of or epoch bound to the current "
            "run attempt; filesystem mtime is observation time only"
        ),
        "runtime_novelty_behavior": (
            "novel owner status or projection values fail closed as explicit unrecognized"
        ),
        "executable_owner_side_closure_signal": (
            "uv run python tools/quality/validation/"
            "check_policy_design_case_layer3_g4_readiness.py --repo-root . "
            "--output-format json exits 0 after owner corruptions prove the "
            "canonical projection ID and exact fields, "
            "public_export_bundle_route_registered=true, an implemented "
            "non-reference-only hook, atomic EXPERT mode.analyst denial, "
            "content hashes, owner time, and runtime novelty behavior"
        ),
    }

    @classmethod
    def _row(cls) -> dict[str, object]:
        return {
            "finding_id": cls.finding_id,
            "finding_kind": "integrate_contract_debt",
            "disposition": "rebind_pending",
            "status": "open_debt",
            "owner_slice": "DS5",
            "owner_team": "team-runtime-quality",
            "capability_states": [
                "implemented_but_not_orchestrated",
                "bridge_missing",
                "consumer_missing",
                "surface_missing",
                "semantic_test_missing",
            ],
            "evidence_refs": [
                "architecture/policy_design_case/layer3_g4_weakest_boundary_composition.json",
                "architecture/policy_design_case/layer3_g4_public_export_projection_refs.json",
                "architecture/policy_design_case/layer3_g4_readiness_manifest.json",
                "architecture/generated_artifacts.toml",
            ],
            "integrate_contract": copy.deepcopy(cls.integrate_contract),
            "rationale": (
                "The G4 owner publishes only reduced reference projections; DS5 may not "
                "invent or route the complete eight-field audience projection."
            ),
            "closure_signal": cls.integrate_contract["executable_owner_side_closure_signal"],
            "decision_date": "2026-08-02",
        }

    def test_schema_requires_external_owner_and_complete_integrate_contract(
        self,
    ) -> None:
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        data["supplemental_findings"] = [self._row()]
        assert checker._schema_errors(data, checker.SCHEMA_PATH) == []

        for field in (
            "owner_team",
            "capability_states",
            "closure_signal",
            "integrate_contract",
        ):
            with self.subTest(missing=field):
                mutation = copy.deepcopy(data)
                mutation["supplemental_findings"][0].pop(field)
                assert checker._schema_errors(mutation, checker.SCHEMA_PATH)

        for field in self.integrate_contract:
            with self.subTest(contract_field=field):
                mutation = copy.deepcopy(data)
                mutation["supplemental_findings"][0]["integrate_contract"].pop(field)
                assert checker._schema_errors(mutation, checker.SCHEMA_PATH)

        wrong_owner = copy.deepcopy(data)
        wrong_owner["supplemental_findings"][0]["owner_team"] = "DS5"
        assert checker._schema_errors(wrong_owner, checker.SCHEMA_PATH)

    def test_g4_integrate_debt_is_descriptor_bound_and_corruption_rejected(
        self,
    ) -> None:
        descriptors = checker.INTEGRATE_DEBT_DESCRIPTORS
        assert {self.finding_id} == set(descriptors)
        assert self._row() == checker.GOVERNED_DEBT_DESCRIPTORS[self.finding_id]

        generated = {row["finding_id"]: row for row in checker._supplemental_findings()}
        assert self._row() == generated[self.finding_id]

        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        for field in ("owner_team", "capability_states", "integrate_contract"):
            with self.subTest(field=field):
                mutation = copy.deepcopy(data)
                row = next(
                    item
                    for item in mutation["supplemental_findings"]
                    if item["finding_id"] == self.finding_id
                )
                value = row[field]
                row[field] = list(reversed(value)) if isinstance(value, list) else "drift"
                errors = checker.validate_register(
                    mutation,
                    live_probes=False,
                    report_parity=False,
                )
                assert f"integrate_contract_debt_drift:{self.finding_id}:{field}" in errors


class AuthorityPresentationCensusTests(unittest.TestCase):
    """Prove every finite C01a sink is branded, benign, or typed debt."""

    def test_every_authority_presentation_prop_is_branded_or_typed_debt(
        self,
    ) -> None:
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        scan = checker._authority_presentation_scan()
        rows = checker._authority_presentation_rows(scan)

        assert len(rows) == 35
        assert (
            sum(row.get("authority_sink", {}).get("sink_kind") == "prop_boundary" for row in rows)
            == 9
        )
        assert (
            sum(
                row.get("authority_sink", {}).get("sink_kind") == "direct_badge_group"
                for row in rows
            )
            == 25
        )
        absence = next(
            row
            for row in rows
            if row["finding_id"] == "authority-presentation-badge-evidence-source-freshness"
        )
        assert absence["authority_sink_absence"] == {
            "sink_kind": "direct_badge_group",
            "descriptor_id": "badge-evidence-source-freshness",
            "consumer_count": 0,
            "predicate_provenance": "recomputed",
            "reason": "no_live_consumer_sites",
        }
        assert "authority_sink" not in absence
        assert absence["status"] == "open_debt"
        assert absence["owner_slice"] == "DS8"
        assert absence["capability_states"] == [
            "producer_missing",
            "bridge_missing",
            "consumer_missing",
            "semantic_test_missing",
        ]
        assert checker._authority_presentation_errors(data, live_probes=True, scan=scan) == []

        for field, value in (
            ("consumer_count", 1),
            ("predicate_provenance", "consumer_asserted"),
            ("reason", "placeholder"),
        ):
            with self.subTest(absence_field=field):
                mutation = copy.deepcopy(data)
                stored = next(
                    row
                    for row in mutation["supplemental_findings"]
                    if row["finding_id"] == absence["finding_id"]
                )
                stored["authority_sink_absence"][field] = value
                assert "authority_presentation_debt_drift:" + absence[
                    "finding_id"
                ] + ":authority_sink_absence" in checker._authority_presentation_errors(
                    mutation, live_probes=False, scan=scan
                )
                assert checker._schema_errors(mutation, checker.SCHEMA_PATH)

        both = copy.deepcopy(data)
        stored_absence = next(
            row
            for row in both["supplemental_findings"]
            if row["finding_id"] == absence["finding_id"]
        )
        stored_absence["authority_sink"] = copy.deepcopy(
            next(
                row["authority_sink"]
                for row in rows
                if "authority_sink" in row
                and row["authority_sink"]["sink_kind"] == "direct_badge_group"
            )
        )
        assert checker._schema_errors(both, checker.SCHEMA_PATH)

    def test_authority_debt_corruptions_fail_closed(self) -> None:
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        finding_id = "authority-presentation-prop-control-approval-readiness"
        corruptions = {}

        missing = copy.deepcopy(data)
        missing["supplemental_findings"] = [
            row for row in missing["supplemental_findings"] if row["finding_id"] != finding_id
        ]
        corruptions["finding_id"] = missing

        for field in ("owner_slice", "capability_states", "closure_signal"):
            mutation = copy.deepcopy(data)
            row = next(
                item
                for item in mutation["supplemental_findings"]
                if item["finding_id"] == finding_id
            )
            row.pop(field)
            corruptions[field] = mutation

        moved = copy.deepcopy(data)
        row = next(
            item for item in moved["supplemental_findings"] if item["finding_id"] == finding_id
        )
        row["authority_sink"]["consumer_sites"][0]["site_sha256"] = "sha256:" + "0" * 64
        corruptions["authority_sink"] = moved

        navigation_only_move = copy.deepcopy(data)
        row = next(
            item
            for item in navigation_only_move["supplemental_findings"]
            if item["finding_id"] == finding_id
        )
        row["authority_sink"]["consumer_sites"][0]["line"] += 1
        assert checker._authority_presentation_errors(navigation_only_move, live_probes=False) == []

        navigation_only_reorder = copy.deepcopy(data)
        row = next(
            item
            for item in navigation_only_reorder["supplemental_findings"]
            if item["finding_id"] == "authority-presentation-badge-compound-decision-grade"
        )
        row["authority_sink"]["consumer_sites"].reverse()
        for receipt in row["authority_sink"]["consumer_sites"]:
            receipt["line"] += 100
        assert (
            checker._authority_presentation_errors(navigation_only_reorder, live_probes=False) == []
        )

        for field, mutation in corruptions.items():
            with self.subTest(field=field):
                errors = checker._authority_presentation_errors(mutation, live_probes=False)
                assert f"authority_presentation_debt_drift:{finding_id}:{field}" in errors

    def test_ds11_trust_presentation_writer_is_exact_idempotent_and_forgery_closed(
        self,
    ) -> None:
        """C04 may replace only its two pinned preimages with semantic receipts."""
        opening = _register_text_at("52182fe26")
        scan = checker._authority_presentation_scan()
        assert checker._ds11_trust_presentation_semantic_errors(scan) == []

        candidate = checker._ds11_trust_presentation_transition_text(
            opening,
            scan=scan,
        )
        assert opening != candidate
        assert candidate == checker._ds11_trust_presentation_transition_text(candidate, scan=scan)
        assert checker._ds11_trust_presentation_preservation_errors(opening, candidate) == []
        opening_report = _git_text(
            "52182fe26",
            "docs/reference/frontend/atlas-frontend-disposition-register.md",
        )
        candidate_report = checker._ds11_trust_presentation_report_transition_text(
            opening_report,
            opening_register_text=opening,
            candidate_register_text=candidate,
        )
        assert opening_report != candidate_report
        assert candidate_report == checker._ds11_trust_presentation_report_transition_text(
            candidate_report, opening_register_text=opening, candidate_register_text=candidate
        )
        candidate_data = json.loads(candidate)
        target_rows = {
            row["finding_id"]: row
            for row in candidate_data["supplemental_findings"]
            if row["finding_id"] in checker.DS11_TRUST_PRESENTATION_FINDING_IDS
        }
        assert set(checker.DS11_TRUST_PRESENTATION_FINDING_IDS) == set(target_rows)
        assert all(row["status"] == "repaired" for row in target_rows.values())
        assert (
            checker._ds11_trust_presentation_candidate_errors(candidate_data, report_parity=False)
            == []
        )
        forged_target = copy.deepcopy(candidate_data)
        forged_target_row = next(
            row
            for row in forged_target["supplemental_findings"]
            if row["finding_id"] == sorted(checker.DS11_TRUST_PRESENTATION_FINDING_IDS)[0]
        )
        forged_target_row["status"] = "open_debt"
        assert checker._ds11_trust_presentation_candidate_errors(
            forged_target,
            report_parity=False,
        )

        def replace_target(text: str, finding_id: str, replacement: dict[str, object]) -> str:
            _start, _end, spans = checker._supplemental_section_spans(text)
            start, end = next(
                (start, end) for candidate_id, start, end in spans if candidate_id == finding_id
            )
            return (
                text[:start] + checker._render_supplemental_finding(replacement) + text[end + 1 :]
            )

        opening_rows = {
            row["finding_id"]: row
            for row in json.loads(opening)["supplemental_findings"]
            if row["finding_id"] in checker.DS11_TRUST_PRESENTATION_FINDING_IDS
        }
        current = REGISTER_PATH.read_text(encoding="utf-8")
        current_predecessor = current
        for finding_id, opening_row in opening_rows.items():
            current_predecessor = replace_target(
                current_predecessor,
                finding_id,
                opening_row,
            )
        current_candidate = checker._ds11_trust_presentation_transition_text(
            current_predecessor,
            scan=scan,
        )
        assert current == current_candidate
        assert (
            checker._ds11_trust_presentation_candidate_errors(
                json.loads(current_candidate), report_parity=False
            )
            == []
        )

        target_id = sorted(checker.DS11_TRUST_PRESENTATION_FINDING_IDS)[0]
        with pytest.raises(ValueError, match="target cardinality"):
            checker._ds11_trust_presentation_transition_text(
                checker._remove_supplemental_finding_text(opening, target_id),
                scan=scan,
            )

        _start, array_end, spans = checker._supplemental_section_spans(opening)
        target_start, target_end = next(
            (start, end) for candidate_id, start, end in spans if candidate_id == target_id
        )
        duplicated = (
            opening[:array_end]
            + ",\n    "
            + opening[target_start : target_end + 1]
            + opening[array_end:]
        )
        with pytest.raises(ValueError, match="target cardinality"):
            checker._ds11_trust_presentation_transition_text(duplicated, scan=scan)

        opening_data = json.loads(opening)
        restamped = copy.deepcopy(
            next(
                row
                for row in opening_data["supplemental_findings"]
                if row["finding_id"] == target_id
            )
        )
        restamped["decision_date"] = "2026-08-27"
        with pytest.raises(ValueError, match="predecessor restamp"):
            checker._ds11_trust_presentation_transition_text(
                replace_target(opening, target_id, restamped),
                scan=scan,
            )

        with pytest.raises(ValueError, match="predecessor restamp"):
            checker._ds11_trust_presentation_transition_text(
                replace_target(opening, target_id, target_rows[target_id]),
                scan=scan,
            )

        report_target = sorted(checker.DS11_TRUST_PRESENTATION_FINDING_IDS)[0]
        report_start, report_end, report_row = checker._ds11_trust_presentation_report_row_span(
            opening_report,
            report_target,
        )
        forged_report = (
            opening_report[:report_start]
            + report_row.replace("`open_debt`", "`repaired`", 1)
            + opening_report[report_end:]
        )
        with pytest.raises(ValueError, match="report transition rejected:predecessor"):
            checker._ds11_trust_presentation_report_transition_text(
                forged_report,
                opening_register_text=opening,
                candidate_register_text=candidate,
            )

        _candidate_start, _candidate_end, candidate_spans = checker._supplemental_section_spans(
            candidate
        )
        peer_start, peer_end = next(
            (start, end)
            for finding_id, start, end in candidate_spans
            if finding_id not in checker.DS11_TRUST_PRESENTATION_FINDING_IDS
        )
        peer_mutated = (
            candidate[:peer_start]
            + candidate[peer_start : peer_end + 1].replace('"rationale":', '"rationale" :', 1)
            + candidate[peer_end + 1 :]
        )
        assert checker._ds11_trust_presentation_preservation_errors(candidate, peer_mutated) == [
            "ds11_trust_presentation_peer_drift"
        ]

        forged_peer = copy.deepcopy(candidate_data)
        peer_row = next(
            row
            for row in forged_peer["supplemental_findings"]
            if row["finding_id"] == "authority-presentation-prop-control-approval-readiness"
        )
        peer_row["status"] = "repaired"
        peer_row.pop("capability_states")
        peer_row.pop("closure_signal")
        schema_errors = checker._schema_errors(forged_peer, checker.SCHEMA_PATH)
        assert any("prop-control-approval-readiness" in error for error in schema_errors), (
            schema_errors
        )

    def test_ds11_trust_presentation_semantics_bind_exact_mechanism_paths(
        self,
    ) -> None:
        """The governed writer must consume the scanner's complete C04 path set."""
        scan = checker._authority_presentation_scan()
        production_paths = {
            row["path"]
            for row in scan["authorityPathFiles"]
            if checker._ds11_is_production_dashboard_source(row["path"])
        }
        assert set(checker.DS11_C04_MECHANISM_PATHS) == production_paths
        production_calls = [
            row
            for row in scan["authorityIssuerFacts"]["directCalls"]
            if checker._ds11_is_production_dashboard_source(str(row["path"]))
        ]
        assert Counter(checker.DS11_C04_ISSUER_CALLERS) == Counter(
            str(row["path"]) for row in production_calls
        )

        missing = copy.deepcopy(scan)
        missing["authorityPathFiles"] = missing["authorityPathFiles"][1:]
        assert (
            "ds11_trust_presentation_mechanism_path_drift"
            in checker._ds11_trust_presentation_semantic_errors(missing)
        )

    def test_ds11_trust_presentation_scanner_rejects_indirect_issuer_access(
        self,
    ) -> None:
        """Compiler census must expose module and alias bypasses to the writer."""
        source_path = "apps/runtime-dashboard/src/shared/ui/ProvenanceStrip.tsx"
        source = (checker.REPO_ROOT / source_path).read_text(encoding="utf-8")
        source += """
import * as ds11NamespaceProbe from "./trust-view/trust-glyphs";
export {
  issueTrustPresentation as ds11ReexportProbe,
} from "./trust-view/trust-glyphs";
export { issueTrustPresentation as ds11LocalReexportProbe };
void import("./trust-view/trust-glyphs").then((module) =>
  module.issueTrustPresentation(null),
);
const ds11RequireProbe = require("./trust-view/trust-glyphs");
ds11RequireProbe.issueTrustPresentation(null);
const ds11AliasProbe = issueTrustPresentation;
ds11AliasProbe(null);
const { issueTrustPresentation: ds11DestructuredProbe } = ds11NamespaceProbe;
ds11DestructuredProbe(null);
ds11NamespaceProbe.issueTrustPresentation(null);
(0, issueTrustPresentation)(null);
issueTrustPresentation.call(null, null);
Reflect.apply(issueTrustPresentation, null, [null]);
Promise.resolve(null).then(issueTrustPresentation);
const ds11StoredIssuerProbe = [issueTrustPresentation];
void ds11StoredIssuerProbe;
"""
        request = {
            "authorityPathDescriptors": (checker._ds11_trust_presentation_path_descriptors()),
            "authorityPropDescriptors": checker._authority_prop_descriptors(),
            "authorityIssuerCallerPaths": checker.DS11_C04_ISSUER_CALLERS,
            "includeDashboardProgramRoots": True,
            "sourceOverrides": {source_path: source},
        }
        scan = checker.status_checker._scan_json(
            json.dumps(request, sort_keys=True, separators=(",", ":"))
        )
        accesses = [
            row
            for row in scan["authorityIssuerFacts"]["moduleAccesses"]
            if row["path"] == source_path
        ]

        assert {
            "alias",
            "dynamic_import",
            "namespace_import",
            "reexport",
            "require",
            "value_reference",
        } == {row["kind"] for row in accesses}
        assert sum(row["kind"] == "reexport" for row in accesses) == 2
        assert (
            "ds11_trust_presentation_unsafe_module_access"
            in checker._ds11_trust_presentation_semantic_errors(scan)
        )

    def test_ds11_trust_presentation_rejects_extra_direct_call_in_owned_path(
        self,
    ) -> None:
        """An eighth mechanism path cannot hide a fifth production issuer call."""
        source_path = "apps/runtime-dashboard/src/shared/ui/trust-view/DisputeBadge.tsx"
        source = (checker.REPO_ROOT / source_path).read_text(encoding="utf-8")
        source += """
import { issueTrustPresentation } from "./trust-glyphs";
void (issueTrustPresentation)(null);
"""
        request = {
            "authorityPathDescriptors": (checker._ds11_trust_presentation_path_descriptors()),
            "authorityPropDescriptors": checker._authority_prop_descriptors(),
            "authorityIssuerCallerPaths": checker.DS11_C04_ISSUER_CALLERS,
            "includeDashboardProgramRoots": True,
            "sourceOverrides": {source_path: source},
        }
        scan = checker.status_checker._scan_json(
            json.dumps(request, sort_keys=True, separators=(",", ":"))
        )

        assert (
            sum(row["path"] == source_path for row in scan["authorityIssuerFacts"]["directCalls"])
            == 1
        )
        assert (
            "ds11_trust_presentation_issuer_caller_drift"
            in checker._ds11_trust_presentation_semantic_errors(scan)
        )

    def test_ds11_trust_presentation_rejects_every_runtime_module_acquisition(
        self,
    ) -> None:
        """Every runtime acquisition form must enter the unsafe census."""
        source_path = "apps/runtime-dashboard/src/shared/ui/trust-view/index.ts"
        source = (checker.REPO_ROOT / source_path).read_text(encoding="utf-8")
        source += """
export * as ds11IssuerNamespaceExport from "./trust-glyphs";
export * from "./trust-glyphs";
export { issueTrustPresentation as ds11IssuerReexport } from "./trust-glyphs";
export { default as ds11IssuerDefaultReexport } from "./trust-glyphs";
import * as ds11IssuerNamespaceImport from "./trust-glyphs";
import ds11IssuerDefaultImport from "./trust-glyphs";
import { issueTrustPresentation } from "./trust-glyphs";
import { issueTrustPresentation as ds11IssuerNamedAlias } from "./trust-glyphs";
import "./trust-glyphs";
import ds11IssuerEquals = require("./trust-glyphs");
void import("./trust-glyphs");
void require("./trust-glyphs");
"""
        request = {
            "authorityPathDescriptors": (checker._ds11_trust_presentation_path_descriptors()),
            "authorityPropDescriptors": checker._authority_prop_descriptors(),
            "authorityIssuerCallerPaths": checker.DS11_C04_ISSUER_CALLERS,
            "includeDashboardProgramRoots": True,
            "sourceOverrides": {source_path: source},
        }
        scan = checker.status_checker._scan_json(
            json.dumps(request, sort_keys=True, separators=(",", ":"))
        )

        assert Counter(
            {
                "alias": 1,
                "default_import": 1,
                "dynamic_import": 1,
                "import_equals": 1,
                "named_import": 1,
                "namespace_import": 1,
                "reexport": 4,
                "require": 1,
                "side_effect_import": 1,
            }
        ) == Counter(
            row["kind"]
            for row in scan["authorityIssuerFacts"]["moduleAccesses"]
            if row["path"] == source_path
        )

    def test_ds11_trust_presentation_admits_erased_type_only_module_forms(
        self,
    ) -> None:
        """Explicitly erased imports and exports are not runtime acquisitions."""
        source_path = "apps/runtime-dashboard/src/shared/ui/trust-view/index.ts"
        source = (checker.REPO_ROOT / source_path).read_text(encoding="utf-8")
        source += """
import type DS11TrustDefault from "./trust-glyphs";
import type { TrustPresentation } from "./trust-glyphs";
import type * as DS11TrustTypes from "./trust-glyphs";
import { type TrustPresentationData } from "./trust-glyphs";
export type * from "./trust-glyphs";
export type * as DS11TrustTypeNamespace from "./trust-glyphs";
export type { TrustPresentation } from "./trust-glyphs";
export { type TrustPresentationData } from "./trust-glyphs";
import type DS11TrustEquals = require("./trust-glyphs");
"""
        request = {
            "authorityPathDescriptors": (checker._ds11_trust_presentation_path_descriptors()),
            "authorityPropDescriptors": checker._authority_prop_descriptors(),
            "authorityIssuerCallerPaths": checker.DS11_C04_ISSUER_CALLERS,
            "includeDashboardProgramRoots": True,
            "sourceOverrides": {source_path: source},
        }
        scan = checker.status_checker._scan_json(
            json.dumps(request, sort_keys=True, separators=(",", ":"))
        )

        assert [
            row
            for row in scan["authorityIssuerFacts"]["moduleAccesses"]
            if row["path"] == source_path
        ] == []

    def test_ds11_trust_presentation_issuer_receipt_is_content_bound(
        self,
    ) -> None:
        """Issuer-marker preservation cannot keep repaired rows admitted."""
        scan = checker._authority_presentation_scan()
        issuer_module = next(
            row
            for row in scan["authorityIssuerFacts"]["modules"]
            if row["path"] == checker.DS11_TRUST_GLYPHS_PATH
        )
        issuer_ref = (
            f"{checker.DS11_TRUST_GLYPHS_PATH}#content-sha256={issuer_module['sourceSha256']}"
        )
        expected_rows = checker._ds11_trust_presentation_rows(scan)
        assert all(issuer_ref in row["evidence_refs"] for row in expected_rows)

        e3df_register = _git_text(
            "e3df33744",
            "architecture/atlas_surfaces/frontend-disposition-register.json",
        )
        candidate = checker._ds11_trust_presentation_transition_text(
            e3df_register,
            scan=scan,
        )
        assert e3df_register != candidate
        assert candidate == checker._ds11_trust_presentation_transition_text(candidate, scan=scan)

        source = (checker.REPO_ROOT / checker.DS11_TRUST_GLYPHS_PATH).read_text(encoding="utf-8")
        request = {
            "authorityPathDescriptors": (checker._ds11_trust_presentation_path_descriptors()),
            "authorityPropDescriptors": checker._authority_prop_descriptors(),
            "authorityIssuerCallerPaths": checker.DS11_C04_ISSUER_CALLERS,
            "includeDashboardProgramRoots": True,
            "sourceOverrides": {
                checker.DS11_TRUST_GLYPHS_PATH: (
                    source + "\n// marker-preserving source-binding mutation\n"
                )
            },
        }
        mutated_scan = checker.status_checker._scan_json(
            json.dumps(request, sort_keys=True, separators=(",", ":"))
        )
        mutated_module = next(
            row
            for row in mutated_scan["authorityIssuerFacts"]["modules"]
            if row["path"] == checker.DS11_TRUST_GLYPHS_PATH
        )
        complete_mutated_scan = copy.deepcopy(scan)
        complete_mutated_scan["authorityIssuerFacts"]["modules"] = [mutated_module]
        errors: list[str] = []
        checker._validate_ds11_trust_presentation_transition_findings(
            json.loads(candidate),
            errors,
            scan=complete_mutated_scan,
        )

        assert {
            "ds11_trust_presentation_transition_drift:" + finding_id
            for finding_id in checker.DS11_TRUST_PRESENTATION_FINDING_IDS
        } == set(errors)

    def test_semantic_copy_debt_uses_simple_panel_only_closure_signal(self) -> None:
        finding_id = "semantic-copy-issuer-panel-consumer-deferral"
        descriptor = checker.PRODUCER_BINDING_DEBT_DESCRIPTORS[finding_id]
        row = next(
            item for item in checker._supplemental_findings() if item["finding_id"] == finding_id
        )
        assert row == {
            "finding_id": finding_id,
            **descriptor,
            "decision_date": checker.DECISION_DATE,
        }
        closure = str(descriptor["closure_signal"])
        test_ids = [part for part in closure.split() if ".test_" in part]
        assert len(test_ids) == 1
        assert "python3 -c" not in closure
        assert "helper" not in closure
        assert "RunExplainabilityPanel" in closure
        assert "issuer declaration" not in closure

    def test_authority_census_rejects_unclassified_and_reclassified_badges(
        self,
    ) -> None:
        scan = checker._authority_presentation_scan()
        classifications = copy.deepcopy(checker.AUTHORITY_BADGE_CLASSIFICATIONS)
        debt_location = next(
            location
            for location, classification in classifications.items()
            if classification.startswith("debt:")
        )
        classifications[debt_location] = "benign:interaction_state"
        errors = checker._badge_classification_errors(scan, classifications)
        assert any(error.startswith("authority_badge_reclassification:") for error in errors), (
            errors
        )

    def test_authority_configuration_keys_are_c21a_identities(self) -> None:
        """Finite Badge/prop classification keys must not encode navigation lines."""
        assert checker.AUTHORITY_BADGE_CLASSIFICATIONS
        assert checker.AUTHORITY_PROP_IDENTITY_CLASSIFICATIONS
        for identity in [
            *checker.AUTHORITY_BADGE_CLASSIFICATIONS,
            *checker.AUTHORITY_PROP_IDENTITY_CLASSIFICATIONS,
        ]:
            assert re.search(r"^[a-f0-9]{64}$", identity)

    def test_authority_identity_denominators_preserve_shared_prop_declaration(self) -> None:
        """P35: the one shared DecisionCard declaration is multiplicity, not overwrite."""
        scan = checker._authority_presentation_scan()
        badge = checker.AUTHORITY_BADGE_CLASSIFICATIONS
        prop = checker.AUTHORITY_PROP_IDENTITY_CLASSIFICATIONS
        prop_records = [record for records in prop.values() for record in records]
        assert len(badge) == 190
        assert len(set(badge)) == 190
        assert len(prop_records) == 73
        assert len(prop) == 72
        shared = [records for records in prop.values() if len(records) == 2]
        assert [
            sorted(records, key=lambda record: record["descriptor_id"]) for records in shared
        ] == [
            [
                {
                    "descriptor_id": "prop-decision-card-confidence",
                    "classification": "debt",
                    "role": "component_declaration",
                },
                {
                    "descriptor_id": "prop-decision-card-verdict",
                    "classification": "debt",
                    "role": "component_declaration",
                },
            ]
        ]

        classifications = copy.deepcopy(checker.AUTHORITY_BADGE_CLASSIFICATIONS)
        classifications.pop(next(iter(classifications)))
        errors = checker._badge_classification_errors(scan, classifications)
        assert any(error.startswith("authority_badge_unclassified:") for error in errors), errors

        fingerprint_drift = copy.deepcopy(scan)
        site = fingerprint_drift["badgeSites"][0]
        site["siteSha256"] = "sha256:" + "0" * 64
        errors = checker._badge_classification_errors(fingerprint_drift)
        assert any(error.startswith("authority_badge_partition_hash_drift:") for error in errors), (
            errors
        )

        prop_fingerprint_drift = copy.deepcopy(scan)
        benign_prop_id = next(
            descriptor_id
            for descriptor_id, spec in checker.AUTHORITY_PROP_CLASSIFICATIONS.items()
            if spec["classification"].startswith("benign:")
        )
        prop_fact = next(
            item
            for item in prop_fingerprint_drift["authorityPropCensus"]
            if item["descriptorId"] == benign_prop_id
        )
        prop_fact["propDeclarationSha256"] = "sha256:" + "0" * 64
        errors = checker._authority_prop_classification_errors(prop_fingerprint_drift)
        assert any(error.startswith("authority_prop_partition_hash_drift:") for error in errors), (
            errors
        )

    def test_cycle_board_strangle_reanchors_authority_presentations(self) -> None:
        """The live Cycle Board replaces, rather than preserves, the retired panel sinks."""
        scan = checker._authority_presentation_scan()
        sites = scan["badgeSites"]
        encoded_by_location = checker._authority_badge_live_identity_by_location(sites)
        identity_rows = [
            checker._typescript_reference_identity_record(identity)
            for identity in encoded_by_location.values()
        ]
        key_by_location = dict(
            zip(
                encoded_by_location,
                checker._typescript_reference_hybrid_keys(identity_rows),
                strict=True,
            )
        )
        cycle_board_path = "apps/runtime-dashboard/src/features/runs/components/CycleBoard.tsx"
        expected = {
            (cycle_board_path, 88): "debt:badge-governed-projection-availability",
            (cycle_board_path, 146): "benign:opaque_metadata_or_taxonomy",
            (cycle_board_path, 521): "debt:badge-governed-projection-availability",
        }
        assert expected == {
            location: checker.AUTHORITY_BADGE_CLASSIFICATIONS[key_by_location[location]]
            for location in expected
        }
        assert not any(str(site["path"]).endswith("/RunExplainabilityPanel.tsx") for site in sites)
        grouped = checker._authority_badge_sites_by_debt_group(scan)
        assert [(cycle_board_path, 88), (cycle_board_path, 521)] == sorted(
            (str(site["path"]), int(site["line"]))
            for site in grouped["badge-governed-projection-availability"]
        )

        props = {str(fact["descriptorId"]): fact for fact in scan["authorityPropCensus"]}
        assert "prop-time-semantics-freshness" not in props
        assert [(cycle_board_path, 525)] == [
            (str(site["path"]), int(site["line"]))
            for site in props["prop-data-freshness"]["consumerSites"]
        ]
        assert len(props["prop-authority-badge-presentation"]["consumerSites"]) == 3
        assert len(props["prop-envelope-authority-purpose"]["consumerSites"]) == 1

    def test_new_direct_badge_site_is_unclassified_until_adjudicated(self) -> None:
        probe_path = (
            "apps/runtime-dashboard/src/shared/lib/domain/unclassifiedAuthorityBadgeProbe.tsx"
        )
        probe_source = (
            'import { Badge } from "@polisyos/atlas-ui";\n'
            'export const Probe = () => <Badge kind="ok">ready</Badge>;\n'
        )
        scan = checker.status_checker._scan(
            {probe_path: probe_source},
            authority_prop_descriptors=checker._authority_prop_descriptors(),
        )
        target_path = checker.REPO_ROOT / probe_path
        original_read_text = Path.read_text

        def read_text_override(path: Path, *args: object, **kwargs: object) -> str:
            if path == target_path:
                return probe_source
            return original_read_text(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", new=read_text_override):
            errors = checker._badge_classification_errors(scan)
        assert any(
            error.startswith(f"authority_badge_unclassified:{probe_path}:") for error in errors
        ), errors

    def test_c01a_dates_and_writer_preserve_accepted_history(self) -> None:
        finding_ids = set(checker.AUTHORITY_PRESENTATION_DEBT_SPECS)
        predecessor_text = _register_text_at("24e66b44ce930c6c85b71af742a9941a3a334bb4")
        self.assertTrue(finding_ids)  # noqa: PT009
        self.assertTrue(  # noqa: PT009
            finding_ids.isdisjoint(_supplemental_rows(predecessor_text))
        )
        original_text = _without_supplemental_rows(
            REGISTER_PATH.read_text(encoding="utf-8"), finding_ids
        )
        self.assertTrue(  # noqa: PT009
            finding_ids.isdisjoint(_supplemental_rows(original_text))
        )
        refreshed = checker._refresh_supplemental_findings_text(original_text)
        self.assertEqual(  # noqa: PT009
            finding_ids,
            finding_ids & set(_supplemental_rows(refreshed)),
        )
        assert refreshed == checker._refresh_supplemental_findings_text(refreshed)
        before = json.loads(original_text)
        after = json.loads(refreshed)
        new_ids = checker._surgical_supplemental_finding_ids(original_text)
        refreshed_new_ids = checker._surgical_supplemental_finding_ids(refreshed)

        assert {
            row["finding_id"]: row["decision_date"]
            for row in before["supplemental_findings"]
            if row["finding_id"] not in new_ids
        } == {
            row["finding_id"]: row["decision_date"]
            for row in after["supplemental_findings"]
            if row["finding_id"] not in refreshed_new_ids
        }
        assert dict(
            Counter(
                row["decision_date"]
                for row in after["supplemental_findings"]
                if row["finding_id"] in checker.AUTHORITY_PRESENTATION_DEBT_SPECS
            )
        ) == {"2026-08-02": 30, "2026-08-24": 5}

    def test_writer_removes_only_retired_authority_presentation_rows(self) -> None:
        original_text = REGISTER_PATH.read_text(encoding="utf-8")
        _start, _end, original_rows = checker._supplemental_section(original_text)
        refresh_owned_ids = checker._surgical_supplemental_finding_ids(original_text)
        accepted_rows = [
            (finding_id, row_text)
            for finding_id, row_text in original_rows
            if finding_id not in refresh_owned_ids
        ]
        assert accepted_rows

        source_row = next(
            json.loads(row_text)
            for _finding_id, row_text in original_rows
            if json.loads(row_text).get("finding_kind") == "authority_presentation_debt"
        )
        retired_id = "authority-presentation-retired-writer-probe"
        retired_row = copy.deepcopy(source_row)
        retired_row["finding_id"] = retired_id
        _array_start, _array_end, spans = checker._supplemental_section_spans(original_text)
        insertion_at = spans[-1][2] + 1
        with_retired_row = (
            original_text[:insertion_at]
            + ",\n    "
            + checker._render_supplemental_finding(retired_row)
            + original_text[insertion_at:]
        )
        assert retired_id in checker._surgical_supplemental_finding_ids(with_retired_row)

        refreshed = checker._refresh_supplemental_findings_text(with_retired_row)
        assert original_text == refreshed
        assert refreshed == checker._refresh_supplemental_findings_text(refreshed)
        _refreshed_start, _refreshed_end, refreshed_rows = checker._supplemental_section(refreshed)
        refreshed_rows_by_id = dict(refreshed_rows)
        assert retired_id not in refreshed_rows_by_id
        assert accepted_rows == [
            (finding_id, refreshed_rows_by_id[finding_id])
            for finding_id, _row_text in accepted_rows
        ]

    def test_duplicate_ids_and_decision_date_rewrites_fail_closed(self) -> None:
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))

        duplicate = copy.deepcopy(data)
        duplicate["supplemental_findings"].append(
            copy.deepcopy(duplicate["supplemental_findings"][0])
        )
        assert "duplicate_supplemental_finding_id" in checker.validate_register(
            duplicate, live_probes=False, schema=False, report_parity=False
        )

        old_row = copy.deepcopy(data)
        old_id = old_row["supplemental_findings"][0]["finding_id"]
        old_row["supplemental_findings"][0]["decision_date"] = "2026-08-02"
        assert f"supplemental_decision_date_drift:{old_id}" in checker.validate_register(
            old_row, live_probes=False, schema=False, report_parity=False
        )

        authority = copy.deepcopy(data)
        authority_row = next(
            row
            for row in authority["supplemental_findings"]
            if row["finding_kind"] == "authority_presentation_debt"
        )
        authority_row["decision_date"] = "2026-07-17"
        assert "supplemental_decision_date_drift:" + authority_row[
            "finding_id"
        ] in checker.validate_register(
            authority, live_probes=False, schema=False, report_parity=False
        )


class TypeScriptReferenceIdentityTests(unittest.TestCase):
    """Exercise stable TypeScript reference identities through the real parser."""

    _SOURCE_PATH = "apps/runtime-dashboard/src/features/example/reference.ts"

    def _identity(self, source: str) -> dict[str, str]:
        return checker._typescript_reference_identity(
            {self._SOURCE_PATH: source},
            source_path=self._SOURCE_PATH,
            role="exported_declaration",
            discriminator="publishDecision",
        )

    def test_formatting_and_line_move_preserve_exact_encoded_identity(self) -> None:
        original = """export async function publishDecision(input: string) {
  const label = "decision";
  return `${label}:${input.trim()}`;
}
"""
        moved_and_reformatted = """

// Navigation changed; the declaration did not.
export async function publishDecision( input:string )
{ const label = 'decision'
  return `${label}:${input.trim()}` }
"""

        assert (
            self._identity(original)["encoded_identity"]
            == self._identity(moved_and_reformatted)["encoded_identity"]
        )

    def test_symbol_rename_emits_named_binding_missing_or_renamed_code(self) -> None:
        reference = self._identity(
            "export async function publishDecision(input: string) { return input; }\n"
        )
        renamed_source = "export async function publishRenamed(input: string) { return input; }\n"

        assert (
            "typescript_reference_binding_missing_or_renamed"
            in checker._validate_typescript_reference_identity(
                reference, {self._SOURCE_PATH: renamed_source}
            )
        )

    def test_construct_rewrite_emits_named_content_drift_code(self) -> None:
        reference = self._identity(
            "export async function publishDecision(input: string) { return input; }\n"
        )
        rewritten_source = (
            "export async function publishDecision(input: string) { return input.toUpperCase(); }\n"
        )

        assert (
            "typescript_reference_content_drift"
            in checker._validate_typescript_reference_identity(
                reference, {self._SOURCE_PATH: rewritten_source}
            )
        )

    def test_import_binding_uses_the_canonical_import_construct(self) -> None:
        source = 'import { components } from "@/api/types";\nexport { components };\n'
        reference = checker._typescript_reference_identity(
            {self._SOURCE_PATH: source},
            source_path=self._SOURCE_PATH,
            role="import_binding",
            discriminator="components",
        )

        assert (
            checker._validate_typescript_reference_identity(reference, {self._SOURCE_PATH: source})
            == []
        )
        assert reference["encoded_identity"].startswith(self._SOURCE_PATH + "#ts-identity=")
        _path, _separator, encoded_payload = reference["encoded_identity"].partition(
            "#ts-identity="
        )
        payload = json.loads(
            base64.urlsafe_b64decode(encoded_payload + "=" * (-len(encoded_payload) % 4))
        )
        assert any(
            "apps/runtime-dashboard/src/api/types.ts" in chain_entry
            for chain_entry in payload["declaration_chain"]
        ), payload
        assert "resolved:components" in payload["declaration_chain"]
        assert (
            "declaration:apps/runtime-dashboard/src/api/types.ts:InterfaceDeclaration"
            in payload["declaration_chain"]
        )

    def test_import_binding_fails_closed_when_the_target_export_is_renamed(self) -> None:
        source_path = "apps/runtime-dashboard/src/features/example/reference.ts"
        target_path = "apps/runtime-dashboard/src/features/example/target.ts"
        source = 'import { published } from "./target";\nexport { published };\n'
        reference = checker._typescript_reference_identity(
            {source_path: source, target_path: "export const published = 1;\n"},
            source_path=source_path,
            role="import_binding",
            discriminator="published",
        )

        assert (
            "typescript_reference_binding_missing_or_renamed"
            in checker._validate_typescript_reference_identity(
                reference, {source_path: source, target_path: "export const renamed = 1;\n"}
            )
        )

    def test_jsx_opening_and_attribute_selectors_preserve_role_specific_identity(self) -> None:
        source_path = self._SOURCE_PATH.removesuffix(".ts") + ".tsx"
        source = """export function Surface() {
  return <Badge tone=\"warning\" label=\"Attention\" />;
}
"""
        opening = checker._typescript_reference_identity(
            {source_path: source},
            source_path=source_path,
            role="jsx_opening",
            discriminator="Badge",
        )
        attribute = checker._typescript_reference_identity(
            {source_path: source},
            source_path=source_path,
            role="jsx_attribute",
            discriminator="tone",
        )

        assert checker._validate_typescript_reference_identity(opening, {source_path: source}) == []
        assert (
            checker._validate_typescript_reference_identity(attribute, {source_path: source}) == []
        )

    def test_unique_content_relocates_after_a_navigation_selected_sibling_is_removed(self) -> None:
        source_path = self._SOURCE_PATH.removesuffix(".ts") + ".tsx"
        source = """export function Surface() {
  return <>
    <Badge tone=\"neutral\" />
    <Badge tone=\"warning\" />
  </>;
}
"""
        reference = checker._typescript_reference_identity(
            {source_path: source},
            source_path=source_path,
            role="jsx_opening",
            discriminator="Badge",
            navigation_hint=4,
        )
        moved = """\nexport function Surface() {
  return <>
    <Badge tone=\"warning\" />
  </>;
}
"""

        assert (
            checker._validate_typescript_reference_identity(reference, {source_path: moved}) == []
        )
        assert "navigation_hint" not in reference["encoded_identity"]

    def test_duplicate_canonical_candidates_are_ambiguous_after_relocation(self) -> None:
        source_path = self._SOURCE_PATH.removesuffix(".ts") + ".tsx"
        one_badge = 'export function Surface() { return <Badge tone="warning" />; }\n'
        duplicated_badges = """export function Surface() {
  return <><Badge tone=\"warning\" /><Badge tone=\"warning\" /></>;
}
"""
        reference = checker._typescript_reference_identity(
            {source_path: one_badge},
            source_path=source_path,
            role="jsx_opening",
            discriminator="Badge",
        )

        assert checker._validate_typescript_reference_identity(
            reference, {source_path: duplicated_badges}
        ) == ["typescript_reference_binding_ambiguous"]

    def test_unique_bound_content_relocates_past_a_distinct_sibling(self) -> None:
        source_path = self._SOURCE_PATH.removesuffix(".ts") + ".tsx"
        one_badge = 'export function Surface() { return <Badge tone="warning" />; }\n'
        second_distinct_badge = """export function Surface() {
  return <><Badge tone=\"warning\" /><Badge tone=\"neutral\" /></>;
}
"""
        reference = checker._typescript_reference_identity(
            {source_path: one_badge},
            source_path=source_path,
            role="jsx_opening",
            discriminator="Badge",
        )

        assert (
            checker._validate_typescript_reference_identity(
                reference, {source_path: second_distinct_badge}
            )
            == []
        )

    def test_unknown_identity_payload_version_fails_closed(self) -> None:
        source = "export async function publishDecision(input: string) { return input; }\n"
        reference = self._identity(source)
        source_path, _, encoded_payload = reference["encoded_identity"].partition("#ts-identity=")
        payload = json.loads(
            base64.urlsafe_b64decode(encoded_payload + "=" * (-len(encoded_payload) % 4))
        )
        payload["version"] = 2
        reference["encoded_identity"] = (
            source_path
            + "#ts-identity="
            + base64.urlsafe_b64encode(
                json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            )
            .decode("ascii")
            .rstrip("=")
        )

        assert checker._validate_typescript_reference_identity(
            reference, {self._SOURCE_PATH: source}
        ) == ["typescript_reference_identity_invalid"]

    def test_malformed_or_forged_identity_payload_fails_closed_without_raising(self) -> None:
        source = "export async function publishDecision(input: string) { return input; }\n"
        reference = self._identity(source)
        path_prefix, _separator, encoded_payload = reference["encoded_identity"].partition(
            "#ts-identity="
        )
        payload = json.loads(
            base64.urlsafe_b64decode(encoded_payload + "=" * (-len(encoded_payload) % 4))
        )
        forged_role = dict(payload)
        forged_role["role"] = "forged_role"
        forged_payload = (
            base64.urlsafe_b64encode(
                json.dumps(forged_role, sort_keys=True, separators=(",", ":")).encode("utf-8")
            )
            .decode("ascii")
            .rstrip("=")
        )

        for encoded_identity in (
            None,
            path_prefix + "#ts-identity=%%%",
            path_prefix + "#ts-identity=" + forged_payload,
        ):
            with self.subTest(encoded_identity=encoded_identity):
                assert checker._validate_typescript_reference_identity(
                    {"encoded_identity": encoded_identity}, {self._SOURCE_PATH: source}
                ) == ["typescript_reference_identity_invalid"]

    def test_call_and_string_literal_roles_bind_enclosing_declarations(self) -> None:
        source = """type RunSummary = {
  /** Current governed status. */
  status: string;
};
const routes = { decision: "/api/v1/decisions" };
function publish(summary: RunSummary) {
  return buildSignedPublicDecisionPacket(summary.status);
}
"""
        call_reference = checker._typescript_reference_identity(
            {self._SOURCE_PATH: source},
            source_path=self._SOURCE_PATH,
            role="call_expression",
            discriminator="buildSignedPublicDecisionPacket",
        )
        literal_reference = checker._typescript_reference_identity(
            {self._SOURCE_PATH: source},
            source_path=self._SOURCE_PATH,
            role="string_literal",
            discriminator="/api/v1/decisions",
        )
        type_property_reference = checker._typescript_reference_identity(
            {self._SOURCE_PATH: source},
            source_path=self._SOURCE_PATH,
            role="type_property",
            discriminator="RunSummary.status",
            navigation_hint=2,
        )
        object_property_reference = checker._typescript_reference_identity(
            {self._SOURCE_PATH: source},
            source_path=self._SOURCE_PATH,
            role="object_property",
            discriminator="routes.decision",
        )

        for reference in (
            call_reference,
            literal_reference,
            type_property_reference,
            object_property_reference,
        ):
            assert (
                checker._validate_typescript_reference_identity(
                    reference, {self._SOURCE_PATH: source}
                )
                == []
            )
        assert "navigation_hint" not in type_property_reference["encoded_identity"]

    def test_c13a_delete_composer_draft_identity_replays_across_line_move(self) -> None:
        """Replay the intended C13a binding across its true line-90 to line-13 move."""
        source_path = "apps/runtime-dashboard/src/app/offline/offlineQueueRepository.ts"
        historical = subprocess.run(  # noqa: S603 - fixed git show commit/path; shell=False
            [
                checker._resolve_executable("git"),
                "show",
                "653f12d08^:policy-engine/" + source_path,
            ],
            cwd=checker.REPO_ROOT.parent,
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
        current = subprocess.run(  # noqa: S603 - fixed git show commit/path; shell=False
            [checker._resolve_executable("git"), "show", "653f12d08:policy-engine/" + source_path],
            cwd=checker.REPO_ROOT.parent,
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout

        historical_identity = checker._typescript_reference_identity(
            {source_path: historical},
            source_path=source_path,
            role="exported_declaration",
            discriminator="deleteComposerDraftRecord",
        )
        current_identity = checker._typescript_reference_identity(
            {source_path: current},
            source_path=source_path,
            role="exported_declaration",
            discriminator="deleteComposerDraftRecord",
        )
        historical_rendering = json.dumps(
            {"observed_refs": [historical_identity["encoded_identity"]]},
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        current_rendering = json.dumps(
            {"observed_refs": [current_identity["encoded_identity"]]},
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")

        assert historical_identity == current_identity
        assert historical_rendering == current_rendering

    def test_c08_content_baselines_remain_whole_file_hashes(self) -> None:
        source = "export async function publishDecision(input: string) { return input; }\n"
        baseline = json.loads(checker.BASELINE_PATH.read_text(encoding="utf-8"))
        c08_binding = next(
            binding
            for binding in baseline["lint"]["resolution_content_bindings"]
            if binding["cluster_id"] == "C08"
        )

        reference = self._identity(source)

        assert "source_content_sha256" not in reference
        assert "lint_resolution_content_hash_drift:C08:" + c08_binding[
            "path"
        ] in checker._resolution_content_binding_errors(
            baseline["lint"], source_bytes_override={c08_binding["path"]: b"C08 whole-file drift"}
        )

    def test_batch_resolver_builds_multiple_direct_bindings_from_one_snapshot(self) -> None:
        """C21b sends many requests through the C21a batch parser API."""
        source_path = self._SOURCE_PATH
        source = "export const first = 1;\nexport const second = 2;\n"
        facts = checker._typescript_reference_construct_facts_batch(
            {source_path: source},
            [
                {
                    "sourcePath": source_path,
                    "role": "variable_declaration",
                    "discriminator": "first",
                },
                {
                    "sourcePath": source_path,
                    "role": "variable_declaration",
                    "discriminator": "second",
                },
            ],
        )
        assert [row["matches"][0]["discriminator"] for row in facts] == ["first", "second"]
        assert [row["programCreateCount"] for row in facts] == [1, 1]

    def test_batch_resolver_uses_one_typescript_program_for_many_requests(self) -> None:
        """C21b cannot regress to one compiler process per identity request."""
        source_path = "apps/runtime-dashboard/src/features/example/batch-reference.ts"
        source = "export const first = 1;\nexport const second = 2;\n"
        with mock.patch.object(checker.subprocess, "run", wraps=subprocess.run) as run:
            checker._typescript_reference_construct_facts_batch(
                {source_path: source},
                [
                    {
                        "sourcePath": source_path,
                        "role": "variable_declaration",
                        "discriminator": "first",
                    },
                    {
                        "sourcePath": source_path,
                        "role": "variable_declaration",
                        "discriminator": "second",
                    },
                ],
            )
        assert run.call_count == 1

    def test_type_property_creation_anchor_uses_syntax_start_not_trivia_span(self) -> None:
        """Adjacent inline prop trivia cannot make the line-3 `tone` anchor ambiguous."""
        source_path = self._SOURCE_PATH
        source = """function Atlas({ tone }: {
  title: string;
  tone?: \"accent\" | \"default\";
  trailing?: string;
}) { return tone; }
"""
        facts = checker._typescript_reference_construct_facts_batch(
            {source_path: source},
            [
                {
                    "sourcePath": source_path,
                    "role": "type_property",
                    "discriminator": "__creation_anchor__",
                }
            ],
        )[0]
        matches = checker._typescript_reference_anchor_matches(
            facts, {"path": source_path, "line": 3, "role": "type_property"}
        )
        assert [match["discriminator"] for match in matches] == ["Atlas.tone"]

    def test_type_property_and_jsx_attribute_identities_survive_a_line_move(self) -> None:
        """Authority prop declaration and use gates bind syntax, not navigation."""
        source_path = self._SOURCE_PATH.removesuffix(".ts") + ".tsx"
        original = """type Props = { tone: \"accent\" | \"default\" };
export function Badge({ tone }: Props) { return <span tone={tone} />; }
"""
        moved = """

type Props = { tone: \"accent\" | \"default\" };
export function Badge({ tone }: Props) { return <span tone={tone} />; }
"""
        prop = checker._typescript_reference_identity(
            {source_path: original},
            source_path=source_path,
            role="type_property",
            discriminator="Props.tone",
        )
        attribute = checker._typescript_reference_identity(
            {source_path: original},
            source_path=source_path,
            role="jsx_attribute",
            discriminator="tone",
        )
        assert checker._validate_typescript_reference_identity(prop, {source_path: moved}) == []
        assert (
            checker._validate_typescript_reference_identity(attribute, {source_path: moved}) == []
        )

    def test_generated_schema_property_is_owner_qualified_and_fails_closed(self) -> None:
        """Generated fields bind their schema owner, content, and unique resolution."""
        source_path = "packages/runtime-api-client/types.ts"
        source = (checker.REPO_ROOT / source_path).read_text(encoding="utf-8")
        discriminator = (
            "components.schemas.polisyos__core__contracts__runtime__LineageRef-Output.status"
        )
        owner_facts = checker._typescript_reference_construct_facts(
            {source_path: source},
            source_path=source_path,
            role="generated_schema_property",
            discriminator=discriminator,
        )
        assert len(owner_facts["matches"]) == 1
        target_match = owner_facts["matches"][0]
        navigation_line = target_match["startLine"]
        legacy_identity = checker._typescript_reference_identity(
            {source_path: source},
            source_path=source_path,
            role="type_property",
            discriminator="components.status",
            navigation_hint=navigation_line,
        )
        _legacy_path, _legacy_marker, legacy_encoded = legacy_identity[
            "encoded_identity"
        ].partition("#ts-identity=")
        legacy_payload = json.loads(
            base64.urlsafe_b64decode(legacy_encoded + "=" * (-len(legacy_encoded) % 4))
        )
        legacy_facts = checker._typescript_reference_construct_facts(
            {source_path: source},
            source_path=source_path,
            role="type_property",
            discriminator="components.status",
        )
        relocation_candidates = [
            match
            for match in legacy_facts["matches"]
            if match["declarationChain"] == legacy_payload["declaration_chain"]
            and match["normalizedTokensSha256"] == legacy_payload["normalized_tokens_sha256"]
        ]
        expected_candidates = {
            "components.schemas.LineageGraphView.status",
            "components.schemas.LineageRef-Input.status",
            "components.schemas.QuantityCoverageEntry.status",
            ("components.schemas.polisyos__core__contracts__runtime__LineageRef-Output.status"),
            ("components.schemas.polisyos__fabric__evidence__decision_data__LineageRef.status"),
        }
        assert {
            match["generatedSchemaProperty"] for match in relocation_candidates
        } == expected_candidates

        identity = checker._typescript_reference_identity(
            {source_path: source},
            source_path=source_path,
            role="generated_schema_property",
            discriminator=discriminator,
            navigation_hint=navigation_line,
        )
        _prefix, _marker, encoded = identity["encoded_identity"].partition("#ts-identity=")
        payload = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        assert payload["version"] == 1
        assert payload["role"] == "generated_schema_property"
        assert not any("line" in key for key in payload)
        assert "navigation_hint" not in identity["encoded_identity"]

        lines = source.splitlines(keepends=True)
        target_index = navigation_line - 1
        target_line = lines[target_index]
        owner_index = next(
            index
            for index in range(target_index - 1, -1, -1)
            if '"polisyos__core__contracts__runtime__LineageRef-Output": {' in lines[index]
        )
        moved_lines = list(lines)
        moved_status = moved_lines.pop(target_index)
        moved_lines.insert(owner_index + 1, moved_status)
        moved = "\n" + "".join(moved_lines)
        assert checker._validate_typescript_reference_identity(identity, {source_path: moved}) == []

        def replace_target_line(replacement: str) -> str:
            changed = list(lines)
            changed[target_index] = replacement
            return "".join(changed)

        renamed = replace_target_line(target_line.replace("status:", "state:"))
        removed = replace_target_line("")
        for mutation in (renamed, removed):
            assert checker._validate_typescript_reference_identity(
                identity, {source_path: mutation}
            ) == ["typescript_reference_binding_missing_or_renamed"]

        drifted = replace_target_line(target_line.replace('"untraced"', '"unknown"'))
        assert checker._validate_typescript_reference_identity(
            identity, {source_path: drifted}
        ) == ["typescript_reference_content_drift"]

        duplicated_lines = list(lines)
        duplicated_lines.insert(target_index + 1, target_line)
        duplicated = "".join(duplicated_lines)
        assert checker._validate_typescript_reference_identity(
            identity, {source_path: duplicated}
        ) == ["typescript_reference_binding_ambiguous"]

    def test_protected_call_and_route_literals_replay_without_navigation_lines(self) -> None:
        """The protected-live direct syntax classes survive a move and reject a rewrite."""
        source_path = self._SOURCE_PATH.removesuffix(".ts") + ".tsx"
        original = """function buildSignedPublicDecisionPacket() { return 1; }
const route = \"/public/decisions/:signedId\";
const packet = buildSignedPublicDecisionPacket();
"""
        moved = """
function buildSignedPublicDecisionPacket() { return 1; }
const route = \"/public/decisions/:signedId\";
const packet = buildSignedPublicDecisionPacket();
"""
        call = checker._typescript_reference_identity(
            {source_path: original},
            source_path=source_path,
            role="call_expression",
            discriminator="buildSignedPublicDecisionPacket",
        )
        route = checker._typescript_reference_identity(
            {source_path: original},
            source_path=source_path,
            role="string_literal",
            discriminator="/public/decisions/:signedId",
        )
        assert checker._validate_typescript_reference_identity(call, {source_path: moved}) == []
        assert checker._validate_typescript_reference_identity(route, {source_path: moved}) == []
        assert checker._validate_typescript_reference_identity(
            call, {source_path: moved.replace("buildSignedPublicDecisionPacket", "renamedPacket")}
        ) == ["typescript_reference_binding_missing_or_renamed"]
        assert checker._validate_typescript_reference_identity(
            route,
            {
                source_path: moved.replace(
                    "public/decisions/:signedId", "public/decisions/:rewritten"
                )
            },
        ) == ["typescript_reference_binding_missing_or_renamed"]
        assert checker._validate_typescript_reference_identity(
            call,
            {
                source_path: moved.replace(
                    "buildSignedPublicDecisionPacket();", "buildSignedPublicDecisionPacket(2);"
                )
            },
        ) == ["typescript_reference_content_drift"]

    def test_same_named_variable_calls_keep_distinct_structural_bindings(self) -> None:
        """Sibling call sites cannot collapse merely because their local name repeats."""
        source_path = self._SOURCE_PATH
        source = """function buildSignedPublicDecisionPacket() { return 1; }
declare function it(name: string, callback: () => void): void;
it("first", () => {
  const signed = buildSignedPublicDecisionPacket();
  return signed;
});
it("second", () => {
  const signed = buildSignedPublicDecisionPacket();
  return signed;
});
"""
        first = checker._typescript_reference_identity(
            {source_path: source},
            source_path=source_path,
            role="call_expression",
            discriminator="buildSignedPublicDecisionPacket",
            navigation_hint=4,
        )
        second = checker._typescript_reference_identity(
            {source_path: source},
            source_path=source_path,
            role="call_expression",
            discriminator="buildSignedPublicDecisionPacket",
            navigation_hint=8,
        )
        assert first["encoded_identity"] != second["encoded_identity"]
        assert checker._validate_typescript_reference_identity(first, {source_path: source}) == []
        assert checker._validate_typescript_reference_identity(second, {source_path: source}) == []

    def test_c21d_real_composer_move_relocates_unique_badges_and_keeps_reds(self) -> None:
        """Replay the seven Badge moves that stopped C13b-R6, including all reds."""
        source_path = "apps/runtime-dashboard/src/features/composer/routes/ComposerModeSections.tsx"

        def historical_source(commit: str) -> str:
            return subprocess.run(  # noqa: S603
                ["git", "show", f"{commit}:policy-engine/{source_path}"],  # noqa: S607
                cwd=checker.REPO_ROOT.parent,
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout

        original = historical_source("f77850487")
        moved = historical_source("a3ad1e615")
        shifts = {
            324: 327,
            545: 548,
            641: 644,
            777: 780,
            876: 879,
            1220: 1268,
            1644: 1701,
        }
        identities = {
            original_line: checker._typescript_reference_identity(
                {source_path: original},
                source_path=source_path,
                role="jsx_opening",
                discriminator="Badge",
                navigation_hint=original_line,
            )
            for original_line in shifts
        }
        moved_identities = {
            original_line: checker._typescript_reference_identity(
                {source_path: moved},
                source_path=source_path,
                role="jsx_opening",
                discriminator="Badge",
                navigation_hint=moved_line,
            )
            for original_line, moved_line in shifts.items()
        }
        original_keys = checker._typescript_reference_hybrid_keys(list(identities.values()))
        moved_keys = checker._typescript_reference_hybrid_keys(list(moved_identities.values()))
        self.assertEqual(original_keys, moved_keys)  # noqa: PT009
        self.assertTrue(  # noqa: PT009
            set(original_keys) <= set(checker.FROZEN_AUTHORITY_BADGE_CLASSIFICATIONS)
        )
        moved_facts = checker._typescript_reference_construct_facts(
            {source_path: moved},
            source_path=source_path,
            role="jsx_opening",
            discriminator="Badge",
        )
        moved_lines_by_chain = {
            tuple(match["declarationChain"]): match["startLine"] for match in moved_facts["matches"]
        }
        self.assertEqual(  # noqa: PT009
            shifts,
            {
                original_line: moved_lines_by_chain[
                    tuple(json.loads(identity["declaration_chain"]))
                ]
                for original_line, identity in identities.items()
            },
        )
        for original_line, identity in identities.items():
            with self.subTest(original_line=original_line):
                assert (
                    checker._validate_typescript_reference_identity(identity, {source_path: moved})
                    == []
                )

        target_line = shifts[1220]

        def replace_target_line(source: str, old: str, new: str) -> str:
            lines = source.splitlines(keepends=True)
            self.assertIn(old, lines[target_line - 1])  # noqa: PT009
            lines[target_line - 1] = lines[target_line - 1].replace(old, new, 1)
            return "".join(lines)

        renamed = replace_target_line(moved, "<Badge", "<RenamedBadge")
        renamed_lines = renamed.splitlines(keepends=True)
        closing_index = next(
            index
            for index in range(target_line, len(renamed_lines))
            if "</Badge>" in renamed_lines[index]
        )
        renamed_lines[closing_index] = renamed_lines[closing_index].replace(
            "</Badge>", "</RenamedBadge>", 1
        )
        renamed = "".join(renamed_lines)
        assert checker._validate_typescript_reference_identity(
            identities[1220], {source_path: renamed}
        ) == ["typescript_reference_binding_missing_or_renamed"]

        rewritten = replace_target_line(
            moved,
            "<Badge",
            '<Badge data-c21d-content="changed"',
        )
        assert checker._validate_typescript_reference_identity(
            identities[1220], {source_path: rewritten}
        ) == ["typescript_reference_content_drift"]

        lines = moved.splitlines(keepends=True)
        closing_index = next(
            index for index in range(target_line, len(lines)) if "</Badge>" in lines[index]
        )
        badge_block = lines[target_line - 1 : closing_index + 1]
        ambiguous = "".join(lines[: closing_index + 1] + badge_block + lines[closing_index + 1 :])
        assert checker._validate_typescript_reference_identity(
            identities[1220], {source_path: ambiguous}
        ) == ["typescript_reference_binding_ambiguous"]

    def test_c21d_governed_batch_gate_replays_real_composer_move_and_reds(self) -> None:
        """The production batch gate, not only its standalone helper, owns relocation."""
        source_path = "apps/runtime-dashboard/src/features/composer/routes/ComposerModeSections.tsx"

        def historical_source(commit: str) -> str:
            return subprocess.run(  # noqa: S603
                ["git", "show", f"{commit}:policy-engine/{source_path}"],  # noqa: S607
                cwd=checker.REPO_ROOT.parent,
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout

        original = historical_source("f77850487")
        moved = historical_source("a3ad1e615")
        shifts = {
            324: 327,
            545: 548,
            641: 644,
            777: 780,
            876: 879,
            1220: 1268,
            1644: 1701,
        }
        references = [
            checker._typescript_reference_identity(
                {source_path: original},
                source_path=source_path,
                role="jsx_opening",
                discriminator="Badge",
                navigation_hint=original_line,
            )["encoded_identity"]
            for original_line in shifts
        ]
        target_reference = references[list(shifts).index(1220)]
        target_line = shifts[1220]
        target_path = checker.REPO_ROOT / source_path
        original_read_text = Path.read_text

        def governed_errors(source: str) -> list[str]:
            def read_text_override(path: Path, *args: object, **kwargs: object) -> str:
                if path == target_path:
                    return source
                return original_read_text(path, *args, **kwargs)

            with mock.patch.object(Path, "read_text", new=read_text_override):
                return checker._typescript_identity_reference_errors(references)

        self.assertEqual([], governed_errors(moved))  # noqa: PT009

        def replace_target_line(source: str, old: str, new: str) -> str:
            lines = source.splitlines(keepends=True)
            self.assertIn(old, lines[target_line - 1])  # noqa: PT009
            lines[target_line - 1] = lines[target_line - 1].replace(old, new, 1)
            return "".join(lines)

        renamed = replace_target_line(moved, "<Badge", "<RenamedBadge")
        renamed_lines = renamed.splitlines(keepends=True)
        closing_index = next(
            index
            for index in range(target_line, len(renamed_lines))
            if "</Badge>" in renamed_lines[index]
        )
        renamed_lines[closing_index] = renamed_lines[closing_index].replace(
            "</Badge>", "</RenamedBadge>", 1
        )
        self.assertEqual(  # noqa: PT009
            ["typescript_reference_binding_missing_or_renamed:" + target_reference],
            governed_errors("".join(renamed_lines)),
        )

        rewritten = replace_target_line(
            moved,
            "<Badge",
            '<Badge data-c21d-content="changed"',
        )
        self.assertEqual(  # noqa: PT009
            ["typescript_reference_content_drift:" + target_reference],
            governed_errors(rewritten),
        )

        lines = moved.splitlines(keepends=True)
        closing_index = next(
            index for index in range(target_line, len(lines)) if "</Badge>" in lines[index]
        )
        badge_block = lines[target_line - 1 : closing_index + 1]
        ambiguous = "".join(lines[: closing_index + 1] + badge_block + lines[closing_index + 1 :])
        self.assertEqual(  # noqa: PT009
            ["typescript_reference_binding_ambiguous:" + target_reference],
            governed_errors(ambiguous),
        )

    def test_c21d_ordinary_import_never_executes_identity_parser(self) -> None:
        """Cold ordinary import cannot reach the retired migration binding site."""
        spec = importlib.util.spec_from_file_location(
            "frontend_disposition_checker_c21d_cold_import", CHECKER_PATH
        )
        if spec is None or spec.loader is None:
            raise RuntimeError("Unable to load a cold C21d checker module")
        module = importlib.util.module_from_spec(spec)
        with mock.patch.object(
            subprocess,
            "run",
            side_effect=AssertionError("ordinary import executed a subprocess"),
        ):
            spec.loader.exec_module(module)
        self.assertEqual(  # noqa: PT009
            172, len(module.DS18_AUTHORITY_BADGE_CLASSIFICATIONS)
        )
        self.assertEqual(  # noqa: PT009
            190, len(module.FROZEN_AUTHORITY_BADGE_CLASSIFICATIONS)
        )
        self.assertEqual(  # noqa: PT009
            72, len(module.FROZEN_AUTHORITY_PROP_IDENTITY_CLASSIFICATIONS)
        )

    def test_c21d_retired_address_owners_are_absent_and_counts_are_complete(self) -> None:
        """All fixed migration addresses are gone; line-free owners retain the census."""
        self.assertFalse(hasattr(checker, "BENIGN_BADGE_CLASS_SPECS"))  # noqa: PT009
        self.assertEqual(  # noqa: PT009
            {
                "interaction_or_editor_state": 14,
                "transport_or_runtime_health": 22,
                "workflow_or_lifecycle_display_without_terminality_inference": 28,
                "layout_or_counts": 19,
                "opaque_metadata_or_taxonomy": 24,
            },
            checker.DS18_BENIGN_BADGE_CLASS_COUNTS,
        )
        self.assertEqual(107, sum(checker.DS18_BENIGN_BADGE_CLASS_COUNTS.values()))  # noqa: PT009
        self.assertEqual(18, len(checker.AUTHORITY_PROP_CLASSIFICATIONS))  # noqa: PT009
        self.assertEqual(  # noqa: PT009
            37,
            sum(
                len(specification["consumer_paths"])
                for specification in checker.AUTHORITY_PROP_CLASSIFICATIONS.values()
            ),
        )
        for specification in checker.AUTHORITY_PROP_CLASSIFICATIONS.values():
            self.assertNotIn("component_declaration_line", specification)  # noqa: PT009
            self.assertNotIn("prop_declaration_line", specification)  # noqa: PT009
            self.assertNotIn("uses", specification)  # noqa: PT009
            self.assertTrue(  # noqa: PT009
                all(isinstance(path, str) for path in specification["consumer_paths"])
            )
        self.assertEqual(26, len(checker.AUTHORITY_BADGE_DEBT_SPECS))  # noqa: PT009
        for specification in checker.AUTHORITY_BADGE_DEBT_SPECS.values():
            self.assertNotIn("locations", specification)  # noqa: PT009
        badge_values = checker.DS18_AUTHORITY_BADGE_CLASSIFICATIONS.values()
        self.assertEqual(59, sum(value.startswith("debt:") for value in badge_values))  # noqa: PT009
        prop_records = [
            record
            for records in checker.FROZEN_AUTHORITY_PROP_IDENTITY_CLASSIFICATIONS.values()
            for record in records
        ]
        self.assertEqual(73, len(prop_records))  # noqa: PT009

        raw_address_residuals = {
            "benign_or_count_anchors": 0
            if not hasattr(checker, "BENIGN_BADGE_CLASS_SPECS")
            else sum(checker.DS18_BENIGN_BADGE_CLASS_COUNTS.values()),
            "debt_group_bindings": sum(
                len(specification.get("locations", ()))
                for specification in checker.AUTHORITY_BADGE_DEBT_SPECS.values()
            ),
            "prop_addresses": sum(
                int("component_declaration_line" in specification)
                + int("prop_declaration_line" in specification)
                + len(specification.get("uses", ()))
                for specification in checker.AUTHORITY_PROP_CLASSIFICATIONS.values()
            ),
        }
        self.assertEqual(  # noqa: PT009
            {
                "benign_or_count_anchors": (107, 0),
                "debt_group_bindings": (59, 0),
                "prop_addresses": (73, 0),
            },
            {
                "benign_or_count_anchors": (
                    sum(checker.DS18_BENIGN_BADGE_CLASS_COUNTS.values()),
                    raw_address_residuals["benign_or_count_anchors"],
                ),
                "debt_group_bindings": (
                    sum(
                        value.startswith("debt:")
                        for value in checker.DS18_AUTHORITY_BADGE_CLASSIFICATIONS.values()
                    ),
                    raw_address_residuals["debt_group_bindings"],
                ),
                "prop_addresses": (len(prop_records), raw_address_residuals["prop_addresses"]),
            },
            "ds5_c21d_retired_raw_address_residual_drift",
        )

    def test_c21d_live_register_identity_census_preserves_every_distinct_binding(self) -> None:
        """Derive C21d's collision-safe identity census after DS8 sink retirement."""
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        references = DS5LineAddressCensusTests._live_references(data)
        identity_references = [
            reference for reference in references if "#ts-identity=" in reference
        ]
        distinct_references = sorted(set(identity_references))
        identities = [
            checker._typescript_reference_identity_record(reference)
            for reference in distinct_references
        ]
        relocation_families = {
            checker._typescript_reference_relocation_family(identity) for identity in identities
        }
        hybrid_keys = checker._typescript_reference_hybrid_keys(identities)

        self.assertEqual(  # noqa: PT009
            143, len(identity_references), "ds5_c21d_identity_reference_drift"
        )
        self.assertEqual(  # noqa: PT009
            119, len(distinct_references), "ds5_c21d_distinct_identity_drift"
        )
        self.assertEqual(  # noqa: PT009
            101, len(relocation_families), "ds5_c21d_relocation_family_drift"
        )
        self.assertEqual(  # noqa: PT009
            119, len(set(hybrid_keys)), "ds5_c21d_hybrid_identity_merge"
        )

    def test_def21_additive_role_preserves_ds5_identity_bytes(self) -> None:
        """Pin the live DS5 bytes through the DS8 sink transition.

        ``fea50aadd`` superseded the original bytes while preserving 155
        identities; ``df0484301`` then retired eight occurrences. The third
        supersession is this DS16 merge: client regeneration made ownerless
        ``components.finished_at`` and ``components.status`` identities
        ambiguous, so they moved to owner-qualified ``generated_schema_property``
        identities for ``RunSummary`` while the corpus stayed at 147. DS8 then
        re-anchors the live supplemental sinks, retires stale identities, and
        re-anchors the query-key construct, moving the corpus to 143. A count-only
        pin would have missed the first and third events, so the ordered byte
        digest remains the binding assertion.
        """
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        identity_references = [
            reference
            for reference in DS5LineAddressCensusTests._live_references(data)
            if "#ts-identity=" in reference
        ]
        encoded = json.dumps(
            identity_references,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")

        assert len(identity_references) == 143
        assert hashlib.sha256(encoded).hexdigest() == (
            "6c0d327298bfa700900b1cf767960b3b076ce3ca5abf30c2421ac450aa5e6c8d"
        )

    def test_c21d_multi_site_authority_sink_ignores_navigation_only_changes(self) -> None:
        """Keep semantic authority membership binding while ignoring nested navigation order."""
        finding_id = "authority-presentation-badge-compound-decision-grade"
        expected_red = f"authority_presentation_debt_drift:{finding_id}:authority_sink"
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))

        def authority_row(document: dict[str, object]) -> dict[str, object]:
            return next(
                row for row in document["supplemental_findings"] if row["finding_id"] == finding_id
            )

        original = authority_row(data)
        original_sink = original["authority_sink"]
        self.assertGreater(len(original_sink["consumer_sites"]), 1)  # noqa: PT009

        navigation_only = copy.deepcopy(data)
        navigation_sink = authority_row(navigation_only)["authority_sink"]
        navigation_sink["component_declaration"]["line"] += 100
        navigation_sink["consumer_sites"].reverse()
        for receipt in navigation_sink["consumer_sites"]:
            receipt["line"] += 100
        self.assertEqual(  # noqa: PT009
            [],
            checker._authority_presentation_errors(navigation_only, live_probes=False),
        )

        def assert_authority_sink_red(mutate: object) -> None:
            mutation = copy.deepcopy(data)
            mutate(authority_row(mutation)["authority_sink"])
            self.assertIn(  # noqa: PT009
                expected_red,
                checker._authority_presentation_errors(mutation, live_probes=False),
            )

        assert_authority_sink_red(
            lambda sink: sink["consumer_sites"][0].__setitem__(
                "path", "apps/runtime-dashboard/src/changed.tsx"
            )
        )
        assert_authority_sink_red(
            lambda sink: sink["consumer_sites"][0].__setitem__("site_sha256", "sha256:" + "0" * 64)
        )
        assert_authority_sink_red(lambda sink: sink["consumer_sites"].pop())
        assert_authority_sink_red(
            lambda sink: sink.__setitem__("consumer_count", sink["consumer_count"] + 1)
        )
        assert_authority_sink_red(
            lambda sink: sink["consumer_sites"].append(copy.deepcopy(sink["consumer_sites"][0]))
        )

    def test_c21d_debt_group_membership_uses_identity_not_site_line(self) -> None:
        """A moved debt site retains its group through its frozen hybrid key."""
        group_id = "badge-review-required-aggregate"
        key = "a" * 64
        original = {"path": "apps/runtime-dashboard/src/example.tsx", "line": 10}
        moved = {"path": original["path"], "line": 200}

        def grouped(site: dict[str, object]) -> dict[str, list[object]]:
            location = (str(site["path"]), int(site["line"]))
            return checker._authority_badge_sites_by_debt_group(
                {"badgeSites": [site]},
                classifications={key: f"debt:{group_id}"},
                live_key_by_location={location: key},
            )

        self.assertEqual([original], grouped(original)[group_id])  # noqa: PT009
        self.assertEqual([moved], grouped(moved)[group_id])  # noqa: PT009

    def test_real_prop_declaration_and_use_move_but_reject_rewrite(self) -> None:
        """Configured prop declaration/use identities ignore navigation lines only."""
        descriptor_id = "prop-segmented-control-tone"
        specification = checker.AUTHORITY_PROP_CLASSIFICATIONS[descriptor_id]
        live_fact = next(
            fact
            for fact in checker._authority_presentation_scan()["authorityPropCensus"]
            if fact["descriptorId"] == descriptor_id
        )
        declaration_path = specification["component_declaration_path"]
        declaration_source = (checker.REPO_ROOT / declaration_path).read_text(encoding="utf-8")
        declaration = checker._typescript_reference_identity(
            {declaration_path: declaration_source},
            source_path=declaration_path,
            role="type_property",
            discriminator="SegmentedControlProps.tone",
            navigation_hint=live_fact["propDeclarationLine"],
        )
        declaration_digest = checker._typescript_reference_hybrid_keys([declaration])[0]
        assert declaration_digest in checker.FROZEN_AUTHORITY_PROP_IDENTITY_CLASSIFICATIONS
        assert (
            checker._validate_typescript_reference_identity(
                declaration, {declaration_path: "\n" + declaration_source}
            )
            == []
        )
        rewritten = declaration_source.replace(
            'tone?: "default" | "rail";',
            'tone?: "default" | "rail" | "changed";',
            1,
        )
        assert checker._validate_typescript_reference_identity(
            declaration, {declaration_path: rewritten}
        ) == ["typescript_reference_content_drift"]
        renamed = declaration_source.replace("tone?:", "renamedTone?:", 1)
        assert checker._validate_typescript_reference_identity(
            declaration, {declaration_path: renamed}
        ) == ["typescript_reference_binding_missing_or_renamed"]

        use_path = specification["consumer_paths"][0]
        live_use = next(site for site in live_fact["consumerSites"] if site["path"] == use_path)
        use_source = (checker.REPO_ROOT / use_path).read_text(encoding="utf-8")
        use = checker._typescript_reference_identity(
            {use_path: use_source},
            source_path=use_path,
            role="jsx_attribute",
            discriminator="tone",
            navigation_hint=live_use["line"],
        )
        assert (
            checker._validate_typescript_reference_identity(use, {use_path: "\n" + use_source})
            == []
        )


class StructuredReferenceIdentityTests(unittest.TestCase):
    """Exercise JSON/TOML selector identities without binding source addresses."""

    _JSON_PATH = "architecture/example/structured-reference.json"
    _TOML_PATH = "architecture/example/structured-reference.toml"

    def test_json_format_key_order_and_row_move_preserve_identity(self) -> None:
        original = """{
  "entries": [
    {"debt_id": "target", "value": {"alpha": 1, "beta": 2}},
    {"debt_id": "other", "value": {"alpha": 3}}
  ]
}
"""
        moved = """{"entries":[
  {"value":{"alpha":3},"debt_id":"other"},
  {"value":{"beta":2,"alpha":1},"debt_id":"target"}
]}
"""

        first = checker._structured_reference_identity(
            {self._JSON_PATH: original},
            source_path=self._JSON_PATH,
            format_adapter="json",
            selector="/entries[debt_id=target]",
        )
        second = checker._structured_reference_identity(
            {self._JSON_PATH: moved},
            source_path=self._JSON_PATH,
            format_adapter="json",
            selector="/entries[debt_id=target]",
        )

        assert first == second
        assert (
            checker._validate_structured_reference_identity(first, {self._JSON_PATH: moved}) == []
        )

    def test_toml_format_and_table_move_preserve_identity(self) -> None:
        original = """[[family]]
id = "target"
outputs = ["dist/client.ts"]

[[family]]
id = "other"
outputs = ["dist/other.ts"]
"""
        moved = """[[family]]
outputs=["dist/other.ts"]
id="other"

[[family]]
outputs = [ "dist/client.ts" ]
id = "target"
"""

        first = checker._structured_reference_identity(
            {self._TOML_PATH: original},
            source_path=self._TOML_PATH,
            format_adapter="toml",
            selector="/family[id=target]/outputs",
        )
        second = checker._structured_reference_identity(
            {self._TOML_PATH: moved},
            source_path=self._TOML_PATH,
            format_adapter="toml",
            selector="/family[id=target]/outputs",
        )

        assert first == second
        assert (
            checker._validate_structured_reference_identity(first, {self._TOML_PATH: moved}) == []
        )

    def test_selector_missing_duplicate_content_drift_and_benign_sibling(self) -> None:
        original = (
            '{"entries":['
            '{"debt_id":"target","value":"kept"},'
            '{"debt_id":"other","value":"control"}'
            "]}"
        )
        reference = checker._structured_reference_identity(
            {self._JSON_PATH: original},
            source_path=self._JSON_PATH,
            format_adapter="json",
            selector="/entries[debt_id=target]",
        )

        cases = {
            "missing": (
                original.replace('"target"', '"renamed"', 1),
                "structured_reference_selector_missing_or_renamed",
            ),
            "duplicate": (
                original.replace(
                    "]}",
                    ',{"debt_id":"target","value":"kept"}]}',
                    1,
                ),
                "structured_reference_selector_ambiguous",
            ),
            "content": (
                original.replace('"kept"', '"rewritten"', 1),
                "structured_reference_content_drift",
            ),
            "non-string-discriminator": (
                original.replace('"target"', "1", 1),
                "structured_reference_selector_missing_or_renamed",
            ),
            "duplicate-object-key": (
                original.replace(
                    '"value":"kept"',
                    '"value":"kept","value":"forged"',
                    1,
                ),
                "structured_reference_source_invalid",
            ),
        }
        for name, (source, code) in cases.items():
            with self.subTest(name=name):
                assert [code] == checker._validate_structured_reference_identity(
                    reference, {self._JSON_PATH: source}
                )

        benign_sibling_change = original.replace('"control"', '"changed"', 1)
        assert (
            checker._validate_structured_reference_identity(
                reference, {self._JSON_PATH: benign_sibling_change}
            )
            == []
        )

    def test_unsupported_adapter_and_malformed_payload_fail_closed(self) -> None:
        source = '{"target":{"value":1}}\n'
        reference = checker._structured_reference_identity(
            {self._JSON_PATH: source},
            source_path=self._JSON_PATH,
            format_adapter="json",
            selector="/target",
        )
        path, _separator, payload_text = reference["encoded_identity"].partition(
            "#structured-identity="
        )
        payload = json.loads(
            base64.urlsafe_b64decode(payload_text + "=" * (-len(payload_text) % 4))
        )
        payload["format_adapter"] = "yaml"

        def encoded(value: dict[str, object], *, prefix: str = path) -> dict[str, str]:
            return {
                "encoded_identity": prefix
                + "#structured-identity="
                + base64.urlsafe_b64encode(
                    json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
                )
                .decode("ascii")
                .rstrip("=")
            }

        unsupported = encoded(payload)

        assert checker._validate_structured_reference_identity(
            unsupported, {self._JSON_PATH: source}
        ) == ["structured_reference_format_unsupported"]

        payload["format_adapter"] = "json"
        version = dict(payload, version=2)
        unknown_key = dict(payload, authorial_line=12)
        path_mismatch = dict(payload, source_path=self._TOML_PATH)
        malformed_cases = (
            encoded(version),
            encoded(unknown_key),
            encoded(payload, prefix=self._TOML_PATH),
        )
        for malformed in malformed_cases:
            with self.subTest(malformed=malformed):
                assert checker._validate_structured_reference_identity(
                    malformed, {self._JSON_PATH: source}
                ) == ["structured_reference_identity_invalid"]
        assert checker._validate_structured_reference_identity(
            encoded(path_mismatch, prefix=self._TOML_PATH), {self._TOML_PATH: source}
        ) == ["structured_reference_format_path_mismatch"]
        assert checker._validate_structured_reference_identity(
            {"encoded_identity": path + "#structured-identity=%%%"}, {self._JSON_PATH: source}
        ) == ["structured_reference_identity_invalid"]

        duplicated_payload = (
            '{"format_adapter":"json","format_adapter":"toml",'
            '"normalized_value_sha256":"'
            + payload["normalized_value_sha256"]
            + '","selector":"/target","source_path":"'
            + self._JSON_PATH
            + '","version":1}'
        )
        assert checker._validate_structured_reference_identity(
            {
                "encoded_identity": path
                + "#structured-identity="
                + base64.urlsafe_b64encode(duplicated_payload.encode("utf-8"))
                .decode("ascii")
                .rstrip("=")
            },
            {self._JSON_PATH: source},
        ) == ["structured_reference_identity_invalid"]

        invalid_source_paths = (
            checker.REGISTER_PATH.resolve().as_posix(),
            "architecture/../schemas/runtime_api_v1.openapi.json",
            "architecture//atlas_surfaces/frontend-disposition-register.json",
        )
        for invalid_source_path in invalid_source_paths:
            invalid_payload = dict(payload, source_path=invalid_source_path)
            invalid_reference = encoded(
                invalid_payload,
                prefix=invalid_source_path,
            )
            with self.subTest(invalid_source_path=invalid_source_path):
                assert checker._validate_structured_reference_identity(
                    invalid_reference, {invalid_source_path: source}
                ) == ["structured_reference_source_path_invalid"]
                encoded_identity = invalid_reference["encoded_identity"]
                assert [
                    "structured_reference_source_path_invalid:" + encoded_identity
                ] == checker._structured_identity_reference_errors([encoded_identity])
                with pytest.raises(ValueError, match="structured_reference_source_path_invalid"):
                    checker._structured_reference_identity(
                        {invalid_source_path: source},
                        source_path=invalid_source_path,
                        format_adapter="json",
                        selector="/target",
                    )

    def test_live_c21c_selector_hashes_are_complete_and_frozen(self) -> None:
        expected_hashes = {
            "architecture/atlas_surfaces/ds4-waist-debt-register.json:16": (
                "c70f0656487e81fc889b19d3f5198eb930eac5e9289d85d99c445cd4785868af"
            ),
            "schemas/runtime_api_v1.openapi.json:2221": (
                "7983a50e47d9c0a6e7785de9367614512ce2be27a3e183ac7d844cb4dba6bd3f"
            ),
            "architecture/generated_artifacts.toml:764": (
                "39d976d308c9d0ddd92032f6fafb308091469c06adc631e380e5f08606bc07fa"
            ),
            "packages/runtime-api-client/package.json:36": (
                "e50f2c5f958378d113048b899f4f05efc1465b714efb22ed8fa83e5140d60eb6"
            ),
        }

        identities = checker._c21c_structured_identity_literals()
        assert set(expected_hashes) == set(identities)
        for legacy_reference, encoded_identity in identities.items():
            _path, payload_text = encoded_identity.split("#structured-identity=", 1)
            payload = json.loads(
                base64.urlsafe_b64decode(payload_text + "=" * (-len(payload_text) % 4))
            )
            assert expected_hashes[legacy_reference] == payload["normalized_value_sha256"], (
                legacy_reference
            )
        descriptor_references = [
            reference
            for descriptor in checker.PRODUCER_BINDING_DEBT_DESCRIPTORS.values()
            for reference in descriptor["evidence_refs"]
            if "#structured-identity=" in reference
        ]
        assert set(checker._C21C_FROZEN_STRUCTURED_IDENTITIES.values()) == set(
            descriptor_references
        )
        assert len(descriptor_references) == 4


class DS5LineAddressCensusTests(unittest.TestCase):
    """Derive DS5-LINE-ADDRESS-01 denominators from the live register owners."""

    _LINE_REFERENCE_RE = re.compile(r"^(.*?):\d+(?::\d+)?$")
    _BOUNDS_ONLY_REFS: ClassVar[set[str]] = {
        "apps/runtime-dashboard/src/shared/lib/a11yAudit.ts:71",
        "apps/runtime-dashboard/src/shared/i18n/messages/icu-messages.ts:1",
        "apps/runtime-dashboard/src/sw.ts:3",
        "apps/runtime-dashboard/src/sw.ts:4",
        "apps/runtime-dashboard/src/sw.ts:9",
        "apps/runtime-dashboard/src/api/types.ts:7050",
    }

    @classmethod
    def _live_references(cls, data: dict[str, object]) -> list[str]:
        """Walk every observed and evidence reference in the live register."""
        references: list[str] = []
        for census in data["reference_censuses"]:
            for probe in census["probes"]:
                references.extend(probe["observed_refs"])
        for finding in data["supplemental_findings"]:
            references.extend(finding["evidence_refs"])
        return references

    def test_ds5_line_address_complete_partition_is_derived_from_live_register(self) -> None:
        """Make every DS5 line-address denominator fail by its named audit key."""
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        references = self._live_references(data)
        line_references = [
            reference for reference in references if self._LINE_REFERENCE_RE.match(reference)
        ]
        extension_counts: dict[str, tuple[int, int]] = {}
        for extension in ("TSX", "TS", "PY", "JSON", "MD", "TOML"):
            extension_references = [
                reference
                for reference in line_references
                if Path(self._LINE_REFERENCE_RE.match(reference).group(1)).suffix
                == "." + extension.lower()
            ]
            extension_counts[extension] = (
                len(extension_references),
                len(
                    {
                        self._LINE_REFERENCE_RE.match(reference).group(1)
                        for reference in extension_references
                    }
                ),
            )

        assert len(references) == 263, "ds5_line_address_total_reference_drift"
        assert len(line_references) == 11, "ds5_line_address_line_reference_drift"
        assert (
            len(
                {self._LINE_REFERENCE_RE.match(reference).group(1) for reference in line_references}
            )
            == 9
        ), "ds5_line_address_line_file_drift"
        assert extension_counts == {
            "TSX": (0, 0),
            "TS": (6, 4),
            "PY": (3, 3),
            "JSON": (0, 0),
            "MD": (2, 2),
            "TOML": (0, 0),
        }, "ds5_line_address_extension_partition_drift"
        assert set(line_references) & self._BOUNDS_ONLY_REFS == self._BOUNDS_ONLY_REFS, (
            "ds5_line_address_bounds_navigation_drift"
        )
        navigation_references = [
            reference
            for reference in line_references
            if Path(self._LINE_REFERENCE_RE.match(reference).group(1)).suffix
            in {".ts", ".py", ".md"}
        ]
        c21c_structured_references = [
            reference for reference in references if "#structured-identity=" in reference
        ]
        assert len(navigation_references) == 11, "ds5_line_address_navigation_reference_drift"
        assert len(c21c_structured_references) == 4, (
            "ds5_line_address_c21c_structured_reference_drift"
        )
        assert (
            len(
                {
                    reference.split("#structured-identity=", 1)[0]
                    for reference in c21c_structured_references
                }
            )
            == 4
        ), "ds5_line_address_c21c_structured_file_drift"

        observed_line_references = [
            reference
            for census in data["reference_censuses"]
            for probe in census["probes"]
            for reference in probe["observed_refs"]
            if self._LINE_REFERENCE_RE.match(reference)
        ]
        authority_evidence_line_references = [
            reference
            for finding in data["supplemental_findings"]
            if "authority_sink" in finding
            for reference in finding["evidence_refs"]
            if self._LINE_REFERENCE_RE.match(reference)
        ]
        descriptor_evidence_line_references = [
            reference
            for finding in data["supplemental_findings"]
            if "authority_sink" not in finding
            for reference in finding["evidence_refs"]
            if self._LINE_REFERENCE_RE.match(reference)
        ]
        assert len(observed_line_references) == 0, "ds5_line_address_observed_line_drift"
        assert len(authority_evidence_line_references) == 0, (
            "ds5_line_address_authority_evidence_line_drift"
        )
        assert len(descriptor_evidence_line_references) == 11, (
            "ds5_line_address_descriptor_evidence_line_drift"
        )
        identity_references = [
            reference for reference in references if "#ts-identity=" in reference
        ]
        assert len(identity_references) == 157, "ds5_c21b_identity_reference_drift"
        identity_payloads = [
            json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            for _path, payload in (
                reference.split("#ts-identity=", 1) for reference in identity_references
            )
        ]
        assert (
            sum(
                isinstance(payload.get("discriminator"), str) and bool(payload["discriminator"])
                for payload in identity_payloads
            )
            == 157
        ), "ds5_c21b_identity_discriminator_drift"
        observed_identities = [
            reference
            for census in data["reference_censuses"]
            for probe in census["probes"]
            for reference in probe["observed_refs"]
            if "#ts-identity=" in reference
        ]
        authority_identities = [
            reference
            for finding in data["supplemental_findings"]
            if "authority_sink" in finding
            for reference in finding["evidence_refs"]
            if "#ts-identity=" in reference
        ]
        descriptor_identities = [
            reference
            for finding in data["supplemental_findings"]
            if "authority_sink" not in finding
            for reference in finding["evidence_refs"]
            if "#ts-identity=" in reference
        ]
        assert len(observed_identities) == 31, "ds5_c21b_observed_identity_drift"
        assert len(authority_identities) == 117, "ds5_c21b_authority_identity_drift"
        assert len(descriptor_identities) == 9, "ds5_c21b_descriptor_identity_drift"
        structured_descriptor_identities = [
            reference
            for finding in data["supplemental_findings"]
            if "authority_sink" not in finding
            for reference in finding["evidence_refs"]
            if "#structured-identity=" in reference
        ]
        assert len(structured_descriptor_identities) == 4, "ds5_c21c_descriptor_identity_drift"
        assert set(checker._C21C_FROZEN_STRUCTURED_IDENTITIES.values()) == set(
            structured_descriptor_identities
        ), "ds5_c21c_descriptor_identity_set_drift"

        authority_rows = [
            finding for finding in data["supplemental_findings"] if "authority_sink" in finding
        ]
        receipt_slots: list[tuple[str, int]] = []
        for row in authority_rows:
            sink = row["authority_sink"]
            receipt_slots.append(
                (sink["component_declaration"]["path"], sink["component_declaration"]["line"])
            )
            if "prop_declaration" in sink:
                receipt_slots.append(
                    (sink["prop_declaration"]["path"], sink["prop_declaration"]["line"])
                )
            receipt_slots.extend((site["path"], site["line"]) for site in sink["consumer_sites"])
        assert len(authority_rows) == 36, "ds5_line_address_authority_row_drift"
        assert len(receipt_slots) == 128, "ds5_line_address_nested_slot_drift"
        assert len({path for path, _line in receipt_slots}) == 41, (
            "ds5_line_address_nested_file_drift"
        )

    def test_c21b_migrates_every_gated_typescript_reference_to_identity(self) -> None:
        """A line address may navigate TypeScript, but cannot gate its disposition."""
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        references = self._live_references(data)
        legacy_gated_ts = [
            reference
            for reference in references
            if self._LINE_REFERENCE_RE.match(reference)
            and Path(self._LINE_REFERENCE_RE.match(reference).group(1)).suffix in {".ts", ".tsx"}
            and reference not in self._BOUNDS_ONLY_REFS
        ]

        assert legacy_gated_ts == [], "ds5_c21b_legacy_gated_typescript_reference"

    def test_c21b_run_summary_properties_keep_their_registered_semantic_identity(self) -> None:
        """Resolve generated fields by schema owner and name, not their old line numbers."""
        source_path = "packages/runtime-api-client/types.ts"
        source = (checker.REPO_ROOT / source_path).read_text(encoding="utf-8")
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        stored_references = [
            reference
            for finding in data["supplemental_findings"]
            for reference in finding["evidence_refs"]
            if reference.startswith(source_path + "#ts-identity=")
        ]
        stored_references.extend(
            reference
            for census in data["reference_censuses"]
            for probe in census["probes"]
            for reference in probe["observed_refs"]
            if reference.startswith(source_path + "#ts-identity=")
        )
        stored_by_discriminator: dict[str, str] = {}
        for reference in stored_references:
            _path, _marker, payload_text = reference.partition("#ts-identity=")
            payload = json.loads(
                base64.urlsafe_b64decode(payload_text + "=" * (-len(payload_text) % 4))
            )
            if payload["role"] == "generated_schema_property" and payload["discriminator"] in {
                "components.schemas.RunSummary.finished_at",
                "components.schemas.RunSummary.status",
            }:
                stored_by_discriminator[payload["discriminator"]] = reference

        self.assertEqual(  # noqa: PT009
            {
                "components.schemas.RunSummary.finished_at",
                "components.schemas.RunSummary.status",
            },
            set(stored_by_discriminator),
        )
        selected_hints = [
            "packages/runtime-api-client/types.ts:10031",
            "packages/runtime-api-client/types.ts:10058",
        ]
        generated = checker._c21b_descriptor_identity_literals(selected_hints)
        expected_by_hint = {
            "packages/runtime-api-client/types.ts:10031": (
                "components.schemas.RunSummary.finished_at"
            ),
            "packages/runtime-api-client/types.ts:10058": "components.schemas.RunSummary.status",
        }
        relocated = source.replace(
            "        RunSummary: {",
            "        C21bOutsideSelector: { status: string };\n        RunSummary: {",
            1,
        )
        self.assertNotEqual(source, relocated)  # noqa: PT009
        for hint, discriminator in expected_by_hint.items():
            with self.subTest(discriminator=discriminator):
                reference = generated[hint]
                self.assertEqual(stored_by_discriminator[discriminator], reference)  # noqa: PT009
                record = checker._typescript_reference_identity_record(reference)
                self.assertEqual(  # noqa: PT009
                    [],
                    checker._validate_typescript_reference_identity(record, {source_path: source}),
                )
                self.assertEqual(  # noqa: PT009
                    [],
                    checker._validate_typescript_reference_identity(
                        record, {source_path: relocated}
                    ),
                )

                if discriminator.endswith("finished_at"):
                    old_property = "finished_at?: string | null;"
                    renamed_property = "ended_at?: string | null;"
                    duplicate_property = old_property + "\n            finished_at?: string | null;"
                else:
                    old_property = "status: string;"
                    renamed_property = "state: string;"
                    duplicate_property = old_property + "\n            status: string;"
                owner_start = source.index("        RunSummary: {")
                owner_end = source.index("        RunTerminality:", owner_start)
                owner = source[owner_start:owner_end]
                self.assertIn(old_property, owner)  # noqa: PT009
                renamed_owner = owner.replace(old_property, renamed_property, 1)
                duplicated_owner = owner.replace(old_property, duplicate_property, 1)
                renamed = source[:owner_start] + renamed_owner + source[owner_end:]
                duplicated = source[:owner_start] + duplicated_owner + source[owner_end:]
                self.assertNotEqual(source, renamed)  # noqa: PT009
                self.assertNotEqual(source, duplicated)  # noqa: PT009
                self.assertEqual(  # noqa: PT009
                    ["typescript_reference_binding_missing_or_renamed"],
                    checker._validate_typescript_reference_identity(record, {source_path: renamed}),
                )
                self.assertEqual(  # noqa: PT009
                    ["typescript_reference_binding_ambiguous"],
                    checker._validate_typescript_reference_identity(
                        record, {source_path: duplicated}
                    ),
                )

    def test_c21b_complete_descriptor_census_keeps_the_retired_query_owner_red(self) -> None:
        """All 15 descriptors are checked; the changed hero owner is not a name-only rebind."""
        hints = list(checker._C21B_DESCRIPTOR_HINTS)
        retired_hook = (
            "apps/runtime-dashboard/src/features/runs/api/useDepthNCycleBoardProjection.ts:156"
        )
        self.assertEqual(15, len(hints))  # noqa: PT009
        self.assertIn(retired_hook, hints)  # noqa: PT009
        resolved = checker._c21b_descriptor_identity_literals(
            [reference for reference in hints if reference != retired_hook]
        )
        self.assertEqual(14, len(resolved))  # noqa: PT009
        self.assertEqual(set(hints) - {retired_hook}, set(resolved))  # noqa: PT009

        expected_missing = (
            "typescript_reference_binding_missing_or_renamed:"
            "apps/runtime-dashboard/src/features/runs/api/"
            "useDepthNCycleBoardProjection.ts:156:exported_declaration:unlabeled"
        )
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", stdout), mock.patch("sys.stderr", stderr):
            exit_code = checker.main(["--print-c21b-descriptor-identities"])
        assert exit_code == 1
        assert stdout.getvalue() == ""
        assert stderr.getvalue().strip() == expected_missing

    def test_c21b_surgical_writer_is_idempotent_on_migrated_register(self) -> None:
        """Migrate the exact pre-C21b register against its matching source tree."""
        predecessor = "f0e138d6bccc27010d1425d947480f68aa01d3e2"
        original = _register_text_at(predecessor)
        baseline_before = checker.BASELINE_PATH.read_bytes()
        original_read_text = Path.read_text

        def predecessor_read_text(path: Path, *args: object, **kwargs: object) -> str:
            try:
                relative = path.relative_to(checker.REPO_ROOT).as_posix()
            except ValueError:
                return original_read_text(path, *args, **kwargs)
            return _git_text(predecessor, relative)

        with mock.patch.object(Path, "read_text", new=predecessor_read_text):
            once = checker._c21b_surgical_identity_text(original)
            twice = checker._c21b_surgical_identity_text(once)

        self.assertNotEqual(original, once)  # noqa: PT009
        assert once == twice
        assert baseline_before == checker.BASELINE_PATH.read_bytes()
        migrated = json.loads(once)
        for census in migrated["reference_censuses"]:
            for probe in census["probes"]:
                observed_refs = probe["observed_refs"]
                assert len(observed_refs) == len(set(observed_refs)), (
                    f"ds5_c21b_observed_identity_duplicate:{census['census_id']}:{probe['kind']}"
                )
        assert (
            sum(
                "#ts-identity=" in reference
                for census in migrated["reference_censuses"]
                for probe in census["probes"]
                for reference in probe["observed_refs"]
            ),
            sum(
                "#ts-identity=" in reference
                for finding in migrated["supplemental_findings"]
                if "authority_sink" in finding
                for reference in finding["evidence_refs"]
            ),
            sum(
                "#ts-identity=" in reference
                for finding in migrated["supplemental_findings"]
                if "authority_sink" not in finding
                for reference in finding["evidence_refs"]
            ),
        ) == (28, 118, 7)
        assert (
            sum(
                reference in self._BOUNDS_ONLY_REFS for reference in self._live_references(migrated)
            )
            == 6
        )
        current = REGISTER_PATH.read_text(encoding="utf-8")
        self.assertEqual(  # noqa: PT009
            current, checker._c21b_surgical_identity_text(current)
        )

    def test_c21b_validator_replays_migrated_protected_probe_identities(self) -> None:
        """The live probe consumer compares canonical C21a identities, not navigation lines."""
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        errors = checker.validate_register(data, live_probes=True, report_parity=False)
        probe_suffix = "census-browser-signing-protected-live:reference_count"
        assert [error for error in errors if error.endswith(probe_suffix)] == []

    def test_c21b_protected_probe_retains_hybrid_identity_multiplicity(self) -> None:
        """A duplicated protected construct remains drift even when its content relocates."""
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        source_path = "apps/runtime-dashboard/src/features/runs/route.tsx"
        target_path = checker.REPO_ROOT / source_path
        original = target_path.read_text(encoding="utf-8")
        duplicated = (
            original
            + "\nexport const c19DuplicateProtectedRoutes = [\n"
            + '  "public/decisions/:signedId",\n'
            + '  "public/decisions/:signedId",\n'
            + "] as const;\n"
        )
        original_read_text = Path.read_text

        def read_text_override(path: Path, *args: object, **kwargs: object) -> str:
            if path == target_path:
                return duplicated
            return original_read_text(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", new=read_text_override):
            errors = checker.validate_register(
                data,
                live_probes=True,
                report_parity=False,
            )

        probe_suffix = "census-browser-signing-protected-live:reference_count"
        assert "census_observation_drift:" + probe_suffix in errors
        assert "census_expected_count_drift:" + probe_suffix in errors

    def test_c21b_probe_mode_preserves_legacy_and_fails_closed_on_invalid_modes(self) -> None:
        """Legacy equality stays exact while mixed and unmappable identity probes fail closed."""
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        census = next(
            row
            for row in data["reference_censuses"]
            if row["census_id"] == "census-browser-signing-protected-live"
        )
        identity_reference = census["probes"][0]["observed_refs"][0]

        assert checker._probe_observation_matches_stored_mode(
            ["apps/runtime-dashboard/src/example.ts:1"], ["apps/runtime-dashboard/src/example.ts:1"]
        ) == (True, None)
        assert checker._probe_observation_matches_stored_mode(
            ["apps/runtime-dashboard/src/example.ts:1"], ["apps/runtime-dashboard/src/example.ts:2"]
        ) == (False, None)
        assert checker._probe_observation_matches_stored_mode(
            [identity_reference, "apps/runtime-dashboard/src/example.ts:1"],
            ["apps/runtime-dashboard/src/example.ts:1"],
        ) == (
            None,
            "census_identity_mode_mixed",
        )
        assert checker._probe_observation_matches_stored_mode(
            [identity_reference], ["README.md:1"]
        ) == (
            None,
            "census_identity_observation_unmappable:README.md:1",
        )

    def test_c21b_real_gate_ignores_moved_construct_and_rejects_rename(self) -> None:
        """The governed gate binds the migrated construct identity, never its line."""
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        source_path = "apps/runtime-dashboard/src/api/hooks/useAuthMe.ts"
        stored_references = [
            reference
            for reference in self._live_references(data)
            if reference.startswith(f"{source_path}#ts-identity=")
        ]
        assert len(stored_references) == 1
        stored_reference = stored_references[0]

        target_path = checker.REPO_ROOT / source_path
        original = target_path.read_text(encoding="utf-8")
        block = """async function fetchAuthMe(): Promise<AuthMePayload> {
  const response = await authAwareRuntimeFetch(
    new Request(buildRuntimeApiUrl("/api/v1/auth/me"), {
      headers: {
        accept: "application/json",
      },
    }),
  );
  const contentType = response.headers.get("content-type") ?? "";
  const payload = contentType.includes("application/json")
    ? await response.json()
    : null;

  if (!response.ok || !payload) {
    throw createRuntimeApiError(
      response,
      payload,
      "Failed to load auth principal",
    );
  }

  return authMeSchema.parse(payload);
}
"""
        assert original.count(block) == 1
        without_block = original.replace(block, "", 1)
        insertion = without_block.index("export const FALLBACK_AUTH_ME")
        moved = without_block[:insertion] + block + "\n" + without_block[insertion:]
        renamed = moved.replace(
            "fetchAuthMe",
            "fetchCurrentAuthMe",
            1,
        )
        original_read_text = Path.read_text

        def validate_with_source(source: str) -> list[str]:
            def read_text_override(path: Path, *args: object, **kwargs: object) -> str:
                if path == target_path:
                    return source
                return original_read_text(path, *args, **kwargs)

            with mock.patch.object(Path, "read_text", new=read_text_override):
                return checker.validate_register(
                    data,
                    live_probes=False,
                    report_parity=False,
                )

        assert validate_with_source(moved) == []
        assert [
            "typescript_reference_binding_missing_or_renamed:" + stored_reference
        ] == validate_with_source(renamed)

    def test_c21c_surgical_writer_is_idempotent_with_navigation_residual(self) -> None:
        """The governed writer leaves only the 11 declared navigation lines."""
        predecessor = _register_text_at("ceccb074658240e1161aa8d85e5f2707dd2d698b")
        predecessor_references = set(self._live_references(json.loads(predecessor)))
        original = REGISTER_PATH.read_text(encoding="utf-8")
        historical_aliases = {
            # C07b moved its structured owner from the dashboard manifest to
            # the package-owned generator dependency; preserve the predecessor
            # as history while asserting the current writer's canonical key.
            "packages/runtime-api-client/package.json:36": (
                "apps/runtime-dashboard/package.json:166"
            ),
        }
        for (
            legacy_reference,
            structured_identity,
        ) in checker._C21C_FROZEN_STRUCTURED_IDENTITIES.items():
            self.assertIn(  # noqa: PT009
                historical_aliases.get(legacy_reference, legacy_reference),
                predecessor_references,
            )
            encoded_identity = json.dumps(structured_identity, ensure_ascii=False)
            encoded_legacy = json.dumps(legacy_reference, ensure_ascii=False)
            self.assertEqual(  # noqa: PT009
                1, original.count(encoded_identity)
            )
            original = original.replace(encoded_identity, encoded_legacy, 1)
        once = checker._c21c_surgical_identity_text(original)
        twice = checker._c21c_surgical_identity_text(once)
        self.assertNotEqual(original, once)  # noqa: PT009
        self.assertEqual(  # noqa: PT009
            REGISTER_PATH.read_text(encoding="utf-8"), once
        )
        assert once == twice
        data = json.loads(once)
        references = self._live_references(data)
        structured = [reference for reference in references if "#structured-identity=" in reference]
        remaining_lines = [
            reference for reference in references if self._LINE_REFERENCE_RE.match(reference)
        ]
        assert set(checker._C21C_FROZEN_STRUCTURED_IDENTITIES.values()) == set(structured)
        assert len(structured) == 4
        assert len(remaining_lines) == 11

    def test_c21c_real_gate_ignores_json_move_but_rejects_rename_and_content(
        self,
    ) -> None:
        """The full governed validator turns on selector/value identity, not line."""
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        source_path = "architecture/atlas_surfaces/ds4-waist-debt-register.json"
        stored_references = [
            reference
            for reference in self._live_references(data)
            if reference.startswith(f"{source_path}#structured-identity=")
        ]
        assert len(stored_references) == 1
        selected_reference = next(
            reference
            for reference in stored_references
            if "ds4-waist-cgf-disposition"
            in json.loads(
                base64.urlsafe_b64decode(
                    reference.split("#structured-identity=", 1)[1]
                    + "=" * (-len(reference.split("#structured-identity=", 1)[1]) % 4)
                )
            )["selector"]
        )
        target_path = checker.REPO_ROOT / source_path
        original = json.loads(target_path.read_text(encoding="utf-8"))
        moved_data = copy.deepcopy(original)
        moved_data["entries"] = list(reversed(moved_data["entries"]))
        moved = json.dumps(moved_data, sort_keys=True, indent=4, ensure_ascii=False) + "\n"
        renamed_data = copy.deepcopy(moved_data)
        renamed_row = next(
            row for row in renamed_data["entries"] if row["debt_id"] == "ds4-waist-cgf-disposition"
        )
        renamed_row["debt_id"] = "renamed-cgf-disposition"
        renamed = json.dumps(renamed_data, sort_keys=True, indent=4, ensure_ascii=False) + "\n"
        changed_data = copy.deepcopy(moved_data)
        changed_row = next(
            row for row in changed_data["entries"] if row["debt_id"] == "ds4-waist-cgf-disposition"
        )
        changed_row["closure_truth"] += " Rewritten."
        changed = json.dumps(changed_data, sort_keys=True, indent=4, ensure_ascii=False) + "\n"
        original_read_text = Path.read_text

        def validate_with_source(source: str) -> list[str]:
            def read_text_override(path: Path, *args: object, **kwargs: object) -> str:
                if path == target_path:
                    return source
                return original_read_text(path, *args, **kwargs)

            with mock.patch.object(Path, "read_text", new=read_text_override):
                return checker.validate_register(data, live_probes=False, report_parity=False)

        assert validate_with_source(moved) == []
        assert ["structured_reference_selector_missing_or_renamed:" + selected_reference] == [
            error
            for error in validate_with_source(renamed)
            if error.startswith("structured_reference_")
        ]
        assert ["structured_reference_content_drift:" + selected_reference] == [
            error
            for error in validate_with_source(changed)
            if error.startswith("structured_reference_")
        ]


class DS8StrangleCoverageTests(unittest.TestCase):
    """Pin the complete DS8 T0/source-freeze estate and generic falsifiers."""

    BASE_COMMIT = "9e6a43b53d11166e90df376940cb34ff15b77289"
    SOURCE_COMMIT = "fd43342f87fda34c6123a8f5f4791f8e3236b4f9"
    WRITER_HEAD_COMMIT = "c393090ab35c242b03314cd2095d195c4e188fc3"

    @classmethod
    def setUpClass(cls) -> None:
        cls.coverage = checker.build_ds8_strangle_coverage(
            baseline_commit=cls.BASE_COMMIT,
            source_commit=cls.SOURCE_COMMIT,
        )

    def test_complete_denominator_and_assignments_are_exact(self) -> None:
        coverage = self.coverage
        assert coverage["predicate_provenance"] == "independently_reconciled"
        assert not coverage["family_complete"]
        assert coverage["baseline"]["all"] == {"files": 207, "physical_lines": 38544}
        assert coverage["baseline"]["production"] == {"files": 145, "physical_lines": 26502}
        assert coverage["baseline"]["tests"] == {"files": 57, "physical_lines": 11575}
        assert coverage["baseline"]["stories"] == {"files": 5, "physical_lines": 467}
        assignments = coverage["assignments"]
        paths = [row["path"] for row in assignments]
        assert len(paths) == len(set(paths))
        assert len(paths) == 217
        dispositions = Counter(row["disposition"] for row in assignments)
        assert dispositions["in_scope"] == 8
        assert dispositions["surface_out_of_scope"] == 137
        assert dispositions["verification_companion"] == 57
        assert dispositions["retained"] == 5
        assert dispositions["new_in_slice"] == 10
        deferred = [row for row in assignments if row["disposition"] == "surface_out_of_scope"]
        assert deferred
        assert all(
            row["owner_team"] == "team-design"
            and row["capability_state"] == "surface_out_of_scope"
            and row["exit_condition"] == "approved_named_successor_slice_moves_row"
            and row["successor_slice"] is None
            for row in deferred
        )
        assert (
            checker.validate_ds8_strangle_coverage(
                coverage,
                expected_baseline_commit=self.BASE_COMMIT,
                expected_source_commit=self.SOURCE_COMMIT,
            )
            == []
        )

    def test_generic_walk_rejects_missing_duplicate_stale_and_nonexistent(self) -> None:
        assert (
            checker.ds8_strangle_corruption_probes(
                self.coverage,
                expected_baseline_commit=self.BASE_COMMIT,
                expected_source_commit=self.SOURCE_COMMIT,
            )
            == []
        )

    def test_writer_rechecks_bytes_but_persistent_gate_tracks_path_roles(self) -> None:
        poisoned = dict(checker._ds8_live_sources())
        target = next(iter(poisoned))
        poisoned[target] += b"// post-census drift\n"
        with mock.patch.object(checker, "_ds8_live_sources", return_value=poisoned):
            assert (
                checker.validate_ds8_strangle_coverage(
                    self.coverage,
                    expected_baseline_commit=self.BASE_COMMIT,
                    expected_source_commit=self.SOURCE_COMMIT,
                )
                == []
            )
            with pytest.raises(ValueError, match="byte reconciliation failed"):
                checker.build_ds8_strangle_coverage(
                    baseline_commit=self.BASE_COMMIT,
                    source_commit=self.SOURCE_COMMIT,
                    require_live_source_match=True,
                )

    def test_reconciled_later_lane_paths_do_not_enter_ds8_coverage(self) -> None:
        live = checker._ds8_live_sources()
        ds16_path = "apps/runtime-dashboard/src/features/runs/export/authorityValueTwin.ts"
        assert ds16_path in live
        assert ds16_path not in {row["path"] for row in self.coverage["assignments"]}
        downstream_tree = {
            **live,
            "apps/runtime-dashboard/src/features/runs/downstream-only.ts": b"",
        }
        downstream_tree.pop(next(iter(self.coverage["assignments"]))["path"])
        with mock.patch.object(checker, "_ds8_live_sources", return_value=downstream_tree):
            assert (
                checker.validate_ds8_strangle_coverage(
                    self.coverage,
                    expected_baseline_commit=self.BASE_COMMIT,
                    expected_source_commit=self.SOURCE_COMMIT,
                )
                == []
            )

    def test_writer_head_is_distinct_from_ds8_coverage_source(self) -> None:
        assert self.SOURCE_COMMIT == checker.DS8_STRANGLE_SOURCE_COMMIT
        assert self.WRITER_HEAD_COMMIT == checker.DS8_STRANGLE_WRITER_HEAD_COMMIT
        assert checker.DS8_STRANGLE_SOURCE_COMMIT != checker.DS8_STRANGLE_WRITER_HEAD_COMMIT

        def git_text(*arguments: str) -> str:
            if arguments == ("symbolic-ref", "-q", "HEAD"):
                return "refs/heads/codex/atlas-ds8-planning\n"
            if arguments == ("rev-parse", "HEAD"):
                return checker.DS8_STRANGLE_WRITER_HEAD_COMMIT + "\n"
            raise AssertionError(arguments)

        completed = mock.Mock(returncode=0, stdout="")
        with (
            mock.patch.object(checker, "_ds8_git_text", side_effect=git_text),
            mock.patch.object(
                checker.subprocess,
                "run",
                side_effect=(completed, completed, completed),
            ),
        ):
            checker._ds8_writer_fence()

    def test_status_candidate_reanchors_only_reconciled_receipts(self) -> None:
        prefix = checker._ds8_coordinate_prefix()
        opening_register = checker._ds8_git_text(
            "show",
            f"{self.WRITER_HEAD_COMMIT}:{prefix}"
            "architecture/atlas_surfaces/frontend-disposition-register.json",
        )
        opening_status = checker._ds8_git_text(
            "show",
            f"{self.WRITER_HEAD_COMMIT}:{prefix}"
            "architecture/atlas_surfaces/status-retirement-inventory.json",
        )
        refreshed_register = checker._refresh_supplemental_findings_text(opening_register)
        register_candidate = checker._ds8_register_candidate_text(
            refreshed_register,
            self.coverage,
        )
        candidate = checker._ds8_status_inventory_candidate_text(
            opening_status,
            register_bytes=register_candidate.encode("utf-8"),
        )
        assert checker.STATUS_INVENTORY_PATH.read_text(encoding="utf-8") == candidate
        opening = json.loads(opening_status)
        parsed = json.loads(candidate)
        expected = copy.deepcopy(opening)
        expected["sources"]["ds19"]["sha256"] = parsed["sources"]["ds19"]["sha256"]
        for key in ("canonical_sha256", "types_sha256"):
            expected["sources"]["generated_client"][key] = parsed["sources"]["generated_client"][
                key
            ]
        expected_status_row = next(
            entry
            for entry in expected["entries"]
            if entry["unit_id"] == "status-inline-review-surface"
        )
        expected_consumer = next(
            entry
            for entry in expected_status_row["consumers"]
            if entry["path"].endswith("/DataIntelligencePanel.tsx")
        )
        expected_consumer["line"] = 1212
        assert expected == parsed

        generated = parsed["sources"]["generated_client"]
        assert (
            checker._sha256(checker.REPO_ROOT / generated["canonical_path"])
            == generated["canonical_sha256"]
        )
        assert (
            checker._sha256(checker.REPO_ROOT / generated["types_path"])
            == generated["types_sha256"]
        )
        row = next(
            entry
            for entry in parsed["entries"]
            if entry["unit_id"] == "status-inline-review-surface"
        )
        consumer = next(
            entry
            for entry in row["consumers"]
            if entry["path"].endswith("/DataIntelligencePanel.tsx")
        )
        assert consumer["line"] == 1212
        assert checker._status_line_leaf_count(parsed) == 387
        assert checker._string_leaf_count(parsed, "#ts-identity=") == 30
        assert (
            checker._ds8_status_candidate_errors(
                parsed, register_bytes=register_candidate.encode("utf-8")
            )
            == []
        )
        debt = checker.status_checker._load_json(  # type: ignore[attr-defined]
            checker.status_checker.WAIST_DEBT_PATH
        )
        original_status_sha256 = checker.status_checker._sha256  # type: ignore[attr-defined]
        opening_register_hash = checker._ds8_digest(opening_register.encode("utf-8"))

        def opening_sha256(path: Path) -> str:
            if path == checker.status_checker.DS19_PATH:
                return opening_register_hash
            return original_status_sha256(path)

        with mock.patch.object(
            checker.status_checker,
            "_sha256",
            side_effect=opening_sha256,
        ):
            opening_diagnostics = checker.status_checker.validate_inventory(
                opening,
                debt,
            )
        candidate_diagnostics = checker.status_checker.validate_inventory(
            parsed,
            debt,
        )
        owned_opening_diagnostics = [
            "inventory_source_hash_drift:packages/runtime-api-client/canonicalRuntimeApiClient.ts",
            "inventory_source_hash_drift:packages/runtime-api-client/types.ts",
            "status_consumers_drift:status-inline-review-surface",
        ]
        assert Counter([*candidate_diagnostics, *owned_opening_diagnostics]) == Counter(
            opening_diagnostics
        )
        assert len(opening_diagnostics) == 16
        assert len(candidate_diagnostics) == 13
        receipt = "".join(f"{diagnostic}\n" for diagnostic in candidate_diagnostics).encode()
        assert len(receipt) == 887
        assert (
            hashlib.sha256(receipt).hexdigest()
            == "511bfd68fea9232d15e33a577859121ca61501a4824a8535ccfd16551ffa17f9"
        )

    def test_companion_baseline_candidate_reanchors_only_three_source_bytes(
        self,
    ) -> None:
        original = checker._ds8_git_text(
            "show",
            (
                f"{self.WRITER_HEAD_COMMIT}:"
                + checker._ds8_coordinate_prefix()
                + "architecture/atlas_surfaces/frontend-baseline-debt-manifest.json"
            ),
        )
        candidate = checker._ds8_baseline_manifest_candidate_text(original)
        assert candidate == checker._ds8_baseline_manifest_candidate_text(candidate)
        original_data = json.loads(original)
        candidate_data = json.loads(candidate)
        original_rows = {
            (row["cluster_id"], row["path"]): row
            for row in original_data["lint"]["resolution_content_bindings"]
        }
        candidate_rows = {
            (row["cluster_id"], row["path"]): row
            for row in candidate_data["lint"]["resolution_content_bindings"]
        }
        changed = {key for key in original_rows if original_rows[key] != candidate_rows[key]}
        assert changed == checker.DS8_BASELINE_CONTENT_REANCHORS
        for key in changed:
            row = candidate_rows[key]
            assert (
                hashlib.sha256((checker.REPO_ROOT / row["path"]).read_bytes()).hexdigest()
                == row["sha256"]
            )
        assert checker.validate_baseline_manifest(candidate_data) == []

    def test_companion_reference_reanchors_resolve_without_peer_drift(self) -> None:
        original = _register_text_at(self.WRITER_HEAD_COMMIT)
        refreshed = checker._refresh_supplemental_findings_text(original)
        self.assertNotEqual(original, refreshed)  # noqa: PT009
        original_rows = {
            row["finding_id"]: row for row in json.loads(original)["supplemental_findings"]
        }
        refreshed_rows = {
            row["finding_id"]: row for row in json.loads(refreshed)["supplemental_findings"]
        }
        for finding_id, source_path in checker.DS8_COMPANION_REFERENCE_PATHS.items():
            before = original_rows[finding_id]
            after = refreshed_rows[finding_id]
            assert {**before, "evidence_refs": after["evidence_refs"]} == after
            references = [
                reference
                for reference in after["evidence_refs"]
                if reference.startswith(source_path + "#")
            ]
            assert len(references) == 1
            errors = (
                checker._typescript_identity_reference_errors(references)
                if "#ts-identity=" in references[0]
                else checker._structured_identity_reference_errors(references)
            )
            assert errors == []
        self.assertEqual(  # noqa: PT009
            refreshed,
            checker._refresh_supplemental_findings_text(refreshed),
        )

    def test_register_writer_is_surgical_and_idempotent(self) -> None:
        original = checker._ds8_git_text(
            "show",
            (
                f"{self.WRITER_HEAD_COMMIT}:"
                + checker._ds8_coordinate_prefix()
                + "architecture/atlas_surfaces/frontend-disposition-register.json"
            ),
        )
        once = checker._ds8_register_candidate_text(original, self.coverage)
        twice = checker._ds8_register_candidate_text(once, self.coverage)
        assert once == twice
        parsed = json.loads(once)
        assert parsed["schema_version"] == "1.1"
        self.assertEqual(  # noqa: PT009
            "1.0", parsed["storage_construction_census"]["schema_version"]
        )
        original_data = json.loads(original)
        parsed.pop("ds8_strangle_coverage")
        parsed["schema_version"] = original_data["schema_version"]
        assert original_data == parsed

    def test_failure_atomic_writer_succeeds_idempotently_and_rolls_back(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = [root / name for name in ("register", "report", "status", "baseline")]
            originals = {path: f"old-{index}\n" for index, path in enumerate(paths)}
            candidates = {path: f"new-{index}\n" for index, path in enumerate(paths)}
            for path, content in originals.items():
                path.write_text(content, encoding="utf-8")
                path.chmod(0o640)

            def validate_new() -> list[str]:
                return [
                    str(path)
                    for path, expected in candidates.items()
                    if path.read_text(encoding="utf-8") != expected
                ]

            checker._failure_atomic_write_texts(candidates, validate_after=validate_new)
            checker._failure_atomic_write_texts(candidates, validate_after=validate_new)
            assert candidates == {path: path.read_text(encoding="utf-8") for path in paths}
            assert all(path.stat().st_mode & 511 == 416 for path in paths)
            assert list(root.glob(".*.tmp")) == []

            for path, content in originals.items():
                path.write_text(content, encoding="utf-8")
            real_replace = checker.os.replace
            calls = 0

            def fail_fourth(source: object, target: object) -> None:
                nonlocal calls
                calls += 1
                if calls == 4:
                    raise OSError("injected fourth promotion failure")
                real_replace(source, target)

            with (
                mock.patch.object(checker.os, "replace", side_effect=fail_fourth),
                pytest.raises(OSError, match="fourth promotion"),
            ):
                checker._failure_atomic_write_texts(candidates, validate_after=validate_new)
            assert originals == {path: path.read_text(encoding="utf-8") for path in paths}
            assert list(root.glob(".*.tmp")) == []

            for path, content in originals.items():
                path.write_text(content, encoding="utf-8")
            real_fsync = checker._fsync_directory
            fsync_calls = 0

            def fail_fourth_fsync(path: Path) -> None:
                nonlocal fsync_calls
                fsync_calls += 1
                if fsync_calls == 4:
                    raise OSError("injected post-replace fsync failure")
                real_fsync(path)

            with (
                mock.patch.object(
                    checker,
                    "_fsync_directory",
                    side_effect=fail_fourth_fsync,
                ),
                pytest.raises(OSError, match="post-replace fsync"),
            ):
                checker._failure_atomic_write_texts(
                    candidates,
                    validate_after=validate_new,
                )
            assert originals == {path: path.read_text(encoding="utf-8") for path in paths}
            assert list(root.glob(".*.tmp")) == []

    def test_staging_and_pre_promote_failures_leave_no_residue(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = [root / name for name in ("register", "report", "status", "baseline")]
            originals = dict.fromkeys(paths, "old\n")
            candidates = dict.fromkeys(paths, "new\n")
            for path in paths:
                path.write_text(originals[path], encoding="utf-8")
            real_stage = checker._stage_same_directory
            stage_calls = 0

            def fail_second_stage(path: Path, payload: bytes) -> Path:
                nonlocal stage_calls
                stage_calls += 1
                if stage_calls == 2:
                    raise OSError("injected staging failure")
                return real_stage(path, payload)

            with (
                mock.patch.object(checker, "_stage_same_directory", side_effect=fail_second_stage),
                pytest.raises(OSError, match="staging failure"),
            ):
                checker._failure_atomic_write_texts(candidates, validate_after=lambda: [])
            assert list(root.glob(".*.tmp")) == []
            assert originals == {path: path.read_text(encoding="utf-8") for path in paths}
            with (
                mock.patch.object(checker.os, "replace") as replace,
                pytest.raises(ValueError, match="pre-promote"),
            ):
                checker._failure_atomic_write_texts(
                    candidates,
                    validate_after=lambda: [],
                    pre_promote=lambda: (_ for _ in ()).throw(ValueError("pre-promote fence")),
                )
            replace.assert_not_called()
            assert list(root.glob(".*.tmp")) == []

    def test_complete_row_projection_is_reported(self) -> None:
        projection = checker._ds8_strangle_report_projection(self.coverage)
        assert "**145**" in projection
        assert "**8**" in projection
        assert "**137**" in projection
        for row in self.coverage["assignments"]:
            assert projection.count(f"`{row['path']}`") == 1


class DS8BPostFreezeTransitionTests(unittest.TestCase):
    """Pin DS8-B's own delta without absorbing post-C07 estate changes."""

    BASE_COMMIT = "23a2c797bececb1757253aa4f1e8ef5999c81601"
    SOURCE_COMMIT = "40226aafe0f668d87aa52fda696cc72fec0be0b5"

    @classmethod
    def setUpClass(cls) -> None:
        cls.historical = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))[
            "ds8_strangle_coverage"
        ]
        cls.transition = checker.build_ds8b_post_freeze_transition(
            baseline_commit=cls.BASE_COMMIT,
            source_commit=cls.SOURCE_COMMIT,
            historical_coverage=cls.historical,
        )

    def test_complete_delta_and_historical_binding_are_exact(self) -> None:
        transition = self.transition
        assert transition["transition_complete"]
        assert transition["changed_existing_path_count"] == 1
        assert transition["new_path_count"] == 5
        assert transition["transition_path_count"] == 6
        assert transition["historical_binding"]["assignment_count"] == 217
        assert transition["historical_binding"]["deferred_count"] == 137
        assert [row["path"] for row in transition["assignments"]] == [
            "apps/runtime-dashboard/src/features/runs/api/useCaseInspection.test.tsx",
            "apps/runtime-dashboard/src/features/runs/api/useCaseInspection.ts",
            "apps/runtime-dashboard/src/features/runs/routes/CaseWorkspacePage.parity.test.tsx",
            "apps/runtime-dashboard/src/features/runs/routes/CaseWorkspacePage.test.tsx",
            "apps/runtime-dashboard/src/features/runs/routes/CaseWorkspacePage.tsx",
            "apps/runtime-dashboard/src/features/runs/routes/CycleBoardConsumerCensus.test.ts",
        ]
        assert not checker.validate_ds8b_post_freeze_transition(
            transition,
            self.historical,
            expected_baseline_commit=self.BASE_COMMIT,
            expected_source_commit=self.SOURCE_COMMIT,
        )

    def test_generic_walk_rejects_all_required_corruptions(self) -> None:
        assert not checker.ds8b_post_freeze_corruption_probes(
            self.transition,
            self.historical,
            expected_baseline_commit=self.BASE_COMMIT,
            expected_source_commit=self.SOURCE_COMMIT,
        )

    def test_surgical_writer_preserves_the_217_row_historical_value(self) -> None:
        prefix = checker._ds8_coordinate_prefix()
        base_register = checker._ds8_git_text(
            "show",
            f"{self.BASE_COMMIT}:{prefix}"
            "architecture/atlas_surfaces/frontend-disposition-register.json",
        )
        base_data = json.loads(base_register)
        original_history = copy.deepcopy(base_data["ds8_strangle_coverage"])
        once = checker._ds8b_register_candidate_text(base_register, self.transition)
        twice = checker._ds8b_register_candidate_text(once, self.transition)
        assert once == twice
        parsed = json.loads(once)
        assert parsed["schema_version"] == "1.2"
        assert parsed["ds8_strangle_coverage"] == original_history
        assert not checker._historical_register_projection_schema_errors(
            parsed,
            top_level_fields=("ds8b_post_freeze_transition",),
        )
        malformed = copy.deepcopy(parsed)
        malformed["ds8b_post_freeze_transition"] = {}
        assert checker._historical_register_projection_schema_errors(
            malformed,
            top_level_fields=("ds8b_post_freeze_transition",),
        )
        parsed.pop("ds8b_post_freeze_transition")
        parsed["schema_version"] = base_data["schema_version"]
        assert parsed == base_data

    def test_writer_live_fence_rejects_post_freeze_source_drift(self) -> None:
        poisoned = dict(checker._ds8_live_sources())
        target = next(iter(poisoned))
        poisoned[target] += b"// post-DS8-B drift\n"
        with (
            mock.patch.object(
                checker,
                "_ds8_live_sources",
                return_value=poisoned,
            ),
            pytest.raises(ValueError, match="byte reconciliation failed"),
        ):
            checker.build_ds8b_post_freeze_transition(
                baseline_commit=self.BASE_COMMIT,
                source_commit=self.SOURCE_COMMIT,
                historical_coverage=self.historical,
                require_live_source_match=True,
            )

    def test_status_companion_maps_only_the_two_regeneration_drifts(self) -> None:
        prefix = checker._ds8_coordinate_prefix()
        opening_register = checker._ds8_git_text(
            "show",
            f"{self.SOURCE_COMMIT}:{prefix}"
            "architecture/atlas_surfaces/frontend-disposition-register.json",
        )
        opening_status_text = checker._ds8_git_text(
            "show",
            f"{self.SOURCE_COMMIT}:{prefix}"
            "architecture/atlas_surfaces/status-retirement-inventory.json",
        )
        opening_status = json.loads(opening_status_text)
        register_candidate = checker._ds8b_register_candidate_text(
            opening_register,
            self.transition,
        )
        self.assertNotIn(  # noqa: PT009
            "ds8b_post_freeze_transition",
            json.loads(opening_register),
        )
        self.assertEqual(  # noqa: PT009
            self.transition,
            json.loads(register_candidate).get("ds8b_post_freeze_transition"),
        )
        original_status = opening_status
        status_candidate = json.loads(
            checker._ds8_status_inventory_candidate_text(
                opening_status_text,
                register_bytes=register_candidate.encode("utf-8"),
            )
        )
        expected = copy.deepcopy(original_status)
        expected["sources"]["ds19"]["sha256"] = checker._ds8_digest(
            register_candidate.encode("utf-8")
        )
        generated = expected["sources"]["generated_client"]
        generated["canonical_sha256"] = checker._sha256(
            checker.REPO_ROOT / generated["canonical_path"]
        )
        generated["types_sha256"] = checker._sha256(checker.REPO_ROOT / generated["types_path"])
        assert status_candidate == expected
        assert not checker._ds8_status_candidate_errors(
            status_candidate,
            register_bytes=register_candidate.encode("utf-8"),
        )

        debt = checker.status_checker._load_json(checker.status_checker.WAIST_DEBT_PATH)
        original_status_sha256 = checker.status_checker._sha256
        opening_register_hash = checker._ds8_digest(opening_register.encode("utf-8"))

        def opening_sha256(path: Path) -> str:
            if path == checker.status_checker.DS19_PATH:
                return opening_register_hash
            return original_status_sha256(path)

        with mock.patch.object(
            checker.status_checker,
            "_sha256",
            side_effect=opening_sha256,
        ):
            opening = checker.status_checker.validate_inventory(opening_status, debt)
        live = checker.status_checker.validate_inventory(
            checker._load_json(checker.STATUS_INVENTORY_PATH), debt
        )
        regeneration_drifts = {
            "inventory_source_hash_drift:packages/runtime-api-client/canonicalRuntimeApiClient.ts",
            "inventory_source_hash_drift:packages/runtime-api-client/types.ts",
        }
        assert regeneration_drifts <= set(opening)
        assert regeneration_drifts <= set(live)
        assert Counter(opening) == Counter(live)

    def test_complete_transition_projection_is_reported(self) -> None:
        projection = checker._ds8b_transition_report_projection(self.transition)
        assert "**217 rows**" in projection
        assert "**137 deferrals**" in projection
        for row in self.transition["assignments"]:
            assert projection.count(f"`{row['path']}`") == 1


class DS9C07AdjudicationTests(unittest.TestCase):
    """Prove C07 owns exactly its 13 roots and five authority findings."""

    def test_all_18_opening_objects_have_one_checked_disposition(self) -> None:
        """Derive, validate, and atomically project the exact DS9 family."""
        predecessor = "b7006c2b2bdbf49a96d1d0b88030cda2388b008e"
        historical = _register_text_at(predecessor)
        current = REGISTER_PATH.read_text(encoding="utf-8")
        historical_targets = {
            label: historical[start:end]
            for label, start, end in checker._ds9_c07_target_spans(historical)
        }
        current_target_spans = checker._ds9_c07_target_spans(current)
        self.assertEqual(  # noqa: PT009
            set(historical_targets),
            {label for label, _start, _end in current_target_spans},
        )
        original = current
        for label, start, end in reversed(current_target_spans):
            original = original[:start] + historical_targets[label] + original[end:]
        scan = checker._authority_presentation_scan()
        candidate = checker._ds9_c07_register_candidate_text(original, scan=scan)
        self.assertNotEqual(original, candidate)  # noqa: PT009
        self.assertEqual(current, candidate)  # noqa: PT009
        data = json.loads(candidate)
        entries = {row["unit_id"]: row for row in data["entries"]}
        errors: list[str] = []
        checker._validate_ds9_c07_adjudication(data, entries, errors)

        self.assertEqual([], errors)  # noqa: PT009
        self.assertEqual(  # noqa: PT009
            set(checker.DS9_C07_ROOT_SCOPE),
            set(checker.DS9_C07_ROOT_SCOPE) & set(entries),
        )
        authority_rows = [
            row
            for row in data["supplemental_findings"]
            if row["finding_id"] in checker.DS9_C07_AUTHORITY_FINDING_IDS
        ]
        self.assertEqual(  # noqa: PT009
            len(checker.DS9_C07_ROOT_SCOPE) + len(checker.DS9_C07_AUTHORITY_FINDING_IDS),
            len(checker.DS9_C07_ROOT_SCOPE) + len(authority_rows),
        )

        captured: dict[Path, str] = {}

        def capture_atomic_family(
            candidates: dict[Path, str],
            *,
            validate_after: object,
            pre_promote: object,
        ) -> None:
            del validate_after
            assert callable(pre_promote)
            pre_promote()
            captured.update(candidates)

        opening_texts = {
            checker.REGISTER_PATH: original,
            checker.REPORT_PATH: checker.render_report(json.loads(original)),
        }
        opening_status = checker._load_json(checker.STATUS_INVENTORY_PATH)
        opening_status["sources"]["ds19"]["sha256"] = checker._ds8_digest(original.encode("utf-8"))
        opening_texts[checker.STATUS_INVENTORY_PATH] = (
            json.dumps(opening_status, indent=2, ensure_ascii=False) + "\n"
        )
        original_read_text = Path.read_text

        def opening_read_text(path: Path, *args: object, **kwargs: object) -> str:
            if path in opening_texts:
                return opening_texts[path]
            return original_read_text(path, *args, **kwargs)

        c13_receipt = checker._c13_independent_print_receipt()
        c06_source = (
            checker.REPO_ROOT
            / "apps/runtime-dashboard/src/features/runs/domain/publicationPacket.ts"
        )
        with (
            mock.patch.object(Path, "read_text", new=opening_read_text),
            _c13_evidence_snapshot(
                c13_receipt,
                extra={
                    c06_source: checker._c03_git_bytes(
                        "show",
                        "e5730cf6a7349d9da276fa9557d61501e0b65c8a:policy-engine/"
                        "apps/runtime-dashboard/src/features/runs/domain/"
                        "publicationPacket.ts",
                    )
                },
            ),
            mock.patch.object(checker, "_ds9_c07_writer_fence"),
            mock.patch.object(
                checker,
                "_failure_atomic_write_texts",
                side_effect=capture_atomic_family,
            ),
        ):
            summary = checker._write_ds9_human_decision_integrity_family()

        self.assertEqual(  # noqa: PT009
            {
                checker.REGISTER_PATH,
                checker.REPORT_PATH,
                checker.STATUS_INVENTORY_PATH,
            },
            set(captured),
        )
        self.assertEqual(candidate, captured[checker.REGISTER_PATH])  # noqa: PT009
        self.assertEqual(  # noqa: PT009
            checker.render_report(data), captured[checker.REPORT_PATH]
        )
        storage_start, storage_end, _storage = checker._json_top_level_object_span(
            candidate,
            "storage_construction_census",
        )
        anchor = '"semantic_class_provenance":'
        anchor_end = candidate.index(anchor, storage_start, storage_end) + len(anchor)
        unrelated_storage_byte = candidate[:anchor_end] + " " + candidate[anchor_end:]
        self.assertTrue(  # noqa: PT009
            checker._ds9_c07_preservation_errors(
                original,
                unrelated_storage_byte,
            )
        )
        status = json.loads(captured[checker.STATUS_INVENTORY_PATH])
        self.assertEqual(  # noqa: PT009
            checker._ds8_digest(candidate.encode("utf-8")),
            status["sources"]["ds19"]["sha256"],
        )
        self.assertEqual(  # noqa: PT009
            {"root_objects": 13, "authority_findings": 5, "objects": 18},
            summary,
        )


class Ds18TimeSemanticsCoverageTests(unittest.TestCase):
    """Reject a moving or marker-only DS18 render denominator."""

    @staticmethod
    def _legacy_non_anchor_source_fields(current: str) -> str:
        """Build a legacy-key fixture without changing any stored values."""
        coverage_start, coverage_end, _coverage = checker._json_top_level_object_span(
            current, "ds18_time_semantics_coverage"
        )
        files_start, files_end, _files = checker._json_field_value_span(
            current,
            field="files",
            within=(coverage_start, coverage_end),
        )
        surface_start, surface_end, _surface = checker._json_top_level_object_span(
            current, checker.DS17_CONFIDENCE_LEDGER_RISK_SPEND_FIELD
        )
        roles_start, roles_end, _roles = checker._json_field_value_span(
            current,
            field="roles",
            within=(surface_start, surface_end),
        )
        replacements = [
            (
                files_start,
                files_end,
                current[files_start:files_end]
                .replace('"component_name":', '"component_identity":')
                .replace('"source_row":', '"line":'),
            ),
            (
                roles_start,
                roles_end,
                current[roles_start:roles_end].replace('"source_row":', '"line":'),
            ),
        ]
        legacy = current
        for start, end, replacement in sorted(replacements, reverse=True):
            legacy = legacy[:start] + replacement + legacy[end:]
        return legacy

    def test_persisted_roots_use_neutral_label_and_coordinate_names(self) -> None:
        """Scanner labels and coordinates cannot masquerade as client bindings."""
        scan = checker._ds18_time_semantics_scan()

        coverage = checker._build_ds18_time_semantics_coverage(scan)
        roots = [root for row in coverage["files"] for root in row["roots"]]

        self.assertTrue(roots)  # noqa: PT009
        self.assertTrue(  # noqa: PT009
            all("component_name" in root for root in roots)
        )
        self.assertTrue(  # noqa: PT009
            all("component_identity" not in root for root in roots)
        )
        self.assertTrue(all("source_row" in root for root in roots))  # noqa: PT009
        self.assertTrue(all("line" not in root for root in roots))  # noqa: PT009

    def test_non_anchor_source_field_migration_is_surgical_and_idempotent(
        self,
    ) -> None:
        """Rename false binding keys without rewriting peer or lineage bytes."""
        current = REGISTER_PATH.read_text(encoding="utf-8")
        original = self._legacy_non_anchor_source_fields(current)
        coverage_start, coverage_end, opening_coverage = checker._json_top_level_object_span(
            original, "ds18_time_semantics_coverage"
        )
        _files_start, _files_end, opening_files = checker._json_field_value_span(
            original,
            field="files",
            within=(coverage_start, coverage_end),
        )
        expected_renamed = sum(
            "component_identity" in root for row in opening_files for root in row["roots"]
        )
        expected_source_lines = sum(
            "line" in root for row in opening_files for root in row["roots"]
        )
        opening_roles = json.loads(original)[checker.DS17_CONFIDENCE_LEDGER_RISK_SPEND_FIELD][
            "roles"
        ]
        expected_ds17_source_lines = sum("line" in role["declaration"] for role in opening_roles)
        self.assertGreater(expected_renamed, 0)  # noqa: PT009
        self.assertEqual(expected_renamed, expected_source_lines)  # noqa: PT009
        self.assertEqual(6, expected_ds17_source_lines)  # noqa: PT009

        candidate, renamed = checker._non_anchor_source_fields_candidate_text(original)

        candidate_coverage_start, candidate_coverage_end, candidate_coverage = (
            checker._json_top_level_object_span(candidate, "ds18_time_semantics_coverage")
        )
        _candidate_files_start, _candidate_files_end, candidate_files = (
            checker._json_field_value_span(
                candidate,
                field="files",
                within=(candidate_coverage_start, candidate_coverage_end),
            )
        )
        self.assertEqual(  # noqa: PT009
            {
                "ds18_component_labels": expected_renamed,
                "ds18_source_lines": expected_source_lines,
                "ds17_source_lines": expected_ds17_source_lines,
            },
            renamed,
        )
        self.assertEqual(  # noqa: PT009
            opening_coverage["historical_lineage"],
            candidate_coverage["historical_lineage"],
        )
        self.assertTrue(  # noqa: PT009
            all(
                "component_name" in root
                and "component_identity" not in root
                and "source_row" in root
                and "line" not in root
                for row in candidate_files
                for root in row["roots"]
            )
        )
        self.assertTrue(  # noqa: PT009
            all(
                "source_row" in role["declaration"] and "line" not in role["declaration"]
                for role in json.loads(candidate)[checker.DS17_CONFIDENCE_LEDGER_RISK_SPEND_FIELD][
                    "roles"
                ]
            )
        )
        repeated, repeated_renamed = checker._non_anchor_source_fields_candidate_text(candidate)
        self.assertEqual(candidate, repeated)  # noqa: PT009
        self.assertEqual(  # noqa: PT009
            {
                "ds18_component_labels": 0,
                "ds18_source_lines": 0,
                "ds17_source_lines": 0,
            },
            repeated_renamed,
        )

    def test_non_anchor_source_field_migration_rejects_ambiguous_root_label(
        self,
    ) -> None:
        """A root may carry the legacy or current label key, never both."""
        original = REGISTER_PATH.read_text(encoding="utf-8")
        ambiguous = original.replace(
            '"component_name": "App",',
            '"component_identity": "App",\n              "component_name": "App",',
            1,
        )
        self.assertNotEqual(original, ambiguous)  # noqa: PT009

        with self.assertRaisesRegex(  # noqa: PT027
            ValueError, "DS18 root component label is ambiguous"
        ):
            checker._non_anchor_source_fields_candidate_text(ambiguous)

    def test_non_anchor_source_field_migration_cli_is_exclusive_and_idempotent(
        self,
    ) -> None:
        """The operator path schema-validates one bounded, repeatable write."""
        current = REGISTER_PATH.read_text(encoding="utf-8")
        original = self._legacy_non_anchor_source_fields(current)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / REGISTER_PATH.name
            target.write_text(original, encoding="utf-8")
            with mock.patch.object(checker, "REGISTER_PATH", target):
                self.assertEqual(  # noqa: PT009
                    0,
                    checker.main(["--migrate-non-anchor-source-fields"]),
                )
                migrated = target.read_text(encoding="utf-8")
                self.assertNotEqual(original, migrated)  # noqa: PT009
                self.assertEqual(  # noqa: PT009
                    [], checker._schema_errors(json.loads(migrated), checker.SCHEMA_PATH)
                )
                self.assertEqual(  # noqa: PT009
                    0,
                    checker.main(["--migrate-non-anchor-source-fields"]),
                )
                self.assertEqual(  # noqa: PT009
                    migrated, target.read_text(encoding="utf-8")
                )
                self.assertEqual(  # noqa: PT009
                    1,
                    checker.main(["--migrate-non-anchor-source-fields", "--check"]),
                )
                self.assertEqual(  # noqa: PT009
                    migrated, target.read_text(encoding="utf-8")
                )

    def test_complete_current_register_is_admitted(self) -> None:
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        errors: list[str] = []

        checker._validate_ds18_time_semantics_coverage(data, errors)

        self.assertEqual([], errors)  # noqa: PT009

    def test_file_and_root_denominators_cannot_self_attest(self) -> None:
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        coverage = data["ds18_time_semantics_coverage"]

        missing_file = copy.deepcopy(data)
        missing_file["ds18_time_semantics_coverage"]["files"].pop()
        file_errors: list[str] = []
        checker._validate_ds18_time_semantics_coverage(missing_file, file_errors)
        self.assertTrue(  # noqa: PT009
            any(
                "ds18_time_semantics_landing_slice_reconciliation_required" in error
                for error in file_errors
            )
        )

        row_with_root = next(row for row in coverage["files"] if row["roots"])
        missing_root = copy.deepcopy(data)
        target = next(
            row
            for row in missing_root["ds18_time_semantics_coverage"]["files"]
            if row["path"] == row_with_root["path"]
        )
        target["roots"].pop()
        root_errors: list[str] = []
        checker._validate_ds18_time_semantics_coverage(missing_root, root_errors)
        self.assertTrue(  # noqa: PT009
            any("ds18_time_semantics_root_inventory_drift" in error for error in root_errors)
        )

    def test_decision_root_requires_fresh_behavior_not_a_ds4_marker(self) -> None:
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        corrupted = copy.deepcopy(data)
        decision_root = next(
            root
            for row in corrupted["ds18_time_semantics_coverage"]["files"]
            for root in row["roots"]
            if root["classification"] == "decision_bearing"
        )
        decision_root["behavioral_evidence"][0]["sha256"] = "sha256:" + "0" * 64

        errors: list[str] = []
        checker._validate_ds18_time_semantics_coverage(corrupted, errors)

        self.assertTrue(  # noqa: PT009
            any("ds18_time_semantics_behavioral_evidence_drift" in error for error in errors)
        )

    def test_post_freeze_root_is_the_landing_slices_red(self) -> None:
        data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
        assert (
            data["ds18_time_semantics_coverage"]["frontend_freeze_commit"]
            == "3011c9584a0327661c8f5a9b695a1769ddb64385"
        )
        frozen_scan = checker._ds18_time_semantics_scan()
        historical_errors: list[str] = []
        checker._validate_ds18_historical_time_semantics_coverage(
            data["ds18_time_semantics_coverage"],
            frozen_scan,
            historical_errors,
        )
        self.assertEqual([], historical_errors)  # noqa: PT009

        later_scan = copy.deepcopy(frozen_scan)
        later_scan["files"].append(
            {
                "path": "apps/runtime-dashboard/src/features/later/LaterDecision.tsx",
                "source_sha256": "sha256:" + "1" * 64,
                "roots": [
                    {
                        "column": 1,
                        "component_identity": "LaterDecision",
                        "kind": "jsx",
                        "line": 1,
                        "root_id": "later-decision:jsx:1:1",
                        "time_semantics_label_render_count": 0,
                    }
                ],
            }
        )
        landing_errors: list[str] = []
        checker._validate_ds18_time_semantics_coverage(
            data,
            landing_errors,
            scan=later_scan,
        )
        self.assertTrue(  # noqa: PT009
            any("landing_slice_reconciliation_required" in error for error in landing_errors)
        )

    def test_reconciled_direct_roots_bind_independent_behavioral_evidence(
        self,
    ) -> None:
        """Each reviewed direct root binds its own selector, bytes, and proof."""
        path_ref = "apps/runtime-dashboard/src/features/runs/components/AcquisitionRouteDetail.tsx"
        structural_test_ref = (
            "apps/runtime-dashboard/src/features/runs/components/"
            "AcquisitionRouteDetail.structural.test.tsx"
        )
        run_test_ref = (
            "apps/runtime-dashboard/src/features/runs/components/"
            "AcquisitionRouteDetail.run.test.tsx"
        )
        scan = {
            "exclusion_policy": "production_source_only",
            "file_count": 1,
            "file_manifest_sha256": "sha256:" + "a" * 64,
            "files": [
                {
                    "path": path_ref,
                    "receipt_kind": "render_roots",
                    "roots": [
                        {
                            "component_identity": "AcquisitionRouteDetail",
                            "root_id": "route-detail:structural",
                            "root_source_sha256": "sha256:" + "1" * 64,
                            "time_semantics_label_render_count": 1,
                        },
                        {
                            "component_identity": "AcquisitionRouteDetail",
                            "root_id": "route-detail:run",
                            "root_source_sha256": "sha256:" + "2" * 64,
                            "time_semantics_label_render_count": 1,
                        },
                        {
                            "component_identity": "AcquisitionRouteDetail",
                            "root_id": "route-detail:interaction-only",
                            "root_source_sha256": "sha256:" + "3" * 64,
                            "time_semantics_label_render_count": 0,
                        },
                    ],
                    "source_sha256": "sha256:" + "b" * 64,
                }
            ],
            "root_count": 3,
            "root_manifest_sha256": "sha256:" + "c" * 64,
            "source_root": "apps/runtime-dashboard/src",
        }
        with (
            mock.patch.object(
                checker,
                "DS18_TIME_SEMANTICS_BEHAVIOR_TESTS",
                {path_ref: [structural_test_ref, run_test_ref]},
            ),
            mock.patch.object(
                checker,
                "DS18_TIME_SEMANTICS_CROSS_FILE_INHERITANCE",
                {},
            ),
            mock.patch.object(
                checker,
                "DS18_TIME_SEMANTICS_DIRECT_FILES",
                set(),
            ),
            mock.patch.object(
                checker,
                "DS18_TIME_SEMANTICS_RECONCILED_DIRECT_ROOTS",
                {
                    path_ref: {
                        (
                            "AcquisitionRouteDetail",
                            0,
                            "sha256:" + "1" * 64,
                        ): (structural_test_ref,),
                        (
                            "AcquisitionRouteDetail",
                            1,
                            "sha256:" + "2" * 64,
                        ): (run_test_ref,),
                    }
                },
                create=True,
            ),
            mock.patch.object(
                checker,
                "DS18_TIME_SEMANTICS_ROOT_INHERITANCE",
                {},
            ),
            mock.patch.object(
                checker,
                "DS18_TIME_SEMANTICS_STRICT_PROJECTION_FILES",
                set(),
            ),
            mock.patch.object(
                checker,
                "_ds18_source_receipt",
                side_effect=lambda ref: {
                    "path": ref,
                    "sha256": "sha256:" + "d" * 64,
                },
            ),
        ):
            coverage = checker._build_ds18_time_semantics_coverage(scan)

        roots = coverage["files"][0]["roots"]
        self.assertEqual(2, coverage["decision_bearing_root_count"])  # noqa: PT009
        self.assertEqual(  # noqa: PT009
            ["decision_bearing", "decision_bearing", "non_decision_bearing"],
            [root["classification"] for root in roots],
        )
        self.assertEqual(  # noqa: PT009
            [structural_test_ref],
            [row["path"] for row in roots[0]["behavioral_evidence"]],
        )
        self.assertEqual(  # noqa: PT009
            [run_test_ref],
            [row["path"] for row in roots[1]["behavioral_evidence"]],
        )

    def test_legacy_direct_file_rejects_a_second_label_bearing_root(self) -> None:
        """Legacy file evidence cannot auto-admit a newly added decision branch."""
        path_ref = "apps/runtime-dashboard/src/features/example/Legacy.tsx"
        test_ref = "apps/runtime-dashboard/src/features/example/Legacy.test.tsx"
        scan = _ds18_synthetic_scan(
            path_ref,
            [
                _ds18_synthetic_root("Legacy", "opening", "1", label_count=1),
                _ds18_synthetic_root("Legacy", "added", "2", label_count=1),
            ],
        )
        with (
            _ds18_synthetic_constants(path_ref, test_ref),
            mock.patch.object(
                checker,
                "DS18_TIME_SEMANTICS_DIRECT_FILES",
                {path_ref},
            ),
            pytest.raises(ValueError, match="exactly one"),
        ):
            checker._build_ds18_time_semantics_coverage(scan)

    def test_reconciled_direct_root_rejects_undeclared_label_root(self) -> None:
        """A new label-bearing branch cannot inherit another root's admission."""
        path_ref = "apps/runtime-dashboard/src/features/example/Decision.tsx"
        test_ref = "apps/runtime-dashboard/src/features/example/Decision.test.tsx"
        scan = _ds18_synthetic_scan(
            path_ref,
            [
                _ds18_synthetic_root("Decision", "declared", "1", label_count=1),
                _ds18_synthetic_root("Decision", "undeclared", "2", label_count=1),
            ],
        )
        with (
            _ds18_synthetic_constants(path_ref, test_ref),
            mock.patch.object(
                checker,
                "DS18_TIME_SEMANTICS_RECONCILED_DIRECT_ROOTS",
                {
                    path_ref: {
                        ("Decision", 0, "sha256:" + "1" * 64): (test_ref,),
                    }
                },
            ),
            pytest.raises(ValueError, match="label-bearing root set"),
        ):
            checker._build_ds18_time_semantics_coverage(scan)

    def test_reconciled_direct_root_rejects_occurrence_retargeting(self) -> None:
        """An occurrence selector cannot silently bind different root bytes."""
        path_ref = "apps/runtime-dashboard/src/features/example/Decision.tsx"
        test_ref = "apps/runtime-dashboard/src/features/example/Decision.test.tsx"
        scan = _ds18_synthetic_scan(
            path_ref,
            [
                _ds18_synthetic_root("Decision", "inserted", "2", label_count=1),
            ],
        )
        with (
            _ds18_synthetic_constants(path_ref, test_ref),
            mock.patch.object(
                checker,
                "DS18_TIME_SEMANTICS_RECONCILED_DIRECT_ROOTS",
                {
                    path_ref: {
                        ("Decision", 0, "sha256:" + "1" * 64): (test_ref,),
                    }
                },
            ),
            pytest.raises(ValueError, match="root digest disagrees"),
        ):
            checker._build_ds18_time_semantics_coverage(scan)

    def test_inherited_target_cannot_already_be_a_direct_root(self) -> None:
        """Inheritance cannot downgrade or duplicate a directly evidenced root."""
        path_ref = "apps/runtime-dashboard/src/features/example/Decision.tsx"
        test_ref = "apps/runtime-dashboard/src/features/example/Decision.test.tsx"
        root_hash = "sha256:" + "1" * 64
        scan = _ds18_synthetic_scan(
            path_ref,
            [_ds18_synthetic_root("Decision", "direct", "1", label_count=1)],
        )
        with (
            _ds18_synthetic_constants(path_ref, test_ref),
            mock.patch.object(
                checker,
                "DS18_TIME_SEMANTICS_RECONCILED_DIRECT_ROOTS",
                {
                    path_ref: {
                        ("Decision", 0, root_hash): (test_ref,),
                    }
                },
            ),
            mock.patch.object(
                checker,
                "DS18_TIME_SEMANTICS_ROOT_INHERITANCE",
                {path_ref: {("Decision", 0, root_hash): ((path_ref, "Decision", 0, root_hash),)}},
            ),
            pytest.raises(ValueError, match="already a direct decision root"),
        ):
            checker._build_ds18_time_semantics_coverage(scan)

    def test_landing_refresh_preserves_an_armed_frontend_freeze(self) -> None:
        """Regeneration must reconcile the landing without disarming its gate."""
        freeze = "3011c9584a0327661c8f5a9b695a1769ddb64385"
        opening = {
            "ds18_time_semantics_coverage": {
                "frontend_freeze_commit": freeze,
            }
        }
        scan = {"files": []}
        rebuilt = {"frontend_freeze_commit": freeze}
        with (
            mock.patch.object(
                checker,
                "_ds18_time_semantics_scan",
                return_value=scan,
            ),
            mock.patch.object(
                checker,
                "_build_ds18_time_semantics_coverage",
                return_value=rebuilt,
            ) as build,
        ):
            refreshed = checker._refresh_ds18_time_semantics_coverage(opening)

        self.assertIs(rebuilt, refreshed)  # noqa: PT009
        build.assert_called_once_with(scan, frontend_freeze_commit=freeze)

    def test_root_scoped_inheritance_does_not_upgrade_a_sibling_root(self) -> None:
        """A reviewed wrapper inherits one owner without relabelling its sibling."""
        path_ref = "apps/runtime-dashboard/src/features/example/Conditional.tsx"
        test_ref = "apps/runtime-dashboard/src/features/example/Conditional.test.tsx"
        scan = {
            "exclusion_policy": "production_source_only",
            "file_count": 1,
            "file_manifest_sha256": "sha256:" + "a" * 64,
            "files": [
                {
                    "path": path_ref,
                    "receipt_kind": "render_roots",
                    "roots": [
                        {
                            "component_identity": "FirstDecision",
                            "root_id": "first",
                            "root_source_sha256": "sha256:" + "1" * 64,
                            "time_semantics_label_render_count": 1,
                        },
                        {
                            "component_identity": "Sibling",
                            "root_id": "sibling",
                            "root_source_sha256": "sha256:" + "2" * 64,
                            "time_semantics_label_render_count": 0,
                        },
                        {
                            "component_identity": "Conditional",
                            "root_id": "wrapper",
                            "root_source_sha256": "sha256:" + "3" * 64,
                            "time_semantics_label_render_count": 0,
                        },
                    ],
                    "source_sha256": "sha256:" + "b" * 64,
                }
            ],
            "root_count": 3,
            "root_manifest_sha256": "sha256:" + "c" * 64,
            "source_root": "apps/runtime-dashboard/src",
        }
        with (
            mock.patch.object(
                checker,
                "DS18_TIME_SEMANTICS_BEHAVIOR_TESTS",
                {path_ref: [test_ref]},
            ),
            mock.patch.object(
                checker,
                "DS18_TIME_SEMANTICS_CROSS_FILE_INHERITANCE",
                {},
            ),
            mock.patch.object(
                checker,
                "DS18_TIME_SEMANTICS_DIRECT_FILES",
                {path_ref},
            ),
            mock.patch.object(
                checker,
                "DS18_TIME_SEMANTICS_RECONCILED_DIRECT_ROOTS",
                {},
            ),
            mock.patch.object(
                checker,
                "DS18_TIME_SEMANTICS_ROOT_INHERITANCE",
                {
                    path_ref: {
                        ("Conditional", 0, "sha256:" + "3" * 64): (
                            (
                                path_ref,
                                "FirstDecision",
                                0,
                                "sha256:" + "1" * 64,
                            ),
                        )
                    }
                },
            ),
            mock.patch.object(
                checker,
                "DS18_TIME_SEMANTICS_STRICT_PROJECTION_FILES",
                set(),
            ),
            mock.patch.object(
                checker,
                "_ds18_source_receipt",
                return_value={"path": test_ref, "sha256": "sha256:" + "d" * 64},
            ),
        ):
            coverage = checker._build_ds18_time_semantics_coverage(scan)

        roots = coverage["files"][0]["roots"]
        self.assertEqual(1, coverage["decision_bearing_root_count"])  # noqa: PT009
        self.assertEqual(1, coverage["inherits_admitted_dom_root_count"])  # noqa: PT009
        self.assertEqual("non_decision_bearing", roots[1]["classification"])  # noqa: PT009
        self.assertEqual("inherits_admitted_dom", roots[2]["classification"])  # noqa: PT009
        self.assertEqual("first", roots[2]["inherited_from"]["root_id"])  # noqa: PT009


class Ds17ConfidenceLedgerRiskSpendRegistrationTests(unittest.TestCase):
    """Bind the DS17 surface to executable sources, tests, and DS18 roots."""

    OPENING_REVISION: ClassVar[str] = "4f6b0ae802bd2bde5ba63512250737bdb4a664f0"
    DS17_PATHS: ClassVar[set[str]] = {
        "apps/runtime-dashboard/src/api/queryKeys.ts",
        "apps/runtime-dashboard/src/features/runs/api/useConfidenceLedgerRiskSpend.ts",
        "apps/runtime-dashboard/src/features/runs/components/ConditionalDeltaFigure.tsx",
        "apps/runtime-dashboard/src/features/runs/components/ConfidenceLedgerRiskSpend.tsx",
        "apps/runtime-dashboard/src/features/runs/domain/confidenceLedgerRiskSpend.ts",
        "apps/runtime-dashboard/src/features/runs/export/confidenceLedgerRiskSpendTwin.ts",
        "apps/runtime-dashboard/src/features/runs/routes/CycleBoardPage.tsx",
    }
    DIRECT_PATHS: ClassVar[set[str]] = {
        "apps/runtime-dashboard/src/features/runs/components/ConditionalDeltaFigure.tsx",
        "apps/runtime-dashboard/src/features/runs/components/ConfidenceLedgerRiskSpend.tsx",
        "apps/runtime-dashboard/src/features/runs/routes/CycleBoardPage.tsx",
    }

    def test_live_builder_derives_six_roles_five_edges_and_governed_scope(
        self,
    ) -> None:
        """Removing any real declaration/call/import must make construction fail."""
        block = checker._build_ds17_confidence_ledger_risk_spend_surface()

        self.assertEqual("DS17", block["owner_slice"])  # noqa: PT009
        self.assertEqual("recomputed", block["predicate_provenance"])  # noqa: PT009
        self.assertEqual(6, block["role_count"])  # noqa: PT009
        self.assertEqual(5, block["edge_count"])  # noqa: PT009
        self.assertEqual(  # noqa: PT009
            {
                "conditional_figure",
                "cycle_board_consumer",
                "domain_validator",
                "exact_twin",
                "governed_projection",
                "panel",
            },
            {row["role_id"] for row in block["roles"]},
        )
        self.assertEqual(  # noqa: PT009
            {
                "packet_schema_version": (
                    "policyos.runtime.confidence_ledger_risk_spend_packet.v1"
                ),
                "projection_id": "confidence-ledger-risk-spend",
                "projection_rule_version": ("policyos.runtime.confidence_ledger_risk_spend.v1"),
                "protected_action": "protected-action://ds17/review-risk-spend",
                "specialized_query_identity": [
                    "runtime",
                    "exports",
                    "governed-projections",
                    "confidence-ledger-risk-spend",
                    {"representation": "specialized-v1"},
                ],
                "stable_address": (
                    "/api/v1/exports/governed-projections/confidence-ledger-risk-spend"
                ),
            },
            block["governed_scope"],
        )
        self.assertEqual(  # noqa: PT009
            checker._canonical_sha256(block["role_manifest"]),
            block["role_manifest_sha256"].removeprefix("sha256:"),
        )
        self.assertEqual(  # noqa: PT009
            checker._canonical_sha256(block["edge_manifest"]),
            block["edge_manifest_sha256"].removeprefix("sha256:"),
        )
        for role in block["roles"]:
            self.assertTrue(role["behavioral_evidence"])  # noqa: PT009
            self.assertTrue(  # noqa: PT009
                (checker.REPO_ROOT / role["source"]["path"]).is_file()
            )
            self.assertTrue(  # noqa: PT009
                all(
                    (checker.REPO_ROOT / receipt["path"]).is_file()
                    for receipt in role["behavioral_evidence"]
                )
            )

    def test_validator_names_absence_scope_role_edge_and_manifest_drift(
        self,
    ) -> None:
        """A plausible-looking DS17 block cannot self-attest its real graph."""
        errors: list[str] = []
        checker._validate_ds17_confidence_ledger_risk_spend_surface({}, errors)
        self.assertEqual(  # noqa: PT009
            ["ds17_confidence_ledger_risk_spend_surface_missing"], errors
        )

        block = checker._build_ds17_confidence_ledger_risk_spend_surface()
        mutations = {
            "scope": lambda value: value["governed_scope"].__setitem__(
                "projection_id", "confidence-ledger-adjacent"
            ),
            "role_source": lambda value: value["roles"][0]["source"].__setitem__(
                "sha256", "sha256:" + "0" * 64
            ),
            "edge": lambda value: value["edges"][0].__setitem__("to_role", "panel"),
            "role_manifest": lambda value: value.__setitem__(
                "role_manifest_sha256", "sha256:" + "0" * 64
            ),
            "edge_manifest": lambda value: value.__setitem__(
                "edge_manifest_sha256", "sha256:" + "0" * 64
            ),
        }
        expected_fragments = {
            "scope": "scope_drift",
            "role_source": "role_source_drift",
            "edge": "edge_drift",
            "role_manifest": "role_manifest_hash_drift",
            "edge_manifest": "edge_manifest_hash_drift",
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label):
                corrupted = copy.deepcopy(block)
                mutate(corrupted)
                candidate = {"ds17_confidence_ledger_risk_spend_surface": corrupted}
                mutation_errors: list[str] = []
                checker._validate_ds17_confidence_ledger_risk_spend_surface(
                    candidate,
                    mutation_errors,
                )
                self.assertTrue(  # noqa: PT009
                    any(expected_fragments[label] in error for error in mutation_errors),
                    mutation_errors,
                )

    def test_validator_rejects_each_non_optional_visual_role(self) -> None:
        """The conditional figure and exact twin cannot disappear independently."""
        block = checker._build_ds17_confidence_ledger_risk_spend_surface()
        for role_id in ("conditional_figure", "exact_twin"):
            with self.subTest(role_id=role_id):
                corrupted = copy.deepcopy(block)
                corrupted["roles"] = [
                    row for row in corrupted["roles"] if row["role_id"] != role_id
                ]
                errors: list[str] = []
                checker._validate_ds17_confidence_ledger_risk_spend_surface(
                    {"ds17_confidence_ledger_risk_spend_surface": corrupted},
                    errors,
                )
                self.assertTrue(  # noqa: PT009
                    any(
                        error == f"ds17_confidence_ledger_role_missing:{role_id}"
                        for error in errors
                    ),
                    errors,
                )

    def test_ast_builder_rejects_validation_bypass_with_identifier_retained(
        self,
    ) -> None:
        """The governed projection must call the validator, not merely import it."""
        path_ref = "apps/runtime-dashboard/src/features/runs/api/useConfidenceLedgerRiskSpend.ts"
        source = (checker.REPO_ROOT / path_ref).read_text(encoding="utf-8")
        original = "return evaluateConfidenceLedgerProtectedQuery({"
        bypass = "return bypassConfidenceLedgerProtectedQuery({"
        self.assertEqual(1, source.count(original))  # noqa: PT009
        mutated = source.replace(original, bypass, 1)
        self.assertIn("evaluateConfidenceLedgerProtectedQuery", mutated)  # noqa: PT009

        with pytest.raises(
            ValueError,
            match="governed_projection_to_domain_validator",
        ):
            checker._build_ds17_confidence_ledger_risk_spend_surface(
                source_overrides={path_ref: mutated}
            )

    def test_behavioral_evidence_rejects_import_with_identifier_only_use(
        self,
    ) -> None:
        """An imported role name outside a test execution is not evidence."""
        path_ref = (
            "apps/runtime-dashboard/src/features/runs/components/ConditionalDeltaFigure.test.tsx"
        )
        scan = checker._ds17_typescript_surface_scan_uncached(
            {
                path_ref: """
import { ConditionalDeltaFigure } from "./ConditionalDeltaFigure";
void ConditionalDeltaFigure;
"""
            }
        )

        with (
            mock.patch.object(
                checker,
                "_ds17_typescript_surface_scan",
                return_value=scan,
            ),
            pytest.raises(ValueError, match="behavioral evidence"),
        ):
            checker._build_ds17_confidence_ledger_risk_spend_surface()

    def test_panel_to_exact_twin_rejects_unlinked_test_cooccurrence(
        self,
    ) -> None:
        """Panel render and twin call must share one root-dataflow path."""
        path_ref = (
            "apps/runtime-dashboard/src/features/runs/export/confidenceLedgerRiskSpendTwin.test.tsx"
        )
        scan = checker._ds17_typescript_surface_scan_uncached(
            {
                path_ref: """
import { render } from "@testing-library/react";
import { ConfidenceLedgerRiskSpend } from "@/features/runs/components/ConfidenceLedgerRiskSpend";
import { evaluateConfidenceLedgerRiskSpendTwin } from "./confidenceLedgerRiskSpendTwin";

it("keeps the panel and twin inputs unrelated", () => {
  render(<ConfidenceLedgerRiskSpend projection={null as never} />);
  evaluateConfidenceLedgerRiskSpendTwin("<div>forged</div>" as never);
});
"""
            }
        )

        with (
            mock.patch.object(
                checker,
                "_ds17_typescript_surface_scan",
                return_value=scan,
            ),
            pytest.raises(ValueError, match="panel_to_exact_twin"),
        ):
            checker._build_ds17_confidence_ledger_risk_spend_surface()

    def test_behavioral_evidence_resolves_alias_and_rejects_shadowing(
        self,
    ) -> None:
        """Runtime aliases bind, while a shadowed alias fails closed."""
        path_ref = (
            "apps/runtime-dashboard/src/features/runs/components/ConditionalDeltaFigure.test.tsx"
        )
        alias_source = """
import { render } from "@testing-library/react";
import { ConditionalDeltaFigure as Figure } from "./ConditionalDeltaFigure";

it("renders the imported role alias", () => {
  render(<Figure packet={null as never} row={null as never} />);
});
"""
        alias_scan = checker._ds17_typescript_surface_scan_uncached({path_ref: alias_source})
        with mock.patch.object(
            checker,
            "_ds17_typescript_surface_scan",
            return_value=alias_scan,
        ):
            checker._build_ds17_confidence_ledger_risk_spend_surface()

        shadowed_scan = checker._ds17_typescript_surface_scan_uncached(
            {
                path_ref: alias_source.replace(
                    "render(<Figure packet={null as never} row={null as never} />);",
                    "const Figure = () => null;\n  render(<Figure />);",
                )
            }
        )
        with (
            mock.patch.object(
                checker,
                "_ds17_typescript_surface_scan",
                return_value=shadowed_scan,
            ),
            pytest.raises(ValueError, match="behavioral evidence"),
        ):
            checker._build_ds17_confidence_ledger_risk_spend_surface()

        inactive_sources = {
            "skipped": alias_source.replace(
                'it("renders the imported role alias"',
                'it.skip("renders the imported role alias"',
            ),
            "statically_dead": alias_source.replace(
                "  render(<Figure packet={null as never} row={null as never} />);",
                "  if (false) {\n"
                "    render(<Figure packet={null as never} row={null as never} />);\n"
                "  }",
            ),
        }
        for label, inactive_source in inactive_sources.items():
            with self.subTest(label=label):
                inactive_scan = checker._ds17_typescript_surface_scan_uncached(
                    {path_ref: inactive_source}
                )
                with (
                    mock.patch.object(
                        checker,
                        "_ds17_typescript_surface_scan",
                        return_value=inactive_scan,
                    ),
                    pytest.raises(ValueError, match="behavioral evidence"),
                ):
                    checker._build_ds17_confidence_ledger_risk_spend_surface()

    def test_panel_to_exact_twin_accepts_one_connected_aliased_root(
        self,
    ) -> None:
        """Alias-aware dataflow joins the rendered panel root to the twin."""
        path_ref = (
            "apps/runtime-dashboard/src/features/runs/export/confidenceLedgerRiskSpendTwin.test.tsx"
        )
        scan = checker._ds17_typescript_surface_scan_uncached(
            {
                path_ref: """
import { render as mount } from "@testing-library/react";
import {
  ConfidenceLedgerRiskSpend as Surface,
} from "@/features/runs/components/ConfidenceLedgerRiskSpend";
import {
  evaluateConfidenceLedgerRiskSpendTwin as reconcile,
} from "./confidenceLedgerRiskSpendTwin";

it("passes the rendered panel root to the twin", () => {
  const view = mount(<Surface projection={null as never} />);
  const root = view.container.querySelector("[data-confidence-surface]");
  if (root === null) throw new Error("missing rendered root");
  reconcile({ root } as never);
});
"""
            }
        )
        with mock.patch.object(
            checker,
            "_ds17_typescript_surface_scan",
            return_value=scan,
        ):
            checker._build_ds17_confidence_ledger_risk_spend_surface()

    def test_behavioral_evidence_rejects_unreachable_test_registration(
        self,
    ) -> None:
        """Only tests registered by reachable active module code may execute."""
        path_ref = (
            "apps/runtime-dashboard/src/features/runs/components/ConditionalDeltaFigure.test.tsx"
        )
        imports = """
import { render } from "@testing-library/react";
import { ConditionalDeltaFigure as Figure } from "./ConditionalDeltaFigure";
"""
        render_test = """
it("renders the role", () => {
  render(<Figure packet={null as never} row={null as never} />);
});
"""
        witnesses = {
            "statically_dead_module_branch": (f"{imports}\nif (false) {{{render_test}}}\n"),
            "nested_under_skipped_test": (
                f'{imports}\nit.skip("disabled parent", () => {{{render_test}}});\n'
            ),
            "nested_under_skipped_suite": (
                f'{imports}\ndescribe.skip("disabled suite", () => {{{render_test}}});\n'
            ),
            "inside_uncalled_registration_function": (
                f"{imports}\nfunction registerRoleTest() {{{render_test}}}\n"
                "void registerRoleTest;\n"
            ),
        }

        for label, source in witnesses.items():
            with self.subTest(label=label):
                scan = checker._ds17_typescript_surface_scan_uncached({path_ref: source})
                with (
                    mock.patch.object(
                        checker,
                        "_ds17_typescript_surface_scan",
                        return_value=scan,
                    ),
                    pytest.raises(ValueError, match="behavioral evidence"),
                ):
                    checker._build_ds17_confidence_ledger_risk_spend_surface()

    def test_behavioral_evidence_accepts_reachable_registration_paths(
        self,
    ) -> None:
        """Reachable suites and called helpers register executable tests."""
        path_ref = (
            "apps/runtime-dashboard/src/features/runs/components/ConditionalDeltaFigure.test.tsx"
        )
        imports = """
import { render } from "@testing-library/react";
import { ConditionalDeltaFigure as Figure } from "./ConditionalDeltaFigure";
"""
        render_test = """
it("renders the role", () => {
  render(<Figure packet={null as never} row={null as never} />);
});
"""
        sources = {
            "reachable_suite": (f'{imports}\ndescribe("active suite", () => {{{render_test}}});\n'),
            "called_registration_helper": (
                f"{imports}\nfunction registerRoleTest() {{{render_test}}}\nregisterRoleTest();\n"
            ),
        }

        for label, source in sources.items():
            with self.subTest(label=label):
                scan = checker._ds17_typescript_surface_scan_uncached({path_ref: source})
                with mock.patch.object(
                    checker,
                    "_ds17_typescript_surface_scan",
                    return_value=scan,
                ):
                    checker._build_ds17_confidence_ledger_risk_spend_surface()

    def test_behavioral_evidence_rejects_dead_js_control_flow_matrix(
        self,
    ) -> None:
        """Only registration arms with statically proven reachability count."""
        path_ref = (
            "apps/runtime-dashboard/src/features/runs/components/ConditionalDeltaFigure.test.tsx"
        )
        imports = """
import { render } from "@testing-library/react";
import { ConditionalDeltaFigure as Figure } from "./ConditionalDeltaFigure";
"""
        test_call = """it("renders the role", () => {
  render(<Figure packet={null as never} row={null as never} />);
})"""
        witnesses = {
            "numeric_zero_if": f"if (0) {{ {test_call}; }}",
            "empty_string_if": f'if ("") {{ {test_call}; }}',
            "null_if": f"if (null) {{ {test_call}; }}",
            "undefined_if": f"if (undefined) {{ {test_call}; }}",
            "false_comparison_if": f"if (1 === 2) {{ {test_call}; }}",
            "dead_else": f"if (1) {{ void 0; }} else {{ {test_call}; }}",
            "short_circuited_and": f"0 && {test_call};",
            "short_circuited_or": f"1 || {test_call};",
            "dead_conditional_arm": f"0 ? {test_call} : 1;",
            "const_bound_falsey": (f"const enabled = 0;\nif (enabled) {{ {test_call}; }}"),
            "unknown_dynamic_guard": (
                f"declare const enabled: boolean;\nif (enabled) {{ {test_call}; }}"
            ),
            "environment_comparison": (f'if (process.env.ENABLED === "true") {{ {test_call}; }}'),
            "boolean_environment_binding": (
                f"const enabled = Boolean(process.env.ENABLED);\nif (enabled) {{ {test_call}; }}"
            ),
            "unknown_conditional": (f"declare const enabled: boolean;\nenabled ? {test_call} : 1;"),
            "unknown_and": (f"declare const enabled: boolean;\nenabled && {test_call};"),
        }

        for label, body in witnesses.items():
            with self.subTest(label=label):
                scan = checker._ds17_typescript_surface_scan_uncached(
                    {path_ref: f"{imports}\n{body}\n"}
                )
                with (
                    mock.patch.object(
                        checker,
                        "_ds17_typescript_surface_scan",
                        return_value=scan,
                    ),
                    pytest.raises(ValueError, match="behavioral evidence"),
                ):
                    checker._build_ds17_confidence_ledger_risk_spend_surface()

    def test_behavioral_evidence_accepts_proven_js_control_flow(
        self,
    ) -> None:
        """Provably selected truthy and short-circuit arms still register."""
        path_ref = (
            "apps/runtime-dashboard/src/features/runs/components/ConditionalDeltaFigure.test.tsx"
        )
        imports = """
import { render } from "@testing-library/react";
import { ConditionalDeltaFigure as Figure } from "./ConditionalDeltaFigure";
"""
        test_call = """it("renders the role", () => {
  render(<Figure packet={null as never} row={null as never} />);
})"""
        sources = {
            "truthy_number": f"if (1) {{ {test_call}; }}",
            "truthy_string": f'if ("enabled") {{ {test_call}; }}',
            "true_comparison": f"if (1 === 1) {{ {test_call}; }}",
            "reachable_and": f"1 && {test_call};",
            "reachable_or": f"0 || {test_call};",
            "reachable_conditional_arm": f"1 ? {test_call} : 0;",
            "const_bound_truthy": (f"const enabled = 1;\nif (enabled) {{ {test_call}; }}"),
            "called_helper_static_argument": (
                f"function registerRoleTest(enabled: boolean) {{\n"
                f"  if (enabled) {{ {test_call}; }}\n"
                "}\nregisterRoleTest(1 === 1);"
            ),
            "test_body_truthy": (
                'it("guards the role", () => {\n'
                '  if ("enabled") {\n'
                "    render(\n"
                "      <Figure packet={null as never} row={null as never} />,\n"
                "    );\n"
                "  }\n});"
            ),
        }

        for label, body in sources.items():
            with self.subTest(label=label):
                scan = checker._ds17_typescript_surface_scan_uncached(
                    {path_ref: f"{imports}\n{body}\n"}
                )
                with mock.patch.object(
                    checker,
                    "_ds17_typescript_surface_scan",
                    return_value=scan,
                ):
                    checker._build_ds17_confidence_ledger_risk_spend_surface()

    def test_behavioral_evidence_rejects_dead_test_body_control_flow_matrix(
        self,
    ) -> None:
        """The same reachability lattice governs an active test's body."""
        path_ref = (
            "apps/runtime-dashboard/src/features/runs/components/ConditionalDeltaFigure.test.tsx"
        )
        imports = """
import { render } from "@testing-library/react";
import { ConditionalDeltaFigure as Figure } from "./ConditionalDeltaFigure";
"""
        role_call = "render(<Figure packet={null as never} row={null as never} />)"
        witnesses = {
            "numeric_zero_if": f"if (0) {{ {role_call}; }}",
            "empty_string_if": f'if ("") {{ {role_call}; }}',
            "null_if": f"if (null) {{ {role_call}; }}",
            "undefined_if": f"if (undefined) {{ {role_call}; }}",
            "false_comparison_if": f"if (1 === 2) {{ {role_call}; }}",
            "dead_else": f"if (1) {{ void 0; }} else {{ {role_call}; }}",
            "short_circuited_and": f"0 && {role_call};",
            "short_circuited_or": f"1 || {role_call};",
            "dead_conditional_arm": f"0 ? {role_call} : 1;",
            "const_bound_falsey": (f"const enabled = 0;\nif (enabled) {{ {role_call}; }}"),
            "unknown_dynamic_guard": (
                f"declare const enabled: boolean;\nif (enabled) {{ {role_call}; }}"
            ),
            "environment_comparison": (f'if (process.env.ENABLED === "true") {{ {role_call}; }}'),
            "boolean_environment_binding": (
                f"const enabled = Boolean(process.env.ENABLED);\nif (enabled) {{ {role_call}; }}"
            ),
            "unknown_conditional": (f"declare const enabled: boolean;\nenabled ? {role_call} : 1;"),
            "unknown_and": (f"declare const enabled: boolean;\nenabled && {role_call};"),
        }

        for label, body in witnesses.items():
            with self.subTest(label=label):
                source = f'{imports}\nit("guards the role", () => {{\n{body}\n}});\n'
                scan = checker._ds17_typescript_surface_scan_uncached({path_ref: source})
                with (
                    mock.patch.object(
                        checker,
                        "_ds17_typescript_surface_scan",
                        return_value=scan,
                    ),
                    pytest.raises(ValueError, match="behavioral evidence"),
                ):
                    checker._build_ds17_confidence_ledger_risk_spend_surface()

    def test_behavioral_evidence_rejects_reference_operator_coercion(
        self,
    ) -> None:
        """Reference operands never borrow host-AST coercion in either phase."""
        path_ref = (
            "apps/runtime-dashboard/src/features/runs/components/ConditionalDeltaFigure.test.tsx"
        )
        imports = """
import { render } from "@testing-library/react";
import { ConditionalDeltaFigure as Figure } from "./ConditionalDeltaFigure";
"""
        test_call = """it("renders the role", () => {
  render(<Figure packet={null as never} row={null as never} />);
})"""
        role_call = "render(<Figure packet={null as never} row={null as never} />)"
        expressions = {
            "empty_array_concatenation": "[] + []",
            "empty_array_inequality": "[] != false",
            "zero_array_inequality": "[0] != false",
            "array_relational": "[] >= [1]",
            "reference_loose_equality": "[] == false",
            "reference_numeric_coercion": "[1] + 1",
            "reference_bitwise_coercion": "[] | 1",
            "distinct_object_strict_comparison": "({}) === ({})",
        }

        for phase in ("registration", "active_test"):
            for expression_label, expression in expressions.items():
                with self.subTest(phase=phase, expression=expression_label):
                    if phase == "registration":
                        body = f"if ({expression}) {{ {test_call}; }}"
                    else:
                        body = (
                            'it("guards the role", () => {\n'
                            f"  if ({expression}) {{ {role_call}; }}\n"
                            "});"
                        )
                    scan = checker._ds17_typescript_surface_scan_uncached(
                        {path_ref: f"{imports}\n{body}\n"}
                    )
                    with (
                        mock.patch.object(
                            checker,
                            "_ds17_typescript_surface_scan",
                            return_value=scan,
                        ),
                        pytest.raises(ValueError, match="behavioral evidence"),
                    ):
                        checker._build_ds17_confidence_ledger_risk_spend_surface()

    def test_behavioral_evidence_accepts_direct_reference_truthiness(
        self,
    ) -> None:
        """Direct object truthiness stays provable without object coercion."""
        path_ref = (
            "apps/runtime-dashboard/src/features/runs/components/ConditionalDeltaFigure.test.tsx"
        )
        imports = """
import { render } from "@testing-library/react";
import { ConditionalDeltaFigure as Figure } from "./ConditionalDeltaFigure";
"""
        test_call = """it("renders the role", () => {
  render(<Figure packet={null as never} row={null as never} />);
})"""
        role_call = "render(<Figure packet={null as never} row={null as never} />)"
        sources = {
            "array_if": f"if ([]) {{ {test_call}; }}",
            "object_if": f"if ({{}}) {{ {test_call}; }}",
            "const_array_if": (f"const enabled = [];\nif (enabled) {{ {test_call}; }}"),
            "array_and": f"[] && {test_call};",
            "object_conditional": f"({{}}) ? {test_call} : 0;",
            "active_test_array_if": (
                f'it("guards the role", () => {{\n  if ([]) {{ {role_call}; }}\n}});'
            ),
            "active_test_object_if": (
                f'it("guards the role", () => {{\n  if ({{}}) {{ {role_call}; }}\n}});'
            ),
        }

        for label, body in sources.items():
            with self.subTest(label=label):
                scan = checker._ds17_typescript_surface_scan_uncached(
                    {path_ref: f"{imports}\n{body}\n"}
                )
                with mock.patch.object(
                    checker,
                    "_ds17_typescript_surface_scan",
                    return_value=scan,
                ):
                    checker._build_ds17_confidence_ledger_risk_spend_surface()

    def test_panel_to_exact_twin_rejects_unknown_guarded_connection(
        self,
    ) -> None:
        """An unproved runtime predicate cannot authorize the twin edge."""
        path_ref = (
            "apps/runtime-dashboard/src/features/runs/export/confidenceLedgerRiskSpendTwin.test.tsx"
        )
        scan = checker._ds17_typescript_surface_scan_uncached(
            {
                path_ref: """
import { render } from "@testing-library/react";
import { ConfidenceLedgerRiskSpend } from "@/features/runs/components/ConfidenceLedgerRiskSpend";
import { evaluateConfidenceLedgerRiskSpendTwin } from "./confidenceLedgerRiskSpendTwin";

declare const enabled: boolean;
it("guards the otherwise connected edge", () => {
  evaluateConfidenceLedgerRiskSpendTwin({ root: "forged" } as never);
  if (enabled) {
    const view = render(
      <ConfidenceLedgerRiskSpend projection={null as never} />,
    );
    const root = view.container.querySelector("[data-confidence-surface]");
    evaluateConfidenceLedgerRiskSpendTwin({ root } as never);
  }
});
"""
            }
        )
        with (
            mock.patch.object(
                checker,
                "_ds17_typescript_surface_scan",
                return_value=scan,
            ),
            pytest.raises(ValueError, match="panel_to_exact_twin"),
        ):
            checker._build_ds17_confidence_ledger_risk_spend_surface()

    def test_real_ds18_builder_partitions_every_current_ds17_root(self) -> None:
        """The three owner roots admit every other current same-file root."""
        scan = checker._ds18_time_semantics_scan()
        coverage = checker._build_ds18_time_semantics_coverage(scan)
        files = [row for row in coverage["files"] if row["path"] in self.DIRECT_PATHS]
        roots = [root for row in files for root in row["roots"]]
        classes = Counter(
            (
                root["classification"],
                root.get("temporal_binding"),
            )
            for root in roots
        )

        self.assertEqual(3, len(files))  # noqa: PT009
        self.assertEqual(32, len(roots))  # noqa: PT009
        self.assertEqual(3, classes[("decision_bearing", "direct_ds4")])  # noqa: PT009
        self.assertEqual(  # noqa: PT009
            len(roots) - 3,
            classes[("inherits_admitted_dom", None)],
        )
        self.assertEqual(len(roots), sum(classes.values()))  # noqa: PT009

    def test_candidate_surgically_updates_only_ds17_and_seven_ds18_rows(
        self,
    ) -> None:
        """Any foreign row, seed, or peer-block movement is a writer failure."""
        opening_text = _register_text_at(self.OPENING_REVISION)
        candidate_text = checker._ds17_confidence_ledger_risk_spend_candidate_text(opening_text)
        repeated = checker._ds17_confidence_ledger_risk_spend_candidate_text(candidate_text)
        self.assertEqual(candidate_text, repeated)  # noqa: PT009

        opening = json.loads(opening_text)
        candidate = json.loads(candidate_text)
        self.assertNotIn(  # noqa: PT009
            "ds17_confidence_ledger_risk_spend_surface", opening
        )
        self.assertIn(  # noqa: PT009
            "ds17_confidence_ledger_risk_spend_surface", candidate
        )
        peer_opening = {
            key: value for key, value in opening.items() if key != "ds18_time_semantics_coverage"
        }
        peer_candidate = {
            key: value
            for key, value in candidate.items()
            if key
            not in {
                "ds17_confidence_ledger_risk_spend_surface",
                "ds18_time_semantics_coverage",
            }
        }
        self.assertEqual(peer_opening, peer_candidate)  # noqa: PT009

        before_coverage = opening["ds18_time_semantics_coverage"]
        after_coverage = candidate["ds18_time_semantics_coverage"]
        frozen_fields = {
            "schema_id",
            "owner_slice",
            "predicate_provenance",
            "source_root",
            "exclusion_policy",
            "scanner",
            "frontend_freeze_commit",
            "landing_slice_rule",
            "landing_slice_checker",
        }
        for field in frozen_fields:
            self.assertEqual(  # noqa: PT009
                before_coverage[field], after_coverage[field], field
            )
        before_files = {row["path"]: row for row in before_coverage["files"]}
        after_files = {row["path"]: row for row in after_coverage["files"]}
        changed_paths = {
            path_ref
            for path_ref in set(before_files) | set(after_files)
            if before_files.get(path_ref) != after_files.get(path_ref)
        }
        self.assertEqual(self.DS17_PATHS, changed_paths)  # noqa: PT009

    def test_surgical_ds18_refresh_accepts_an_owned_row_subset(self) -> None:
        """Later DS17 edits refresh exactly the owned receipts that moved."""
        opening = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))[
            "ds18_time_semantics_coverage"
        ]
        fresh = copy.deepcopy(opening)
        target = next(
            row
            for row in fresh["files"]
            if row["path"] == checker.DS17_CONFIDENCE_LEDGER_PANEL_PATH
        )
        target["source_sha256"] = "sha256:" + "0" * 64

        candidate = checker._ds17_surgical_ds18_coverage(opening, fresh)

        self.assertEqual(fresh, candidate)  # noqa: PT009

        foreign = copy.deepcopy(opening)
        foreign_target = next(
            row
            for row in foreign["files"]
            if row["path"] not in checker.DS17_CONFIDENCE_LEDGER_DS18_PATHS
        )
        foreign_target["source_sha256"] = "sha256:" + "1" * 64
        with pytest.raises(ValueError, match="DS17 DS18 foreign row drift"):
            checker._ds17_surgical_ds18_coverage(opening, foreign)

        missing = copy.deepcopy(opening)
        missing["files"] = [
            row
            for row in missing["files"]
            if row["path"] != checker.DS17_CONFIDENCE_LEDGER_PANEL_PATH
        ]
        with pytest.raises(ValueError, match="DS17 DS18 authorized row missing"):
            checker._ds17_surgical_ds18_coverage(opening, missing)

    def test_historical_ds18_validator_still_replays_the_opening_receipt(
        self,
    ) -> None:
        """The landing writer must not change the historical replay mechanism."""
        coverage = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))[
            "ds18_time_semantics_coverage"
        ]
        scanner_fields = {
            "column": "column",
            "component_name": "component_identity",
            "epoch_context_read_count": "epoch_context_read_count",
            "epoch_semantics_prop_count": "epoch_semantics_prop_count",
            "epoch_semantics_provider_render_count": ("epoch_semantics_provider_render_count"),
            "kind": "kind",
            "source_row": "line",
            "root_id": "root_id",
            "root_source_sha256": "root_source_sha256",
            "time_semantics_label_render_count": ("time_semantics_label_render_count"),
        }
        frozen_scan = {
            "source_root": coverage["source_root"],
            "exclusion_policy": coverage["exclusion_policy"],
            "file_count": coverage["source_file_count"],
            "root_count": coverage["root_count"],
            "file_manifest_sha256": coverage["file_manifest_sha256"],
            "root_manifest_sha256": coverage["root_manifest_sha256"],
            "files": [
                {
                    "path": row["path"],
                    "source_sha256": row["source_sha256"],
                    "receipt_kind": row["receipt_kind"],
                    "roots": [
                        {
                            scanner_key: root[stored_key]
                            for stored_key, scanner_key in scanner_fields.items()
                        }
                        for root in row["roots"]
                    ],
                }
                for row in coverage["files"]
            ],
        }
        errors: list[str] = []
        checker._validate_ds18_historical_time_semantics_coverage(
            coverage,
            frozen_scan,
            errors,
        )
        self.assertEqual([], errors)  # noqa: PT009

    def test_validate_register_executes_ds17_validator(self) -> None:
        """Removing the real validation call must turn this corruption green-red."""
        candidate = json.loads(
            checker._ds17_confidence_ledger_risk_spend_candidate_text(
                REGISTER_PATH.read_text(encoding="utf-8")
            )
        )
        candidate["ds17_confidence_ledger_risk_spend_surface"]["edges"][0]["to_role"] = "panel"

        with (
            mock.patch.object(checker, "_validate_producer_binding_debt_findings"),
            mock.patch.object(checker, "_validate_integrate_contract_debt_findings"),
            mock.patch.object(checker, "_authority_presentation_errors", return_value=[]),
            mock.patch.object(checker, "_supplemental_findings", return_value=[]),
            mock.patch.object(checker, "_validate_ds6_register_transition_findings"),
            mock.patch.object(checker, "_validate_ds11_trust_presentation_transition_findings"),
            mock.patch.object(checker, "_schema_errors", return_value=["schema:test-stop"]),
        ):
            errors = checker.validate_register(
                candidate,
                live_probes=False,
                schema=True,
                report_parity=False,
            )

        self.assertTrue(  # noqa: PT009
            any("ds17_confidence_ledger_edge_drift" in error for error in errors),
            errors,
        )

    def test_writer_uses_one_atomic_register_report_candidate(self) -> None:
        """The owner writer must promote the validated register/report pair once."""
        captured: dict[Path, str] = {}

        def capture(
            candidates: dict[Path, str],
            *,
            validate_after: object,
            pre_promote: object,
        ) -> None:
            del validate_after, pre_promote
            captured.update(candidates)

        with mock.patch.object(
            checker,
            "_failure_atomic_write_texts",
            side_effect=capture,
        ) as atomic_write:
            summary = checker._write_ds17_confidence_ledger_risk_spend_family()

        atomic_write.assert_called_once()
        self.assertEqual(  # noqa: PT009
            {checker.REGISTER_PATH, checker.REPORT_PATH}, set(captured)
        )
        candidate = json.loads(captured[checker.REGISTER_PATH])
        self.assertEqual(  # noqa: PT009
            checker.render_report(candidate), captured[checker.REPORT_PATH]
        )
        self.assertIn(  # noqa: PT009
            "### DS17 confidence-ledger risk-spend surface",
            captured[checker.REPORT_PATH],
        )
        self.assertEqual(6, summary["roles"])  # noqa: PT009
        self.assertEqual(5, summary["edges"])  # noqa: PT009


if __name__ == "__main__":
    unittest.main()
