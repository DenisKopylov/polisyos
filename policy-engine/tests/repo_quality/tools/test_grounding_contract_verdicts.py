"""CLI witnesses for typed CG1/CG2 checker verdicts."""

from __future__ import annotations

import builtins
import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import pytest
from pydantic import ValidationError

from polisyos.pdc import gy_content_hash
from tools.lib.fs import measured_read_bytes
from tools.quality.validation import check_grounding_bind_contract as cg2
from tools.quality.validation import check_grounding_credal_reference_contract as credal
from tools.quality.validation import check_grounding_relation_contract as cg1


class GroundingContractVerdictTests(unittest.TestCase):
    """Check CLI status and disclosure without invoking product runtimes."""

    def test_unexpected_read_error_is_redacted_unrun_for_both_checkers(self) -> None:
        for checker in (cg1, cg2):
            with self.subTest(checker=checker.__name__):
                output = io.StringIO()

                def unreadable_input(_repo_root, **_selection):
                    raise OSError("synthetic read secret must not be rendered")

                with (
                    patch.object(checker, "validate", side_effect=unreadable_input),
                    redirect_stdout(output),
                ):
                    exit_code = checker.main(["--check", "--output-format", "json"])

                rendered = output.getvalue()
                report = json.loads(rendered)
                assert exit_code == 2
                assert report["status"] == "UNRUN"
                assert report["issues"] == [{"code": "inspection_unrun"}]
                failure = report["inspection_failure"]
                assert failure["error_type"] == "OSError"
                assert set(failure["source_frame"]) == {"path", "line", "function"}
                assert "synthetic read secret" not in rendered
                assert report["measurement"]["declared_inputs"]["source_modules"]
                assert report["measurement"]["unresolved_by_construction"]

    def test_completed_checks_keep_pass_and_fail_exit_codes(self) -> None:
        for checker in (cg1, cg2):
            with self.subTest(checker=checker.__name__, status="pass"):
                output = io.StringIO()
                with (
                    patch.object(
                        checker,
                        "validate",
                        return_value={"status": "pass", "issues": []},
                    ),
                    redirect_stdout(output),
                ):
                    exit_code = checker.main(["--check", "--output-format", "json"])
                assert exit_code == 0
                assert json.loads(output.getvalue())["status"] == "pass"

            with self.subTest(checker=checker.__name__, status="fail"):
                output = io.StringIO()
                with (
                    patch.object(
                        checker,
                        "validate",
                        return_value={
                            "status": "fail",
                            "issues": [{"code": "synthetic_semantic_failure"}],
                        },
                    ),
                    redirect_stdout(output),
                ):
                    exit_code = checker.main(["--check", "--output-format", "json"])
                report = json.loads(output.getvalue())
                assert exit_code == 1
                assert report["status"] == "fail"
                assert report["issues"] == [{"code": "synthetic_semantic_failure"}]

    def test_current_false_analog_changes_only_the_positive_probe_sign(self) -> None:
        for sign, opposite in (("increase", "decrease"), ("decrease", "increase")):
            with self.subTest(sign=sign):
                positive = {
                    "raw_text": "The same admitted intervention",
                    "signature": {
                        "op": "tax_credit_rate",
                        "sign": sign,
                        "admissibility": "passed",
                        "x_do": {"rate": 0.08},
                    },
                }
                false_analog = cg2._opposite_sign_probe(positive)
                assert false_analog == {
                    **positive,
                    "signature": {**positive["signature"], "sign": opposite},
                }
                assert positive["signature"]["sign"] == sign

        with pytest.raises(ValueError, match="cg2_false_analog_requires_definite_sign"):
            cg2._opposite_sign_probe({"signature": {"sign": None}})

    def test_current_veto_removal_requires_the_typed_closed_bind_attempt(self) -> None:
        gate = Mock()
        refusal = "bind_certificate_requires_robust_singleton"
        attempted = {
            "decision": "bind",
            "decisive_reason": "bind_eligible",
            "open_obligations": [],
            "obligations": [{"status": "closed"}],
        }

        def typed_refusal(payload):
            return ValidationError.from_exception_data(
                "GroundingDecisionCertificate",
                [{"type": "value_error", "input": payload, "ctx": {"error": ValueError(refusal)}}],
            )

        for failure, expected in (
            (ValueError(refusal), False),
            (typed_refusal({**attempted, "open_obligations": ["unit"]}), False),
            (typed_refusal(attempted), True),
        ):
            with self.subTest(failure=failure):
                gate.certificate_for.side_effect = failure
                facts = cg2._mutation_decision_summary(
                    gate=gate, certificate=object(), calibration_ledger=None, verify_veto=True
                )
                assert facts["dto_invariant_raised"] is expected

    def test_cg2_writes_and_checks_only_the_selected_current_artifact(self) -> None:
        with TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            historical = root / "architecture/policy_design_case/grounding_bind_contract.json"
            historical.parent.mkdir(parents=True)
            historical.write_text('{"schema_version":"v3"}\n', encoding="utf-8")
            original = historical.read_bytes()
            proof_name = "architecture/policy_design_case/corr/grounding_proof_world_input.v2.json"
            proof = root / proof_name
            proof.parent.mkdir()
            proof.write_text('{"fixture":"selected"}\n', encoding="utf-8")
            elsewhere = root / "outside-selector.json"
            elsewhere.write_bytes(proof.read_bytes())
            output_name = "architecture/policy_design_case/grounding_bind_contract.v4.json"
            output = root / output_name
            flags = [
                "--repo-root",
                str(root),
                "--output-format",
                "json",
            ]

            def live(repo_root, *, proof_world_input, current_output):
                assert repo_root == root and proof_world_input == proof and current_output == output
                return {
                    "schema_version": cg2.SCHEMA_VERSION,
                    "canonical_attempt": {"status": "blocked"},
                    "reference": {"reference_epoch": "synthetic"},
                    "behavioral_mutations": [],
                    "proof_world_input": json.loads(measured_read_bytes(proof)),
                    "synthetic": True,
                }

            with (
                patch.object(cg2, "build_live_payload", side_effect=live),
                patch.object(cg2, "_core_issues", side_effect=lambda *_args, **_kwargs: []),
            ):
                written = io.StringIO()
                with redirect_stdout(written):
                    assert cg2.main([*flags, "--write"]) == 0
                payload = output.read_bytes()
                assert json.loads(payload)["schema_version"] == cg2.SCHEMA_VERSION
                assert historical.read_bytes() == original
                assert (
                    json.loads(written.getvalue())["measurement"]["actual_reads"]["inputs"][0][
                        "path"
                    ]
                    == proof_name
                )

                checked = io.StringIO()
                with redirect_stdout(checked):
                    assert cg2.main([*flags, "--check"]) == 0
                receipt = json.loads(checked.getvalue())["measurement"]
                assert {row["path"] for row in receipt["actual_reads"]["inputs"]} == {
                    proof_name,
                    output_name,
                }
                assert receipt["unresolved_by_construction"]

                rejected = io.StringIO()
                with redirect_stdout(rejected):
                    assert cg2.main([*flags, "--write"]) == 0
                assert json.loads(rejected.getvalue())["status"] == "pass"
                assert output.read_bytes() == payload

                changed = json.loads(payload)
                changed["synthetic"] = 1
                output.write_text(json.dumps(changed), encoding="utf-8")
                denied = io.StringIO()
                with redirect_stdout(denied):
                    assert cg2.main([*flags, "--check"]) == 1
                assert json.loads(denied.getvalue())["issues"] == [
                    {"code": "grounding_bind_contract_drift", "path": str(output)}
                ]

                duplicate = payload.decode().replace(
                    '"synthetic": true', '"synthetic": false,\n  "synthetic": true'
                )
                assert duplicate.encode() != payload
                assert json.loads(duplicate) == json.loads(payload)
                output.write_text(duplicate, encoding="utf-8")
                denied = io.StringIO()
                with redirect_stdout(denied):
                    assert cg2.main([*flags, "--check"]) == 1
                assert json.loads(denied.getvalue())["issues"] == [
                    {"code": "grounding_bind_contract_drift", "path": str(output)}
                ]

                proof.unlink()
                unread = io.StringIO()
                with redirect_stdout(unread):
                    assert cg2.main([*flags, "--check"]) == 2
                actual = json.loads(unread.getvalue())["measurement"]["actual_reads"]
                assert actual["complete_verdict"] is False
                assert actual["inputs"] == [
                    {
                        "path": proof_name,
                        "operation": "read_bytes",
                        "status": "unreadable",
                        "error": "FileNotFoundError",
                    }
                ]
                assert historical.read_bytes() == original

    def test_cg2_refuses_historical_alias_and_withholds_a_failed_current_write(self) -> None:
        with TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            historical = root / cg2.HISTORICAL_OUTPUT_PATH
            historical.parent.mkdir(parents=True)
            historical.write_text('{"schema_version":"v3"}\n', encoding="utf-8")
            original = historical.read_bytes()
            assert cg2.declared_outputs() == [cg2.OUTPUT_PATH]
            assert cg2.declared_output_schema_versions() == {cg2.OUTPUT_PATH: cg2.SCHEMA_VERSION}
            proof = root / "binding.json"
            proof.write_text("{}", encoding="utf-8")
            alias = root / "grounding-alias.v4.json"
            alias.symlink_to(historical)
            output = root / "grounding-bind.v4.json"
            flags = ["--repo-root", str(root), "--proof-world-input", proof.name]

            with (
                patch.object(cg2, "build_live_payload") as build,
                patch.object(cg2, "validate") as validate,
            ):
                for path in (cg2.HISTORICAL_OUTPUT_PATH, cg2.OUTPUT_PATH, alias.name, proof.name):
                    for operation in ("--write", "--check"):
                        with self.subTest(path=path, operation=operation):
                            rendered = io.StringIO()
                            with redirect_stdout(rendered):
                                assert (
                                    cg2.main(
                                        [
                                            *flags,
                                            "--current-output",
                                            path,
                                            operation,
                                            "--output-format",
                                            "json",
                                        ]
                                    )
                                    == 2
                                )
                            report = json.loads(rendered.getvalue())
                            assert report["status"] == "UNRUN"
                            assert report["inspection_failure"]["error_type"] == "ValueError"
                build.assert_not_called()
                validate.assert_not_called()
            assert historical.read_bytes() == original

            with (
                patch.object(cg2, "build_live_payload", return_value={}),
                patch.object(cg2, "_core_issues", return_value=[{"code": "semantic_failure"}]),
                redirect_stdout(io.StringIO()),
            ):
                assert cg2.main([*flags, "--current-output", output.name, "--write"]) == 1
            assert not output.exists()
            assert historical.read_bytes() == original

    def test_cg2_missing_selected_binding_stops_before_runtime_imports(self) -> None:
        original_import = builtins.__import__

        def import_without_runtime(name, *args, **kwargs):
            if name.startswith("polisyos.runtime"):
                raise RuntimeError("the missing input must be measured first")
            return original_import(name, *args, **kwargs)

        with TemporaryDirectory() as scratch:
            rendered = io.StringIO()
            with (
                patch("builtins.__import__", side_effect=import_without_runtime),
                redirect_stdout(rendered),
            ):
                assert (
                    cg2.main(
                        [
                            "--repo-root",
                            scratch,
                            "--proof-world-input",
                            "absent-input.json",
                            "--current-output",
                            "grounding-bind.v4.json",
                            "--check",
                            "--output-format",
                            "json",
                        ]
                    )
                    == 2
                )
            report = json.loads(rendered.getvalue())
            assert report["inspection_failure"]["error_type"] == "FileNotFoundError"
            assert report["measurement"]["actual_reads"]["inputs"] == [
                {
                    "path": "absent-input.json",
                    "operation": "read_bytes",
                    "status": "unreadable",
                    "error": "FileNotFoundError",
                }
            ]


def test_credal_checker_rejects_malformed_digest_with_shape_markers() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    payload = json.loads((repo_root / credal.OUTPUT_PATH).read_text(encoding="utf-8"))
    code = "grounding_credal_reference_hash_invalid"
    assert code not in {issue["code"] for issue in credal.validate_payload(payload)["issues"]}
    for material in (
        payload["reference"]["sample_edges"],
        payload["reference"]["component_versions"],
    ):
        corrupted = json.loads(json.dumps(payload))
        corrupted["reference"]["reference_hash"] = gy_content_hash(material)[:-1]
        report = credal.validate_payload(corrupted)
        assert report["status"] == "fail"
        assert code in {issue["code"] for issue in report["issues"]}


def test_credal_checker_rejects_valid_digest_content_drift() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    payload = json.loads((repo_root / credal.OUTPUT_PATH).read_text(encoding="utf-8"))
    baseline = credal.validate(repo_root, live_payload=payload)
    assert baseline["status"] == "pass"

    original_reference = payload["reference"]
    original_hash = original_reference["reference_hash"]
    negative_hash = next(
        (
            candidate_hash
            for material in (
                original_reference["sample_edges"],
                original_reference["component_versions"],
            )
            if (candidate_hash := gy_content_hash(material)) != original_hash
        ),
        None,
    )
    assert negative_hash is not None
    assert negative_hash != original_hash

    corrupted = json.loads(json.dumps(payload))
    corrupted["reference"]["reference_hash"] = negative_hash
    assert set(corrupted["reference"]) == set(original_reference)
    assert all(
        corrupted["reference"][key] == value
        for key, value in original_reference.items()
        if key != "reference_hash"
    )
    report = credal.validate(repo_root, live_payload=corrupted)
    codes = {issue["code"] for issue in report["issues"]}
    assert report["status"] == "fail"
    assert "grounding_credal_reference_contract_drift" in codes
    assert "grounding_credal_reference_hash_invalid" not in codes

    output = io.StringIO()
    with (
        patch.object(credal, "build_live_payload", return_value=payload),
        redirect_stdout(output),
    ):
        exit_code = credal.main(
            [
                "--repo-root",
                str(repo_root),
                "--corrupt-field-drift-check",
                "--output-format",
                "json",
            ]
        )
    control_report = json.loads(output.getvalue())
    assert exit_code == 0
    assert control_report["status"] == "pass"
    assert control_report["reference_hash_before"] != control_report["reference_hash_probe"]
    assert control_report["negative_hash_shape_preserved"] is True
    assert "grounding_credal_reference_contract_drift" in control_report["corrupt_issue_codes"]
    assert "grounding_credal_reference_hash_invalid" not in control_report["corrupt_issue_codes"]


if __name__ == "__main__":
    unittest.main()
