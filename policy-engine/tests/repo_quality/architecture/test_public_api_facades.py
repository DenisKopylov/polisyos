from __future__ import annotations

import ast
import importlib
from pathlib import Path

ROOT_PUBLIC_MODULES = {
    "core": ["polisyos.core"],
    "ir": ["polisyos.ir", "polisyos.ir.trinity", "polisyos.ir.linker", "polisyos.ir.migrations"],
    "fabric": ["polisyos.fabric", "polisyos.fabric.world"],
    "foundry": ["polisyos.foundry"],
    "scientist": ["polisyos.scientist"],
    "lex": ["polisyos.lex"],
    "scholar": ["polisyos.scholar"],
    "data_forge": ["polisyos.data_forge", "polisyos.data_forge.read_api"],
}


def test_public_modules_importable() -> None:
    for modules in ROOT_PUBLIC_MODULES.values():
        for module_name in modules:
            try:
                importlib.import_module(module_name)
            except ModuleNotFoundError as exc:
                missing = exc.name or ""
                if missing.startswith("polisyos"):
                    raise


def test_root_facades_define_all_and_no_star_reexport() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    src_root = repo_root / "src" / "polisyos"

    for root in ROOT_PUBLIC_MODULES:
        init_path = src_root / root / "__init__.py"
        assert init_path.exists(), f"Missing facade module: {init_path}"

        tree = ast.parse(init_path.read_text(encoding="utf-8"))
        has_all = False
        has_star_import = False

        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "__all__":
                        has_all = True
            if isinstance(node, ast.AnnAssign):
                if isinstance(node.target, ast.Name) and node.target.id == "__all__":
                    has_all = True
            if isinstance(node, ast.ImportFrom):
                if any(alias.name == "*" for alias in node.names):
                    has_star_import = True

        assert has_all, f"{init_path} must define curated __all__"
        assert not has_star_import, f"{init_path} must not use star re-export"


def test_scientist_claim_authority_facade_preserves_owner_objects() -> None:
    scientist = importlib.import_module("polisyos.scientist")
    claims = importlib.import_module("polisyos.scientist.evidence.claims.head_index")
    bridge = importlib.import_module("polisyos.scientist.governance.continuous.lifecycle_bridge")

    expected = {
        "ClaimLedgerCurrentHeadProjection": claims.ClaimLedgerCurrentHeadProjection,
        "ClaimLedgerOwnerPort": claims.ClaimLedgerOwnerPort,
        "ClaimLifecycleBridgeAdvanced": claims.ClaimLifecycleBridgeAdvanced,
        "build_default_claim_ledger_owner": claims.build_default_claim_ledger_owner,
        "EpochClaimLifecycleBridgeService": bridge.EpochClaimLifecycleBridgeService,
        "build_epoch_claim_lifecycle_bridge": bridge.build_epoch_claim_lifecycle_bridge,
    }
    assert set(expected) <= set(scientist.__all__)
    for name, owner_object in expected.items():
        assert getattr(scientist, name) is owner_object


def test_normative_job_surface_uses_the_core_contract_facade() -> None:
    contracts = importlib.import_module("polisyos.core.contracts")
    owner = importlib.import_module("polisyos.core.contracts.control")
    response = contracts.ControlJobResponse
    assert response is owner.ControlJobResponse
    status = importlib.import_module("polisyos.runtime.http.services.control_job_support_status")
    assert "ControlJobState" in contracts.__all__
    assert (
        status.ControlJobSupportStatusResponse.model_fields["state"].annotation
        is owner.ControlJobState
    )
    consumer = importlib.import_module("polisyos.runtime.http.services.control.generation_cycle")
    assert consumer.NormativeEvidenceSubmissionResponse.model_fields["job"].annotation is response


def test_governed_public_record_facade_preserves_owner_objects() -> None:
    facade = importlib.import_module("polisyos.scientist.governance.continuous")
    owner = importlib.import_module(
        "polisyos.scientist.governance.continuous.governed_public_record"
    )
    assert set(owner.__all__) <= set(facade.__all__)
    for name in owner.__all__:
        assert getattr(facade, name) is getattr(owner, name)


def test_cross_package_readers_use_the_declared_owner_objects() -> None:
    """An importable implementation alone cannot satisfy the consumer contract."""
    from polisyos.ir import artifacts
    from polisyos.ir.artifacts import contracts
    from polisyos.runtime.http.services import cycle_board_local_history
    from polisyos.runtime.quality import local_data_only_test
    from polisyos.scientist import policy_design, publishing
    from polisyos.scientist.methods.backtesting import dated_replay
    from polisyos.scientist.nodes.builtins import state_keys
    from polisyos.scientist.policy_design import output
    from polisyos.scientist.publishing import publisher
    from polisyos.scientist.validation import policy_verified

    assert "normalize_input_refs" in artifacts.__all__
    assert artifacts.normalize_input_refs is contracts.normalize_input_refs
    assert dated_replay.normalize_input_refs is artifacts.normalize_input_refs
    assert "ARTIFACT_POLICY_REQUEST_FRAME_REF" in state_keys.__all__
    assert (
        cycle_board_local_history.ARTIFACT_POLICY_REQUEST_FRAME_REF
        is state_keys.ARTIFACT_POLICY_REQUEST_FRAME_REF
    )
    assert "PolicyRequestFrame" in policy_verified.__all__
    assert cycle_board_local_history.PolicyRequestFrame is policy_verified.PolicyRequestFrame
    assert "load_replayable_audit_bundle" in policy_design.__all__
    assert policy_design.load_replayable_audit_bundle is output.load_replayable_audit_bundle
    assert local_data_only_test.load_replayable_audit_bundle is output.load_replayable_audit_bundle
    assert "DecisionGradeExport" in publishing.__all__
    for name in publishing.__all__:
        assert getattr(publishing, name) is getattr(publisher, name)


def test_document_exporters_share_owner_types_without_publishing_the_runtime_module() -> None:
    from polisyos.core.contracts import bureaucratic, runtime
    from polisyos.runtime.http.services import bureaucratic_docx, bureaucratic_rendering

    assert "BureaucraticEditableDocx" in bureaucratic.__all__
    assert "BureaucraticDocument" in bureaucratic.__all__
    assert "ControlJobResponse" not in bureaucratic.__all__
    assert bureaucratic_docx.BureaucraticEditableDocx is runtime.BureaucraticEditableDocx
    assert bureaucratic_rendering.BureaucraticDocument is runtime.BureaucraticDocument
    for name in bureaucratic.__all__:
        assert getattr(bureaucratic, name) is getattr(runtime, name)
