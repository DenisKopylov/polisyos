#!/usr/bin/env python3
"""Audit W11.E compilation truthfulness against adjudicated corpus annotations."""

from __future__ import annotations

# ruff: noqa: ANN401
import argparse
import hashlib
import json
import re
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tools.lib.fs import (
    FileReadMeasurement,
    atomic_write_json,
    measure_file_reads,
    measured_is_dir,
    measured_is_file,
    measured_read_text,
)
from tools.lib.imports import ensure_repo_import_roots

REPO_ROOT, _SRC_ROOT = ensure_repo_import_roots(__file__)

from polisyos.core.contracts.runtime import UniversalAuthorityProfile  # noqa: E402
from polisyos.ir.governance.policy_composition import PolicyLayerLevel  # noqa: E402
from polisyos.ir.governance.problem_frame import ProblemDomain  # noqa: E402
from polisyos.obligation_graph import (  # noqa: E402
    ComplexityBudget,
    ObligationGraph,
    compile_obligation_graph,
)
from polisyos.obligation_rules import build_seed_obligation_rule_catalog  # noqa: E402
from polisyos.policy_grammar import (  # noqa: E402
    PolicyGrammarCompiler,
    PolicyGrammarConceptSpineRefs,
    PolicyGrammarIntent,
    facet_snapshots_for_obligation_graph,
)
from polisyos.runtime.quality.capability_ratchet import PURPOSE_MULTIPLIERS  # noqa: E402
from polisyos.runtime.quality.construct_registry import load_construct_registry  # noqa: E402

SCHEMA_VERSION = "policyos.policy_design_case.compilation_truthfulness.v2"
TOOL_NAME = "quality.validation.check-compilation-truthfulness"
GENERATED_AT = "2026-05-24T00:00:00Z"
DEFAULT_CORPUS_PATH = Path("tests/fixtures/universal-corpus")
DEFAULT_OUTPUT = Path("_build/.tmp/production-quality/compilation_truthfulness_report.json")
SOURCE_BASIS_NOT_ESTABLISHED = "w11e_w6c_source_basis_not_established"

W11E_BUCKETS = (
    "true_positive_obligations",
    "missed_obligations",
    "hallucinated_obligations",
    "scope_drift_obligations",
    "authority_drift_obligations",
)
SCORE_WEIGHTS: Mapping[str, float] = {
    "true_positive_obligations": PURPOSE_MULTIPLIERS["evidence_producer"],
    "missed_obligations": PURPOSE_MULTIPLIERS["authority_gate"],
    "hallucinated_obligations": PURPOSE_MULTIPLIERS["authority_gate"],
    "scope_drift_obligations": PURPOSE_MULTIPLIERS["closeout_input"],
    "authority_drift_obligations": PURPOSE_MULTIPLIERS["authority_gate"],
}
EXPECTED_ANNOTATION_STATUSES = frozenset(
    {
        "",
        "required",
        "expected",
        "active",
        "governed",
        "mandatory",
        "review_required",
        "limitation_required",
        "contested",
    }
)
NON_EXPECTED_ANNOTATION_STATUSES = frozenset(
    {"not_required", "rejected", "out_of_scope", "withdrawn", "deprecated"}
)


class CompilationTruthfulnessInputError(ValueError):
    """Raised when a W11 corpus case cannot feed the compilation path."""


def build_compilation_truthfulness_report(
    *,
    repo_root: str | Path = REPO_ROOT,
    corpus_path: str | Path = DEFAULT_CORPUS_PATH,
    generated_at: str = GENERATED_AT,
) -> dict[str, Any]:
    """Compile each corpus case and report W11.E truthfulness metrics.

    Args:
        repo_root: Product repository root. It is recorded for traceability.
        corpus_path: JSON case file or directory containing W11.D case fixtures.
        generated_at: Deterministic report timestamp.

    Returns:
        Machine-readable report with per-case W11.E buckets, weighted scores,
        aggregate truthfulness rate, and domain/authority slices.
    """

    root = Path(repo_root).resolve()
    corpus = Path(corpus_path).expanduser()
    if not corpus.is_absolute():
        corpus = root / corpus
    corpus = corpus.resolve()
    with measure_file_reads(root) as input_measurement:
        cases, load_issues = _load_cases(corpus, measurement=input_measurement)
        case_reports = [
            _audit_case(case, repo_root=root, source_path=case.get("_source_path"))
            for case in cases
        ]
        input_receipt = input_measurement.snapshot(complete_verdict=not load_issues)
        input_receipt["unresolved_by_construction"].extend(
            [
                "The governed construct registry is read by its package loader through a direct reader outside this explicit corpus-read receipt.",
                "Imported W6.A/W6.C code, the seed obligation catalog and runtime services are not observed by this file-read collector.",
            ]
        )
    issues = [*load_issues, *(issue for case in case_reports for issue in case["issues"])]
    if not cases:
        issues.append(
            _issue(
                "w11e_corpus_empty",
                "Compilation truthfulness requires at least one W11 outcome corpus case.",
                severity="fail",
            )
        )
    validation_status = (
        "fail"
        if any(issue.get("severity") == "fail" for issue in issues)
        else "blocked"
        if any(issue.get("severity") == "blocked" for issue in issues)
        else "pass"
    )
    summary = _summary(case_reports, status=validation_status)
    return {
        "schema_version": SCHEMA_VERSION,
        "tool": TOOL_NAME,
        "generated_at": generated_at,
        "repo_root": str(root),
        "corpus_path": str(corpus),
        "input_receipt": input_receipt,
        "measurement_capability": {
            "status": "verification_missing",
            "reason_code": SOURCE_BASIS_NOT_ESTABLISHED,
            "boundary": (
                "W11.E has no independent, content-bound W6.C facet-source verifier with "
                "verifier provenance, so candidate bundles cannot supply measured authoritative "
                "outcomes."
            ),
        },
        "score_weights": dict(SCORE_WEIGHTS),
        "summary": summary,
        "cases": case_reports,
        "issues": issues,
    }


def validate_compilation_truthfulness_report(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate that a W11.E report preserves the required error buckets."""

    issues: list[dict[str, Any]] = []
    if payload.get("schema_version") != SCHEMA_VERSION:
        issues.append(
            _issue(
                "compilation_truthfulness_schema_version_invalid",
                "Report schema_version does not match the W11.E contract.",
                severity="fail",
                expected=SCHEMA_VERSION,
                actual=payload.get("schema_version"),
            )
        )
    issues.extend(_validate_input_receipt(payload))
    capability = payload.get("measurement_capability")
    if not isinstance(capability, Mapping) or (
        capability.get("status") != "verification_missing"
        or capability.get("reason_code") != SOURCE_BASIS_NOT_ESTABLISHED
    ):
        issues.append(
            _issue(
                "compilation_truthfulness_capability_status_invalid",
                "W11.E must preserve its missing source-basis verification capability.",
                severity="fail",
            )
        )
    cases = payload.get("cases")
    if not isinstance(cases, list):
        issues.append(
            _issue(
                "compilation_truthfulness_cases_missing",
                "Report must contain a cases array.",
                severity="fail",
            )
        )
        cases = []
    if not cases:
        issues.append(
            _issue(
                "compilation_truthfulness_cases_empty",
                "W11.E cannot validate a report without a non-empty selected case denominator.",
                severity="fail",
            )
        )
    measured_cases: list[Mapping[str, Any]] = []
    not_measured_cases: list[Mapping[str, Any]] = []
    for index, case in enumerate(cases):
        if not isinstance(case, Mapping):
            issues.append(
                _issue(
                    "compilation_truthfulness_case_invalid",
                    "Each case report must be a mapping.",
                    severity="fail",
                    case_index=index,
                )
            )
            continue
        for bucket in W11E_BUCKETS:
            if bucket not in case:
                issues.append(
                    _issue(
                        "compilation_truthfulness_bucket_missing",
                        (
                            "W11.E reports must separate true_positive, missed, "
                            "hallucinated, scope_drift, and authority_drift buckets."
                        ),
                        severity="fail",
                        case_id=case.get("case_id"),
                        bucket=bucket,
                    )
                )
            elif not isinstance(case.get(bucket), list):
                issues.append(
                    _issue(
                        "compilation_truthfulness_bucket_invalid",
                        "W11.E bucket values must be arrays.",
                        severity="fail",
                        case_id=case.get("case_id"),
                        bucket=bucket,
                    )
                )
        measurement_status = case.get("measurement_status")
        if measurement_status not in {"measured", "not_measured"}:
            issues.append(
                _issue(
                    "compilation_truthfulness_measurement_status_missing",
                    "Each case must distinguish measured outcomes from not_measured cases.",
                    severity="fail",
                    case_id=case.get("case_id"),
                )
            )
            continue
        if measurement_status == "not_measured":
            not_measured_cases.append(case)
            if (
                case.get("status") != "blocked"
                or case.get("per_case_truthfulness_score") is not None
                or any(case.get(bucket) for bucket in W11E_BUCKETS)
            ):
                issues.append(
                    _issue(
                        "compilation_truthfulness_unmeasured_score_invalid",
                        "Unmeasured cases cannot carry an authoritative score or outcome buckets.",
                        severity="fail",
                        case_id=case.get("case_id"),
                    )
                )
            if case.get("measurement_reason_code") == SOURCE_BASIS_NOT_ESTABLISHED:
                diagnostic = case.get("candidate_diagnostic")
                if (
                    not isinstance(diagnostic, Mapping)
                    or diagnostic.get("status") != "candidate_only_not_measured"
                    or diagnostic.get("reason_code") != SOURCE_BASIS_NOT_ESTABLISHED
                    or diagnostic.get("source_basis_status") != "not_established"
                    or diagnostic.get("capability_reality_label") != "verification_missing"
                    or not _candidate_denominator_is_complete(diagnostic)
                ):
                    issues.append(
                        _issue(
                            "compilation_truthfulness_candidate_only_integrity_invalid",
                            "Candidate-only cases must retain the reason and exact W6.C denominators.",
                            severity="fail",
                            case_id=case.get("case_id"),
                        )
                    )
            continue

        measured_cases.append(case)
        issues.append(
            _issue(
                "compilation_truthfulness_verified_path_missing",
                (
                    "W11.E has no independently verified W6.C source-basis path, so a measured "
                    "outcome is not currently admissible."
                ),
                severity="fail",
                case_id=case.get("case_id"),
            )
        )
        if not isinstance(case.get("per_case_truthfulness_score"), int | float) or isinstance(
            case.get("per_case_truthfulness_score"), bool
        ):
            issues.append(
                _issue(
                    "compilation_truthfulness_score_missing",
                    "Measured cases must report a numeric per_case_truthfulness_score.",
                    severity="fail",
                    case_id=case.get("case_id"),
                )
            )
    summary = payload.get("summary")
    if not isinstance(summary, Mapping) or "aggregate_compilation_truthfulness_rate" not in summary:
        issues.append(
            _issue(
                "compilation_truthfulness_summary_invalid",
                "Report summary must include aggregate_compilation_truthfulness_rate.",
                severity="fail",
            )
        )
    elif (
        summary.get("case_count") != len(cases)
        or summary.get("blocked_case_count")
        != sum(1 for case in cases if isinstance(case, Mapping) and case.get("status") == "blocked")
        or summary.get("measured_case_count") != len(measured_cases)
        or summary.get("not_measured_case_count") != len(not_measured_cases)
        or summary.get("scored_case_denominator") != len(measured_cases)
        or (not_measured_cases and summary.get("status") not in {"blocked", "fail"})
        or (
            not measured_cases
            and summary.get("aggregate_compilation_truthfulness_rate") is not None
        )
        or (not not_measured_cases and summary.get("status") == "blocked")
    ):
        issues.append(
            _issue(
                "compilation_truthfulness_denominator_invalid",
                "Summary must report only measured cases in its score denominator.",
                severity="fail",
            )
        )
    return {"status": "fail" if issues else "pass", "issues": issues}


def _candidate_denominator_is_complete(diagnostic: Mapping[str, Any]) -> bool:
    """Check candidate counts without treating them as measured obligations."""
    values = tuple(
        diagnostic.get(field)
        for field in (
            "candidate_frontier_count",
            "candidate_bundle_denominator",
            "candidate_proposal_denominator",
        )
    )
    return (
        all(
            isinstance(value, int) and not isinstance(value, bool) and value >= 0
            for value in values
        )
        and values[0] <= values[1] <= values[2]
        and diagnostic.get("selection_partition_complete") is True
    )


def _validate_input_receipt(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Reconcile W11.E's selected corpus members with the exact bytes still available."""
    receipt = payload.get("input_receipt")
    if not isinstance(receipt, Mapping):
        return [
            _issue(
                "compilation_truthfulness_input_receipt_missing",
                "W11.E must retain the explicit corpus selection and file-read receipt.",
                severity="fail",
            )
        ]
    inputs = receipt.get("inputs")
    if not isinstance(inputs, list):
        return [
            _issue(
                "compilation_truthfulness_input_receipt_invalid",
                "The corpus input receipt must contain an inputs array.",
                severity="fail",
            )
        ]
    issues: list[dict[str, Any]] = []
    if receipt.get("complete_verdict") is not True:
        issues.append(
            _issue(
                "compilation_truthfulness_input_selection_incomplete",
                "A W11.E report with an incomplete corpus-read receipt cannot be validated.",
                severity="fail",
            )
        )
    selectors = [
        row
        for row in inputs
        if isinstance(row, Mapping) and row.get("operation") == "select_w11e_case_files"
    ]
    if len(selectors) != 1:
        return [
            _issue(
                "compilation_truthfulness_selection_receipt_invalid",
                "W11.E must retain exactly one corpus selector and its denominator.",
                severity="fail",
            )
        ]
    selection = selectors[0]
    selected_paths = selection.get("selected_paths")
    selected_count = selection.get("selected_file_count")
    excluded_paths = selection.get("excluded_paths")
    excluded_count = selection.get("excluded_file_count")
    if (
        not isinstance(selected_paths, list)
        or not all(isinstance(path, str) and path for path in selected_paths)
        or len(set(selected_paths)) != len(selected_paths)
        or not isinstance(excluded_paths, list)
        or not all(isinstance(path, str) and path for path in excluded_paths)
        or len(set(excluded_paths)) != len(excluded_paths)
        or not isinstance(selected_count, int)
        or isinstance(selected_count, bool)
        or selected_count != len(selected_paths)
        or not isinstance(excluded_count, int)
        or isinstance(excluded_count, bool)
        or excluded_count != len(excluded_paths)
    ):
        return [
            _issue(
                "compilation_truthfulness_selection_receipt_invalid",
                "The selected corpus file count must match the enumerated selected paths.",
                severity="fail",
            )
        ]

    repo_root = Path(str(payload.get("repo_root") or REPO_ROOT)).resolve()

    def resolved(value: str) -> Path:
        path = Path(value)
        return (path if path.is_absolute() else repo_root / path).resolve()

    selected = {resolved(path) for path in selected_paths}
    excluded = {resolved(path) for path in excluded_paths}
    if len(selected) != len(selected_paths) or len(excluded) != len(excluded_paths):
        issues.append(
            _issue(
                "compilation_truthfulness_selection_receipt_invalid",
                "The selected and excluded corpus paths must be unique after resolution.",
                severity="fail",
            )
        )
    reads = [
        row for row in inputs if isinstance(row, Mapping) and row.get("operation") == "read_text"
    ]
    read_path_values = [resolved(str(row.get("path"))) for row in reads if row.get("path")]
    read_paths = set(read_path_values)
    if read_paths != selected or len(read_path_values) != len(reads) or len(reads) != len(selected):
        issues.append(
            _issue(
                "compilation_truthfulness_read_set_mismatch",
                "Every selected corpus file must have exactly one recorded content-read attempt.",
                severity="fail",
                selected_file_count=len(selected),
                read_file_count=len(read_paths),
            )
        )
    for row in reads:
        if row.get("status") != "read":
            issues.append(
                _issue(
                    "compilation_truthfulness_input_read_incomplete",
                    "Every selected corpus member must have a successful recorded read.",
                    severity="fail",
                    source_path=row.get("path"),
                    read_status=row.get("status"),
                )
            )
            continue
        path_value = str(row.get("path") or "")
        digest_value = row.get("text_sha256")
        characters_value = row.get("characters")
        if (
            not isinstance(digest_value, str)
            or len(digest_value) != 64
            or any(character not in "0123456789abcdef" for character in digest_value)
            or not isinstance(characters_value, int)
            or isinstance(characters_value, bool)
            or characters_value < 0
        ):
            issues.append(
                _issue(
                    "compilation_truthfulness_input_digest_invalid",
                    "Each successful corpus read must retain a valid content digest and character count.",
                    severity="fail",
                    source_path=path_value,
                )
            )
            continue
        try:
            text_value = resolved(path_value).read_text(
                encoding=str(row.get("encoding") or "utf-8")
            )
        except (OSError, UnicodeError) as exc:
            issues.append(
                _issue(
                    "compilation_truthfulness_input_changed_or_unreadable",
                    str(exc),
                    severity="fail",
                    source_path=path_value,
                )
            )
            continue
        digest = hashlib.sha256(text_value.encode("utf-8")).hexdigest()
        if digest != row.get("text_sha256") or len(text_value) != row.get("characters"):
            issues.append(
                _issue(
                    "compilation_truthfulness_input_content_changed",
                    "A corpus file no longer matches the bytes read by the deciding W11.E run.",
                    severity="fail",
                    source_path=path_value,
                )
            )

    corpus_value = payload.get("corpus_path")
    selector_path = selection.get("path")
    if not isinstance(corpus_value, str) or not corpus_value or not isinstance(selector_path, str):
        issues.append(
            _issue(
                "compilation_truthfulness_corpus_path_missing",
                "W11.E must bind the selected corpus receipt to its declared corpus path.",
                severity="fail",
            )
        )
    else:
        corpus_path = resolved(corpus_value)
        if resolved(selector_path) != corpus_path:
            issues.append(
                _issue(
                    "compilation_truthfulness_corpus_path_mismatch",
                    "The selector receipt does not match the declared W11.E corpus path.",
                    severity="fail",
                )
            )
        with measure_file_reads(repo_root) as current_measurement:
            current_cases, current_load_issues = _load_cases(
                corpus_path,
                measurement=current_measurement,
            )
            current_receipt = current_measurement.snapshot(complete_verdict=not current_load_issues)
        if current_load_issues:
            issues.append(
                _issue(
                    "compilation_truthfulness_current_corpus_unreadable",
                    "The current corpus cannot reproduce its recorded selected-case denominator.",
                    severity="fail",
                    load_issue_count=len(current_load_issues),
                )
            )
        current_selectors = [
            row
            for row in current_receipt["inputs"]
            if row.get("operation") == "select_w11e_case_files"
        ]
        if len(current_selectors) != 1:
            issues.append(
                _issue(
                    "compilation_truthfulness_current_selection_invalid",
                    "The current corpus must produce exactly one selector receipt.",
                    severity="fail",
                )
            )
        else:
            current_selection = current_selectors[0]
            current_selected_paths = current_selection.get("selected_paths", [])
            current_excluded_paths = current_selection.get("excluded_paths", [])
            if {resolved(path) for path in current_selected_paths} != selected or {
                resolved(path) for path in current_excluded_paths
            } != excluded:
                issues.append(
                    _issue(
                        "compilation_truthfulness_corpus_selection_changed",
                        "The current corpus file census differs from the W11.E recorded selection.",
                        severity="fail",
                        recorded_selected_file_count=len(selected),
                        current_selected_file_count=len(current_selected_paths),
                    )
                )

        def case_identity(case: Mapping[str, Any], *, source_field: str) -> tuple[Path, str] | None:
            source = case.get(source_field)
            case_id = _to_trimmed_text(case.get("case_id") or case.get("id") or case.get("name"))
            if not isinstance(source, str) or not source or not case_id:
                return None
            return resolved(source), case_id

        current_identities = [
            case_identity(case, source_field="_source_path") for case in current_cases
        ]
        report_cases = payload.get("cases")
        reported_identities = (
            [
                case_identity(case, source_field="source_path")
                if isinstance(case, Mapping)
                else None
                for case in report_cases
            ]
            if isinstance(report_cases, list)
            else []
        )
        if (
            any(identity is None for identity in current_identities)
            or any(identity is None for identity in reported_identities)
            or Counter(current_identities) != Counter(reported_identities)
        ):
            issues.append(
                _issue(
                    "compilation_truthfulness_case_denominator_mismatch",
                    "Reported W11.E case identities must match every selected corpus case exactly.",
                    severity="fail",
                    selected_case_count=len(current_identities),
                    reported_case_count=len(reported_identities),
                )
            )
    if not isinstance(receipt.get("unresolved_by_construction"), list) or not receipt.get(
        "unresolved_by_construction"
    ):
        issues.append(
            _issue(
                "compilation_truthfulness_receipt_boundary_missing",
                "The input receipt must retain named operations it does not observe.",
                severity="fail",
            )
        )
    return issues


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for W11.E compilation truthfulness auditing."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root",
        default=str(REPO_ROOT),
        help="Policy engine repository root.",
    )
    parser.add_argument(
        "--corpus",
        default=str(DEFAULT_CORPUS_PATH),
        help="W11.D case file or directory. Ignored when --self-test is used.",
    )
    parser.add_argument("--output", default=None, help="Write report JSON to this path.")
    parser.add_argument(
        "--fail-under",
        type=float,
        default=None,
        help="Return non-zero when aggregate truthfulness is below this 0-100 score.",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run a built-in W11.E smoke corpus instead of reading --corpus.",
    )
    args = parser.parse_args(argv)

    output = Path(args.output) if args.output else None
    if args.self_test:
        with tempfile.TemporaryDirectory(prefix="policyos-w11e-self-test-") as tmp:
            corpus_dir = Path(tmp) / "corpus"
            corpus_dir.mkdir(parents=True)
            atomic_write_json(corpus_dir / "self-test-case.json", _self_test_case_payload())
            report = build_compilation_truthfulness_report(
                repo_root=args.repo_root,
                corpus_path=corpus_dir,
            )
            return _finish_report(
                report,
                output=output,
                fail_under=args.fail_under,
                expected_candidate_only_smoke=True,
            )
    report = build_compilation_truthfulness_report(
        repo_root=args.repo_root,
        corpus_path=args.corpus,
    )
    return _finish_report(report, output=output, fail_under=args.fail_under)


def _finish_report(
    report: dict[str, Any],
    *,
    output: Path | None,
    fail_under: float | None,
    expected_candidate_only_smoke: bool = False,
) -> int:
    validation = validate_compilation_truthfulness_report(report)
    if validation["issues"]:
        report["issues"] = [*report.get("issues", []), *validation["issues"]]
        report["summary"]["status"] = "fail"
    if expected_candidate_only_smoke:
        report["input_receipt"]["complete_verdict"] = False
        report["input_receipt"]["unresolved_by_construction"].append(
            "The synthetic self-test corpus is deleted after this command and cannot be replayed from the retained report."
        )
    if output is not None:
        atomic_write_json(output, report)
    else:
        json.dump(report, sys.stdout, indent=2, ensure_ascii=False)
        sys.stdout.write("\n")

    status = report["summary"]["status"]
    if expected_candidate_only_smoke:
        expected = (
            status == "blocked"
            and validation["status"] == "pass"
            and report["summary"].get("not_measured_case_count") == 1
            and report["summary"].get("scored_case_denominator") == 0
        )
        return 0 if expected else 1
    if validation["status"] == "fail" or status == "fail":
        return 1
    if status == "blocked":
        return 2
    aggregate = report["summary"].get("aggregate_compilation_truthfulness_rate")
    if fail_under is not None and (
        not isinstance(aggregate, int | float) or aggregate < fail_under
    ):
        return 1
    return 0


def test_self_test_cli_contract(tmp_path: Path) -> None:
    """Pytest-compatible self-test for the documented W11.E command contract."""

    output = tmp_path / "compilation-truthfulness-self-test.json"
    exit_code = main(["--self-test", "--output", str(output)])
    if exit_code != 0:
        raise AssertionError(f"W11.E self-test exited with {exit_code}")
    payload = json.loads(output.read_text(encoding="utf-8"))
    if payload["summary"]["status"] != "blocked":
        raise AssertionError("W11.E self-test must preserve the candidate-only block.")
    if payload["summary"]["scored_case_denominator"] != 0:
        raise AssertionError("W11.E self-test must not produce a truthfulness score.")


def _audit_case(
    case: Mapping[str, Any],
    *,
    repo_root: Path,
    source_path: object | None = None,
) -> dict[str, Any]:
    case_id = _required_text(
        case.get("case_id") or case.get("id") or case.get("name"),
        field_name="case_id",
    )
    domain = _normalized_token(case.get("domain") or _nested(case, ("intent", "problem_domain")))
    authority_level = _normalized_token(
        case.get("authority_level")
        or _nested(case, ("intent", "authority_level"))
        or _nested(case, ("expert_adjudication", "authority_level"))
        or _nested(case, ("claim_evidence_annotations", "authority_level"))
        or "research"
    )
    issues: list[dict[str, Any]] = []
    if not _annotation_obligations(case):
        issues.append(
            _issue(
                "w11b_annotations_missing",
                "W11.E cannot score a case without W11.B obligation annotations.",
                severity="fail",
                case_id=case_id,
            )
        )
    adjudication = _mapping(case.get("expert_adjudication") or case.get("adjudication"))
    if not adjudication:
        issues.append(
            _issue(
                "w11c_adjudication_missing",
                "W11.E cannot count truthfulness without W11.C expert adjudication.",
                severity="fail",
                case_id=case_id,
            )
        )

    compiled_obligations: list[dict[str, Any]] = []
    candidate_diagnostic: dict[str, Any] | None = None
    obligation_graph_ref = None
    claim_decomposition_ref = None
    producer_pipeline_status = "blocked"
    producer_pipeline_ref = None
    compilation_status = "blocked"
    measurement_status = "not_measured"
    measurement_reason_code = "w11e_compilation_failed"
    annotations = _expected_annotation_records(case)
    try:
        compiled = _run_w6_w7(case, repo_root=repo_root, case_id=case_id)
        graph = compiled["obligation_graph"]
        obligation_graph_ref = graph.graph_id
        if compiled.get("measurement_status") == "not_measured":
            measurement_reason_code = str(compiled["measurement_reason_code"])
            candidate_records = list(compiled["candidate_obligations"])
            candidate_buckets = _compare_obligations(
                compiled_obligations=candidate_records,
                annotations=annotations,
            )
            candidate_diagnostic = {
                **dict(compiled["candidate_diagnostic"]),
                "diagnostic_buckets": candidate_buckets,
                "construct_vocabulary": _compare_construct_vocabulary(
                    case_id=case_id,
                    case=case,
                    compiled_obligations=candidate_records,
                    annotations=annotations,
                    obligation_buckets=candidate_buckets,
                ),
            }
            compilation_status = "candidate_only_not_measured"
            producer_pipeline_status = "not_run"
            issues.append(
                _issue(
                    measurement_reason_code,
                    (
                        "W6.C returned candidate-only bundles without a verified facet-source "
                        "basis; W11.E cannot calculate authoritative truthfulness."
                    ),
                    severity="blocked",
                    case_id=case_id,
                    source_basis_status=graph.source_basis_status,
                    candidate_frontier_count=len(graph.candidate_frontier),
                    candidate_bundle_denominator=len(graph.bundle_ledger),
                    candidate_proposal_denominator=len(graph.candidate_ledger),
                )
            )
        else:
            compiled_obligations = _compiled_obligation_records(graph)
            claim_decomposition_ref = compiled["claim_decomposition_ref"]
            producer_pipeline_status = str(compiled["producer_pipeline"].get("status") or "blocked")
            producer_pipeline_ref = compiled["producer_pipeline"].get("producer_pipeline_ref")
            compilation_status = "pass"
            measurement_status = "measured"
            measurement_reason_code = ""
    except Exception as exc:
        code = getattr(exc, "code", "w11e_compilation_failed")
        issues.append(
            _issue(
                str(code),
                str(exc),
                severity="fail",
                case_id=case_id,
            )
        )

    buckets = (
        _compare_obligations(compiled_obligations=compiled_obligations, annotations=annotations)
        if measurement_status == "measured"
        else {bucket: [] for bucket in W11E_BUCKETS}
    )
    construct_vocabulary = (
        _compare_construct_vocabulary(
            case_id=case_id,
            case=case,
            compiled_obligations=compiled_obligations,
            annotations=annotations,
            obligation_buckets=buckets,
        )
        if measurement_status == "measured"
        else _unmeasured_construct_vocabulary()
    )
    score = _score_buckets(buckets) if measurement_status == "measured" else None
    status = (
        "blocked"
        if measurement_status != "measured"
        or any(issue.get("severity") == "fail" for issue in issues)
        else "pass"
    )
    return {
        "case_id": case_id,
        "source_path": str(source_path) if source_path else None,
        "domain": domain,
        "authority_level": authority_level,
        "status": status,
        "measurement_status": measurement_status,
        "measurement_reason_code": measurement_reason_code,
        "measurement_denominator": {
            "expected_annotation_obligation_count": len(annotations),
            "authoritative_compiled_obligation_count": len(compiled_obligations),
            "scored_obligation_count": len(compiled_obligations)
            if measurement_status == "measured"
            else 0,
        },
        "compilation_status": compilation_status,
        "producer_pipeline_status": producer_pipeline_status,
        "obligation_graph_ref": obligation_graph_ref,
        "claim_decomposition_ref": claim_decomposition_ref,
        "producer_pipeline_ref": producer_pipeline_ref,
        "adjudication_label": _to_trimmed_text(
            adjudication.get("case_label") if adjudication else None
        ),
        "score_weights": dict(SCORE_WEIGHTS),
        **buckets,
        "candidate_diagnostic": candidate_diagnostic,
        "construct_vocabulary": construct_vocabulary,
        "per_case_truthfulness_score": score,
        "issues": issues,
    }


def _run_w6_w7(
    case: Mapping[str, Any],
    *,
    repo_root: Path,
    case_id: str,
) -> dict[str, Any]:
    del repo_root
    run_id = _required_text(case.get("run_id") or f"run-{case_id}", field_name="run_id")
    intent_payload = _mapping(case.get("intent")) or case
    intent_text = _compilation_intent_text(case, intent_payload=intent_payload)
    authority_level = _normalized_token(
        case.get("authority_level")
        or intent_payload.get("authority_level")
        or _nested(case, ("claim_evidence_annotations", "authority_level"))
        or "research"
    )
    authority_profile = UniversalAuthorityProfile(
        profile_id=_to_trimmed_text(intent_payload.get("authority_profile_ref"))
        or _to_trimmed_text(case.get("authority_profile_ref"))
        or f"authority_profile.{authority_level}",
        authority_type=_enum_value(
            PolicyLayerLevel,
            intent_payload.get("authority_type")
            or case.get("authority_type")
            or _authority_type_for_level(authority_level),
            default=PolicyLayerLevel.LOCAL,
        ),
    )
    compiled_case = PolicyGrammarCompiler().compile(
        intent=PolicyGrammarIntent(
            intent_id=_to_trimmed_text(intent_payload.get("intent_id")) or case_id,
            text=intent_text,
            domain=_enum_value(
                ProblemDomain,
                intent_payload.get("problem_domain")
                or case.get("problem_domain")
                or case.get("domain"),
                default=ProblemDomain.CUSTOM,
            ),
        ),
        authority_profile=authority_profile,
        concept_spine_refs=_concept_spine_refs(case, case_id=case_id),
    )
    if compiled_case.facets is None:
        blocker_codes = [blocker.code for blocker in compiled_case.blockers]
        raise CompilationTruthfulnessInputError(
            "W6.A grammar compilation blocked: " + ", ".join(blocker_codes)
        )

    compilation_inputs = _mapping(case.get("compilation_inputs"))
    governed_rules: Sequence[Any]
    if "governed_rules" in compilation_inputs:
        governed_rules = _sequence(compilation_inputs.get("governed_rules"))
    elif compilation_inputs.get("use_seed_rule_catalog") is False:
        governed_rules = ()
    else:
        governed_rules = build_seed_obligation_rule_catalog().rules
    graph = compile_obligation_graph(
        run_id=run_id,
        facets=facet_snapshots_for_obligation_graph(compiled_case),
        governed_rules=governed_rules,
        candidate_sources=_sequence(
            compilation_inputs.get("candidate_sources") or case.get("candidate_sources")
        ),
        complexity_budget=ComplexityBudget.model_validate(
            _mapping(compilation_inputs.get("complexity_budget")) or {}
        ),
        generated_at=datetime(2026, 5, 24, tzinfo=UTC),
        graph_id=f"obligation-graph-{_slug(case_id)}",
        intent_text=intent_text,
    )
    try:
        graph = ObligationGraph.model_validate(graph.model_dump(mode="python"))
    except Exception as exc:
        raise CompilationTruthfulnessInputError(
            f"W6.C obligation graph failed receiver integrity validation: {exc}"
        ) from exc

    if (
        graph.schema_version != "policyos.obligation_graph.v2"
        or graph.source_basis_status != "not_established"
        or graph.blocking_frontier
    ):
        raise CompilationTruthfulnessInputError(
            "W11.E has no independent source verifier for this W6.C graph version or basis."
        )

    candidate_records = _candidate_obligation_records(graph)
    return {
        "compiled_case": compiled_case,
        "obligation_graph": graph,
        "measurement_status": "not_measured",
        "measurement_reason_code": SOURCE_BASIS_NOT_ESTABLISHED,
        "candidate_obligations": candidate_records,
        "candidate_diagnostic": {
            "status": "candidate_only_not_measured",
            "capability_reality_label": "verification_missing",
            "missing_capability_labels": ["verification_missing"],
            "reason_code": SOURCE_BASIS_NOT_ESTABLISHED,
            "source_basis_status": graph.source_basis_status,
            "authority_boundary": {
                "authoritative_for": list(graph.authority_boundary.get("authoritative_for", ())),
                "may_not_use_for": list(graph.authority_boundary.get("may_not_use_for", ())),
            },
            "candidate_frontier_count": len(graph.candidate_frontier),
            "candidate_bundle_denominator": len(graph.bundle_ledger),
            "candidate_proposal_denominator": len(graph.candidate_ledger),
            "deferred_or_rejected_count": len(graph.deferred_or_rejected),
            "selection_partition_complete": graph.selection_partition_complete,
            "complexity_budget": graph.complexity_budget.model_dump(mode="json"),
            "unresolved_by_construction": [
                (
                    "W11.E receives no independently resolved, content-bound W6.C facet-source "
                    "basis or verifier provenance."
                ),
                (
                    "Case evidence outside the selected intent, governed_rules and candidate_sources "
                    "inputs is not reconciled by this caller."
                ),
            ],
        },
    }


def _compare_obligations(
    *,
    compiled_obligations: Sequence[Mapping[str, Any]],
    annotations: Sequence[Mapping[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    matches: list[tuple[Mapping[str, Any], Mapping[str, Any], str]] = []
    unmatched_compiled = list(compiled_obligations)
    missed: list[dict[str, Any]] = []
    for annotation in annotations:
        match = _best_compiled_match(annotation, unmatched_compiled)
        if match is None:
            missed.append(dict(annotation))
            continue
        compiled, basis = match
        unmatched_compiled.remove(compiled)
        matches.append((annotation, compiled, basis))

    true_positive: list[dict[str, Any]] = []
    scope_drift: list[dict[str, Any]] = []
    authority_drift: list[dict[str, Any]] = []
    for annotation, compiled, basis in matches:
        scope_changed = _scope_drift(annotation, compiled)
        authority_changed = _authority_drift(annotation, compiled)
        row = _match_row(annotation, compiled, match_basis=basis)
        if scope_changed:
            scope_drift.append(
                {
                    **row,
                    "expected_scope": _to_trimmed_text(annotation.get("scope")),
                    "compiled_scope": _to_trimmed_text(compiled.get("scope")),
                }
            )
        if authority_changed:
            authority_drift.append(
                {
                    **row,
                    "expected_authority_level": _annotation_authority(annotation),
                    "compiled_authority_level": _compiled_authority(compiled),
                }
            )
        if not scope_changed and not authority_changed:
            true_positive.append(row)

    return {
        "true_positive_obligations": true_positive,
        "missed_obligations": missed,
        "hallucinated_obligations": [dict(item) for item in unmatched_compiled],
        "scope_drift_obligations": scope_drift,
        "authority_drift_obligations": authority_drift,
    }


def _score_buckets(buckets: Mapping[str, Sequence[Any]]) -> float:
    positive = (
        len(buckets["true_positive_obligations"]) * SCORE_WEIGHTS["true_positive_obligations"]
    )
    penalty = sum(
        len(buckets[bucket]) * SCORE_WEIGHTS[bucket]
        for bucket in W11E_BUCKETS
        if bucket != "true_positive_obligations"
    )
    if positive == 0.0 and penalty == 0.0:
        return 100.0
    return round(100.0 * positive / (positive + penalty), 2)


def _best_compiled_match(
    annotation: Mapping[str, Any],
    compiled_obligations: Sequence[Mapping[str, Any]],
) -> tuple[Mapping[str, Any], str] | None:
    if not compiled_obligations:
        return None
    scored = [(_match_score(annotation, compiled), compiled) for compiled in compiled_obligations]
    scored.sort(key=lambda item: item[0][0], reverse=True)
    (score, basis), compiled = scored[0]
    if score >= 40:
        return compiled, basis
    family = _normalized_token(annotation.get("family"))
    if family:
        family_matches = [
            compiled
            for compiled in compiled_obligations
            if _normalized_token(compiled.get("family")) == family
        ]
        if len(family_matches) == 1:
            return family_matches[0], "unique_family"
    return None


def _match_score(
    annotation: Mapping[str, Any],
    compiled: Mapping[str, Any],
) -> tuple[int, str]:
    annotation_ids = {
        _normalized_token(value)
        for value in (
            annotation.get("annotation_id"),
            annotation.get("compiled_obligation_id"),
            annotation.get("compiled_ref"),
            annotation.get("obligation_id"),
            annotation.get("id"),
        )
        if _to_trimmed_text(value)
    }
    compiled_ids = {
        _normalized_token(value)
        for value in (
            compiled.get("compiled_obligation_id"),
            compiled.get("frontier_id"),
            compiled.get("bundle_id"),
            compiled.get("annotation_id"),
            compiled.get("annotation_obligation_id"),
            *(_sequence(compiled.get("candidate_refs"))),
        )
        if _to_trimmed_text(value)
    }
    if annotation_ids.intersection(compiled_ids):
        return 100, "explicit_id"
    score = 0
    basis: list[str] = []
    if _normalized_token(annotation.get("family")) == _normalized_token(compiled.get("family")):
        score += 20
        basis.append("family")
    if _annotation_remedy(annotation) and _annotation_remedy(annotation) == _normalized_token(
        compiled.get("remedy_path")
    ):
        score += 25
        basis.append("remedy_path")
    similarity = _text_similarity(_annotation_text(annotation), _compiled_text(compiled))
    if similarity >= 0.45:
        score += 20
        basis.append("text_similarity")
    return score, "+".join(basis) or "no_match"


def _compiled_obligation_records(graph: ObligationGraph) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for item in graph.blocking_frontier:
        metadata = dict(getattr(item, "metadata", {}) or {})
        records.append(
            {
                "compiled_obligation_id": item.frontier_id,
                "bundle_id": item.bundle_id,
                "annotation_obligation_id": _to_trimmed_text(
                    metadata.get("annotation_obligation_id")
                ),
                "family": item.bundle_key.family,
                "remedy_path": item.bundle_key.remedy_path,
                "scope": item.bundle_key.scope,
                "authority_level": item.bundle_key.authority_profile,
                "temporal_window": item.bundle_key.temporal_window,
                "obligation_text": item.obligation_text,
                "priority_class": item.priority_class.value,
                "source_classes": [source.value for source in item.source_classes],
                "candidate_refs": list(item.candidate_refs),
                "required_evidence_constructs": _construct_refs(
                    metadata.get("required_evidence_constructs") or metadata.get("construct_refs")
                ),
                "truthfulness_scope": (
                    "vertical_case_annotation"
                    if metadata.get("annotation_obligation_id")
                    else "horizontal_governance"
                ),
            }
        )
    vertical_annotation_records = [row for row in records if row.get("annotation_obligation_id")]
    if vertical_annotation_records:
        records = vertical_annotation_records
    records.sort(
        key=lambda row: (
            str(row["family"]),
            str(row["remedy_path"]),
            str(row["compiled_obligation_id"]),
        )
    )
    return records


def _candidate_obligation_records(graph: ObligationGraph) -> list[dict[str, Any]]:
    """Project W6.C proposals for diagnostics without assigning them measured authority."""
    records: list[dict[str, Any]] = []
    for item in graph.candidate_frontier:
        metadata = dict(item.metadata)
        records.append(
            {
                "candidate_bundle_id": item.bundle_id,
                "compiled_obligation_id": item.bundle_id,
                "annotation_obligation_id": _to_trimmed_text(
                    metadata.get("annotation_obligation_id")
                ),
                "family": item.bundle_key.family,
                "remedy_path": item.bundle_key.remedy_path,
                "scope": item.bundle_key.scope,
                "authority_level": item.bundle_key.authority_profile,
                "temporal_window": item.bundle_key.temporal_window,
                "obligation_text": item.canonical_obligation_text,
                "candidate_priority_class": item.canonical_priority.value,
                "source_classes": [source.value for source in item.source_classes],
                "candidate_refs": list(item.candidate_refs),
                "required_evidence_constructs": _construct_refs(
                    metadata.get("required_evidence_constructs") or metadata.get("construct_refs")
                ),
                "truthfulness_scope": (
                    "vertical_case_annotation"
                    if metadata.get("annotation_obligation_id")
                    else "horizontal_governance"
                ),
            }
        )
    records.sort(
        key=lambda row: (
            str(row["family"]),
            str(row["remedy_path"]),
            str(row["candidate_bundle_id"]),
        )
    )
    return records


def _expected_annotation_records(case: Mapping[str, Any]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for index, row in enumerate(_annotation_obligations(case)):
        status = _normalized_token(row.get("status"))
        if status in NON_EXPECTED_ANNOTATION_STATUSES:
            continue
        if status not in EXPECTED_ANNOTATION_STATUSES:
            status = status or "expected"
        records.append(
            {
                "annotation_id": _to_trimmed_text(row.get("obligation_id") or row.get("id"))
                or f"annotation-obligation-{index:04d}",
                "family": _normalized_token(_annotation_family(row)),
                "remedy_path": _annotation_remedy(row),
                "scope": _normalized_scope(row.get("scope")),
                "authority_level": _annotation_authority(row),
                "description": _annotation_text(row),
                "construct_refs": _construct_refs(
                    row.get("construct_refs")
                    or row.get("required_evidence_constructs")
                    or row.get("construct_ref")
                ),
                "status": status,
                "source_ref": _to_trimmed_text(row.get("source_ref") or row.get("text_ref")),
            }
        )
    return records


def _unmeasured_construct_vocabulary() -> dict[str, Any]:
    """Expose the shape without implying missing or matched construct evidence."""
    return {
        "reported": False,
        "measurement_status": "not_measured",
        "construct_expectation_status": "not_measured",
        "expected_construct_sources": [],
        "compiled_constructs": [],
        "expected_constructs": [],
        "true_positive_constructs": [],
        "missed_constructs": [],
        "hallucinated_constructs": [],
        "authority_drift_constructs": [],
    }


def _compare_construct_vocabulary(
    *,
    case_id: str,
    case: Mapping[str, Any],
    compiled_obligations: Sequence[Mapping[str, Any]],
    annotations: Sequence[Mapping[str, Any]],
    obligation_buckets: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
) -> dict[str, Any]:
    compiled = tuple(
        dict.fromkeys(
            construct
            for obligation in compiled_obligations
            for construct in _construct_refs(obligation.get("required_evidence_constructs"))
        )
    )
    annotation_expected = tuple(
        construct
        for annotation in annotations
        for construct in _construct_refs(annotation.get("construct_refs"))
    )
    registry_expected = _construct_registry_refs_for_case(case_id)
    case_expected = _case_level_construct_refs(case)
    expected = tuple(dict.fromkeys((*annotation_expected, *registry_expected, *case_expected)))
    expectation_status = "labeled" if expected else "unlabeled"
    expected_sources = tuple(
        source
        for source, rows in (
            ("obligation_annotations", annotation_expected),
            ("construct_registry_corpus_bindings", registry_expected),
            ("case_annotations", case_expected),
        )
        if rows
    )
    compiled_set = set(compiled)
    expected_set = set(expected)
    authority_drift_constructs = {
        construct
        for row in _sequence((obligation_buckets or {}).get("authority_drift_obligations"))
        if isinstance(row, Mapping)
        for construct in _construct_refs(row.get("construct_refs"))
    }
    return {
        "reported": True,
        "construct_expectation_status": expectation_status,
        "expected_construct_sources": sorted(expected_sources),
        "compiled_constructs": sorted(compiled_set),
        "expected_constructs": sorted(expected_set),
        "true_positive_constructs": sorted(compiled_set & expected_set),
        "missed_constructs": sorted(expected_set - compiled_set),
        "hallucinated_constructs": (
            sorted(compiled_set - expected_set) if expectation_status == "labeled" else []
        ),
        "authority_drift_constructs": sorted(authority_drift_constructs),
    }


def _construct_registry_refs_for_case(case_id: str) -> tuple[str, ...]:
    try:
        registry = load_construct_registry()
    except Exception:
        return ()
    return tuple(
        dict.fromkeys(
            construct.construct_id
            for construct in registry.constructs
            for binding in construct.corpus_bindings
            if binding.case_id == case_id
        )
    )


def _case_level_construct_refs(case: Mapping[str, Any]) -> tuple[str, ...]:
    annotations = _mapping(case.get("annotations"))
    claim_evidence = _mapping(case.get("claim_evidence_annotations"))
    return tuple(
        dict.fromkeys(
            [
                *_construct_refs(case.get("construct_refs")),
                *_construct_refs(case.get("expected_constructs")),
                *_construct_refs(annotations.get("construct_refs")),
                *_construct_refs(annotations.get("expected_constructs")),
                *_construct_refs(claim_evidence.get("construct_refs")),
                *_construct_refs(claim_evidence.get("expected_constructs")),
            ]
        )
    )


def _annotation_obligations(case: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
    annotations = _mapping(case.get("annotations"))
    candidates = (
        annotations.get("obligations"),
        annotations.get("expected_obligations"),
        case.get("obligations"),
        _nested(case, ("claim_evidence_decomposition", "obligations")),
        _nested(case, ("claim_evidence_annotations", "obligations")),
    )
    for candidate in candidates:
        rows = tuple(item for item in _sequence(candidate) if isinstance(item, Mapping))
        if rows:
            return rows
    return ()


def _load_cases(
    path: Path,
    *,
    measurement: FileReadMeasurement | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    issues: list[dict[str, Any]] = []
    try:
        if measured_is_file(path):
            files = (path,)
            selector = "explicit_file"
            excluded: tuple[Path, ...] = ()
        elif measured_is_dir(path):
            cases_path = path / "cases"
            if measured_is_dir(cases_path):
                files = tuple(sorted(cases_path.glob("*.json")))
                selector = "cases/*.json"
                excluded = ()
            else:
                discovered = tuple(sorted(path.rglob("*.json")))
                excluded = tuple(
                    file_path for file_path in discovered if _is_non_case_fixture_path(file_path)
                )
                files = tuple(file_path for file_path in discovered if file_path not in excluded)
                selector = "**/*.json excluding producer stub fixtures"
        else:
            if measurement is not None:
                measurement.record(
                    path,
                    "select_w11e_case_files",
                    status="absent",
                    selector="explicit file or corpus directory",
                    selected_file_count=0,
                )
            return [], [
                _issue(
                    "w11e_corpus_path_missing",
                    f"W11.E corpus path does not exist: {path}",
                    severity="fail",
                )
            ]
    except OSError as exc:
        if measurement is not None:
            measurement.record(
                path,
                "select_w11e_case_files",
                status="unreadable",
                selector="explicit file or corpus directory",
                selected_file_count=0,
                selected_paths=[],
                error=type(exc).__name__,
            )
        return [], [
            _issue(
                "w11e_corpus_path_unreadable",
                str(exc),
                severity="fail",
                source_path=str(path),
            )
        ]

    if measurement is not None:
        measurement.record(
            path,
            "select_w11e_case_files",
            status="selected",
            selector=selector,
            selected_file_count=len(files),
            selected_paths=[str(file_path) for file_path in files],
            excluded_file_count=len(excluded),
            excluded_paths=[str(file_path) for file_path in excluded],
        )
    cases: list[dict[str, Any]] = []
    for file_path in files:
        try:
            payload = json.loads(measured_read_text(file_path, encoding="utf-8"))
        except (OSError, UnicodeError) as exc:
            issues.append(
                _issue(
                    "w11e_case_json_unreadable",
                    str(exc),
                    severity="fail",
                    source_path=str(file_path),
                )
            )
            continue
        except json.JSONDecodeError as exc:
            issues.append(
                _issue(
                    "w11e_case_json_invalid",
                    str(exc),
                    severity="fail",
                    source_path=str(file_path),
                )
            )
            continue
        for case in _cases_from_payload(payload):
            case["_source_path"] = str(file_path)
            cases.append(case)
    return cases, issues


def _cases_from_payload(payload: Any) -> tuple[dict[str, Any], ...]:
    if isinstance(payload, list):
        return tuple(
            dict(item)
            for item in payload
            if isinstance(item, Mapping) and _looks_like_w11e_case(item)
        )
    if isinstance(payload, Mapping):
        if isinstance(payload.get("cases"), list):
            return tuple(
                dict(item)
                for item in payload["cases"]
                if isinstance(item, Mapping) and _looks_like_w11e_case(item)
            )
        if (payload.get("case_id") or payload.get("id")) and _looks_like_w11e_case(payload):
            return (dict(payload),)
    return ()


def _is_non_case_fixture_path(path: Path) -> bool:
    parts = {part.casefold() for part in path.parts}
    return "producer_stubs" in parts or path.name.endswith(".producer_stubs.json")


def _looks_like_w11e_case(payload: Mapping[str, Any]) -> bool:
    return bool(
        payload.get("compilation_intent_text")
        or _nested(payload, ("intent", "text"))
        or payload.get("intent_text")
        or payload.get("policy_intent")
    )


def _summary(case_reports: Sequence[Mapping[str, Any]], *, status: str) -> dict[str, Any]:
    measured_cases = [case for case in case_reports if case.get("measurement_status") == "measured"]
    not_measured_cases = [
        case for case in case_reports if case.get("measurement_status") == "not_measured"
    ]
    scores = [float(case["per_case_truthfulness_score"]) for case in measured_cases]
    construct_rows = [
        _mapping(case.get("construct_vocabulary"))
        for case in measured_cases
        if isinstance(case.get("construct_vocabulary"), Mapping)
    ]
    candidate_rows = [
        _mapping(case.get("candidate_diagnostic"))
        for case in not_measured_cases
        if isinstance(case.get("candidate_diagnostic"), Mapping)
    ]
    return {
        "status": status,
        "case_count": len(case_reports),
        "blocked_case_count": sum(1 for case in case_reports if case.get("status") == "blocked"),
        "measured_case_count": len(measured_cases),
        "not_measured_case_count": len(not_measured_cases),
        "scored_case_denominator": len(scores),
        "aggregate_compilation_truthfulness_rate": _average(scores),
        "candidate_diagnostic_summary": {
            "status": "candidate_only_not_measured" if candidate_rows else "not_available",
            "candidate_only_case_count": len(candidate_rows),
            "candidate_frontier_count": sum(
                int(row.get("candidate_frontier_count") or 0) for row in candidate_rows
            ),
            "candidate_bundle_denominator": sum(
                int(row.get("candidate_bundle_denominator") or 0) for row in candidate_rows
            ),
            "candidate_proposal_denominator": sum(
                int(row.get("candidate_proposal_denominator") or 0) for row in candidate_rows
            ),
        },
        "construct_vocabulary": {
            "reported": bool(measured_cases),
            "measurement_status": "measured" if measured_cases else "not_measured",
            "case_count": len(construct_rows),
            "compiled_construct_count": len(
                {
                    construct
                    for row in construct_rows
                    for construct in _sequence(row.get("compiled_constructs"))
                }
            ),
            "true_positive_construct_count": len(
                {
                    construct
                    for row in construct_rows
                    for construct in _sequence(row.get("true_positive_constructs"))
                }
            ),
            "missed_construct_count": sum(
                len(_sequence(row.get("missed_constructs"))) for row in construct_rows
            ),
            "hallucinated_construct_count": sum(
                len(_sequence(row.get("hallucinated_constructs"))) for row in construct_rows
            ),
            "authority_drift_construct_count": sum(
                len(_sequence(row.get("authority_drift_constructs"))) for row in construct_rows
            ),
        },
        "by_domain": _slice_summary(case_reports, "domain"),
        "by_authority_level": _slice_summary(case_reports, "authority_level"),
    }


def _slice_summary(
    case_reports: Sequence[Mapping[str, Any]],
    field_name: str,
) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for case in case_reports:
        grouped[_normalized_token(case.get(field_name)) or "unknown"].append(case)
    return {
        key: {
            "case_count": len(rows),
            "blocked_case_count": sum(1 for row in rows if row.get("status") == "blocked"),
            "measured_case_count": sum(
                1 for row in rows if row.get("measurement_status") == "measured"
            ),
            "not_measured_case_count": sum(
                1 for row in rows if row.get("measurement_status") == "not_measured"
            ),
            "scored_case_denominator": sum(
                1 for row in rows if row.get("measurement_status") == "measured"
            ),
            "aggregate_compilation_truthfulness_rate": _average(
                [
                    float(row["per_case_truthfulness_score"])
                    for row in rows
                    if row.get("measurement_status") == "measured"
                ]
            ),
        }
        for key, rows in sorted(grouped.items())
    }


def _compilation_intent_text(
    case: Mapping[str, Any],
    *,
    intent_payload: Mapping[str, Any],
) -> str:
    return _required_text(
        case.get("compilation_intent_text")
        or _nested(case, ("metadata", "compilation_intent_text"))
        or intent_payload.get("text")
        or case.get("intent_text")
        or case.get("policy_intent"),
        field_name="intent.text",
    )


def _concept_spine_refs(case: Mapping[str, Any], *, case_id: str) -> PolicyGrammarConceptSpineRefs:
    refs = _mapping(case.get("concept_spine_refs"))
    if not refs:
        raise CompilationTruthfulnessInputError(
            "W11.D case fixture must provide concept_spine_refs for W6.A compilation."
        )
    return PolicyGrammarConceptSpineRefs(
        concept_spine_ref=_required_text(
            refs.get("concept_spine_ref"),
            field_name="concept_spine_ref",
        ),
        jurisdiction_spine_ref=_required_text(
            refs.get("jurisdiction_spine_ref"),
            field_name="jurisdiction_spine_ref",
        ),
        canonical_concept_refs=tuple(
            _sequence(refs.get("canonical_concept_refs")) or (f"concept://w11e/{_slug(case_id)}",)
        ),
        facet_concept_refs=_mapping(refs.get("facet_concept_refs")),
    )


def _self_test_case_payload() -> dict[str, Any]:
    return {
        "case_id": "w11e-self-test",
        "domain": "housing",
        "authority_level": "production",
        "intent": {
            "intent_id": "w11e-self-test",
            "text": (
                "Provide a means-tested housing voucher subsidy for low-income renters "
                "in Kyiv oblast through municipal service centres, with annual "
                "appropriations and public monitoring in 2026."
            ),
            "problem_domain": "social",
            "authority_type": "local",
        },
        "concept_spine_refs": {
            "concept_spine_ref": "concept-spine://w11e/self-test",
            "jurisdiction_spine_ref": "jurisdiction-spine://w11e/self-test",
            "canonical_concept_refs": ["concept://w11e/housing"],
        },
        "compilation_inputs": {
            "use_seed_rule_catalog": False,
            "complexity_budget": {"max_frontier_items": 5},
            "candidate_sources": [
                {
                    "candidate_id": "candidate-data-freshness",
                    "family": "data",
                    "obligation_text": "Resolve data obligation through source freshness.",
                    "source_class": "producer_blocker",
                    "source_ref": "fixture://candidate-data-freshness",
                    "owner": "team-evaluation",
                    "scope": "kyiv:housing",
                    "authority_profile": "production",
                    "temporal_window": "2026",
                    "remedy_path": "source_freshness",
                    "priority_hint": "mandatory",
                    "authority_allowance_passed": True,
                    "admissibility_passed": True,
                    "current_run_relevance_passed": True,
                    "material_public_risk_passed": True,
                    "marginal_assurance_value": 10.0,
                    "expected_cost": 0.0,
                    "degradation_risk": 0.0,
                    "reviewer_burden_minutes": 0.0,
                    "complexity_cost": 1.0,
                    "lineage_refs": ["fixture://lineage/candidate-data-freshness"],
                    "escalation_owner": "team-evaluation",
                }
            ],
        },
        "producer_pipeline": {"producers": [_self_test_producer()]},
        "annotations": {
            "obligations": [
                {
                    "obligation_id": "ann-data-freshness",
                    "family": "data",
                    "remedy_path": "source_freshness",
                    "scope": "kyiv:housing",
                    "authority_level": "production",
                    "description": "Data freshness must cover the housing voucher claim time.",
                }
            ]
        },
        "expert_adjudication": {
            "case_label": "semantic_pass",
            "reviewer_role": "policy_domain_expert",
            "rubric_revision": "w11.c-self-test",
        },
    }


def _self_test_producer() -> dict[str, Any]:
    return {
        "producer_component": "fabric",
        "consumed_concept_refs": ["concept://w11e/housing"],
        "consumed_requirement_refs": ["req://w11e/data"],
        "expected_output_families": ["fabric.source_contract_binding.v1"],
        "first_pass_bindings": [
            {
                "binding_id": "label.fabric.context",
                "binding_kind": "label",
                "disposition": "context_only",
                "concept_ref": "concept://w11e/housing",
                "label": "fabric context label",
            }
        ],
        "second_pass_bindings": [
            {
                "binding_id": "binding.fabric.source",
                "binding_kind": "dataset",
                "disposition": "selected",
                "concept_ref": "concept://w11e/housing",
                "requirement_ref": "req://w11e/data",
                "artifact_ref": "source://w11e/housing-admin",
                "time_role": "observation_time",
            }
        ],
        "requested_deadline_s": 5.0,
    }


def _scope_drift(annotation: Mapping[str, Any], compiled: Mapping[str, Any]) -> bool:
    expected = _normalized_scope(annotation.get("scope"))
    actual = _normalized_scope(compiled.get("scope"))
    return bool(expected and actual and expected != actual)


def _authority_drift(annotation: Mapping[str, Any], compiled: Mapping[str, Any]) -> bool:
    expected = _annotation_authority(annotation)
    actual = _compiled_authority(compiled)
    return bool(expected and actual and expected != actual)


def _match_row(
    annotation: Mapping[str, Any],
    compiled: Mapping[str, Any],
    *,
    match_basis: str,
) -> dict[str, Any]:
    return {
        "annotation_id": _to_trimmed_text(annotation.get("annotation_id")),
        "compiled_obligation_id": _to_trimmed_text(compiled.get("compiled_obligation_id")),
        "family": _normalized_token(compiled.get("family") or annotation.get("family")),
        "remedy_path": _normalized_token(
            compiled.get("remedy_path") or annotation.get("remedy_path")
        ),
        "scope": _normalized_scope(compiled.get("scope") or annotation.get("scope")),
        "authority_level": _compiled_authority(compiled) or _annotation_authority(annotation),
        "construct_refs": list(
            dict.fromkeys(
                [
                    *_construct_refs(annotation.get("construct_refs")),
                    *_construct_refs(compiled.get("required_evidence_constructs")),
                ]
            )
        ),
        "match_basis": match_basis,
    }


def _annotation_remedy(row: Mapping[str, Any]) -> str:
    return _normalized_token(
        row.get("remedy_path")
        or row.get("required_evidence_family")
        or row.get("required_evidence")
        or row.get("obligation_type")
    )


def _annotation_family(row: Mapping[str, Any]) -> str:
    explicit = _normalized_token(row.get("family") or row.get("obligation_family"))
    if explicit:
        return explicit
    return _required_evidence_family_to_obligation_family(row.get("required_evidence_family"))


def _required_evidence_family_to_obligation_family(value: object) -> str:
    text = _normalized_token(value)
    if not text:
        return ""
    if any(token in text for token in ("legal", "court", "statute", "competence")):
        return "legal"
    if any(token in text for token in ("budget", "fiscal", "funding", "cost", "tax")):
        return "fiscal"
    if any(
        token in text
        for token in ("data", "registry", "source", "lineage", "snapshot", "administrative")
    ):
        return "data"
    if any(token in text for token in ("method", "evaluation", "causal", "counterfactual")):
        return "method"
    if any(token in text for token in ("participation", "consultation", "stakeholder")):
        return "participation"
    if any(token in text for token in ("equity", "distributional", "exclusion", "access")):
        return "equity"
    if any(token in text for token in ("delivery", "capacity", "implementation", "monitoring")):
        return "implementation"
    return text


def _annotation_authority(row: Mapping[str, Any]) -> str:
    return _normalized_token(
        row.get("authority_level")
        or row.get("authority_profile")
        or row.get("authority_profile_ref")
    )


def _compiled_authority(row: Mapping[str, Any]) -> str:
    return _normalized_token(
        row.get("authority_level")
        or row.get("authority_profile")
        or row.get("authority_profile_ref")
    )


def _annotation_text(row: Mapping[str, Any]) -> str:
    return _to_trimmed_text(
        row.get("description")
        or row.get("obligation_text")
        or row.get("text")
        or row.get("reviewer_notes")
    )


def _compiled_text(row: Mapping[str, Any]) -> str:
    return _to_trimmed_text(row.get("obligation_text") or row.get("description") or row.get("text"))


def _text_similarity(left: str, right: str) -> float:
    left_tokens = set(_tokens(left))
    right_tokens = set(_tokens(right))
    if not left_tokens or not right_tokens:
        return 0.0
    return len(left_tokens.intersection(right_tokens)) / len(left_tokens.union(right_tokens))


def _tokens(value: str) -> tuple[str, ...]:
    return tuple(token for token in re.split(r"[^a-z0-9]+", value.casefold()) if len(token) > 2)


def _construct_refs(value: object) -> tuple[str, ...]:
    refs: list[str] = []
    for item in _sequence(value):
        text = _to_trimmed_text(item)
        if not text:
            continue
        normalized = text if text.startswith("construct:") else f"construct:{text}"
        if normalized not in refs:
            refs.append(normalized)
    return tuple(refs)


def _mapping(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _sequence(value: object) -> tuple[Any, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, Sequence):
        return tuple(value)
    return ()


def _nested(mapping: Mapping[str, Any], path: Sequence[str]) -> object | None:
    current: object = mapping
    for key in path:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current


def _enum_value(enum_cls: Any, value: object, *, default: Any) -> Any:
    if value is None or value == "":
        return default
    if isinstance(value, enum_cls):
        return value
    text = str(value).strip()
    try:
        return enum_cls(text)
    except ValueError:
        pass
    try:
        return enum_cls[text.upper().replace("-", "_")]
    except KeyError:
        return default


def _authority_type_for_level(authority_level: str) -> str:
    if authority_level in {"federal", "state", "local", "organizational"}:
        return authority_level
    return "local"


def _average(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 2)


def _required_text(value: object, *, field_name: str) -> str:
    text = _to_trimmed_text(value)
    if not text:
        raise CompilationTruthfulnessInputError(f"{field_name} is required")
    return text


def _to_trimmed_text(value: object) -> str:
    return str(value or "").strip()


def _normalized_scope(value: object) -> str:
    return _normalized_token(value)


def _normalized_token(value: object) -> str:
    text = _to_trimmed_text(value).casefold().replace("::", ":")
    text = re.sub(r"\s+", "_", text)
    text = re.sub(r"[^a-z0-9_.:/-]+", "_", text)
    return text.strip("_")


def _slug(value: object) -> str:
    text = re.sub(r"[^a-zA-Z0-9_.-]+", "-", _to_trimmed_text(value))
    return text.strip("-").casefold() or "unknown"


def _issue(code: str, message: str, *, severity: str = "error", **extra: Any) -> dict[str, Any]:
    return {
        "code": code,
        "message": message,
        "severity": severity,
        **{key: value for key, value in extra.items() if value is not None},
    }


if __name__ == "__main__":
    raise SystemExit(main())
