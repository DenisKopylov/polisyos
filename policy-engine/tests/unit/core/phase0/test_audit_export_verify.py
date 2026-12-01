from __future__ import annotations

import io
import json
import sys
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.artifacts.manifest import InputRef
from polisyos.core.artifacts.signing import Ed25519Signer, KeyPair
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.audit import (
    AuditPackageAssembler,
    AuditPackageVerifier,
    ExportOptions,
    ExportProfile,
    SigningPolicy,
    StepStatus,
    VerificationReport,
    render_markdown,
)
from polisyos.core.audit.verifier import _has_cycle
from polisyos.core.contracts.provenance import (
    EntityType,
    ProvenanceCoreGraph,
    ProvenanceEntity,
)
from polisyos.core.run.context import RunContext


def _build_signed_run(
    tmp_path: Path,
    *,
    provenance_edges: list[tuple[str, str]] | None = None,
) -> tuple[FileSystemCAS, str, Path]:
    store = FileSystemCAS(tmp_path / ".polisyos")
    registry_ref = store.put_json(
        {"registry": {"version": 1}},
        PutOptions(kind="core.registry_bundle", media_type="application/json"),
    )
    run_id = "R_audit_test"
    run = RunContext.start(store=store, registry_bundle=registry_ref, run_id=run_id)

    source = store.put_json(
        {"source": True},
        PutOptions(kind="fabric.data_snapshot", media_type="application/json"),
    )
    packet_inputs = [InputRef(artifact_id=source.artifact_id, role="input.data_snapshot_ref")]
    packet_payload: dict[str, Any] = {
        "schema_version": "3.0",
        "run_id": run_id,
        "inputs": {"data_snapshot_ref": str(source.artifact_id)},
        "artifacts": {},
    }
    if provenance_edges is not None:
        provenance_graph = ProvenanceCoreGraph(graph_id=f"{run_id}_provenance")
        node_ids = sorted({node for edge in provenance_edges for node in edge})
        now = datetime.now(UTC)
        for node_id in node_ids:
            provenance_graph.add_entity(
                ProvenanceEntity(
                    entity_id=node_id,
                    entity_type=EntityType.DATASET,
                    label=node_id,
                    created_at=now,
                )
            )
        for source_id, target_id in provenance_edges:
            provenance_graph.add_derivation(source_id, target_id)
        provenance_ref = store.put_json(
            provenance_graph.to_dict(),
            PutOptions(kind="fabric.provenance_graph", media_type="application/json"),
        )
        packet_payload["inputs"]["provenance_ref"] = str(provenance_ref.artifact_id)
        packet_payload["provenance_ref"] = str(provenance_ref.artifact_id)
        packet_inputs.append(
            InputRef(artifact_id=provenance_ref.artifact_id, role="input.provenance_ref")
        )
    packet = store.put_json(
        packet_payload,
        PutOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            inputs=packet_inputs,
        ),
    )
    run.add_output(packet)
    run.finalize("ok")

    keypair = KeyPair.generate()
    signer = Ed25519Signer.from_pem(keypair.private_pem())
    store.sign_all_artifacts(signer, only_unsigned=False, max_workers=2)

    trusted_dir = tmp_path / "trusted"
    trusted_dir.mkdir(parents=True, exist_ok=True)
    (trusted_dir / "audit.pub").write_bytes(keypair.public_pem())
    return store, run_id, trusted_dir


def test_audit_verifier_cycle_controls() -> None:
    assert not _has_cycle([])
    assert not _has_cycle([("a", "b"), ("a", "b")])
    assert _has_cycle([("a", "a")])
    assert _has_cycle([("isolated", "sink"), ("left", "right"), ("right", "left")])


def test_audit_stock_cli_verifies_long_provenance_dag_and_rejects_cycle(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tools.ops_runners.runtime_cli import main as runtime_cli_main

    edge_count = 2_200
    dag_edges = [(f"node-{index}", f"node-{index + 1}") for index in range(edge_count)]
    cycle_edges = [*dag_edges, (f"node-{edge_count}", "node-0")]

    for case_name, edges, expected_exit in (
        ("long_dag", dag_edges, 0),
        ("long_cycle", cycle_edges, 1),
    ):
        case_root = tmp_path / case_name
        case_root.mkdir()
        store, run_id, trusted_dir = _build_signed_run(case_root, provenance_edges=edges)
        archive = AuditPackageAssembler(
            cas=store,
            runs_dir=store.root / "runs",
            options=ExportOptions(
                profile=ExportProfile.FULL,
                signing_policy=SigningPolicy.STRICT,
                include_visualization=False,
            ),
        ).export(run_id, case_root / "audit").archive_path

        exit_code = runtime_cli_main(
            [
                "audit",
                "verify",
                str(archive),
                "--trusted-keys-dir",
                str(trusted_dir),
                "--format",
                "json",
            ]
        )
        captured = capsys.readouterr()
        report = json.loads(captured.out)
        assert captured.err == ""
        assert exit_code == expected_exit
        if case_name == "long_dag":
            assert report["overall_status"] == "PASS"
            assert report["provenance_validation"]["checks_failed"] == 0
            assert not any(item["code"] == "PROV_CYCLE_DETECTED" for item in report["failures"])
        else:
            cycle_failures = [
                item for item in report["failures"] if item["code"] == "PROV_CYCLE_DETECTED"
            ]
            assert report["overall_status"] == "FAIL"
            assert report["provenance_validation"]["status"] == "FAIL"
            assert len(cycle_failures) == 1


def test_audit_export_and_verify_full(tmp_path: Path) -> None:
    store, run_id, trusted_dir = _build_signed_run(tmp_path)
    assembler = AuditPackageAssembler(
        cas=store,
        runs_dir=store.root / "runs",
        options=ExportOptions(
            profile=ExportProfile.FULL,
            signing_policy=SigningPolicy.STRICT,
        ),
    )
    result = assembler.export(run_id, tmp_path / "audit_full")
    assert result.archive_path.exists()

    verifier = AuditPackageVerifier(trusted_keys_dir=trusted_dir)
    report = verifier.verify(result.archive_path)
    assert report.overall_status == "PASS"
    assert report.failures == []
    assert "Overall Status" in render_markdown(report)


def test_audit_export_and_verify_manifests_only(tmp_path: Path) -> None:
    store, run_id, trusted_dir = _build_signed_run(tmp_path)
    assembler = AuditPackageAssembler(
        cas=store,
        runs_dir=store.root / "runs",
        options=ExportOptions(
            profile=ExportProfile.MANIFESTS_ONLY,
            signing_policy=SigningPolicy.STRICT,
        ),
    )
    result = assembler.export(run_id, tmp_path / "audit_manifests")
    verifier = AuditPackageVerifier(trusted_keys_dir=trusted_dir)
    report = verifier.verify(result.archive_path)
    assert report.overall_status == "PASS"
    assert report.cas_integrity.status in {StepStatus.WARN, StepStatus.SKIP}


def test_audit_verify_requires_trust_anchor_by_default(tmp_path: Path) -> None:
    store, run_id, _ = _build_signed_run(tmp_path)
    assembler = AuditPackageAssembler(
        cas=store,
        runs_dir=store.root / "runs",
        options=ExportOptions(profile=ExportProfile.FULL, signing_policy=SigningPolicy.STRICT),
    )
    result = assembler.export(run_id, tmp_path / "audit_untrusted")

    report = AuditPackageVerifier().verify(result.archive_path)
    assert report.overall_status == "FAIL"
    assert any(item.code == "UNTRUSTED_KEY" for item in report.failures)


def test_audit_verify_require_slsa_fails_for_legacy_package(tmp_path: Path) -> None:
    store, run_id, trusted_dir = _build_signed_run(tmp_path)
    assembler = AuditPackageAssembler(
        cas=store,
        runs_dir=store.root / "runs",
        options=ExportOptions(
            profile=ExportProfile.FULL,
            signing_policy=SigningPolicy.STRICT,
            slsa_mode="off",
        ),
    )
    result = assembler.export(run_id, tmp_path / "audit_no_slsa")

    report = AuditPackageVerifier(
        trusted_keys_dir=trusted_dir,
        require_slsa=True,
    ).verify(result.archive_path)
    assert report.overall_status == "FAIL"
    assert any(item.code == "SLSA_MISSING" for item in report.failures)


def _export_local_slsa_run(tmp_path: Path) -> tuple[Path, Path]:
    store, run_id, trusted_dir = _build_signed_run(tmp_path)
    assembler = AuditPackageAssembler(
        cas=store,
        runs_dir=store.root / "runs",
        options=ExportOptions(
            profile=ExportProfile.FULL,
            signing_policy=SigningPolicy.STRICT,
            slsa_mode="local",
            slsa_policy="required",
        ),
    )
    result = assembler.export(run_id, tmp_path / "audit_with_slsa")
    return result.archive_path, trusted_dir


def test_audit_export_with_local_slsa_and_verify(tmp_path: Path) -> None:
    archive_path, trusted_dir = _export_local_slsa_run(tmp_path)
    report = AuditPackageVerifier(
        trusted_keys_dir=trusted_dir,
        require_slsa=True,
    ).verify(archive_path)
    assert report.overall_status == "PASS"
    assert report.slsa_verification.status == StepStatus.PASS


def _slsa_parse_failure(tmp_path: Path, body: str) -> str:
    slsa_dir = tmp_path / "slsa"
    slsa_dir.mkdir(parents=True)
    (slsa_dir / "attestation.json").write_text(body, encoding="utf-8")
    (slsa_dir / "signature.json").write_text("{bad", encoding="utf-8")
    report = VerificationReport(package_path=str(tmp_path))
    step = AuditPackageVerifier(require_slsa=True)._verify_slsa(tmp_path, report, {})
    assert step.status is StepStatus.FAIL
    [failure] = report.failures
    assert failure.path == "slsa/attestation.json"
    return failure.code


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ("{bad", "SLSA_ATTESTATION_INVALID_JSON"),
        ("{}", "SLSA_ATTESTATION_INVALID_STRUCTURE"),
    ],
)
def test_audit_verifier_reports_slsa_parse_failures_before_signature(
    tmp_path: Path, body: str, code: str
) -> None:
    assert _slsa_parse_failure(tmp_path, body) == code


@pytest.mark.integration
def test_retained_audit_slsa_statement_uses_its_lexical_import_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.core.audit import verifier
    from polisyos.core.security.slsa import models
    from polisyos.runtime.quality import confidence_ledger as ledger

    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()

    def forbidden_parser(payload: object) -> None:
        pytest.fail(f"unexpected statement parser dispatch for {payload!r}")

    with monkeypatch.context() as mutation:
        mutation.setattr(verifier, "_parse_slsa_statement", forbidden_parser)
        assert _slsa_parse_failure(tmp_path / "malformed-json", "{bad") == (
            "SLSA_ATTESTATION_INVALID_JSON"
        )

    archive_path, trusted_dir = _export_local_slsa_run(tmp_path)
    report = AuditPackageVerifier(trusted_keys_dir=trusted_dir, require_slsa=True).verify(
        archive_path
    )
    assert report.overall_status == "PASS"
    assert report.slsa_verification.status is StepStatus.PASS

    root = ledger._loaded_policy_engine_root()
    modules = (verifier, models)
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix()) for module in modules
    )
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    capture = observed.capture
    for module, (name, relative) in zip(modules, closure, strict=True):
        assert observed.retains_repository_source(module, name, Path(relative))
    parser = verifier._parse_slsa_statement
    initializer = capture.completed(verifier.__name__).code
    assert capture._code_belongs_to(initializer, parser.__code__)
    export = models.InTotoStatement.__name__
    [event] = [
        item
        for item in observed.events[(verifier.__name__, models.__name__)]
        if export in item.requested_exports
    ]
    capture._check_import_event_anchor(event)
    assert event.caller_code is parser.__code__ and event.provider is models
    assert event.retained_exports[export] is models.InTotoStatement

    def project() -> str:
        return ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=observed
        )[0]

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        first = project()
        [selected] = [
            row
            for row in json.loads(first)["bindings"]
            if row["provider"] == models.__name__
            and row["attribute"] == export
            and row["selected"] == "true"
        ]
        assert selected["importers"] == [
            {
                "module": verifier.__name__,
                "name": export,
                "scope": "function_local",
                "owner": parser.__name__,
                "line": str(event.caller_line),
            }
        ]
        with monkeypatch.context() as mutation:
            mutation.setattr(verifier, "_parse_slsa_statement", forbidden_parser)
            with pytest.raises(
                ledger.ConfidenceLedgerError,
                match=r"selected importer owner differs from pinned source: .*\._parse_slsa_statement",
            ):
                project()
        assert project() == first
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


def test_audit_verify_blocks_path_traversal_archive(tmp_path: Path) -> None:
    archive = tmp_path / "malicious.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        payload = b"owned"
        info = tarfile.TarInfo("../evil.txt")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))

    report = AuditPackageVerifier().verify(archive)
    assert report.overall_status == "FAIL"
    assert any(item.code == "UNSAFE_ARCHIVE" for item in report.failures)
