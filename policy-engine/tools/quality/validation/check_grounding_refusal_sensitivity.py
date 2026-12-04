"""Declare or recompute the full L6/WMR constructed-mismatch refusal suite."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

from polisyos.runtime.quality._grounding_refusal_schema import (
    GROUNDING_REFUSAL_SENSITIVITY_SCHEMA_VERSION,
)

if TYPE_CHECKING:
    from polisyos.runtime.quality.world_model_record import WorldModelRecord
    from tools.lib.fs import FileReadMeasurement

OUTPUT_PATH = "architecture/policy_design_case/corr/grounding_refusal_sensitivity.json"


def declared_outputs() -> list[str]:
    """Return the run result, excluding immutable controlling declarations."""
    return [OUTPUT_PATH]


def declared_output_schema_versions() -> dict[str, str]:
    """Bind the declared report to the schema version this producer writes."""
    return {OUTPUT_PATH: GROUNDING_REFUSAL_SENSITIVITY_SCHEMA_VERSION}


def _resolve_proof_world(
    root: Path, binding_path: Path, world_cas: Path, world_ref: str
) -> tuple[WorldModelRecord, dict[str, str]]:
    from polisyos.core import artifacts
    from polisyos.runtime.quality.grounding_calibration import (
        GroundingProofWorldInput,
        resolve_grounding_proof_world_input,
    )
    from polisyos.runtime.quality.world_model_record import load_world_model_record
    from tools.lib.fs import measured_read_bytes, resolve_admitted_path

    path = resolve_admitted_path(root / binding_path, root)
    location = resolve_admitted_path(root / world_cas, root)
    if location != root / world_cas or not location.is_dir():
        raise ValueError("corr_proof_world_selected_cas_unavailable")
    proof_bytes = measured_read_bytes(path)
    binding = GroundingProofWorldInput.model_validate_json(proof_bytes)
    if location.resolve() != (root / binding.cas_root).resolve() or world_ref != str(
        binding.source_ref.artifact_id
    ):
        raise ValueError("corr_proof_world_selection_mismatch")
    world = resolve_grounding_proof_world_input(root, binding)
    store = artifacts.FileSystemCAS(location)
    selected = artifacts.artifact_ref_for_manifest(store.get_manifest(binding.source_ref))
    if load_world_model_record(store, selected) != world:
        raise ValueError("corr_proof_world_selected_profile_mismatch")
    return world, {
        "grounding_proof_world_input": f"repo:{path.relative_to(root).as_posix()}@sha256:{sha256(proof_bytes).hexdigest()}",
        "grounding_proof_world_source_ref": selected.model_dump_json(),
        "grounding_proof_world_source_schema": binding.source_schema_version,
    }


def main() -> int:
    """Keep declaration and execution as separate explicit invocations."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--declare", action="store_true")
    parser.add_argument("--declare-proof-input", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--world-cas", type=Path, required=True)
    parser.add_argument("--world-ref", required=True)
    parser.add_argument("--declarations", type=Path)
    parser.add_argument("--proof-input", type=Path)
    parser.add_argument("--report", type=Path, default=Path(OUTPUT_PATH))
    args = parser.parse_args()
    if sum((args.declare, args.declare_proof_input, args.check, args.write)) != 1:
        parser.error("choose exactly one of --declare, --declare-proof-input, --write or --check")
    root = args.repo_root.resolve()
    if args.declare_proof_input:
        from polisyos.runtime.quality.grounding_calibration import (
            PROOF_WORLD_INPUT_PATH,
            produce_grounding_proof_world_input,
        )

        path = root / (args.proof_input or Path(PROOF_WORLD_INPUT_PATH))
        if not path.resolve().is_relative_to(root):
            raise ValueError("proof_input_output_escapes_repo")
        if path.exists():
            raise ValueError("proof_input_already_declared_append_a_new_binding")
        declaration = produce_grounding_proof_world_input(
            root,
            world_cas=args.world_cas,
            world_ref=args.world_ref,
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(declaration.model_dump_json(indent=2) + "\n", encoding="utf-8")
        print(
            json.dumps(
                {
                    "status": "declared",
                    "path": str(path.relative_to(root)),
                    "content_hash": declaration.content_hash,
                    "source_ref": declaration.source_ref.model_dump(mode="json"),
                    "synthetic": declaration.synthetic,
                },
                indent=2,
            )
        )
        return 0
    if args.declarations is None:
        parser.error("--declarations is required for refusal frame/suite operations")
    if args.proof_input is None:
        return _run_frame_suite(root, args)
    from tools.lib.fs import measure_file_reads

    with measure_file_reads(root) as measured:
        try:
            return _run_frame_suite(root, args, measured=measured)
        except (OSError, ValueError) as exc:
            print(
                json.dumps(
                    {
                        "status": "fail",
                        "issues": [str(exc)],
                        "measurement": measured.snapshot(complete_verdict=False),
                    },
                    sort_keys=True,
                )
            )
            return 1


def _run_frame_suite(
    root: Path, args: argparse.Namespace, *, measured: FileReadMeasurement | None = None
) -> int:
    from polisyos.core import artifacts
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.grounding_calibration import (
        CalibrationFrame,
        DeclaredRefusalSuite,
        GroundingEpochScope,
        build_owner_frame_inputs,
        build_refusal_reference_scaffold,
        declare_calibration_frame,
        declare_refusal_suite,
        difficulty_tier,
        run_refusal_suite,
        source_clusters,
    )
    from polisyos.runtime.quality.world_model_record import load_world_model_record
    from tools.lib.fs import SecureOutputRoot, measured_read_bytes, resolve_admitted_path

    proof_sources: dict[str, str] = {}
    declarations_path = args.declarations
    report_path = args.report
    if args.proof_input is not None:
        declarations_path = resolve_admitted_path(root / declarations_path, root)
        report_path = resolve_admitted_path(root / report_path, root)
        if not args.declare and report_path == (root / OUTPUT_PATH).resolve():
            raise ValueError("corr_proof_world_requires_separate_report")
        world, proof_sources = _resolve_proof_world(
            root, args.proof_input, args.world_cas, args.world_ref
        )
    else:
        if not args.world_cas.exists():
            from polisyos.runtime.quality.intervention_substrate import (
                production_composed_world_model_record,
            )

            # Reuse the canonical builder; never replace missing source with a fixture.
            production_composed_world_model_record(root)
        world = load_world_model_record(artifacts.FileSystemCAS(args.world_cas), args.world_ref)
    inputs, sources = build_owner_frame_inputs(root, world, domain=world.policy_domain)
    sources.update(proof_sources)
    reference = build_refusal_reference_scaffold(root, world)
    paths = {name: declarations_path / f"{name}.json" for name in ("frame", "suite")}
    if proof_sources:
        paths = {name: resolve_admitted_path(path, root) for name, path in paths.items()}
    if args.declare:
        if any(path.exists() for path in paths.values()):
            raise ValueError("declarations_already_exist_append_a_new_campaign")
        # Deterministic input-only first eligible stratum; no CG1/CG2 decisions run here.
        eligible = sorted(
            {
                (row.operator_family, row.target_type, row.domain, difficulty_tier(row))
                for row in inputs
                if row.ambiguity is None and row.operator_family and row.target_type
            }
        )
        if not eligible:
            raise ValueError("no_eligible_input_stratum_established")
        now = datetime.now(UTC)
        frame = declare_calibration_frame(
            inputs,
            source_refs=sources,
            selected_stratum=eligible[0],
            declared_at=now,
            epoch_scope=GroundingEpochScope(
                proposer_model="owner_input_projection_no_model",
                prompt_version="no_prompt",
                atom_birth_cohort=(
                    f"{now.date().isoformat()}-owner-inputs"
                    if proof_sources
                    else "2026-09-08-owner-inputs"
                ),
                reference_epoch=reference.reference_epoch,
            ),
        )
        suite = declare_refusal_suite(frame, reference, declared_at=now)
        declarations = {"frame": frame, "suite": suite}
        if proof_sources:
            with SecureOutputRoot(root) as output:
                for name, declaration in declarations.items():
                    output.write_text(paths[name], declaration.model_dump_json(indent=2) + "\n")
        else:
            declarations_path.mkdir(parents=True, exist_ok=True)
            for name, declaration in declarations.items():
                paths[name].write_text(declaration.model_dump_json(indent=2) + "\n")
        print(
            json.dumps(
                {
                    "stage": "declared_not_executed",
                    "frame_hash": frame.content_hash,
                    "suite_hash": suite.content_hash,
                    "complete_input_denominator": len(inputs),
                    "source_clusters": len(source_clusters(inputs)),
                    "predeclared_mismatches": len(suite.mismatches),
                    "ambiguous_inputs": list(suite.ambiguous_inputs),
                    "limitation": suite.limitation,
                    **({"measurement": measured.snapshot()} if measured is not None else {}),
                },
                sort_keys=True,
            )
        )
        return 0
    frame = CalibrationFrame.model_validate_json(measured_read_bytes(paths["frame"]))
    suite = DeclaredRefusalSuite.model_validate_json(measured_read_bytes(paths["suite"]))
    current_frame = declare_calibration_frame(
        inputs,
        source_refs=sources,
        selected_stratum=frame.selected_stratum,
        epoch_scope=frame.epoch_scope,
        declared_at=frame.declared_at,
    )
    if current_frame.content_hash != frame.content_hash:
        raise ValueError("complete_owner_frame_content_drift")
    retained = json.loads(measured_read_bytes(report_path)) if args.check else None
    report = run_refusal_suite(
        suite,
        frame,
        reference,
        executed_at=datetime.fromisoformat(retained["executed_at"]) if retained else None,
    )
    issues = list(report["issues"])
    if args.check and retained != report:
        issues.append("persisted_refusal_result_drift")
    if args.write:
        payload = json.dumps(report, sort_keys=True, indent=2) + "\n"
        if proof_sources:
            with SecureOutputRoot(root) as output:
                output.write_text(report_path, payload)
        else:
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(payload)
    print(
        json.dumps(
            {
                "status": "fail" if issues else "pass",
                "issues": issues,
                "result_path": str(report_path),
                "result_hash": gy_content_hash(report),
                "suite_hash": suite.content_hash,
                "statement": report["statement"],
                **({"measurement": measured.snapshot()} if measured is not None else {}),
            },
            sort_keys=True,
        )
    )
    return 1 if issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
