"""Behavioral tests for the DS4 status-retirement authority guard."""

from __future__ import annotations

import base64
import copy
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pytest

ATLAS_DIR = Path(__file__).resolve().parent
CHECKER_PATH = ATLAS_DIR / "check_status_retirement_inventory.py"
INVENTORY_PATH = ATLAS_DIR / "status-retirement-inventory.json"
WAIST_DEBT_PATH = ATLAS_DIR / "ds4-waist-debt-register.json"

C21_INTERACTION_IDS = {
    "semantic-simulation-severity",
    "semantic-quick-insights-panel-level",
    "semantic-insight-callout-insight-level",
}
C21_RETIRED_IDS = {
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
C22_REMAINDER_IDS = {
    "semantic-status-run-badge-kind",
    "semantic-glyph-glyph-intent",
    "semantic-simulation-to-severity",
    "semantic-composer-resolve-launch-badge-kind",
    "semantic-launch-run-resolve-status-kind",
    "semantic-workflow-dag-status-kind",
}

_SPEC = importlib.util.spec_from_file_location("status_retirement_checker", CHECKER_PATH)
if _SPEC is None or _SPEC.loader is None:  # pragma: no cover - import bootstrap guard
    raise RuntimeError(f"Unable to import status checker from {CHECKER_PATH}")
checker = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(checker)


def _artifacts() -> tuple[dict[str, object], dict[str, object]]:
    return (
        json.loads(INVENTORY_PATH.read_text(encoding="utf-8")),
        json.loads(WAIST_DEBT_PATH.read_text(encoding="utf-8")),
    )


def _receipt_report(errors: list[str] | None = None) -> dict[str, object]:
    """Return the complete deciding census shape used by CLI boundary tests."""
    return {
        "errors": errors or [],
        "summary": {"successful_input_read_count": 0},
        "candidate_population": {
            "total": 0,
            "by_suffix": {".json": 0, ".toml": 0},
            "path_sha256": "0" * 64,
        },
        "selection": {"kind": "git_ls_files", "selector_argv": []},
        "input_receipts": {"successful_read_count": 0, "successful_reads": []},
        "input_boundaries": [],
    }


def _scan_receipt() -> dict[str, object]:
    """Provide a compact source-boundary receipt for CLI tests."""
    return {
        "sourceDenominators": {
            "selection": {"included_roots": ["apps/runtime-dashboard/src/"]},
            "statusInventorySources": {
                "count": 1,
                "files": [
                    {"path": "apps/runtime-dashboard/src/api/validators.ts", "file_type": ".ts"}
                ],
                "path_sha256": "b" * 64,
            },
        }
    }


class StatusRetirementInventoryTests(unittest.TestCase):
    """Prove the guard recomputes ownership rather than trusting markers."""

    def test_shared_scan_adds_declaration_census_without_changing_ds4_estate(
        self,
    ) -> None:
        inventory, debt = _artifacts()
        scan = checker._scan()

        assert scan["sourceDenominators"]["atlasUiProduction"] == 36
        assert "unauthorizedStatusOwners" not in scan
        assert "unauthorizedStatusSinks" not in scan
        assert isinstance(scan["authoritySinkDeclarations"], list)
        source_receipt = scan["sourceDenominators"]
        status_sources = source_receipt["statusInventorySources"]
        assert status_sources["count"] == len(status_sources["files"])
        assert len(status_sources["path_sha256"]) == len("sha256:") + 64
        assert any(
            row["path"] == "apps/runtime-dashboard/src/api/validators.ts"
            and row["file_type"] == ".ts"
            for row in status_sources["files"]
        )
        assert {
            "path": "apps/runtime-dashboard/src/test/fixtures/controlPreAdmissionAttempt.ts",
            "file_type": ".ts",
        } in status_sources["files"]
        assert source_receipt["selection"]["exclusion_rules"]
        assert (
            "do not exclude apps/runtime-dashboard/src/test/ directories as a whole"
            in (source_receipt["selection"]["exclusion_rules"])
        )
        assert checker._validate_live_observations(inventory, scan) == []
        assert not any(
            "artifactStatus" in error for error in checker._validate_live_scan(inventory, scan)
        )
        assert {
            key: checker._summary(inventory, debt)[key]
            for key in (
                "current_authored",
                "ds1_rows",
                "live_status_definitions",
                "live_semantic_candidates",
                "semantic_retirement_debt",
            )
        } == {
            "current_authored": 10,
            "ds1_rows": 47,
            "live_status_definitions": 115,
            "live_semantic_candidates": 32,
            "semantic_retirement_debt": 0,
        }

    def test_live_status_definitions_keep_distinct_non_authority_owners(self) -> None:
        """Bind each new status to its real owner and catch an omitted live definition."""
        inventory, _ = _artifacts()
        scan = checker._scan()
        assert checker._validate_live_scan(inventory, scan) == []
        for symbol, classification, kind in (
            ("FramingState", "interaction_transport_status", "local_declaration"),
            ("runPaperBasisBindingFixture", "test_fixture_status", "test_fixture"),
            ("PreviewRequestState", "interaction_transport_status", "local_declaration"),
            ("RunReportSnapshot", "status_projection", "presentation_projection"),
        ):
            reduced = copy.deepcopy(inventory)
            rows = reduced["live_status_definitions"]
            (actual,) = [row for row in rows if row["owner"]["symbol"] == symbol]
            assert actual["classification"] == classification
            assert actual["owner"]["kind"] == kind
            assert actual["does_not_change_ds1_denominator"] is True
            assert actual["source_span"]["field_name"] == "status"
            rows.remove(actual)
            errors = checker._validate_live_scan(reduced, scan)
            assert "live_status_observation_unregistered:status" in errors
            if symbol == "RunReportSnapshot":
                assert "semantic_candidate_members_unresolved:status" in errors

        reduced = copy.deepcopy(inventory)
        (authz,) = [
            row for row in reduced["entries"] if row["unit_id"] == "status-inline-authz-provider"
        ]
        (preview_consumer,) = [
            row
            for row in authz["consumers"]
            if Path(row["path"]).name == "DataIntelligencePanel.tsx"
        ]
        authz["consumers"].remove(preview_consumer)
        assert checker._validate_live_scan(reduced, scan) == [
            "status_consumers_drift:status-inline-authz-provider"
        ]

    def test_authoritative_json_loader_rejects_duplicate_keys(self) -> None:
        """Duplicate governed keys cannot collapse to Python's final value."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "inventory.json"
            path.write_text(
                '{"live_status_definitions":[],"live_status_definitions":[{"id":"hidden"}]}',
                encoding="utf-8",
            )
            with pytest.raises(checker._DuplicateJsonKeyError):
                checker._load_json(path)

    def test_live_observation_join_detects_addition_change_and_removal(self) -> None:
        path = "apps/runtime-dashboard/src/shared/lib/domain/probe.ts"
        fact = {
            "kind": "const",
            "path": path,
            "startLine": 4,
            "endLine": 8,
            "declarationName": "ProbeStatus",
            "fieldName": None,
            "ownerName": "ProbeStatus",
            "members": ["blocked", "ready"],
            "typeExpression": '["ready", "blocked"] as const',
            "unresolved": ["non_string_union_arm"],
        }
        row = {
            "definition_kind": "const",
            "source_span": {
                "path": path,
                "start_line": 4,
                "end_line": 8,
                "declaration_name": "ProbeStatus",
            },
            "literal_members": ["blocked", "ready"],
            "type_expression": '["ready", "blocked"] as const',
            "unresolved": ["non_string_union_arm"],
            "owner": {
                "kind": "local_declaration",
                "module_path": path,
                "symbol": "ProbeStatus",
            },
            "classification": "status_projection",
            "rationale": "Probe source owns the locally declared status projection.",
            "verification_refs": [
                "architecture/atlas_surfaces/test_status_retirement_inventory.py"
            ],
            "does_not_change_ds1_denominator": True,
        }
        inventory = {
            "entries": [],
            "semantic_exemptions": [],
            "live_status_definitions": [row],
            "live_semantic_candidates": [],
        }
        scan = {
            "definitions": [fact],
            "authorityCandidates": [],
        }
        assert checker._validate_live_observations(inventory, scan) == []

        changed = copy.deepcopy(scan)
        changed["definitions"][0]["members"] = ["blocked", "ready", "warn"]
        assert "live_status_observation_members_drift:ProbeStatus" in (
            checker._validate_live_observations(inventory, changed)
        )

        unresolved_changed = copy.deepcopy(scan)
        unresolved_changed["definitions"][0]["unresolved"] = []
        assert "live_status_observation_unresolved_drift:ProbeStatus" in (
            checker._validate_live_observations(inventory, unresolved_changed)
        )

        owner_changed = copy.deepcopy(inventory)
        owner_changed["live_status_definitions"][0]["owner"]["symbol"] = "OtherOwner"
        assert "live_status_observation_owner_drift:ProbeStatus" in (
            checker._validate_live_observations(owner_changed, scan)
        )

        added = copy.deepcopy(scan)
        added["definitions"].append(
            {
                **fact,
                "startLine": 12,
                "endLine": 12,
                "declarationName": "AddedStatus",
                "ownerName": "AddedStatus",
            }
        )
        assert "live_status_observation_unregistered:AddedStatus" in (
            checker._validate_live_observations(inventory, added)
        )

        removed = {"definitions": [], "authorityCandidates": []}
        assert "live_status_observation_missing:ProbeStatus" in (
            checker._validate_live_observations(inventory, removed)
        )

    def test_registered_open_status_projection_keeps_unresolved_scope_distinct(
        self,
    ) -> None:
        """A joined display projection can stay open while unrelated candidates fail closed."""
        path = "apps/runtime-dashboard/src/features/clerk/components/ControlFailurePanel.tsx"
        status_fact = {
            "kind": "inline",
            "path": path,
            "startLine": 100,
            "endLine": 100,
            "declarationName": None,
            "ownerName": "ApprovalReadiness",
            "fieldName": "qualityStatus",
            "members": [],
            "typeExpression": "string | null",
            "unresolved": ["non_string_union_arm"],
        }
        status_row = {
            "definition_kind": "inline",
            "source_span": {
                "path": path,
                "start_line": 100,
                "end_line": 100,
                "field_name": "qualityStatus",
            },
            "literal_members": [],
            "type_expression": "string | null",
            "unresolved": ["non_string_union_arm"],
            "owner": {
                "kind": "presentation_projection",
                "module_path": path,
                "symbol": "ApprovalReadiness",
            },
            "classification": "status_projection",
            "rationale": "The panel displays the quality label; eligibility is checked separately.",
            "verification_refs": [
                "architecture/atlas_surfaces/test_status_retirement_inventory.py"
            ],
            "does_not_change_ds1_denominator": True,
        }
        partial_fact = {
            **status_fact,
            "fieldName": "partialStatus",
            "typeExpression": '"ready" | string',
        }
        partial_row = copy.deepcopy(status_row)
        partial_row["source_span"]["field_name"] = "partialStatus"
        partial_row["type_expression"] = '"ready" | string'
        inventory = {
            "entries": [],
            "semantic_exemptions": [],
            "live_status_definitions": [status_row, partial_row],
            "live_semantic_candidates": [],
        }
        scan = {
            "definitions": [status_fact, partial_fact],
            "authorityCandidates": [
                status_fact,
                partial_fact,
                {
                    "kind": "named",
                    "path": "apps/runtime-dashboard/src/shared/lib/domain/probe.ts",
                    "startLine": 3,
                    "endLine": 3,
                    "declarationName": "ProbeSeverity",
                    "ownerName": "ProbeSeverity",
                    "fieldName": None,
                    "members": [],
                    "typeExpression": "BaseSeverity | string",
                    "unresolved": ["non_string_union_arm"],
                },
            ],
        }

        status_scan = {
            "definitions": [status_fact, partial_fact],
            "authorityCandidates": [status_fact, partial_fact],
        }
        assert checker._validate_live_observations(inventory, status_scan) == []
        semantic_inventory, _debt = _artifacts()
        semantic_inventory["live_status_definitions"].extend([status_row, partial_row])
        errors = checker._validate_semantic_candidates(semantic_inventory, scan)
        assert "semantic_candidate_members_unresolved:qualityStatus" not in errors
        assert "semantic_candidate_members_unresolved:partialStatus" in errors
        assert "semantic_candidate_members_unresolved:ProbeSeverity" in errors

        semantic_inventory["live_status_definitions"] = [
            row
            for row in semantic_inventory["live_status_definitions"]
            if row["source_span"].get("field_name") not in {"qualityStatus", "partialStatus"}
        ]
        unregistered_errors = checker._validate_semantic_candidates(semantic_inventory, scan)
        assert "semantic_candidate_members_unresolved:qualityStatus" in unregistered_errors

    def test_cli_runs_corruption_probes_even_when_inventory_has_baseline_errors(self) -> None:
        emitted: list[tuple[str, bool]] = []

        def capture(value: object, *, stderr: bool = False) -> None:
            emitted.append((str(value), stderr))

        with (
            mock.patch.object(checker, "validate_inventory", return_value=["baseline:red"]),
            mock.patch.object(checker, "_scan", return_value=_scan_receipt()),
            mock.patch.object(checker, "build_repository_report", return_value=_receipt_report()),
            mock.patch.object(checker, "_corruption_probes", return_value=[]),
            mock.patch.object(checker, "_emit_cli", side_effect=capture),
        ):
            result = checker.main(["--check", "--corruption-probes"])

        assert result == 1
        assert ("status-retirement corruption probes: PASS", False) in emitted
        assert ("baseline:red", True) in emitted

    def test_deciding_cli_report_exposes_generated_client_input_receipts(self) -> None:
        emitted: list[tuple[str, bool]] = []
        receipt_report = _receipt_report()
        receipt_report["summary"] = {"successful_input_read_count": 1}
        receipt_report["candidate_population"] = {
            "total": 3,
            "by_suffix": {".json": 2, ".toml": 1},
            "path_sha256": "c" * 64,
        }
        receipt_report["selection"] = {
            "kind": "git_ls_files",
            "selector_argv": ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        }
        receipt_report["input_receipts"] = {
            "successful_read_count": 1,
            "successful_reads": [
                {
                    "path": "packages/runtime-api-client/types.ts",
                    "file_type": ".ts",
                    "bytes": 17,
                    "sha256": "a" * 64,
                }
            ],
            "excluded_candidates": [],
        }
        receipt_report["input_boundaries"] = [
            {
                "path": "artifacts/empty.stdout.json",
                "outcome": "empty_captured_stdout",
                "role_evidence": [
                    {
                        "artifact_path": "artifacts/run.json",
                        "pointer": "/stdout",
                        "role": "captured_stdout",
                    }
                ],
            }
        ]

        with (
            mock.patch.object(checker, "validate_inventory", return_value=[]),
            mock.patch.object(checker, "_scan", return_value=_scan_receipt()),
            mock.patch.object(checker, "build_repository_report", return_value=receipt_report),
            mock.patch.object(
                checker,
                "_emit_cli",
                side_effect=lambda value, stderr=False: emitted.append((str(value), stderr)),
            ),
        ):
            result = checker.main(["--check"])

        assert result == 0
        assert len(emitted) == 1
        report = json.loads(emitted[0][0])
        assert report["generated_client_receipt_census"] == {
            "summary": receipt_report["summary"],
            "candidate_population": receipt_report["candidate_population"],
            "selection": receipt_report["selection"],
            "input_receipts": receipt_report["input_receipts"],
            "input_boundaries": receipt_report["input_boundaries"],
            "status_source_receipt": _scan_receipt()["sourceDenominators"],
        }
        assert (
            report["generated_client_receipt_census"]["input_boundaries"][0]["role_evidence"][0][
                "role"
            ]
            == "captured_stdout"
        )

    def test_command_gate_rejects_an_incomplete_generated_receipt_population(
        self,
    ) -> None:
        """The status command consumes the census instead of relying on manual use."""
        with (
            mock.patch.object(checker, "validate_inventory", return_value=[]),
            mock.patch.object(checker, "_scan", return_value=_scan_receipt()),
            mock.patch.object(
                checker,
                "build_repository_report",
                return_value=_receipt_report(["anchor_population_mismatch:probe"]),
            ),
        ):
            self.assertEqual(1, checker.main([]))  # noqa: PT009

    def test_direct_script_entrypoint_resolves_the_receipt_census(self) -> None:
        """The documented path invocation loads the mandatory census bridge."""
        completed = subprocess.run(  # noqa: S603 - fixed interpreter and checker path
            [sys.executable, str(CHECKER_PATH), "--help"],
            cwd=checker.REPO_ROOT,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(0, completed.returncode, completed.stderr)  # noqa: PT009
        self.assertNotIn("ModuleNotFoundError", completed.stderr)  # noqa: PT009

    def test_rejects_a_renamed_local_authority_union(self) -> None:
        inventory, debt = _artifacts()
        errors = checker.validate_inventory(
            inventory,
            debt,
            source_overrides={
                "apps/runtime-dashboard/src/shared/lib/domain/revivedAuthority.ts": (
                    'export type EvidencePosture = "none" | "disputed" '
                    '| "under_review" | "resolved";\n'
                )
            },
        )
        assert "local_authority_restatement:EvidencePosture" in errors

    def test_rejects_an_inline_authority_synonym(self) -> None:
        inventory, debt = _artifacts()
        errors = checker.validate_inventory(
            inventory,
            debt,
            source_overrides={
                "apps/runtime-dashboard/src/shared/lib/domain/inlineAuthority.ts": (
                    'export interface LocalProjection { verdict: "approved" | "rejected"; }\n'
                )
            },
        )
        assert "unregistered_status_definition:inlineAuthority.ts:verdict" in errors

    def test_rejects_a_present_but_fake_generated_import(self) -> None:
        inventory, debt = _artifacts()
        errors = checker.validate_inventory(
            inventory,
            debt,
            source_overrides={
                "apps/runtime-dashboard/src/shared/lib/domain/fakeImport.ts": (
                    'import type { VerificationMetadata } from "@polisyos/runtime-api-client";\n'
                    'export type LocalDispute = "none" | "disputed" '
                    '| "under_review" | "resolved";\n'
                    'export type Marker = VerificationMetadata["dispute_status"];\n'
                )
            },
        )
        assert "local_authority_restatement:LocalDispute" in errors

    def test_nested_status_family_survives_unrelated_non_string_metadata(self) -> None:
        """A real status family remains visible beside non-status metadata."""
        scan = checker._scan(
            {
                "apps/runtime-dashboard/src/test/evidence/semanticConstants.ts": (
                    'export interface ObservedReviewState { status: "open" | "closed"; }\n'
                    "export const REVIEW_STATUS_VOCABULARY = {\n"
                    '  status: { pending: "pending", approved: "approved" },\n'
                    '  metadata: { label: "unrelated", revision: 1 },\n'
                    "} as const;\n"
                )
            }
        )

        matching = [
            fact
            for fact in scan["authorityCandidates"]
            if fact.get("declarationName") == "REVIEW_STATUS_VOCABULARY"
        ]
        assert len(matching) == 1
        assert matching[0]["ownerName"] == "REVIEW_STATUS_VOCABULARY"
        inline = [
            fact
            for fact in scan["definitions"]
            if fact.get("fieldName") == "status" and fact.get("ownerName") == "ObservedReviewState"
        ]
        assert len(inline) == 1
        assert inline[0]["members"] == ["closed", "open"]
        assert matching[0]["members"] == ["approved", "pending"]

    def test_status_vocabularies_resolve_spreads_aliases_and_reject_partial_sets(
        self,
    ) -> None:
        """Spread values resolve completely or the candidate is marked unresolved."""
        inventory, _debt = _artifacts()
        scan = checker._scan(
            {
                "apps/runtime-dashboard/src/test/evidence/statusAliases.ts": (
                    'import type { InteractionState } from "@/shared/lib/domain/statusOwnership";\n'
                    'const BASE_PHASES = ["queued", "running"] as const;\n'
                    'const EXTRA_PHASES = ["failed"] as const;\n'
                    'const BASE_STATES = { starting: "starting", complete: "complete" } as const;\n'
                    'const { status: localStatus } = { status: "ready" };\n'
                    "export const WORKFLOW_STATUS_VOCABULARY = {\n"
                    '  status: [...BASE_PHASES, ...EXTRA_PHASES, "cancelled"],\n'
                    '  state: { ...BASE_STATES, paused: "paused" },\n'
                    '  metadata: { label: "workflow", revision: 1 },\n'
                    "} as const;\n"
                    'type BasePhase = "queued" | "running";\n'
                    'type RuntimePhase = BasePhase | "failed";\n'
                    "type JobStatus = RuntimePhase | string;\n"
                    "export interface RuntimeRecord { status: RuntimePhase; }\n"
                    'export interface GeneratedContract { status: "captured" | "rejected"; }\n'
                    'type IndexedStatus = GeneratedContract["status"];\n'
                    "export interface IndexedRecord { status: IndexedStatus; }\n"
                    "export interface NullableRecord { inference_status: "
                    '("unknown" | "calibrated") | null | undefined; }\n'
                    'type WrappedState = InteractionState<"ready" | "loading">;\n'
                    "export interface WrappedRecord { status: WrappedState; }\n"
                    "declare const MissingStatusValues: readonly string[];\n"
                    'export const INCOMPLETE_STATUS_VOCABULARY = ["ready", '
                    "...MissingStatusValues] as const;\n"
                )
            }
        )

        complete = next(
            fact
            for fact in scan["authorityCandidates"]
            if fact.get("declarationName") == "WORKFLOW_STATUS_VOCABULARY"
        )
        assert complete["members"] == [
            "cancelled",
            "complete",
            "failed",
            "paused",
            "queued",
            "running",
            "starting",
        ]
        assert complete["unresolved"] == []

        runtime_phase = next(
            fact for fact in scan["definitions"] if fact.get("declarationName") == "RuntimePhase"
        )
        assert runtime_phase["members"] == ["failed", "queued", "running"]
        assert not any(
            fact.get("ownerName") == "RuntimeRecord" and fact.get("fieldName") == "status"
            for fact in scan["definitions"]
        )
        job_status = next(
            fact for fact in scan["definitions"] if fact.get("declarationName") == "JobStatus"
        )
        assert job_status["members"] == []
        assert job_status["unresolved"]
        assert "semantic_candidate_members_unresolved:JobStatus" in (
            checker._validate_semantic_candidates(inventory, scan)
        )
        indexed_status = next(
            fact for fact in scan["definitions"] if fact.get("declarationName") == "IndexedStatus"
        )
        assert indexed_status["members"] == ["captured", "rejected"]
        nullable_status = next(
            fact
            for fact in scan["definitions"]
            if fact.get("ownerName") == "NullableRecord"
            and fact.get("fieldName") == "inference_status"
        )
        assert nullable_status["members"] == ["calibrated", "unknown"]
        assert nullable_status.get("unresolved", []) == []
        assert not any(
            fact.get("declarationName") == "WrappedState" for fact in scan["authorityCandidates"]
        )
        assert not any(
            fact.get("declarationName") == "WrappedRecord" for fact in scan["definitions"]
        )
        incomplete = next(
            fact
            for fact in scan["authorityCandidates"]
            if fact.get("declarationName") == "INCOMPLETE_STATUS_VOCABULARY"
        )
        assert incomplete["members"] == []
        assert incomplete["unresolved"] == ["uninitialized_reference"]
        assert "semantic_candidate_members_unresolved:INCOMPLETE_STATUS_VOCABULARY" in (
            checker._validate_semantic_candidates(inventory, scan)
        )

    def test_rejects_a_sibling_interaction_consumer_in_an_authority_slot(self) -> None:
        inventory, debt = _artifacts()
        errors = checker.validate_inventory(
            inventory,
            debt,
            source_overrides={
                "apps/runtime-dashboard/src/shared/lib/domain/siblingConsumer.ts": (
                    "import { createInteractionState, presentAuthority } "
                    'from "./statusOwnership";\n'
                    'const transport = createInteractionState("ready", "transport");\n'
                    "presentAuthority(transport);\n"
                )
            },
        )
        assert "interaction_state_reaches_authority_slot:siblingConsumer.ts" in errors

    def test_rejects_missing_duplicate_and_unknown_ds1_joins(self) -> None:
        inventory, debt = _artifacts()
        for mutation_kind in ("missing", "duplicate", "unknown"):
            with self.subTest(mutation_kind=mutation_kind):
                mutation = copy.deepcopy(inventory)
                entries = mutation["entries"]
                if mutation_kind == "missing":
                    entries.pop()
                elif mutation_kind == "duplicate":
                    entries[-1] = copy.deepcopy(entries[0])
                else:
                    entries[-1]["unit_id"] = "status-unknown-c05-probe"
                errors = checker.validate_inventory(mutation, debt, live_probes=False)
                assert any(error.startswith("ds1_status_join_") for error in errors), errors

    def test_rejects_an_invalid_target_cluster(self) -> None:
        inventory, debt = _artifacts()
        mutation = copy.deepcopy(inventory)
        mutation["entries"][0]["target_cluster"] = "C20"
        errors = checker.validate_inventory(mutation, debt, live_probes=False)
        assert any("target_cluster" in error for error in errors), errors

    def test_rejects_interaction_without_a_compile_barrier(self) -> None:
        inventory, debt = _artifacts()
        mutation = copy.deepcopy(inventory)
        row = next(
            entry for entry in mutation["entries"] if entry["classification"] == "interaction_state"
        )
        row.pop("authority_slot_barrier_ref")
        errors = checker.validate_inventory(mutation, debt, live_probes=False)
        assert any("authority_slot_barrier_ref" in error for error in errors), errors

    def test_schema_admits_continuous_c21_through_c23_targets(self) -> None:
        inventory, debt = _artifacts()
        row = inventory["semantic_exemptions"][0]
        for target in ("C21", "C22", "C22a", "C22b", "C22c", "C22d", "C23"):
            with self.subTest(target=target):
                mutation = copy.deepcopy(inventory)
                mutation_row = next(
                    entry
                    for entry in mutation["semantic_exemptions"]
                    if entry["candidate_id"] == row["candidate_id"]
                )
                mutation_row["target_cluster"] = target
                errors = checker.validate_inventory(mutation, debt, live_probes=False)
                assert not any(
                    error.startswith("schema:status-retirement-inventory:")
                    and "target_cluster" in error
                    for error in errors
                ), errors

    def test_c21_records_the_exact_thirteen_and_leaves_exactly_six_for_c22(
        self,
    ) -> None:
        inventory, debt = _artifacts()
        rows = inventory["semantic_exemptions"]

        assert {
            row["candidate_id"] for row in rows if row["target_cluster"] == "C21"
        } == C21_INTERACTION_IDS | C21_RETIRED_IDS
        assert {
            row["candidate_id"]
            for row in rows
            if row["target_cluster"] in checker.C22_SUBCLUSTER_IDS
        } == C22_REMAINDER_IDS
        assert not any(row["target_cluster"] == "C23" for row in rows), (
            "C23 owns behavioral containment, not a definition row"
        )
        assert all(
            row["disposition"] == "interaction_state"
            for row in rows
            if row["candidate_id"] in C21_INTERACTION_IDS
        )
        assert all(
            row["current_definition_state"] == "retired"
            for row in rows
            if row["candidate_id"] in C21_RETIRED_IDS
        )
        assert len(rows) == 59
        assert inventory["denominators"]["ds1_rows"] == 47
        live_c22_rows = {
            row["candidate_id"]
            for row in rows
            if row["target_cluster"] in checker.C22_SUBCLUSTER_IDS
            and row["disposition"] == "retirement_debt"
            and row["current_definition_state"] == "present"
        }
        assert len(live_c22_rows) == checker._summary(inventory, debt)["semantic_retirement_debt"]

    def test_c22_subcluster_partition_is_exact(self) -> None:
        inventory, debt = _artifacts()
        expected = {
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
        assert expected == getattr(checker, "C22_SUBCLUSTER_IDS", {})
        rows = inventory["semantic_exemptions"]
        for cluster, candidate_ids in expected.items():
            with self.subTest(cluster=cluster):
                assert candidate_ids == {
                    row["candidate_id"] for row in rows if row["target_cluster"] == cluster
                }
        assert not any(row["target_cluster"] == "C22" for row in rows)
        assert not any(row["target_cluster"] == "C23" for row in rows)
        live_partition_rows = sum(
            row["current_definition_state"] == "present"
            for row in rows
            if row["target_cluster"] in expected
        )
        assert live_partition_rows == checker._summary(inventory, debt)["semantic_retirement_debt"]

    def test_c22_remainder_retirement_requires_absent_definition_and_evidence(
        self,
    ) -> None:
        inventory, _debt = _artifacts()
        row = next(
            entry
            for entry in inventory["semantic_exemptions"]
            if entry["candidate_id"] == "semantic-status-run-badge-kind"
        )

        assert row["current_definition_state"] == "retired"
        retired_c22_rows = sum(
            entry["target_cluster"] in checker.C22_SUBCLUSTER_IDS
            and entry["disposition"] == "retirement_debt"
            and entry["current_definition_state"] == "retired"
            and bool(entry.get("protected_source_paths"))
            and bool(entry.get("verification_refs"))
            for entry in inventory["semantic_exemptions"]
        )
        assert (
            inventory["denominators"]["current_total"] - retired_c22_rows
            == checker._summary(inventory, _debt)["current_authored"]
        )
        assert (
            "c22_remainder_disposition_drift:semantic-status-run-badge-kind"
            not in checker._validate_c21_partition(inventory)
        )

        missing_evidence = copy.deepcopy(inventory)
        missing_evidence_row = next(
            entry
            for entry in missing_evidence["semantic_exemptions"]
            if entry["candidate_id"] == row["candidate_id"]
        )
        missing_evidence_row.pop("protected_source_paths")
        assert (
            "c22_remainder_disposition_drift:semantic-status-run-badge-kind"
            in checker._validate_c21_partition(missing_evidence)
        )

        revived_source = {
            row["source_span"]["path"]: (
                'export type RunBadgeKind = "ok" | "fail" | "warn" | "unknown";\n'
            )
        }
        assert (
            "retired_semantic_definition_survives:semantic-status-run-badge-kind"
            in checker._validate_source_overrides(inventory, revived_source)
        )

    def test_authored_summary_uses_lifecycle_state_not_candidate_ids(self) -> None:
        inventory, debt = _artifacts()
        baseline = checker._summary(inventory, debt)["current_authored"]
        synthetic = copy.deepcopy(
            next(row for row in inventory["semantic_exemptions"] if row["target_cluster"] == "C22d")
        )
        synthetic["candidate_id"] = "semantic-synthetic-future-retirement"
        synthetic["current_definition_state"] = "retired"
        synthetic["protected_source_paths"] = [
            "apps/runtime-dashboard/src/synthetic/futureRetirement.ts"
        ]
        inventory["semantic_exemptions"].append(synthetic)

        assert synthetic["candidate_id"] not in checker.C22_REMAINDER_IDS
        assert baseline - 1 == checker._summary(inventory, debt)["current_authored"]

    def test_every_retired_semantic_row_drives_generic_revival_protection(
        self,
    ) -> None:
        inventory, _debt = _artifacts()
        mutation = copy.deepcopy(inventory)
        older_row = next(
            row
            for row in mutation["semantic_exemptions"]
            if row["candidate_id"] == "semantic-lineage-freshness"
        )
        older_row["protected_source_paths"] = [
            "apps/runtime-dashboard/src/shared/lib/domain/lineageProbe.ts"
        ]
        expected = [
            {
                "candidateId": row["candidate_id"],
                "members": sorted(row["literal_members"]),
                "paths": sorted(row["protected_source_paths"]),
                "revivalContract": row.get("revival_contract"),
            }
            for row in mutation["semantic_exemptions"]
            if row["current_definition_state"] == "retired" and row.get("protected_source_paths")
        ]

        assert expected == checker._protected_semantic_definitions(mutation)

    def test_retired_revival_contracts_separate_status_and_glyph_meaning_from_ui_state(
        self,
    ) -> None:
        inventory, _debt = _artifacts()
        mutation = copy.deepcopy(inventory)
        protected_path = "apps/runtime-dashboard/src/synthetic/semantic-revival-probe.tsx"
        for candidate_id in (
            "semantic-status-run-badge-kind",
            "semantic-glyph-glyph-intent",
        ):
            row = next(
                entry
                for entry in mutation["semantic_exemptions"]
                if entry["candidate_id"] == candidate_id
            )
            row["protected_source_paths"] = [protected_path]

        ui_state_source = """
            declare const Glyph: (props: any) => any;
            declare const OtherGlyph: (props: any) => any;
            declare const Badge: (props: any) => any;
            let MutableIntentGlyph = Glyph;
            MutableIntentGlyph = OtherGlyph;
            let mutableGlyphProps: Record<string, string> = { intent: "evidence" };
            mutableGlyphProps = { name: "evidence" };
            type ProbeProps = { target: { id: string } | null; className: string };
            export function Probe({ target, className }: ProbeProps) {
              const found = target ?? null;
              const status: string = "loading";
              const kind = status === "loading" ? "warn" : "ok";
              const fakeRun: { run_id: string; source_kind: string; status: string } = {
                run_id: "local", source_kind: "local", status: "loading"
              };
              const fakeKind = fakeRun.status === "loading" ? "warn" : "ok";
              type AuthzContextValue = {
                status: "error" | "loading" | "ready" | "unverified";
              };
              function mayOpenWorkspace(identityStatus: AuthzContextValue["status"]) {
                return identityStatus === "ready" ? true : false;
              }
              const identityKind = mayOpenWorkspace("ready") ? "ok" : "warn";
              if (!found) return false;
              return <><Glyph name="evidence" className={className} />
                <Glyph {...mutableGlyphProps} />
                <MutableIntentGlyph name="evidence" intent="verified" />
                <Badge kind={kind} />
                <Badge kind={fakeKind} />
                <Badge kind={identityKind} /></>;
            }
        """
        unrelated = checker._scan(
            {protected_path: ui_state_source},
            inventory=mutation,
        )
        assert unrelated.get("protectedRevivals", []) == []

        revived_source = """
            import type { RunSummary } from "@polisyos/runtime-api-client";
            declare const Badge: (props: any) => any;
            declare const Glyph: (props: any) => any;
            const IntentGlyph = Glyph;
            export function Probe({ status }: { status: RunSummary["status"] }) {
              const target = null as { id: string } | null;
              const glyphProps = { intent: status === "completed" ? "verified" : "blocked" };
              if (!target) return false;
              const kind = status === "completed" ? "ok" : "warn";
              return status === "failed"
                ? <Badge kind="fail" />
                : <><Badge kind={kind} />
                    <IntentGlyph
                      name="evidence"
                      intent={status === "completed" ? "verified" : "blocked"}
                    />
                    <IntentGlyph {...glyphProps} /></>;
            }
        """
        revived = checker._scan(
            {protected_path: revived_source},
            inventory=mutation,
        )
        revivals = revived.get("protectedRevivals", [])
        assert {fact["candidateId"] for fact in revivals} == {
            "semantic-status-run-badge-kind",
            "semantic-glyph-glyph-intent",
        }
        assert sum(fact["candidateId"] == "semantic-glyph-glyph-intent" for fact in revivals) >= 2

    def test_c22_behavioral_scanner_rejects_record_map_conditional_synonym_and_fake_owner_import(
        self,
    ) -> None:
        inventory, _debt = _artifacts()
        mutation = copy.deepcopy(inventory)
        row = next(
            entry
            for entry in mutation["semantic_exemptions"]
            if entry["candidate_id"] == "semantic-status-run-badge-kind"
        )
        row["current_definition_state"] = "retired"
        paths = {
            name: f"apps/runtime-dashboard/src/features/runs/domain/c22-{name}.tsx"
            for name in (
                "renamed",
                "record-map",
                "conditional",
                "badge-variable",
                "visual-class",
                "terminal-branch",
                "polling-branch",
                "completed-action",
                "sibling-helper",
                "sibling-consumer",
                "fake-owner",
                "fake-consumer",
                "fake-badge-tone",
                "unresolved-owner",
                "helper-only",
                "inline-owner",
                "object-helper-spread",
                "property-assignment-read",
                "property-assignment-spread",
                "non-jsx-lifecycle",
                "boolean-wrapper",
                "direct-owner-clothing",
                "identity-owner-clothing",
                "aliased-owner-clothing",
                "object-owner-clothing",
                "function-alias-clothing",
                "object-function-alias-clothing",
                "object-owner-spread",
                "inline-owner-spread",
            )
        }
        row["protected_source_paths"] = sorted(paths.values())
        owner_imports = (
            'import type { RunSummary } from "@polisyos/runtime-api-client";\n'
            'import { Badge } from "@polisyos/atlas-ui";\n'
        )
        classifier = (
            'function project(value: RunSummary["status"]) {\n'
            "  return value === 'settled' ? 'stable' : value === 'waiting' ? "
            "'watching' : value === 'denied' ? 'limited' : 'opaque';\n"
            "}\n"
        )
        overrides = {
            paths["renamed"]: (
                owner_imports
                + "function renamed(value: string) {\n"
                + "  if (value === 'a') return 'ok';\n"
                + "  if (value === 'b') return 'fail';\n"
                + "  if (value === 'c') return 'warn';\n"
                + "  return 'unknown';\n}\n"
                + 'export const Probe = ({ status }: { status: RunSummary["status"] }) '
                + "=> <Badge kind={renamed(status) as never}>x</Badge>;\n"
            ),
            paths["record-map"]: (
                owner_imports
                + "const TONES: Record<string, string> = { settled: 'stable', "
                + "waiting: 'watching', denied: 'limited' };\n"
                + 'function project(value: RunSummary["status"]) { '
                + "return TONES[value] ?? 'opaque'; }\n"
                + 'export const Probe = ({ status }: { status: RunSummary["status"] }) '
                + "=> <Badge kind={project(status) as never}>x</Badge>;\n"
            ),
            paths["conditional"]: (
                owner_imports
                + 'function project(value: RunSummary["status"]) {\n'
                + "  return value === 'settled' ? 'stable' : value === 'waiting' ? "
                + "'watching' : value === 'denied' ? 'limited' : 'opaque';\n}\n"
                + 'export const Probe = ({ status }: { status: RunSummary["status"] }) '
                + "=> <Badge kind={project(status) as never}>x</Badge>;\n"
            ),
            paths["badge-variable"]: (
                owner_imports
                + classifier
                + 'export function Probe({ status }: { status: RunSummary["status"] }) {\n'
                + "  const clothing = project(status);\n"
                + "  return <Badge kind={clothing as never}>x</Badge>;\n}\n"
            ),
            paths["visual-class"]: (
                owner_imports
                + classifier
                + 'export function Probe({ status }: { status: RunSummary["status"] }) {\n'
                + "  const clothing = project(status);\n"
                + "  return <span className={clothing}>x</span>;\n}\n"
            ),
            paths["terminal-branch"]: (
                owner_imports
                + classifier
                + 'export function Probe({ status }: { status: RunSummary["status"] }) {\n'
                + "  const terminal = project(status);\n"
                + "  if (terminal) return <button>stop</button>;\n"
                + "  return null;\n}\n"
            ),
            paths["polling-branch"]: (
                owner_imports
                + classifier
                + 'export function Probe({ status }: { status: RunSummary["status"] }) {\n'
                + "  const polling = project(status);\n"
                + "  return polling ? <span>stop polling</span> : <span>poll</span>;\n}\n"
            ),
            paths["completed-action"]: (
                owner_imports
                + classifier
                + 'export function Probe({ status }: { status: RunSummary["status"] }) {\n'
                + "  const completed = project(status);\n"
                + "  return <button disabled={!completed}>open result</button>;\n}\n"
            ),
            paths["sibling-helper"]: (
                'import type { RunSummary } from "@polisyos/runtime-api-client";\n'
                + 'export function sibling(value: RunSummary["status"]) {\n'
                + "  return value === 'settled' ? 'stable' : 'opaque';\n}\n"
            ),
            paths["sibling-consumer"]: (
                'import { Badge } from "@polisyos/atlas-ui";\n'
                + 'import type { RunSummary } from "@polisyos/runtime-api-client";\n'
                + 'import { sibling } from "./c22-sibling-helper";\n'
                + 'export const Probe = ({ status }: { status: RunSummary["status"] }) '
                + "=> <Badge kind={sibling(status) as never}>x</Badge>;\n"
            ),
            paths["fake-owner"]: ("export interface RunSummary { status: string }\n"),
            paths["fake-consumer"]: (
                'import { Badge } from "@polisyos/atlas-ui";\n'
                + 'import type { RunSummary } from "./c22-fake-owner";\n'
                + 'function project(value: RunSummary["status"]) {\n'
                + "  return value === 'settled' ? 'stable' : 'opaque';\n}\n"
                + 'export const Probe = ({ status }: { status: RunSummary["status"] }) '
                + "=> <Badge kind={project(status) as never}>x</Badge>;\n"
            ),
            paths["fake-badge-tone"]: (
                'import type { RunWorkflowNodeView } from "@polisyos/runtime-api-client";\n'
                + 'import { Badge } from "@polisyos/atlas-ui";\n'
                + "type BadgeTone = 'stable' | 'opaque';\n"
                + 'function project(value: RunWorkflowNodeView["status"]): BadgeTone {\n'
                + "  return value === 'ok' ? 'stable' : 'opaque';\n}\n"
                + "export const Probe = "
                + '({ status }: { status: RunWorkflowNodeView["status"] }) '
                + "=> <Badge kind={project(status) as never}>x</Badge>;\n"
            ),
            paths["unresolved-owner"]: (
                'import type { MissingOwner } from "@missing/owner";\n'
                + 'import { Badge, type BadgeTone } from "@polisyos/atlas-ui";\n'
                + 'function project(value: MissingOwner["state"]): BadgeTone {\n'
                + "  return value === 'settled' ? 'ok' : 'neutral';\n}\n"
                + "export const Probe = "
                + '({ value }: { value: MissingOwner["state"] }) '
                + "=> <Badge kind={project(value)}>x</Badge>;\n"
            ),
            paths["helper-only"]: (
                'import type { RunSummary } from "@polisyos/runtime-api-client";\n'
                + 'export function project(value: RunSummary["status"]) {\n'
                + "  return value === 'settled' ? 'stable' : 'opaque';\n}\n"
            ),
            paths["inline-owner"]: (
                'import type { RunSummary } from "@polisyos/runtime-api-client";\n'
                + 'import { Badge } from "@polisyos/atlas-ui";\n'
                + "export const Probe = "
                + '({ status }: { status: RunSummary["status"] }) => '
                + "<Badge kind={(status === 'settled' ? 'ok' : 'neutral') as never}>"
                + "x</Badge>;\n"
            ),
            paths["object-helper-spread"]: (
                owner_imports
                + 'function project(value: RunSummary["status"]) {\n'
                + "  return { kind: value === 'settled' ? 'stable' : 'opaque' };\n}\n"
                + 'export function Probe({ status }: { status: RunSummary["status"] }) {\n'
                + "  const clothing = project(status);\n"
                + "  return <Badge {...(clothing as never)}>x</Badge>;\n}\n"
            ),
            paths["property-assignment-read"]: (
                owner_imports
                + classifier
                + 'export function Probe({ status }: { status: RunSummary["status"] }) {\n'
                + "  const props: { kind?: string } = {};\n"
                + "  props.kind = project(status);\n"
                + "  return <Badge kind={props.kind as never}>x</Badge>;\n}\n"
            ),
            paths["property-assignment-spread"]: (
                owner_imports
                + classifier
                + 'export function Probe({ status }: { status: RunSummary["status"] }) {\n'
                + "  const props: { kind?: string } = {};\n"
                + "  props.kind = project(status);\n"
                + "  return <Badge {...(props as never)}>x</Badge>;\n}\n"
            ),
            paths["non-jsx-lifecycle"]: (
                'import type { RunSummary } from "@polisyos/runtime-api-client";\n'
                + 'function guessedTerminal(value: RunSummary["status"]) {\n'
                + "  return value === 'settled';\n}\n"
                + 'export function refetchInterval(status: RunSummary["status"]) {\n'
                + "  return guessedTerminal(status) ? false : 1000;\n}\n"
            ),
            paths["boolean-wrapper"]: (
                owner_imports
                + classifier
                + "export const Probe = "
                + '({ status }: { status: RunSummary["status"] }) => '
                + "<button disabled={Boolean(project(status))}>open</button>;\n"
            ),
            paths["direct-owner-clothing"]: (
                owner_imports
                + "export const Probe = "
                + '({ status }: { status: RunSummary["status"] }) => '
                + "<Badge kind={status as never}>x</Badge>;\n"
            ),
            paths["identity-owner-clothing"]: (
                owner_imports
                + "function identity<T>(value: T): T { return value; }\n"
                + "export const Probe = "
                + '({ status }: { status: RunSummary["status"] }) => '
                + "<Badge kind={identity(status) as never}>x</Badge>;\n"
            ),
            paths["aliased-owner-clothing"]: (
                owner_imports
                + 'type RunStatus = RunSummary["status"];\n'
                + "function project(value: RunStatus) {\n"
                + "  return value === 'settled' ? 'stable' : 'opaque';\n}\n"
                + "export const Probe = ({ status }: { status: RunStatus }) => "
                + "<Badge kind={project(status) as never}>x</Badge>;\n"
            ),
            paths["object-owner-clothing"]: (
                owner_imports
                + 'export function Probe({ status }: { status: RunSummary["status"] }) {\n'
                + "  const envelope = { value: status };\n"
                + "  return <Badge kind={envelope.value as never}>x</Badge>;\n}\n"
            ),
            paths["function-alias-clothing"]: (
                owner_imports
                + classifier
                + "const alias = project;\n"
                + "export const Probe = "
                + '({ status }: { status: RunSummary["status"] }) => '
                + "<Badge kind={alias(status) as never}>x</Badge>;\n"
            ),
            paths["object-function-alias-clothing"]: (
                owner_imports
                + classifier
                + "const adapters = { project };\n"
                + "export const Probe = "
                + '({ status }: { status: RunSummary["status"] }) => '
                + "<Badge kind={adapters.project(status) as never}>x</Badge>;\n"
            ),
            paths["object-owner-spread"]: (
                owner_imports
                + 'export function Probe({ status }: { status: RunSummary["status"] }) {\n'
                + "  const props = { kind: status };\n"
                + "  return <Badge {...(props as never)}>x</Badge>;\n}\n"
            ),
            paths["inline-owner-spread"]: (
                owner_imports
                + "export const Probe = "
                + '({ status }: { status: RunSummary["status"] }) => '
                + "<Badge {...({ kind: status } as never)}>x</Badge>;\n"
            ),
        }

        validators_path = "apps/runtime-dashboard/src/api/validators.ts"
        runs_list_path = "apps/runtime-dashboard/src/features/runs/routes/RunsListPage.tsx"
        fake_zod_owner_path = (
            "apps/runtime-dashboard/src/features/runs/domain/c22-fake-zod-owner.tsx"
        )
        fake_zod_consumer_path = (
            "apps/runtime-dashboard/src/features/runs/domain/c22-fake-zod-consumer.tsx"
        )
        overrides[validators_path] = (
            'import { z } from "zod";\n'
            "const runSummarySchema = z.object({\n"
            "  run_id: z.string(),\n"
            '  source_kind: z.literal("core_run"),\n'
            "  status: z.string(),\n"
            "}).strict();\n"
            "const runsListSchema = z.object({\n"
            "  runs: z.array(runSummarySchema).optional(),\n"
            "}).strict();\n"
            "export type RunsListPayload = z.infer<typeof runsListSchema>;\n"
        )
        overrides[runs_list_path] = (
            'import { Badge } from "@polisyos/atlas-ui";\n'
            'import type { RunsListPayload } from "@/api/validators";\n'
            "function project(status: string) {\n"
            '  return status === "completed" ? "ok" : "neutral";\n'
            "}\n"
            'export function Probe({ runs }: { runs: RunsListPayload["runs"] }) {\n'
            "  return <>{runs?.map((run) => (\n"
            "    <Badge kind={project(run.status) as never}>run</Badge>\n"
            "  ))}</>;\n"
            "}\n"
        )
        overrides[fake_zod_owner_path] = (
            'import { z } from "zod";\n'
            "const runSummarySchema = z.object({\n"
            "  run_id: z.string(),\n"
            '  source_kind: z.literal("core_run"),\n'
            "  status: z.string(),\n"
            "}).strict();\n"
            "const runsListSchema = z.object({\n"
            "  runs: z.array(runSummarySchema).optional(),\n"
            "}).strict();\n"
            "export type FakeRunsListPayload = z.infer<typeof runsListSchema>;\n"
        )
        overrides[fake_zod_consumer_path] = (
            'import { Badge } from "@polisyos/atlas-ui";\n'
            'import type { FakeRunsListPayload } from "./c22-fake-zod-owner";\n'
            "function project(status: string) {\n"
            '  return status === "completed" ? "ok" : "neutral";\n'
            "}\n"
            'export function Probe({ runs }: { runs: FakeRunsListPayload["runs"] }) {\n'
            "  return <>{runs?.map((run) => (\n"
            "    <Badge kind={project(run.status) as never}>run</Badge>\n"
            "  ))}</>;\n"
            "}\n"
        )

        assert runs_list_path not in row["protected_source_paths"]
        scan = checker._scan(overrides, inventory=mutation)
        rejected_paths = {revival["path"] for revival in scan.get("protectedRevivals", [])}
        expected_consumers = {
            path
            for name, path in paths.items()
            if name not in {"sibling-helper", "fake-owner", "helper-only"}
        }
        expected_consumers.add(runs_list_path)
        assert expected_consumers == rejected_paths
        assert fake_zod_consumer_path not in rejected_paths

    def test_const_vocabulary_resolves_generated_theme_and_density_tokens(
        self,
    ) -> None:
        density_path = "apps/runtime-dashboard/src/app/providers/DensityProvider.tsx"
        theme_path = "apps/runtime-dashboard/src/app/providers/ThemeProvider.tsx"
        fake_path = "apps/runtime-dashboard/src/app/providers/c22-fake-descriptors.ts"
        scan = checker._scan(
            {
                density_path: (
                    'import { densityModeDescriptors } from "@polisyos/atlas-ui";\n'
                    "export const SUPPORTED_DENSITIES = [\n"
                    "  densityModeDescriptors.comfortable.attribute,\n"
                    "  densityModeDescriptors.compact.attribute,\n"
                    "  densityModeDescriptors.condensed.attribute,\n"
                    "] as const;\n"
                ),
                theme_path: (
                    'import { themeModeDescriptors } from "@polisyos/atlas-ui";\n'
                    "export const SUPPORTED_THEMES = [\n"
                    "  themeModeDescriptors.light.attribute,\n"
                    "  themeModeDescriptors.dark.attribute,\n"
                    "  themeModeDescriptors.system.attribute,\n"
                    "] as const;\n"
                ),
                fake_path: (
                    "const localDescriptors = { compact: { attribute: 'fake' } } as const;\n"
                    "export const SUPPORTED_FAKE = [localDescriptors.compact.attribute] as const;\n"
                ),
            }
        )
        facts = {
            fact["declarationName"]: fact
            for fact in scan.get("authorityCandidates", [])
            if fact.get("declarationName")
            in {
                "SUPPORTED_DENSITIES",
                "SUPPORTED_THEMES",
                "SUPPORTED_FAKE",
            }
        }
        assert facts["SUPPORTED_DENSITIES"]["members"] == [
            "comfortable",
            "compact",
            "condensed",
        ]
        assert facts["SUPPORTED_DENSITIES"]["unresolved"] == []
        assert facts["SUPPORTED_THEMES"]["members"] == [
            "dark",
            "light",
            "system",
        ]
        assert facts["SUPPORTED_THEMES"]["unresolved"] == []
        assert facts["SUPPORTED_FAKE"]["members"] == []
        assert facts["SUPPORTED_FAKE"]["unresolved"] == ["unresolved_reference"]

    def test_c22d_rejects_fake_launch_owner_and_allows_canonical_launch_owner(
        self,
    ) -> None:
        inventory, _debt = _artifacts()
        mutation = copy.deepcopy(inventory)
        composer_id = "semantic-composer-resolve-launch-badge-kind"
        launch_id = "semantic-launch-run-resolve-status-kind"
        for candidate_id in (composer_id, launch_id):
            row = next(
                entry
                for entry in mutation["semantic_exemptions"]
                if entry["candidate_id"] == candidate_id
            )
            row["current_definition_state"] = "retired"

        owner_path = "apps/runtime-dashboard/src/features/composer/domain/launchPresentation.ts"
        composer_path = (
            "apps/runtime-dashboard/src/features/composer/routes/ComposerModeSections.tsx"
        )
        launch_path = "apps/runtime-dashboard/src/features/composer/routes/LaunchRunPage.tsx"
        badge = 'import { Badge } from "@polisyos/atlas-ui";\n'
        fake_owner = (
            "export interface LocalLaunchResponse { status: 'accepted' | 'rejected' }\n"
            "export function launchStatusTone("
            "status: LocalLaunchResponse['status']): 'ok' | 'fail' {\n"
            "  return status === 'accepted' ? 'ok' : 'fail';\n"
            "}\n"
        )
        fake_consumer = (
            "import type { LocalLaunchResponse } from '../domain/launchPresentation';\n"
            "import { launchStatusTone } from '../domain/launchPresentation';\n"
            + badge
            + "export const Probe = ({ status }: { status: LocalLaunchResponse['status'] }) => "
            "<Badge kind={launchStatusTone(status)}>x</Badge>;\n"
        )
        fake = checker._scan(
            {
                owner_path: fake_owner,
                composer_path: fake_consumer,
                launch_path: fake_consumer,
            },
            inventory=mutation,
        )
        fake_revivals = {
            (row["candidateId"], row["path"]) for row in fake.get("protectedRevivals", [])
        }
        assert (composer_id, composer_path) in fake_revivals
        assert (launch_id, launch_path) in fake_revivals
        assert ("semantic-status-run-badge-kind", composer_path) not in fake_revivals
        assert ("semantic-status-run-badge-kind", launch_path) not in fake_revivals
        assert (launch_id, composer_path) not in fake_revivals
        assert (composer_id, launch_path) not in fake_revivals

        same_name_owner = (
            "export interface RunLaunchResponse { status: 'accepted' | 'rejected' }\n"
            "export type BadgeTone = 'ok' | 'fail';\n"
            "export function launchStatusTone(status: RunLaunchResponse['status']): BadgeTone {\n"
            "  return status === 'accepted' ? 'ok' : 'fail';\n"
            "}\n"
        )
        same_name_consumer = (
            "import { launchStatusTone, type RunLaunchResponse } "
            "from '../domain/launchPresentation';\n"
            + badge
            + "export const Probe = ({ status }: { status: RunLaunchResponse['status'] }) => "
            "<Badge kind={launchStatusTone(status)}>x</Badge>;\n"
        )
        same_name = checker._scan(
            {
                owner_path: same_name_owner,
                composer_path: same_name_consumer,
                launch_path: same_name_consumer,
            },
            inventory=mutation,
        )
        same_name_revivals = {
            (row["candidateId"], row["path"]) for row in same_name.get("protectedRevivals", [])
        }
        assert (composer_id, composer_path) in same_name_revivals
        assert (launch_id, launch_path) in same_name_revivals

        generated_owner = (
            'import type { RunLaunchResponse } from "@polisyos/runtime-api-client";\n'
            "export function launchStatusTone("
            "status: RunLaunchResponse['status']): 'ok' | 'fail' {\n"
            "  return status === 'accepted' ? 'ok' : 'fail';\n"
            "}\n"
        )
        generated_consumer = (
            'import type { RunLaunchResponse } from "@polisyos/runtime-api-client";\n'
            "import { launchStatusTone } from '../domain/launchPresentation';\n"
            + badge
            + "export const Probe = ({ status }: { status: RunLaunchResponse['status'] }) => "
            "<Badge kind={launchStatusTone(status)}>x</Badge>;\n"
        )
        generated = checker._scan(
            {
                owner_path: generated_owner,
                composer_path: generated_consumer,
                launch_path: generated_consumer,
            },
            inventory=mutation,
        )
        assert generated.get("protectedRevivals", []) == []

        generated_alias_owner = (
            'import type { RunLaunchResponse } from "@polisyos/runtime-api-client";\n'
            "export type ApiLaunch = RunLaunchResponse;\n"
            "export function launchStatusTone(status: ApiLaunch['status']): 'ok' | 'fail' {\n"
            "  return status === 'accepted' ? 'ok' : 'fail';\n"
            "}\n"
        )
        aliased_consumer = (
            "import type { ApiLaunch } from '../domain/launchPresentation';\n"
            "import { launchStatusTone } from '../domain/launchPresentation';\n"
            + badge
            + "export const Probe = ({ status }: { status: ApiLaunch['status'] }) => "
            "<Badge kind={launchStatusTone(status)}>x</Badge>;\n"
        )
        generated_alias = checker._scan(
            {
                owner_path: generated_alias_owner,
                composer_path: aliased_consumer,
                launch_path: aliased_consumer,
            },
            inventory=mutation,
        )
        assert generated_alias.get("protectedRevivals", []) == []

        local_alias_owner = (
            "export interface LocalLaunchResponse { status: 'accepted' | 'rejected' }\n"
            "export type ApiLaunch = LocalLaunchResponse;\n"
            "export function launchStatusTone(status: ApiLaunch['status']): 'ok' | 'fail' {\n"
            "  return status === 'accepted' ? 'ok' : 'fail';\n"
            "}\n"
        )
        local_alias = checker._scan(
            {
                owner_path: local_alias_owner,
                composer_path: aliased_consumer,
                launch_path: aliased_consumer,
            },
            inventory=mutation,
        )
        local_alias_revivals = {
            (row["candidateId"], row["path"]) for row in local_alias.get("protectedRevivals", [])
        }
        assert (composer_id, composer_path) in local_alias_revivals
        assert (launch_id, launch_path) in local_alias_revivals

    def test_c22_behavioral_scanner_allows_generated_indexed_owner_types_and_badge_tone(
        self,
    ) -> None:
        inventory, _debt = _artifacts()
        mutation = copy.deepcopy(inventory)
        row = next(
            entry
            for entry in mutation["semantic_exemptions"]
            if entry["candidate_id"] == "semantic-status-run-badge-kind"
        )
        row["current_definition_state"] = "retired"
        source_path = (
            "apps/runtime-dashboard/src/features/runs/domain/c22-generated-owner-positive.tsx"
        )
        raw_path = (
            "apps/runtime-dashboard/src/features/runs/domain/c22-raw-owner-label-positive.tsx"
        )
        layout_path = "apps/runtime-dashboard/src/features/runs/domain/c22-layout-positive.tsx"
        constant_path = (
            "apps/runtime-dashboard/src/features/runs/domain/c22-constant-helper-positive.tsx"
        )
        logging_path = "apps/runtime-dashboard/src/features/runs/domain/c22-logging-positive.tsx"
        observation_assignment_path = (
            "apps/runtime-dashboard/src/features/runs/domain/"
            "c22-observation-assignment-positive.tsx"
        )
        children_spread_path = (
            "apps/runtime-dashboard/src/features/runs/domain/c22-children-spread-positive.tsx"
        )
        row["protected_source_paths"] = [
            source_path,
            raw_path,
            layout_path,
            constant_path,
            logging_path,
            observation_assignment_path,
            children_spread_path,
        ]
        source = (
            'import type { RunWorkflowNodeView } from "@polisyos/runtime-api-client";\n'
            'import { Badge, type BadgeTone } from "@polisyos/atlas-ui";\n'
            'const TONES: Record<RunWorkflowNodeView["status"], BadgeTone> = {\n'
            "  ok: 'ok', skip: 'neutral', fail: 'fail', unknown: 'neutral',\n"
            "};\n"
            'function tone(status: RunWorkflowNodeView["status"]): BadgeTone {\n'
            "  return TONES[status];\n"
            "}\n"
            "export const Probe = "
            '({ status }: { status: RunWorkflowNodeView["status"] }) => '
            "<Badge kind={tone(status)}>x</Badge>;\n"
        )

        raw_source = (
            'import type { RunSummary } from "@polisyos/runtime-api-client";\n'
            'function raw(value: RunSummary["status"]) { return value; }\n'
            "export const Probe = "
            '({ status }: { status: RunSummary["status"] }) => '
            "<code>{raw(status)}</code>;\n"
        )
        layout_source = (
            "function layout(width: number) {\n"
            "  if (width > 1200) return 'grid-cols-3';\n"
            "  if (width > 800) return 'grid-cols-2';\n"
            "  return 'grid-cols-1';\n"
            "}\n"
            "export const Probe = ({ width }: { width: number }) => "
            "<span className={layout(width)}>x</span>;\n"
        )
        constant_source = (
            'import type { RunSummary } from "@polisyos/runtime-api-client";\n'
            'import { Badge } from "@polisyos/atlas-ui";\n'
            'function project(value: RunSummary["status"]) {\n'
            "  return value === 'settled' ? 'stable' : 'opaque';\n"
            "}\n"
            "export const Probe = () => "
            "<Badge kind={project('settled') as never}>x</Badge>;\n"
        )
        logging_source = (
            'import type { RunSummary } from "@polisyos/runtime-api-client";\n'
            'export function Probe({ status }: { status: RunSummary["status"] }) {\n'
            "  if (status === 'settled') console.debug(status);\n"
            "  return <span>static</span>;\n"
            "}\n"
        )
        observation_assignment_source = (
            'import type { RunSummary } from "@polisyos/runtime-api-client";\n'
            'export function Probe({ status }: { status: RunSummary["status"] }) {\n'
            "  let observed = '';\n"
            "  if (status === 'settled') observed = status;\n"
            "  console.debug(observed);\n"
            "  return <span>static</span>;\n"
            "}\n"
        )
        children_spread_source = (
            'import type { RunSummary } from "@polisyos/runtime-api-client";\n'
            'export function Probe({ status }: { status: RunSummary["status"] }) {\n'
            "  const props = { children: status };\n"
            "  return <code {...props} />;\n"
            "}\n"
        )
        scan = checker._scan(
            {
                source_path: source,
                raw_path: raw_source,
                layout_path: layout_source,
                constant_path: constant_source,
                logging_path: logging_source,
                observation_assignment_path: observation_assignment_source,
                children_spread_path: children_spread_source,
            },
            inventory=mutation,
        )

        assert scan.get("protectedRevivals", []) == []

    def test_rejects_semantic_interaction_state_without_an_authority_barrier(
        self,
    ) -> None:
        inventory, debt = _artifacts()
        mutation = copy.deepcopy(inventory)
        row = next(
            entry
            for entry in mutation["semantic_exemptions"]
            if entry["disposition"] == "interaction_state"
        )
        row.pop("authority_slot_barrier_ref")

        errors = checker.validate_inventory(mutation, debt, live_probes=False)

        assert any("authority_slot_barrier_ref" in error for error in errors), errors

    def test_inventory_generated_c21_revival_variants_fail_closed(self) -> None:
        inventory, debt = _artifacts()
        row = next(
            entry
            for entry in inventory["semantic_exemptions"]
            if entry["candidate_id"] == "semantic-types-confidence-level"
        )
        members = list(row["literal_members"])
        literal_union = " | ".join(repr(member) for member in members)
        reversed_union = "\n  | ".join(repr(member) for member in reversed(members))
        literal_array = ", ".join(repr(member) for member in members)
        source_path = row["source_span"]["path"]
        probes = {
            "renamed_union": f"export type OpaqueVocabulary = {literal_union};\n",
            "alias_indirection": (
                f"type HiddenVocabulary = {literal_union};\n"
                "export type OpaqueAlias = HiddenVocabulary;\n"
            ),
            "reordered_reformatted_union": (
                f"export type OpaqueVocabulary =\n  | {reversed_union};\n"
            ),
            "inline_reconstruction": (f"export interface Probe {{ mode: {literal_union}; }}\n"),
            "const_reconstruction": (
                f"export const OPAQUE_VOCABULARY = [{literal_array}] as const;\n"
            ),
            "helper_reconstruction": (
                "export function classify(value: number) {\n"
                f"  if (value > 0.8) return {members[0]!r};\n"
                f"  if (value > 0.5) return {members[1]!r};\n"
                f"  return {members[2]!r};\n"
                "}\n"
            ),
            "sibling_consumer_reclassification": (
                "export const PRESENTATION = {\n"
                + "\n".join(f"  value{index}: {member!r}," for index, member in enumerate(members))
                + "\n} as const;\n"
            ),
        }

        for name, source in probes.items():
            with self.subTest(name=name):
                errors = checker.validate_inventory(
                    inventory,
                    debt,
                    source_overrides={source_path: source},
                    live_probes=False,
                )
                assert any(
                    error.startswith("retired_semantic_definition_survives:")
                    or error.startswith("unregistered_semantic_definition:")
                    for error in errors
                ), errors

    def test_inventory_generated_c21_synonym_helper_revival_fails_closed(
        self,
    ) -> None:
        inventory, debt = _artifacts()
        row = next(
            entry
            for entry in inventory["semantic_exemptions"]
            if entry["candidate_id"] == "semantic-types-confidence-level"
        )
        source_path = next(
            path for path in row["protected_source_paths"] if path.endswith("FrequencyDots.tsx")
        )
        label_pool = ("strong", "moderate", "weak", "opaque")
        labels = [label_pool[index] for index, _ in enumerate(row["literal_members"])]
        branches = "".join(
            f"  if (value > {8 - index * 3} / 10) return {label!r};\n"
            for index, label in enumerate(labels[:-1])
        )
        classifier = f"function choose(value: number) {{\n{branches}  return {labels[-1]!r};\n}}\n"
        revivals = {
            "direct": (
                f"{classifier}"
                "export function Probe({ value }: { value: number }) {\n"
                "  const result = choose(value);\n"
                "  return <span className={result}>x</span>;\n"
                "}\n"
            ),
            "wrapper_return": (
                f"{classifier}"
                "function clothing(value: number) { return choose(value); }\n"
                "export function Probe({ value }: { value: number }) {\n"
                "  return <span className={clothing(value)}>x</span>;\n"
                "}\n"
            ),
            "later_assignment": (
                f"{classifier}"
                "export function Probe({ value }: { value: number }) {\n"
                "  let result = '';\n"
                "  result = choose(value);\n"
                "  return <span className={result}>x</span>;\n"
                "}\n"
            ),
            "jsx_spread": (
                f"{classifier}"
                "export function Probe({ value }: { value: number }) {\n"
                "  const props = { className: choose(value) };\n"
                "  return <span {...props}>x</span>;\n"
                "}\n"
            ),
            "object_indirected_labels": (
                "const labels = {\n"
                + ",\n".join(f"  value{index}: {label!r}" for index, label in enumerate(labels))
                + "\n};\n"
                "function choose(value: number) {\n"
                + "".join(
                    f"  if (value > {8 - index * 3} / 10) return labels.value{index};\n"
                    for index in range(len(labels) - 1)
                )
                + f"  return labels.value{len(labels) - 1};\n"
                "}\n"
                "export function Probe({ value }: { value: number }) {\n"
                "  return <span className={choose(value)}>x</span>;\n"
                "}\n"
            ),
            "sink_class_composition": (
                f"{classifier}"
                "declare function cx(...values: string[]): string;\n"
                "export function Probe({ value }: { value: number }) {\n"
                "  return <span className={cx('p-2', choose(value))}>x</span>;\n"
                "}\n"
            ),
            "helper_class_composition": (
                "declare function cx(...values: string[]): string;\n"
                "function choose(value: number) {\n"
                "  return cx(\n"
                "    'p-2',\n"
                f"    value > 0.8 ? {labels[0]!r} : "
                f"value > 0.5 ? {labels[1]!r} : {labels[2]!r},\n"
                "  );\n"
                "}\n"
                "export function Probe({ value }: { value: number }) {\n"
                "  return <span className={choose(value)}>x</span>;\n"
                "}\n"
            ),
            "conditional_branch_class_composition": (
                "declare function cx(...values: string[]): string;\n"
                "function choose(value: number) {\n"
                "  return value > 0.8\n"
                f"    ? cx('p-2', {labels[0]!r})\n"
                "    : value > 0.5\n"
                f"      ? cx('p-2', {labels[1]!r})\n"
                f"      : cx('p-2', {labels[2]!r});\n"
                "}\n"
                "export function Probe({ value }: { value: number }) {\n"
                "  return <span className={choose(value)}>x</span>;\n"
                "}\n"
            ),
        }

        for name, source in revivals.items():
            with self.subTest(name=name):
                errors = checker.validate_inventory(
                    inventory,
                    debt,
                    source_overrides={source_path: source},
                    live_probes=False,
                )
                assert (
                    "retired_semantic_definition_survives:semantic-types-confidence-level" in errors
                )

        responsive_layout = (
            "function layout(width: number) {\n"
            "  if (width > 1200) return 'grid-cols-3';\n"
            "  if (width > 800) return 'grid-cols-2';\n"
            "  return 'grid-cols-1';\n"
            "}\n"
            "export function Probe({ width }: { width: number }) {\n"
            "  return <span className={layout(width)}>x</span>;\n"
            "}\n"
        )
        layout_errors = checker.validate_inventory(
            inventory,
            debt,
            source_overrides={source_path: responsive_layout},
            live_probes=False,
        )
        assert not any(
            error.startswith("retired_semantic_definition_survives:") for error in layout_errors
        ), layout_errors

    def test_source_flip_rejects_every_protected_c21_retired_owner(self) -> None:
        inventory, debt = _artifacts()
        rows = [
            row
            for row in inventory["semantic_exemptions"]
            if row["candidate_id"] in C21_RETIRED_IDS
        ]
        assert {row["candidate_id"] for row in rows} == C21_RETIRED_IDS

        for row in rows:
            with self.subTest(candidate_id=row["candidate_id"]):
                members = list(row["literal_members"])
                literal_array = ", ".join(repr(member) for member in members)
                source = f"export const REVIVED_VOCABULARY = [{literal_array}] as const;\n"
                errors = checker.validate_inventory(
                    inventory,
                    debt,
                    source_overrides={row["source_span"]["path"]: source},
                    live_probes=False,
                )
                assert (
                    f"retired_semantic_definition_survives:{row['candidate_id']}" in errors
                    or any(
                        error.startswith("unregistered_semantic_definition:") for error in errors
                    )
                ), errors

    def test_rejects_a_removed_row_whose_source_survives(self) -> None:
        inventory, debt = _artifacts()
        mutation = copy.deepcopy(inventory)
        row = next(
            entry
            for entry in mutation["entries"]
            if entry["unit_id"] == "status-collaboration-session"
        )
        row["source_span"]["path"] = (
            "apps/runtime-dashboard/src/shared/lib/domain/statusOwnership.ts"
        )
        errors = checker.validate_inventory(mutation, debt)
        assert "removed_source_survives:status-collaboration-session" in errors

    def test_allows_a_retired_definition_when_its_owner_file_remains(self) -> None:
        inventory, _debt = _artifacts()
        row = next(
            entry
            for entry in inventory["entries"]
            if entry["unit_id"] == "status-quantity-provenance"
        )

        source = Path(row["source_span"]["path"])
        assert row["current_definition_state"] == "retired"
        assert (checker.REPO_ROOT / source).exists()
        errors = checker._validate_live_scan(inventory, checker._scan())

        assert errors == []

    def test_retired_generated_index_successor_does_not_restate_local_union(self) -> None:
        """Generated indexed successors preserve source ownership across retirement."""
        inventory, _debt = _artifacts()
        retired = next(
            entry
            for entry in inventory["entries"]
            if entry["unit_id"] == "status-inline-counterfactual-badge"
        )
        generated_fact = {
            "path": retired["source_span"]["path"],
            "typeExpression": 'ScenarioRef["status"]',
        }
        local_union_fact = {
            **generated_fact,
            "typeExpression": '"draft" | "computed" | "stale" | "failed"',
        }

        assert checker._fact_is_generated_indexed_replacement(generated_fact, retired)
        assert not checker._fact_is_generated_indexed_replacement(local_union_fact, retired)

    def test_rejects_a_revived_retired_semantic_definition(self) -> None:
        inventory, debt = _artifacts()
        row = next(
            entry
            for entry in inventory["semantic_exemptions"]
            if entry["candidate_id"] == "semantic-lineage-freshness"
        )
        assert row["current_definition_state"] == "retired"
        errors = checker.validate_inventory(
            inventory,
            debt,
            source_overrides={
                row["source_span"]["path"]: (
                    'export type LineageFreshness = "current" | "stale" | "unknown";\n'
                )
            },
        )

        assert "unregistered_status_definition:quantity.types.ts:LineageFreshness" in errors

    def test_rejects_same_set_binding_to_the_wrong_generated_field(self) -> None:
        inventory, debt = _artifacts()
        mutation = copy.deepcopy(inventory)
        row = next(entry for entry in mutation["entries"] if entry["unit_id"] == "status-scenario")
        row["owner_type"]["query"] = 'VerificationMetadata["verification_status"]'
        errors = checker.validate_inventory(mutation, debt, live_probes=False)
        assert "generated_query_drift:status-scenario" in errors

    def test_rejects_a_self_consistent_anchor_that_misstates_the_local_source_owner(self) -> None:
        inventory, debt = _artifacts()
        mutation = copy.deepcopy(inventory)
        row = next(
            entry for entry in mutation["entries"] if entry["unit_id"] == "status-verification"
        )
        row["owner_type"]["query"] = 'VerificationMetadata["verification_status"]'
        row["generated_anchor"].update(
            {
                "export_symbol": "VerificationMetadata",
                "canonical_line": 1000,
                "schema_line": 10334,
                "field": "verification_status",
            }
        )

        errors = checker.validate_inventory(mutation, debt, live_probes=False)

        assert "generated_source_binding_drift:status-verification" in errors

    def test_rejects_denominator_drift_but_lines_only_navigate(self) -> None:
        inventory, debt = _artifacts()
        denominator_mutation = copy.deepcopy(inventory)
        denominator_mutation["denominators"]["current_total"] = 47
        errors = checker.validate_inventory(denominator_mutation, debt, live_probes=False)
        assert "current_denominator_drift" in errors

        anchor_mutation = copy.deepcopy(inventory)
        row = next(
            entry for entry in anchor_mutation["entries"] if entry["unit_id"] == "status-scenario"
        )
        row["generated_anchor"]["canonical_line"] = 1
        row["generated_anchor"]["schema_line"] = 1
        errors = checker.validate_inventory(anchor_mutation, debt, live_probes=False)
        assert not any(error.startswith("generated_anchor_drift:") for error in errors), errors

        identity_mutation = copy.deepcopy(inventory)
        identity_row = next(
            entry for entry in identity_mutation["entries"] if entry["unit_id"] == "status-scenario"
        )
        anchor = identity_row["generated_anchor"]
        anchor["canonical_identity"], anchor["schema_identity"] = (
            anchor["schema_identity"],
            anchor["canonical_identity"],
        )
        errors = checker.validate_inventory(identity_mutation, debt, live_probes=False)
        assert any(error.startswith("anchor_identity_slot_drift:") for error in errors), errors

        hidden_navigation_mutation = copy.deepcopy(inventory)
        hidden_row = next(
            entry
            for entry in hidden_navigation_mutation["entries"]
            if entry["unit_id"] == "status-scenario"
        )
        encoded_identity = hidden_row["generated_anchor"]["schema_identity"]
        source_path, encoded_payload = encoded_identity.split("#ts-identity=", 1)
        payload = json.loads(
            base64.urlsafe_b64decode(encoded_payload + "=" * (-len(encoded_payload) % 4))
        )
        payload["navigation_hint"] = hidden_row["generated_anchor"]["schema_line"]
        hidden_row["generated_anchor"]["schema_identity"] = (
            source_path
            + "#ts-identity="
            + base64.urlsafe_b64encode(
                json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
            )
            .decode("ascii")
            .rstrip("=")
        )
        errors = checker.validate_inventory(hidden_navigation_mutation, debt, live_probes=False)
        assert any("typescript_reference_identity_invalid" in error for error in errors), errors

    def test_generated_anchor_accepts_only_retired_historical_source_absence(self) -> None:
        inventory, debt = _artifacts()
        historical = next(
            entry
            for entry in inventory["entries"]
            if entry["unit_id"] == "status-inline-readiness-gate"
        )
        assert historical["current_definition_state"] == "retired"
        assert (
            "generated_source_missing:status-inline-readiness-gate"
            not in checker.validate_inventory(inventory, debt, live_probes=False)
        )

        mutation = copy.deepcopy(inventory)
        row = next(
            entry
            for entry in mutation["entries"]
            if entry["unit_id"] == "status-inline-readiness-gate"
        )
        row["current_definition_state"] = "present"
        errors = checker.validate_inventory(mutation, debt, live_probes=False)

        assert "generated_source_missing:status-inline-readiness-gate" in errors

    def test_rejects_a_fourth_waist_row_or_non_ds5_owner(self) -> None:
        inventory, debt = _artifacts()
        fourth = copy.deepcopy(debt)
        fourth["entries"].append(copy.deepcopy(fourth["entries"][0]))
        fourth["entries"][-1]["debt_id"] = "ds4-waist-fourth-probe"
        errors = checker.validate_inventory(inventory, fourth, live_probes=False)
        assert "waist_debt_count:4" in errors

        wrong_owner = copy.deepcopy(debt)
        wrong_owner["entries"][0]["owner"] = "DS4"
        errors = checker.validate_inventory(inventory, wrong_owner, live_probes=False)
        assert "waist_debt_owner:ds4-waist-cgf-disposition" in errors

    def test_public_inventory_validation_consumes_waist_semantic_errors(self) -> None:
        """The public status gate cannot bypass the waist semantic consumer."""
        inventory, debt = _artifacts()
        sentinel = "waist_semantic_consumer_sentinel"
        with mock.patch.object(
            checker,
            "_validate_waist_debt",
            return_value=[sentinel],
        ) as waist_validator:
            errors = checker.validate_inventory(
                inventory,
                debt,
                live_probes=False,
            )

        assert sentinel in errors
        waist_validator.assert_called_once_with(debt)

    def test_waist_anchors_bind_each_present_generated_construct(self) -> None:
        """The status consumer ignores navigation but fails on semantic drift."""
        _inventory, debt = _artifacts()
        canonical_path = "packages/runtime-api-client/canonicalRuntimeApiClient.ts"
        types_path = "packages/runtime-api-client/types.ts"
        canonical_source = (checker.REPO_ROOT / canonical_path).read_text(encoding="utf-8")
        types_source = (checker.REPO_ROOT / types_path).read_text(encoding="utf-8")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / canonical_path).parent.mkdir(parents=True)

            def waist_errors(
                canonical: str = canonical_source,
                types: str = types_source,
                artifact: dict[str, object] = debt,
            ) -> list[str]:
                (root / canonical_path).write_text(canonical, encoding="utf-8")
                (root / types_path).write_text(types, encoding="utf-8")
                return checker._validate_waist_debt(artifact, repo_root=root)

            assert waist_errors() == []

            navigation_only = copy.deepcopy(debt)
            for row in navigation_only["entries"]:
                anchor = row["generated_client_anchor"]
                for field in ("canonical_line", "schema_line"):
                    if field in anchor:
                        anchor[field] += 10_000
            assert waist_errors(artifact=navigation_only) == []

            renamed = canonical_source.replace(
                "export type GenerationCycleDispositionPayload =",
                "export type RenamedGenerationCycleDispositionPayload =",
                1,
            )
            assert any(
                "typescript_reference_binding_missing_or_renamed" in error
                for error in waist_errors(canonical=renamed)
            )

            content_drift = types_source.replace("bridge_artifacts:", "bridge_receipts:", 1)
            assert any(
                "typescript_reference_content_drift" in error
                for error in waist_errors(types=content_drift)
            )

            comment_only = canonical_source + "\n// DecisionGrade stays owner-generated.\n"
            assert waist_errors(canonical=comment_only) == []

            renamed_decision_grade = canonical_source.replace(
                "export type DecisionGrade =",
                "export type RenamedDecisionGrade =",
                1,
            )
            assert any(
                "typescript_reference_binding_missing_or_renamed" in error
                for error in waist_errors(canonical=renamed_decision_grade)
            )

            decision_grade_drift = types_source.replace(
                '"advisory_admissible" | "decision_admissible";',
                '"advisory_admissible" | "decision_admissible" | "review_required";',
                1,
            )
            assert any(
                "typescript_reference_content_drift" in error
                for error in waist_errors(types=decision_grade_drift)
            )

    def test_rejects_an_unregistered_semantic_union_outside_the_status_denominator(self) -> None:
        inventory, debt = _artifacts()
        mutation = copy.deepcopy(inventory)
        removed = next(
            entry
            for entry in mutation["semantic_exemptions"]
            if entry["current_definition_state"] == "present"
            and entry["source_span"].get("declaration_name")
        )
        mutation["semantic_exemptions"].remove(removed)

        errors = checker.validate_inventory(mutation, debt)

        assert (
            "unregistered_semantic_definition:" + removed["source_span"]["declaration_name"]
            in errors
        )

    def test_decision_grade_presentation_is_a_content_bound_non_status_taxonomy(
        self,
    ) -> None:
        """Admit the owner-derived map without treating it as frontend authority."""
        inventory, _debt = _artifacts()
        scan = checker._scan()
        finding = "unregistered_semantic_definition:decisionGradePresentationByOwnerGrade"

        self.assertNotIn(  # noqa: PT009
            finding, checker._validate_semantic_candidates(inventory, scan)
        )
        row = next(
            candidate
            for candidate in inventory["semantic_exemptions"]
            if candidate["candidate_id"] == "semantic-decision-grade-presentation"
        )
        self.assertEqual("non_status_taxonomy", row["disposition"])  # noqa: PT009
        self.assertTrue(row["does_not_change_ds1_denominator"])  # noqa: PT009

        missing = copy.deepcopy(inventory)
        missing["semantic_exemptions"].remove(
            next(
                candidate
                for candidate in missing["semantic_exemptions"]
                if candidate["candidate_id"] == "semantic-decision-grade-presentation"
            )
        )
        self.assertIn(  # noqa: PT009
            finding, checker._validate_semantic_candidates(missing, scan)
        )

        drifted = copy.deepcopy(inventory)
        drifted_row = next(
            candidate
            for candidate in drifted["semantic_exemptions"]
            if candidate["candidate_id"] == "semantic-decision-grade-presentation"
        )
        drifted_row["literal_members"] = ["unsupported"]
        self.assertIn(  # noqa: PT009
            "semantic_literal_members_drift:semantic-decision-grade-presentation",
            checker._validate_semantic_candidates(drifted, scan),
        )

    def test_scan_routes_authority_like_confidence_and_severity_unions_to_semantic_candidates(
        self,
    ) -> None:
        scan = checker._scan(
            {
                "apps/runtime-dashboard/src/shared/lib/domain/semanticProbe.ts": (
                    'export type ConfidenceLadderRung = "low" | "high";\n'
                    'export type RunBadgeKind = "success" | "failure";\n'
                    'export interface Probe { severity: "low" | "high"; }\n'
                )
            }
        )

        candidates = {
            fact.get("declarationName") or fact.get("fieldName")
            for fact in scan["authorityCandidates"]
        }
        assert {"ConfidenceLadderRung", "RunBadgeKind", "severity"} == candidates

    def test_scan_rejects_authority_like_function_and_method_return_unions(
        self,
    ) -> None:
        inventory, debt = _artifacts()

        errors = checker.validate_inventory(
            inventory,
            debt,
            source_overrides={
                "apps/runtime-dashboard/src/shared/lib/domain/returnVocabulary.ts": (
                    "export function projectionVerdict(): "
                    '"admissible" | "blocked" { return "blocked"; }\n'
                    "export class ProjectionPresenter {\n"
                    "  authorityTone(): "
                    '"ok" | "fail" { return "fail"; }\n'
                    "}\n"
                )
            },
            live_probes=False,
        )

        assert "unregistered_semantic_definition:projectionVerdict" in errors
        assert "unregistered_semantic_definition:authorityTone" in errors

    def test_live_scan_rejects_an_interaction_state_reaching_an_authority_slot(
        self,
    ) -> None:
        inventory, _debt = _artifacts()
        scan = copy.deepcopy(checker._scan())
        scan["interactionLeaks"].append(
            {
                "path": "apps/runtime-dashboard/src/shared/lib/domain/liveLeak.ts",
                "line": 7,
            }
        )

        errors = checker._validate_live_scan(inventory, scan)

        assert "interaction_state_reaches_authority_slot:liveLeak.ts" in errors

    def test_scan_rejects_a_nullable_semantic_string_vocabulary(self) -> None:
        inventory, debt = _artifacts()

        errors = checker.validate_inventory(
            inventory,
            debt,
            source_overrides={
                "apps/runtime-dashboard/src/shared/lib/domain/nullableGrade.ts": (
                    'export type DecisionGrade = "pass" | "fail" | null;\n'
                )
            },
            live_probes=False,
        )

        assert "unregistered_status_definition:nullableGrade.ts:DecisionGrade" in errors

    def test_scan_rejects_an_as_const_semantic_vocabulary(self) -> None:
        inventory, debt = _artifacts()

        errors = checker.validate_inventory(
            inventory,
            debt,
            source_overrides={
                "apps/runtime-dashboard/src/shared/lib/domain/gradeVocabulary.ts": (
                    'export const DecisionGradeVocabulary = ["pass", "fail"] as const;\n'
                )
            },
            live_probes=False,
        )

        assert "unregistered_semantic_definition:DecisionGradeVocabulary" in errors

    def test_const_semantic_candidates_require_flat_closed_value_sets(self) -> None:
        """Nested schema/config literals do not masquerade as state vocabularies."""
        scan = checker._scan(
            {
                "apps/runtime-dashboard/src/test/evidence/semanticConstants.ts": (
                    "export const ATLAS_EVIDENCE_RECEIPT_SCHEMA = "
                    '{ id: "receipt", version: "1.0.0" } as const;\n'
                    "export const RUN_PAPER_AUTHORITY_NONRECEIPT_REQUIREMENTS = "
                    '[{ field: "grounding", deniedUses: ["publication"] }] as const;\n'
                    "export const PUBLISHABILITY_STATUS_KEYS = "
                    '["blocked", "draft", "publishable"] as const;\n'
                )
            }
        )

        candidates = {
            fact.get("declarationName") or fact.get("fieldName")
            for fact in scan["authorityCandidates"]
        }
        assert "PUBLISHABILITY_STATUS_KEYS" in candidates
        assert "ATLAS_EVIDENCE_RECEIPT_SCHEMA" not in candidates
        assert "RUN_PAPER_AUTHORITY_NONRECEIPT_REQUIREMENTS" not in candidates

    def test_scan_rejects_aliased_interaction_factory_and_authority_sink(self) -> None:
        inventory, debt = _artifacts()

        errors = checker.validate_inventory(
            inventory,
            debt,
            source_overrides={
                "apps/runtime-dashboard/src/shared/lib/domain/aliasedLeak.ts": (
                    "import { createInteractionState as makeInteraction, "
                    "presentAuthority as showAuthority } "
                    'from "./statusOwnership";\n'
                    'const transport = makeInteraction("ready", "transport");\n'
                    "showAuthority(transport);\n"
                )
            },
            live_probes=False,
        )

        assert "interaction_state_reaches_authority_slot:aliasedLeak.ts" in errors

    def test_scan_rejects_an_interaction_state_returned_by_a_helper(self) -> None:
        inventory, debt = _artifacts()

        errors = checker.validate_inventory(
            inventory,
            debt,
            source_overrides={
                "apps/runtime-dashboard/src/shared/lib/domain/helperLeak.ts": (
                    "import { createInteractionState, presentAuthority } "
                    'from "./statusOwnership";\n'
                    "function interactionForAuthority() {\n"
                    '  return createInteractionState("ready", "transport");\n'
                    "}\n"
                    "presentAuthority(interactionForAuthority());\n"
                )
            },
            live_probes=False,
        )

        assert "interaction_state_reaches_authority_slot:helperLeak.ts" in errors

    def test_summary_counts_only_live_semantic_retirement_debt(self) -> None:
        inventory, debt = _artifacts()
        expected = sum(
            row["disposition"] == "retirement_debt" and row["current_definition_state"] == "present"
            for row in inventory["semantic_exemptions"]
        )

        assert expected == checker._summary(inventory, debt)["semantic_retirement_debt"]


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
