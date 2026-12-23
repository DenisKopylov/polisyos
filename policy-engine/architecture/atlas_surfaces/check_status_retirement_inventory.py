#!/usr/bin/env python3
"""Validate the DS4 status-retirement inventory against live TypeScript."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker


def _resolve_executable(command: str) -> str:
    """Resolve a configured executable once without changing PATH lookup order."""
    resolved = shutil.which(command)
    return str(Path(resolved).resolve()) if resolved is not None else command


def _emit_cli(value: object, *, stderr: bool = False) -> None:
    """Write one print-compatible CLI value and its default trailing newline."""
    stream = sys.stderr if stderr else sys.stdout
    stream.write(str(value) + "\n")


try:
    from architecture.atlas_surfaces.generated_client_receipt_census import (
        build_repository_report,
        validate_anchor_identity_document,
    )
except ModuleNotFoundError as error:
    if error.name != "architecture":  # pragma: no cover - preserve nested failures
        raise
    from generated_client_receipt_census import (
        build_repository_report,
        validate_anchor_identity_document,
    )

ATLAS_DIR = Path(__file__).resolve().parent
REPO_ROOT = ATLAS_DIR.parents[1]
INVENTORY_PATH = ATLAS_DIR / "status-retirement-inventory.json"
INVENTORY_SCHEMA_PATH = ATLAS_DIR / "status-retirement-inventory.schema.json"
WAIST_DEBT_PATH = ATLAS_DIR / "ds4-waist-debt-register.json"
WAIST_SCHEMA_PATH = ATLAS_DIR / "ds4-waist-debt-register.schema.json"
DS1_PATH = ATLAS_DIR / "live-application-readiness-ledger.json"
DS19_PATH = ATLAS_DIR / "frontend-disposition-register.json"
SCAN_PATH = ATLAS_DIR / "status_retirement_scan.mjs"

EXPECTED_CLASSIFICATIONS = {
    "lattice_derived": 15,
    "interaction_state": 24,
    "removed": 8,
}
EXPECTED_WAIST_TARGETS = {
    "ds4-waist-cache-age": "C09",
    "ds4-waist-decision-grade": "C14",
    "ds4-waist-cgf-disposition": "C19",
}
C21_INTERACTION_IDS = frozenset(
    {
        "semantic-simulation-severity",
        "semantic-quick-insights-panel-level",
        "semantic-insight-callout-insight-level",
    }
)
C21_RETIRED_IDS = frozenset(
    {
        "semantic-types-confidence-level",
        "semantic-janus-glyph-janus-glyph-intent",
        "semantic-temporal-capability-banner-tone",
        "semantic-production-slice-retry-profile",
        "semantic-use-chat-store-confidence-level",
        "semantic-compare-tone-81",
        "semantic-compare-tone-86",
        "semantic-outcome-delta-tone",
        "semantic-evidence-sigil-fresc-profile",
        "semantic-confidence-colors",
    }
)
C22_SUBCLUSTER_IDS = {
    "C22b": frozenset({"semantic-status-run-badge-kind"}),
    "C22c": frozenset({"semantic-glyph-glyph-intent"}),
    "C22d": frozenset(
        {
            "semantic-simulation-to-severity",
            "semantic-composer-resolve-launch-badge-kind",
            "semantic-launch-run-resolve-status-kind",
            "semantic-workflow-dag-status-kind",
        }
    ),
}
C22_REMAINDER_IDS = frozenset().union(*C22_SUBCLUSTER_IDS.values())
C22_REVIVAL_CONTRACTS = {
    "semantic-status-run-badge-kind": {
        "kind": "run_status_projection",
        "owner_fields": ["status", "state"],
        "owner_type_refs": [
            {
                "module_path": "apps/runtime-dashboard/src/api/validators.ts",
                "symbol": "RunDetailsView",
            },
            {
                "module_path": "packages/runtime-api-client/canonicalRuntimeApiClient.ts",
                "symbol": "RunDetails",
            },
            {
                "module_path": "packages/runtime-api-client/canonicalRuntimeApiClient.ts",
                "symbol": "RunSummary",
            },
            {
                "module_path": "packages/runtime-api-client/canonicalRuntimeApiClient.ts",
                "symbol": "RunWorkflowNodeView",
            },
        ],
        "owner_schema_refs": [
            {
                "module_path": "apps/runtime-dashboard/src/api/validators.ts",
                "schema_symbol": "runSummarySchema",
                "list_schema_symbol": "runsListSchema",
                "payload_symbol": "RunsListPayload",
                "collection_field": "runs",
                "status_field": "status",
            }
        ],
    },
    "semantic-glyph-glyph-intent": {
        "kind": "glyph_intent_sink",
        "component": "Glyph",
        "direct_props": ["intent", "data-glyph-intent", "data-intent"],
        "projected_presentation_props": ["className", "style", "color"],
    },
    "semantic-composer-resolve-launch-badge-kind": {
        "kind": "unverified_indexed_status_projection",
        "owner_fields": ["status"],
        "owner_type_refs": [
            {
                "module_path": "packages/runtime-api-client/canonicalRuntimeApiClient.ts",
                "symbol": "RunLaunchResponse",
            }
        ],
    },
    "semantic-launch-run-resolve-status-kind": {
        "kind": "unverified_indexed_status_projection",
        "owner_fields": ["status"],
        "owner_type_refs": [
            {
                "module_path": "packages/runtime-api-client/canonicalRuntimeApiClient.ts",
                "symbol": "RunLaunchResponse",
            }
        ],
    },
}
REQUIRED_HISTORICAL_SEMANTIC_ROWS = {
    "semantic-decision-grade-presentation": {
        "current_definition_state": "retired",
        "source_path": (
            "apps/runtime-dashboard/src/shared/ui/compounds/decisionGradePresentation.ts"
        ),
        "declaration_name": "decisionGradePresentationByOwnerGrade",
        "literal_members": [
            "advisory_admissible",
            "decision_admissible",
            "descriptive_only",
            "unsupported",
        ],
        "type_expression": (
            "{\n"
            '  unsupported: "unsupported",\n'
            '  descriptive_only: "descriptive_only",\n'
            '  advisory_admissible: "advisory_admissible",\n'
            '  decision_admissible: "decision_admissible",\n'
            "} as const satisfies Record<DecisionGrade, DecisionGrade>"
        ),
        "disposition": "non_status_taxonomy",
        "target_cluster": "C14",
        "does_not_change_ds1_denominator": True,
    },
}


class _DuplicateJsonKeyError(ValueError):
    """A JSON object repeated a key, so its binding is ambiguous."""


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build JSON objects without Python's last-key-wins ambiguity."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJsonKeyError(key)
        result[key] = value
    return result


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=_reject_duplicate_json_keys,
    )


def _sha256(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _schema_errors(value: Mapping[str, Any], schema_path: Path, artifact_name: str) -> list[str]:
    schema = _load_json(schema_path)
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    errors: list[str] = []
    for error in sorted(validator.iter_errors(value), key=lambda item: list(item.path)):
        location = ".".join(str(part) for part in error.path) or "root"
        errors.append(f"schema:{artifact_name}:{location}:{error.message}")
    return errors


@lru_cache(maxsize=32)
def _scan_json(request_json: str) -> dict[str, Any]:
    completed = subprocess.run(  # noqa: S603 - fixed Node scanner path; request JSON uses stdin; shell=False
        [_resolve_executable("node"), str(SCAN_PATH)],
        cwd=REPO_ROOT,
        input=request_json,
        capture_output=True,
        check=False,
        text=True,
    )
    if completed.returncode != 0:
        raise RuntimeError("status TypeScript scan failed: " + completed.stderr.strip())
    result = json.loads(completed.stdout)
    if not isinstance(result, dict):
        raise RuntimeError("status TypeScript scan returned a non-object")
    for finding_key in (
        "authorityCandidates",
        "definitions",
        "interactionLeaks",
        "protectedRevivals",
        "authoritySinkDeclarations",
        "badgeSites",
        "authorityPropCensus",
    ):
        if not isinstance(result.get(finding_key), list):
            raise RuntimeError(f"status TypeScript scan returned invalid {finding_key} findings")
    request = json.loads(request_json)
    if request.get("validateOverrideDiagnostics") is True and not isinstance(
        result.get("overrideDiagnostics"), list
    ):
        raise RuntimeError("status TypeScript scan returned invalid overrideDiagnostics findings")
    if "sourceOverrides" not in request and not isinstance(result.get("sourceDenominators"), dict):
        raise RuntimeError("status TypeScript scan returned invalid source denominators")
    return result


def _protected_semantic_definitions(
    inventory: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Project every path-protected retired row into generic revival guards."""
    return [
        {
            "candidateId": row["candidate_id"],
            "members": sorted(row["literal_members"]),
            "paths": sorted(row["protected_source_paths"]),
            "revivalContract": row.get("revival_contract"),
        }
        for row in inventory.get("semantic_exemptions", [])
        if row.get("current_definition_state") == "retired" and row.get("protected_source_paths")
    ]


def _scan(
    source_overrides: Mapping[str, str] | None = None,
    *,
    inventory: Mapping[str, Any] | None = None,
    validate_override_diagnostics: bool = False,
    authority_prop_descriptors: Sequence[Mapping[str, str]] = (),
) -> dict[str, Any]:
    request = (
        {"sourceOverrides": dict(sorted(source_overrides.items()))}
        if source_overrides is not None
        else {}
    )
    if source_overrides is not None and validate_override_diagnostics:
        request["validateOverrideDiagnostics"] = True
    if authority_prop_descriptors:
        request["authorityPropDescriptors"] = [
            dict(sorted(descriptor.items())) for descriptor in authority_prop_descriptors
        ]
    if inventory is not None:
        request["protectedDefinitions"] = _protected_semantic_definitions(inventory)
        generated = inventory.get("sources", {}).get("generated_client", {})
        request["generatedDefinitionPaths"] = sorted(
            {str(generated[key]) for key in ("canonical_path", "types_path") if generated.get(key)}
        )
    return _scan_json(json.dumps(request, sort_keys=True, separators=(",", ":")))


def _ds1_status_ids(ds1: Mapping[str, Any]) -> set[str]:
    return {
        entry["surface_id"] for entry in ds1["entries"] if entry["surface_id"].startswith("status-")
    }


def _entry_key_from_fact(fact: Mapping[str, Any]) -> tuple[Any, ...]:
    return (
        fact["kind"],
        fact["path"],
        fact["startLine"],
        fact.get("declarationName"),
        fact.get("fieldName"),
    )


def _entry_key(entry: Mapping[str, Any]) -> tuple[Any, ...]:
    span = entry["source_span"]
    return (
        entry["definition_kind"],
        span["path"],
        span["start_line"],
        span.get("declaration_name"),
        span.get("field_name"),
    )


def _semantic_key(entry: Mapping[str, Any]) -> tuple[Any, ...]:
    span = entry["source_span"]
    return (
        entry["definition_kind"],
        span["path"],
        span["start_line"],
        span.get("declaration_name"),
        span.get("field_name"),
    )


def _definition_identity(entry: Mapping[str, Any]) -> tuple[Any, ...]:
    """Identify an authored definition independently of line-number movement."""
    span = entry["source_span"]
    return (
        entry["definition_kind"],
        span["path"],
        span.get("declaration_name"),
        span.get("field_name"),
    )


def _fact_identity(fact: Mapping[str, Any]) -> tuple[Any, ...]:
    return (
        fact["kind"],
        fact["path"],
        fact.get("declarationName"),
        fact.get("fieldName"),
    )


def _semantic_name(fact: Mapping[str, Any]) -> str:
    return str(fact.get("declarationName") or fact.get("fieldName") or "unknown")


def _consumer_set(consumers: Sequence[Mapping[str, Any]]) -> set[tuple[Any, ...]]:
    return {(item["path"], item["line"], item["kind"]) for item in consumers}


def _validate_sources(inventory: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    source_specs = [
        (inventory["sources"]["ds1"]["path"], inventory["sources"]["ds1"]["sha256"]),
        (inventory["sources"]["ds19"]["path"], inventory["sources"]["ds19"]["sha256"]),
        (
            inventory["sources"]["generated_client"]["canonical_path"],
            inventory["sources"]["generated_client"]["canonical_sha256"],
        ),
        (
            inventory["sources"]["generated_client"]["types_path"],
            inventory["sources"]["generated_client"]["types_sha256"],
        ),
    ]
    for relative, expected_hash in source_specs:
        path = REPO_ROOT / relative
        if not path.exists():
            errors.append(f"inventory_source_missing:{relative}")
        elif _sha256(path) != expected_hash:
            errors.append(f"inventory_source_hash_drift:{relative}")
    return errors


def _validate_ds1_ds19_joins(
    inventory: Mapping[str, Any], ds1: Mapping[str, Any], ds19: Mapping[str, Any]
) -> list[str]:
    errors: list[str] = []
    expected = _ds1_status_ids(ds1)
    ids = [entry["unit_id"] for entry in inventory["entries"]]
    counts = Counter(ids)
    for unit_id, count in sorted(counts.items()):
        if count > 1:
            errors.append(f"ds1_status_join_duplicate:{unit_id}:{count}")
    for unit_id in sorted(expected - set(ids)):
        errors.append(f"ds1_status_join_missing:{unit_id}")
    for unit_id in sorted(set(ids) - expected):
        errors.append(f"ds1_status_join_unknown:{unit_id}")

    register_ids = {
        entry["unit_id"] for entry in ds19["entries"] if entry["unit_id"].startswith("status-")
    }
    if register_ids != expected:
        errors.append("ds19_status_join_drift")
    collaboration = next(
        (entry for entry in ds19["entries"] if entry["unit_id"] == "status-collaboration-session"),
        None,
    )
    if not collaboration or (
        collaboration["disposition"] != "deleted" or collaboration["strangle_status"] != "strangled"
    ):
        errors.append("collaboration_ds19_terminal_receipt_drift")
    return errors


def _validate_denominators(inventory: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    entries = inventory["entries"]
    named = sum(entry["definition_kind"] == "named" for entry in entries) + sum(
        entry["definition_kind"] == "deleted" for entry in entries
    )
    inline = sum(entry["definition_kind"] == "inline" for entry in entries)
    current_named = sum(
        entry["definition_kind"] == "named" and entry["current_definition_state"] == "present"
        for entry in entries
    )
    current_inline = sum(
        entry["definition_kind"] == "inline" and entry["current_definition_state"] == "present"
        for entry in entries
    )
    deleted = sum(entry["current_definition_state"] == "deleted" for entry in entries)
    retired = sum(entry["current_definition_state"] == "retired" for entry in entries)
    actual = {
        "ds1_rows": len(entries),
        "ds1_named": named,
        "ds1_inline": inline,
        "current_named": current_named,
        "current_inline": current_inline,
        "current_total": current_named + current_inline,
        "retired_definitions": retired,
        "already_deleted": deleted,
    }
    if inventory["denominators"] != actual:
        errors.append("current_denominator_drift")
    classifications = Counter(entry["classification"] for entry in entries)
    if dict(classifications) != EXPECTED_CLASSIFICATIONS:
        errors.append(
            "classification_denominator_drift:"
            + json.dumps(dict(sorted(classifications.items())), sort_keys=True)
        )
    return errors


def _validate_generated_anchors(inventory: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    for entry in inventory["entries"]:
        if entry["classification"] != "lattice_derived":
            continue
        unit_id = entry["unit_id"]
        anchor = entry["generated_anchor"]
        symbol = anchor["export_symbol"]
        field = anchor.get("field")
        expected_query = f'{symbol}["{field}"]' if field else symbol
        if entry["owner_type"].get("query") != expected_query:
            errors.append(f"generated_query_drift:{unit_id}")
        source_path = REPO_ROOT / entry["source_span"]["path"]
        if not source_path.exists():
            if entry["current_definition_state"] == "present":
                errors.append(f"generated_source_missing:{unit_id}")
        elif '["' in entry.get(
            "type_expression", ""
        ) and "@polisyos/runtime-api-client" in source_path.read_text(encoding="utf-8"):
            source_query = _resolve_local_generated_query(entry)
            if source_query != expected_query:
                errors.append(f"generated_source_binding_drift:{unit_id}")
    generated_client = inventory["sources"]["generated_client"]
    errors.extend(
        validate_anchor_identity_document(
            inventory,
            artifact_path="architecture/atlas_surfaces/status-retirement-inventory.json",
            repo_root=REPO_ROOT,
            target_paths=(
                generated_client["canonical_path"],
                generated_client["types_path"],
            ),
        )
    )
    return errors


def _resolve_local_generated_query(entry: Mapping[str, Any]) -> str | None:
    """Resolve a local indexed alias back to its generated-client export."""
    expression = str(entry.get("type_expression", "")).strip()
    indexed = re.fullmatch(r'([A-Za-z_$][\w$]*)\["([^"\n]+)"\]', expression)
    if indexed is None:
        return None
    base, field = indexed.groups()
    source_path = REPO_ROOT / entry["source_span"]["path"]
    source = source_path.read_text(encoding="utf-8")

    generated_imports: dict[str, str] = {}
    for match in re.finditer(
        r"import\s+type\s*\{(?P<body>.*?)\}\s*from\s*"
        r'["\']@polisyos/runtime-api-client["\']\s*;',
        source,
        flags=re.DOTALL,
    ):
        for raw_item in match.group("body").split(","):
            item = raw_item.strip()
            if not item:
                continue
            parts = re.fullmatch(
                r"([A-Za-z_$][\w$]*)(?:\s+as\s+([A-Za-z_$][\w$]*))?",
                item,
            )
            if parts is None:
                continue
            symbol, alias = parts.groups()
            generated_imports[alias or symbol] = symbol

    local_aliases = dict(
        re.findall(
            r"export\s+type\s+([A-Za-z_$][\w$]*)\s*=\s*"
            r"([A-Za-z_$][\w$]*)\s*;",
            source,
        )
    )
    visited: set[str] = set()
    while base in local_aliases and base not in visited:
        visited.add(base)
        base = local_aliases[base]
    symbol = generated_imports.get(base)
    return f'{symbol}["{field}"]' if symbol else None


def _fact_is_generated_indexed_replacement(
    fact: Mapping[str, Any], retired_entry: Mapping[str, Any]
) -> bool:
    """Accept a retired slot only when its current type is its declared generated successor."""
    owner = retired_entry.get("owner_type", {})
    if not isinstance(owner, Mapping) or owner.get("kind") != "generated_indexed":
        return False
    expected_query = owner.get("query")
    if not isinstance(expected_query, str):
        return False
    actual_query = _resolve_local_generated_query(
        {
            "source_span": {"path": fact.get("path")},
            "type_expression": fact.get("typeExpression", ""),
        }
    )
    return actual_query == expected_query


def _validate_refs_and_removals(inventory: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    for entry in inventory["entries"]:
        unit_id = entry["unit_id"]
        for reference in entry["verification_refs"]:
            relative = reference.split("#", 1)[0].split(":", 1)[0]
            if not (REPO_ROOT / relative).exists():
                errors.append(f"verification_ref_missing:{unit_id}:{reference}")
        if entry["classification"] == "interaction_state":
            reference = entry.get("authority_slot_barrier_ref", "")
            if not reference or not (REPO_ROOT / reference.split("#", 1)[0]).exists():
                errors.append(f"authority_slot_barrier_ref_missing:{unit_id}")
        if entry["current_definition_state"] != "deleted":
            continue
        source_path = REPO_ROOT / entry["source_span"]["path"]
        if source_path.exists():
            errors.append(f"removed_source_survives:{unit_id}")
        evidence = entry.get("removal_evidence", {})
        if all(key in evidence for key in ("pre_deletion_commit", "git_blob")):
            git_ref = (
                f"{evidence['pre_deletion_commit']}:policy-engine/{entry['source_span']['path']}"
            )
            completed = subprocess.run(  # noqa: S603 - fixed git rev-parse; inventory ref validated; shell=False
                [_resolve_executable("git"), "rev-parse", git_ref],
                cwd=REPO_ROOT,
                check=False,
                capture_output=True,
                text=True,
            )
            if completed.returncode != 0 or completed.stdout.strip() != evidence["git_blob"]:
                errors.append(f"removal_blob_drift:{unit_id}")
    for row in inventory.get("semantic_exemptions", []):
        if row.get("disposition") != "interaction_state":
            continue
        candidate_id = str(row.get("candidate_id", "unknown"))
        reference = str(row.get("authority_slot_barrier_ref", ""))
        if not reference or not (REPO_ROOT / reference.split("#", 1)[0]).exists():
            errors.append(f"authority_slot_barrier_ref_missing:{candidate_id}")
    for collection_name in ("live_status_definitions", "live_semantic_candidates"):
        for row in inventory.get(collection_name, []):
            label = _observation_label(row)
            for reference in row.get("verification_refs", []):
                relative = str(reference).split("#", 1)[0].split(":", 1)[0]
                if not (REPO_ROOT / relative).exists():
                    errors.append(f"live_observation_verification_ref_missing:{label}:{reference}")
    return errors


def _validate_c21_partition(inventory: Mapping[str, Any]) -> list[str]:
    """Require the architect-approved exact C21/C22 subcluster partition."""
    rows = inventory.get("semantic_exemptions", [])
    by_id = {str(row.get("candidate_id")): row for row in rows if isinstance(row, Mapping)}
    errors: list[str] = []
    c21 = {
        candidate_id for candidate_id, row in by_id.items() if row.get("target_cluster") == "C21"
    }
    expected_c21 = C21_INTERACTION_IDS | C21_RETIRED_IDS
    if c21 != expected_c21:
        errors.append("c21_semantic_partition_drift")
    for cluster, expected_ids in C22_SUBCLUSTER_IDS.items():
        actual_ids = {
            candidate_id
            for candidate_id, row in by_id.items()
            if row.get("target_cluster") == cluster
        }
        if actual_ids != expected_ids:
            errors.append(f"{cluster.lower()}_semantic_partition_drift")
    if any(row.get("target_cluster") == "C22" for row in by_id.values()):
        errors.append("c22_unsplit_definition_row_forbidden")
    if any(row.get("target_cluster") == "C23" for row in by_id.values()):
        errors.append("c23_definition_row_forbidden")
    for candidate_id in C21_INTERACTION_IDS:
        row = by_id.get(candidate_id, {})
        if (
            row.get("current_definition_state") != "retired"
            or row.get("disposition") != "interaction_state"
            or not row.get("authority_slot_barrier_ref")
        ):
            errors.append(f"c21_interaction_disposition_drift:{candidate_id}")
    for candidate_id in C21_RETIRED_IDS:
        row = by_id.get(candidate_id, {})
        if (
            row.get("current_definition_state") != "retired"
            or row.get("disposition") != "retirement_debt"
            or not row.get("protected_source_paths")
        ):
            errors.append(f"c21_retirement_disposition_drift:{candidate_id}")
    for candidate_id in C22_REMAINDER_IDS:
        row = by_id.get(candidate_id, {})
        expected_cluster = next(
            cluster
            for cluster, candidate_ids in C22_SUBCLUSTER_IDS.items()
            if candidate_id in candidate_ids
        )
        state = row.get("current_definition_state")
        if (
            state not in {"present", "retired"}
            or row.get("disposition") != "retirement_debt"
            or row.get("target_cluster") != expected_cluster
            or (
                state == "retired"
                and (not row.get("protected_source_paths") or not row.get("verification_refs"))
            )
        ):
            errors.append(f"c22_remainder_disposition_drift:{candidate_id}")
        expected_contract = C22_REVIVAL_CONTRACTS.get(candidate_id)
        if expected_contract is not None and state == "retired":
            if row.get("revival_contract") != expected_contract:
                errors.append(f"c22_revival_contract_drift:{candidate_id}")
        elif row.get("revival_contract") is not None:
            errors.append(f"c22_revival_contract_unexpected:{candidate_id}")
    return errors


def _observation_label(fact: Mapping[str, Any]) -> str:
    span = fact.get("source_span", {})
    return str(
        fact.get("declarationName")
        or fact.get("fieldName")
        or span.get("declaration_name")
        or span.get("field_name")
        or "unknown"
    )


def _live_observation_errors(
    facts: Mapping[tuple[Any, ...], Mapping[str, Any]],
    rows: Sequence[Mapping[str, Any]],
    *,
    label: str,
) -> list[str]:
    errors: list[str] = []
    registered: dict[tuple[Any, ...], Mapping[str, Any]] = {}
    for row in rows:
        try:
            key = _entry_key(row)
        except (KeyError, TypeError):
            errors.append(f"{label}_row_invalid")
            continue
        if key in registered:
            errors.append(f"{label}_row_duplicate:{_observation_label(row)}")
        registered[key] = row

    for key in sorted(set(facts) - set(registered), key=str):
        errors.append(f"{label}_unregistered:{_observation_label(facts[key])}")
    for key in sorted(set(registered) - set(facts), key=str):
        errors.append(f"{label}_missing:{_observation_label(registered[key])}")
    for key in sorted(set(facts) & set(registered), key=str):
        fact = facts[key]
        row = registered[key]
        name = _observation_label(fact)
        span = row["source_span"]
        if span.get("start_line") != fact.get("startLine") or span.get("end_line") != fact.get(
            "endLine"
        ):
            errors.append(f"{label}_span_drift:{name}")
        if row.get("definition_kind") != fact.get("kind"):
            errors.append(f"{label}_kind_drift:{name}")
        if row.get("unresolved", []) != fact.get("unresolved", []):
            errors.append(f"{label}_unresolved_drift:{name}")
        if row.get("literal_members") != fact.get("members"):
            errors.append(f"{label}_members_drift:{name}")
        if row.get("type_expression") != fact.get("typeExpression"):
            errors.append(f"{label}_type_drift:{name}")
        owner = row.get("owner", {})
        fact_owner = fact.get("ownerName") or fact.get("declarationName") or fact.get("fieldName")
        if (
            owner.get("module_path") != fact.get("path")
            or owner.get("symbol") != fact_owner
            or (
                owner.get("kind") == "generated_contract_alias"
                and owner.get("contract_ref") != fact.get("typeExpression")
            )
        ):
            errors.append(f"{label}_owner_drift:{name}")
    return errors


def _validate_live_observations(inventory: Mapping[str, Any], scan: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    all_status_facts = {_entry_key_from_fact(fact): fact for fact in scan.get("definitions", [])}
    present_status_keys = {
        _entry_key(entry)
        for entry in inventory["entries"]
        if entry["current_definition_state"] == "present"
    }
    retired_status_identities = {
        _definition_identity(entry)
        for entry in inventory["entries"]
        if entry["current_definition_state"] == "retired"
    }
    supplemental_status_facts = {
        key: fact
        for key, fact in all_status_facts.items()
        if key not in present_status_keys and _fact_identity(fact) not in retired_status_identities
    }
    errors.extend(
        _live_observation_errors(
            supplemental_status_facts,
            inventory.get("live_status_definitions", []),
            label="live_status_observation",
        )
    )

    all_semantic_facts = {
        _entry_key_from_fact(fact): fact for fact in scan.get("authorityCandidates", [])
    }
    status_keys = set(all_status_facts)
    semantic_exemption_keys = {_entry_key(row) for row in inventory.get("semantic_exemptions", [])}
    supplemental_semantic_facts = {
        key: fact
        for key, fact in all_semantic_facts.items()
        if key not in status_keys and key not in semantic_exemption_keys
    }
    errors.extend(
        _live_observation_errors(
            supplemental_semantic_facts,
            inventory.get("live_semantic_candidates", []),
            label="live_semantic_candidate",
        )
    )
    return errors


def _validate_live_scan(
    inventory: Mapping[str, Any], scan: Mapping[str, Any] | None = None
) -> list[str]:
    errors: list[str] = []
    if scan is None:
        scan = _scan(inventory=inventory)
    errors.extend(_validate_live_observations(inventory, scan))
    facts = {_entry_key_from_fact(fact): fact for fact in scan["definitions"]}
    present_entries = {
        _entry_key(entry): entry
        for entry in inventory["entries"]
        if entry["current_definition_state"] == "present"
    }
    retired_entries = {
        _definition_identity(entry): entry
        for entry in inventory["entries"]
        if entry["current_definition_state"] == "retired"
    }
    generated_replacement_keys = {
        key
        for key, fact in facts.items()
        if (retired_entry := retired_entries.get(_fact_identity(fact))) is not None
        and _fact_is_generated_indexed_replacement(fact, retired_entry)
    }
    retired_fact_keys = {
        key
        for key, fact in facts.items()
        if _fact_identity(fact) in retired_entries and key not in generated_replacement_keys
    }
    live_status_keys = {_entry_key(row) for row in inventory.get("live_status_definitions", [])}
    for key in sorted(retired_fact_keys, key=str):
        entry = retired_entries[_fact_identity(facts[key])]
        errors.append(f"retired_status_definition_survives:{entry['unit_id']}")
    for key in sorted(
        set(facts)
        - set(present_entries)
        - retired_fact_keys
        - live_status_keys
        - generated_replacement_keys,
        key=str,
    ):
        fact = facts[key]
        name = fact.get("declarationName") or fact.get("fieldName") or "unknown"
        errors.append(f"unregistered_status_definition:{Path(fact['path']).name}:{name}")
    for key in sorted(set(present_entries) - set(facts), key=str):
        errors.append(f"registered_status_definition_missing:{present_entries[key]['unit_id']}")
    for key in sorted(set(facts) & set(present_entries), key=str):
        fact = facts[key]
        entry = present_entries[key]
        unit_id = entry["unit_id"]
        if fact["members"] != entry["literal_members"]:
            errors.append(f"status_literal_members_drift:{unit_id}")
        if fact["typeExpression"] != entry["type_expression"]:
            errors.append(f"status_type_expression_drift:{unit_id}")
        if _consumer_set(fact["consumers"]) != _consumer_set(entry["consumers"]):
            errors.append(f"status_consumers_drift:{unit_id}")

    ds1_facts = {key: fact for key, fact in facts.items() if key in present_entries}
    named = sum(fact["kind"] == "named" for fact in ds1_facts.values())
    inline = sum(fact["kind"] == "inline" for fact in ds1_facts.values())
    denominators = inventory["denominators"]
    if (named, inline, named + inline) != (
        denominators["current_named"],
        denominators["current_inline"],
        denominators["current_total"],
    ):
        errors.append("live_status_denominator_drift")
    for leak in scan.get("interactionLeaks", []):
        errors.append("interaction_state_reaches_authority_slot:" + Path(leak["path"]).name)
    for revival in scan.get("protectedRevivals", []):
        errors.append(
            "retired_semantic_definition_survives:" + str(revival.get("candidateId", "unknown"))
        )
    errors.extend(_validate_semantic_candidates(inventory, scan))
    return errors


def _validate_semantic_candidates(
    inventory: Mapping[str, Any], scan: Mapping[str, Any] | None = None
) -> list[str]:
    """Reconcile semantic unions outside the immutable DS1 status denominator."""
    errors: list[str] = []
    if scan is None:
        scan = _scan()

    status_keys = {_entry_key_from_fact(fact) for fact in scan.get("definitions", [])}
    live_candidate_keys = {_entry_key(row) for row in inventory.get("live_semantic_candidates", [])}
    candidates = {
        _entry_key_from_fact(fact): fact
        for fact in scan.get("authorityCandidates", [])
        if _entry_key_from_fact(fact) not in status_keys
        and _entry_key_from_fact(fact) not in live_candidate_keys
    }
    registered_rows = inventory.get("semantic_exemptions", [])
    if not isinstance(registered_rows, list):
        return ["semantic_exemptions_invalid"]

    registered: dict[tuple[Any, ...], Mapping[str, Any]] = {}
    retired: dict[tuple[Any, ...], Mapping[str, Any]] = {}
    candidate_ids: Counter[str] = Counter()
    for row in registered_rows:
        if not isinstance(row, Mapping):
            errors.append("semantic_exemption_invalid")
            continue
        candidate_id = str(row.get("candidate_id", "unknown"))
        candidate_ids[candidate_id] += 1
        try:
            key = _semantic_key(row)
        except (KeyError, TypeError):
            errors.append(f"semantic_exemption_invalid:{candidate_id}")
            continue
        state = row.get("current_definition_state")
        target = retired if state == "retired" else registered
        if key in registered or key in retired:
            errors.append(f"semantic_definition_join_duplicate:{candidate_id}")
        target[key] = row
        if row.get("does_not_change_ds1_denominator") is not True:
            errors.append(f"semantic_denominator_barrier_missing:{candidate_id}")

    for candidate_id, count in sorted(candidate_ids.items()):
        if count > 1:
            errors.append(f"semantic_candidate_id_duplicate:{candidate_id}:{count}")
    for candidate_id, expected in REQUIRED_HISTORICAL_SEMANTIC_ROWS.items():
        matches = [
            row
            for row in registered_rows
            if isinstance(row, Mapping) and row.get("candidate_id") == candidate_id
        ]
        if not matches:
            errors.append("unregistered_semantic_definition:" + expected["declaration_name"])
            continue
        row = matches[0]
        span = row.get("source_span", {})
        if (
            row.get("current_definition_state") != expected["current_definition_state"]
            or span.get("path") != expected["source_path"]
            or span.get("declaration_name") != expected["declaration_name"]
            or row.get("type_expression") != expected["type_expression"]
            or row.get("disposition") != expected["disposition"]
            or row.get("target_cluster") != expected["target_cluster"]
            or row.get("does_not_change_ds1_denominator")
            is not expected["does_not_change_ds1_denominator"]
        ):
            errors.append(f"historical_semantic_retirement_drift:{candidate_id}")
        if row.get("literal_members") != expected["literal_members"]:
            errors.append(f"semantic_literal_members_drift:{candidate_id}")
    registered_status_rows = {
        _entry_key(row): row for row in inventory.get("live_status_definitions", [])
    }
    definition_keys = {_entry_key_from_fact(fact) for fact in scan.get("definitions", [])}
    for fact in scan.get("authorityCandidates", []):
        unresolved = fact.get("unresolved")
        key = _entry_key_from_fact(fact)
        row = registered_status_rows.get(key)
        expression_arms = {arm.strip() for arm in str(fact.get("typeExpression", "")).split("|")}
        open_scalar_status = (
            key in definition_keys
            and isinstance(row, Mapping)
            and fact.get("kind") == "inline"
            and not fact.get("members")
            and unresolved == ["non_string_union_arm"]
            and len(expression_arms & {"string", "number"}) == 1
            and bool(expression_arms & {"null", "undefined"})
            and expression_arms <= {"string", "number", "null", "undefined"}
            and row.get("definition_kind") == "inline"
            and row.get("classification")
            in {
                "status_projection",
                "interaction_transport_status",
                "epoch_freshness_status",
                "evidence_calculation_status",
                "test_protocol_status",
            }
            and row.get("literal_members") == []
            and row.get("type_expression") == fact.get("typeExpression")
            and row.get("unresolved") == unresolved
        )
        if unresolved and not open_scalar_status:
            errors.append(f"semantic_candidate_members_unresolved:{_semantic_name(fact)}")

    retired_identities = {_definition_identity(row): row for row in retired.values()}
    retired_candidate_keys = {
        key for key, fact in candidates.items() if _fact_identity(fact) in retired_identities
    }
    for key in sorted(retired_candidate_keys, key=str):
        row = retired_identities[_fact_identity(candidates[key])]
        errors.append(
            "retired_semantic_definition_survives:" + str(row.get("candidate_id", "unknown"))
        )
    for key in sorted(
        set(candidates) - set(registered) - retired_candidate_keys,
        key=str,
    ):
        errors.append(f"unregistered_semantic_definition:{_semantic_name(candidates[key])}")
    for key in sorted(set(registered) - set(candidates), key=str):
        errors.append(
            "registered_semantic_definition_missing:"
            + str(registered[key].get("candidate_id", "unknown"))
        )
    for key in sorted(set(candidates) & set(registered), key=str):
        fact = candidates[key]
        row = registered[key]
        candidate_id = str(row.get("candidate_id", "unknown"))
        span = row.get("source_span", {})
        if span.get("end_line") != fact.get("endLine"):
            errors.append(f"semantic_source_span_drift:{candidate_id}")
        if row.get("literal_members") != fact.get("members"):
            errors.append(f"semantic_literal_members_drift:{candidate_id}")
        if row.get("type_expression") != fact.get("typeExpression"):
            errors.append(f"semantic_type_expression_drift:{candidate_id}")
    return errors


def _validate_source_overrides(
    inventory: Mapping[str, Any], source_overrides: Mapping[str, str]
) -> list[str]:
    errors: list[str] = []
    scan = _scan(source_overrides, inventory=inventory)
    definition_identities = {_fact_identity(fact) for fact in scan.get("definitions", [])}
    protected_sets = {
        tuple(sorted(entry["literal_members"]))
        for entry in inventory["entries"]
        if entry["classification"] == "lattice_derived" and entry["literal_members"]
    }
    for fact in scan.get("definitions", []):
        file_name = Path(fact["path"]).name
        if fact["kind"] == "inline":
            errors.append(
                f"unregistered_status_definition:{file_name}:{fact.get('fieldName', 'unknown')}"
            )
            continue
        name = fact.get("declarationName", "unknown")
        if tuple(sorted(fact.get("members", []))) in protected_sets:
            errors.append(f"local_authority_restatement:{name}")
        else:
            errors.append(f"unregistered_status_definition:{file_name}:{name}")
    for fact in scan.get("authorityCandidates", []):
        if _fact_identity(fact) in definition_identities:
            continue
        errors.append(f"unregistered_semantic_definition:{_semantic_name(fact)}")
    for leak in scan.get("interactionLeaks", []):
        errors.append(f"interaction_state_reaches_authority_slot:{Path(leak['path']).name}")
    for revival in scan.get("protectedRevivals", []):
        errors.append(
            "retired_semantic_definition_survives:" + str(revival.get("candidateId", "unknown"))
        )
    return errors


def _validate_waist_debt(
    debt: Mapping[str, Any],
    *,
    repo_root: Path = REPO_ROOT,
) -> list[str]:
    """Validate waist ownership and generated-client semantics from one census."""
    errors: list[str] = []
    entries = debt.get("entries", [])
    if len(entries) != 3:
        errors.append(f"waist_debt_count:{len(entries)}")
    ids = [entry.get("debt_id") for entry in entries]
    if set(ids) != set(EXPECTED_WAIST_TARGETS) or len(ids) != len(set(ids)):
        errors.append("waist_debt_identity_drift")
    for entry in entries:
        debt_id = entry.get("debt_id", "unknown")
        if entry.get("owner") != "DS5 waist" or entry.get("owner_slice") != "DS5":
            errors.append(f"waist_debt_owner:{debt_id}")
        if EXPECTED_WAIST_TARGETS.get(debt_id) != entry.get("target_cluster"):
            errors.append(f"waist_debt_target:{debt_id}")
        if entry.get("capability_states") != ["bridge_missing", "surface_missing"]:
            errors.append(f"waist_debt_states:{debt_id}")
        anchor = entry.get("generated_client_anchor", {})
        canonical = repo_root / anchor.get("canonical_path", "missing")
        types = repo_root / anchor.get("types_path", "missing")
        if not canonical.exists() or not types.exists():
            errors.append(f"waist_debt_anchor_missing:{debt_id}")
    canonical_paths = {
        entry.get("generated_client_anchor", {}).get("canonical_path")
        for entry in entries
        if isinstance(entry, Mapping)
    }
    types_paths = {
        entry.get("generated_client_anchor", {}).get("types_path")
        for entry in entries
        if isinstance(entry, Mapping)
    }
    if (
        len(canonical_paths) == 1
        and len(types_paths) == 1
        and all(isinstance(path, str) for path in (*canonical_paths, *types_paths))
    ):
        errors.extend(
            validate_anchor_identity_document(
                debt,
                artifact_path=("architecture/atlas_surfaces/ds4-waist-debt-register.json"),
                repo_root=repo_root,
                target_paths=(*canonical_paths, *types_paths),
            )
        )
    else:
        errors.append("waist_debt_generated_target_drift")
    return errors


def validate_inventory(
    inventory: Mapping[str, Any],
    debt: Mapping[str, Any],
    *,
    source_overrides: Mapping[str, str] | None = None,
    live_probes: bool = True,
    live_scan: Mapping[str, Any] | None = None,
) -> list[str]:
    """Return deterministic errors for artifact, source, and authority drift."""
    errors = [
        *_schema_errors(inventory, INVENTORY_SCHEMA_PATH, "status-retirement-inventory"),
        *_schema_errors(debt, WAIST_SCHEMA_PATH, "ds4-waist-debt-register"),
    ]
    # Preserve class-level diagnostics even when an outer cardinality/const schema
    # check also fails; deeper validators run only once the strict shapes hold.
    if errors:
        if isinstance(inventory.get("entries"), list):
            errors.extend(
                _validate_ds1_ds19_joins(inventory, _load_json(DS1_PATH), _load_json(DS19_PATH))
            )
        if isinstance(debt.get("entries"), list):
            errors.extend(_validate_waist_debt(debt))
        if isinstance(inventory.get("semantic_exemptions"), list) and live_probes:
            errors.extend(_validate_semantic_candidates(inventory))
        return sorted(set(errors))
    ds1 = _load_json(DS1_PATH)
    ds19 = _load_json(DS19_PATH)
    errors.extend(_validate_sources(inventory))
    errors.extend(_validate_ds1_ds19_joins(inventory, ds1, ds19))
    errors.extend(_validate_denominators(inventory))
    errors.extend(_validate_generated_anchors(inventory))
    errors.extend(_validate_refs_and_removals(inventory))
    errors.extend(_validate_c21_partition(inventory))
    errors.extend(_validate_waist_debt(debt))
    if live_probes:
        errors.extend(_validate_live_scan(inventory, live_scan))
    if source_overrides is not None:
        errors.extend(_validate_source_overrides(inventory, source_overrides))
    return sorted(set(errors))


def _corruption_probes(
    inventory: Mapping[str, Any],
    debt: Mapping[str, Any],
    *,
    outcomes: list[dict[str, Any]] | None = None,
) -> list[str]:
    escaped: list[str] = []
    probes = {
        "renamed-authority-union": (
            {
                "apps/runtime-dashboard/src/shared/lib/domain/probe.ts": (
                    'export type EvidencePosture = "none" | "disputed" '
                    '| "under_review" | "resolved";\n'
                )
            },
            "local_authority_restatement:EvidencePosture",
        ),
        "inline-authority-synonym": (
            {
                "apps/runtime-dashboard/src/shared/lib/domain/probe.ts": (
                    'export interface Probe { verdict: "approved" | "rejected"; }\n'
                )
            },
            "unregistered_status_definition:probe.ts:verdict",
        ),
        "present-but-fake-import": (
            {
                "apps/runtime-dashboard/src/shared/lib/domain/probe.ts": (
                    'import type { VerificationMetadata } from "@polisyos/runtime-api-client";\n'
                    'export type LocalDispute = "none" | "disputed" '
                    '| "under_review" | "resolved";\n'
                    'export type Marker = VerificationMetadata["dispute_status"];\n'
                )
            },
            "local_authority_restatement:LocalDispute",
        ),
        "sibling-interaction-consumer": (
            {
                "apps/runtime-dashboard/src/shared/lib/domain/probe.ts": (
                    "import { createInteractionState, presentAuthority } "
                    'from "./statusOwnership";\n'
                    'const transport = createInteractionState("ready", "transport");\n'
                    "presentAuthority(transport);\n"
                )
            },
            "interaction_state_reaches_authority_slot:probe.ts",
        ),
        "nullable-semantic-union": (
            {
                "apps/runtime-dashboard/src/shared/lib/domain/probe.ts": (
                    'export type DecisionGrade = "pass" | "fail" | null;\n'
                )
            },
            "unregistered_status_definition:probe.ts:DecisionGrade",
        ),
        "as-const-semantic-vocabulary": (
            {
                "apps/runtime-dashboard/src/shared/lib/domain/probe.ts": (
                    'export const DecisionGradeVocabulary = ["pass", "fail"] as const;\n'
                )
            },
            "unregistered_semantic_definition:DecisionGradeVocabulary",
        ),
        "aliased-interaction-consumer": (
            {
                "apps/runtime-dashboard/src/shared/lib/domain/probe.ts": (
                    "import { createInteractionState as makeInteraction, "
                    "presentAuthority as showAuthority } "
                    'from "./statusOwnership";\n'
                    'const transport = makeInteraction("ready", "transport");\n'
                    "showAuthority(transport);\n"
                )
            },
            "interaction_state_reaches_authority_slot:probe.ts",
        ),
        "helper-return-interaction-consumer": (
            {
                "apps/runtime-dashboard/src/shared/lib/domain/probe.ts": (
                    "import { createInteractionState, presentAuthority } "
                    'from "./statusOwnership";\n'
                    "function interactionForAuthority() {\n"
                    '  return createInteractionState("ready", "transport");\n'
                    "}\n"
                    "presentAuthority(interactionForAuthority());\n"
                )
            },
            "interaction_state_reaches_authority_slot:probe.ts",
        ),
    }
    for name, (sources, expected) in probes.items():
        errors = validate_inventory(inventory, debt, source_overrides=sources, live_probes=False)
        rejected = expected in errors
        if outcomes is not None:
            outcomes.append(
                {
                    "probe": name,
                    "outcome": "rejected" if rejected else "escaped",
                    "expected_diagnostic": expected,
                }
            )
        if not rejected:
            escaped.append(name)

    missing = copy.deepcopy(inventory)
    missing["entries"].pop()
    missing_errors = validate_inventory(missing, debt, live_probes=False)
    missing_rejected = any(error.startswith("ds1_status_join_missing:") for error in missing_errors)
    if outcomes is not None:
        outcomes.append(
            {
                "probe": "missing-ds1-join",
                "outcome": "rejected" if missing_rejected else "escaped",
                "expected_diagnostic": "ds1_status_join_missing:*",
            }
        )
    if not missing_rejected:
        escaped.append("missing-ds1-join")
    fourth = copy.deepcopy(debt)
    fourth["entries"].append(copy.deepcopy(fourth["entries"][0]))
    fourth["entries"][-1]["debt_id"] = "ds4-waist-fourth-probe"
    fourth_errors = validate_inventory(inventory, fourth, live_probes=False)
    fourth_rejected = "waist_debt_count:4" in fourth_errors
    if outcomes is not None:
        outcomes.append(
            {
                "probe": "fourth-waist-row",
                "outcome": "rejected" if fourth_rejected else "escaped",
                "expected_diagnostic": "waist_debt_count:4",
            }
        )
    if not fourth_rejected:
        escaped.append("fourth-waist-row")
    return escaped


def _summary(inventory: Mapping[str, Any], debt: Mapping[str, Any]) -> dict[str, Any]:
    retired_c22_definitions = sum(
        row.get("target_cluster") in C22_SUBCLUSTER_IDS
        and row.get("disposition") == "retirement_debt"
        and row.get("current_definition_state") == "retired"
        and bool(row.get("protected_source_paths"))
        and bool(row.get("verification_refs"))
        for row in inventory["semantic_exemptions"]
    )
    return {
        "classifications": dict(
            sorted(Counter(entry["classification"] for entry in inventory["entries"]).items())
        ),
        "current_authored": (inventory["denominators"]["current_total"] - retired_c22_definitions),
        "ds1_rows": inventory["denominators"]["ds1_rows"],
        "semantic_exemptions": len(inventory["semantic_exemptions"]),
        "live_status_definitions": len(inventory.get("live_status_definitions", [])),
        "live_semantic_candidates": len(inventory.get("live_semantic_candidates", [])),
        "semantic_retirement_debt": sum(
            row["disposition"] == "retirement_debt" and row["current_definition_state"] == "present"
            for row in inventory["semantic_exemptions"]
        ),
        "waist_debt_rows": len(debt["entries"]),
    }


def _receipt_decision_payload(
    receipt_report: Mapping[str, Any],
    status_source_receipt: Mapping[str, Any],
) -> dict[str, Any]:
    """Expose exact source and artifact boundaries plus compact populations."""
    population = receipt_report["candidate_population"]
    return {
        "summary": receipt_report["summary"],
        "candidate_population": {
            "total": population["total"],
            "by_suffix": population["by_suffix"],
            "path_sha256": population["path_sha256"],
        },
        "selection": receipt_report["selection"],
        "input_receipts": receipt_report["input_receipts"],
        "input_boundaries": receipt_report["input_boundaries"],
        "status_source_receipt": status_source_receipt,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--corruption-probes", action="store_true")
    args = parser.parse_args(argv)
    inventory = _load_json(INVENTORY_PATH)
    debt = _load_json(WAIST_DEBT_PATH)
    live_scan = _scan(inventory=inventory)
    errors = validate_inventory(inventory, debt, live_scan=live_scan)
    receipt_report = build_repository_report(repo_root=REPO_ROOT)
    errors.extend(f"generated_client_receipt_census:{error}" for error in receipt_report["errors"])
    escaped: list[str] = []
    probe_outcomes: list[dict[str, Any]] = []
    if args.corruption_probes:
        escaped = _corruption_probes(inventory, debt, outcomes=probe_outcomes)
        if escaped:
            errors.append("corruption probes escaped: " + ", ".join(escaped))
        else:
            _emit_cli("status-retirement corruption probes: PASS")
    if errors:
        for error in errors:
            _emit_cli(error, stderr=True)
        _emit_cli(
            json.dumps(
                {
                    "gate_status": "failed",
                    "errors": sorted(set(errors)),
                    **(
                        {"corruption_probe_outcomes": probe_outcomes}
                        if args.corruption_probes
                        else {}
                    ),
                    "generated_client_receipt_census": _receipt_decision_payload(
                        receipt_report,
                        live_scan["sourceDenominators"],
                    ),
                },
                indent=2,
                sort_keys=True,
            ),
            stderr=True,
        )
        return 1
    summary = _summary(inventory, debt)
    summary["gate_status"] = "passed"
    if args.corruption_probes:
        summary["corruption_probe_outcomes"] = probe_outcomes
    summary["generated_client_receipt_census"] = _receipt_decision_payload(
        receipt_report,
        live_scan["sourceDenominators"],
    )
    _emit_cli(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
