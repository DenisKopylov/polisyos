from __future__ import annotations

import base64
import hashlib
import importlib
import json
import os
import subprocess
import sys
import zlib
from collections.abc import Callable
from contextlib import suppress
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from functools import lru_cache
from inspect import Parameter, signature
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from types import SimpleNamespace
from typing import Any, get_type_hints
from uuid import uuid4

import pytest

import polisyos.runtime.quality.confidence_ledger as confidence_ledger_module
import polisyos.runtime.quality.epoch_validity_cascade as epoch_cascade_module
import polisyos.runtime.quality.generation_cycle as generation_cycle_module
import polisyos.runtime.quality.promotion_sequence as promotion_sequence_module
from polisyos.core import artifacts as core_artifacts
from polisyos.core import canon
from polisyos.core import contracts as core_contracts
from polisyos.core.artifacts import FileSystemCAS
from polisyos.core.contracts.c4_persisted_profiles import c4_profile
from polisyos.core.contracts.value_outer_set import DataTrust, ValueOuterSet
from polisyos.data_forge.read_api.catalog import build_slice0_fixture_catalog_graph
from polisyos.pdc import (
    ArtifactRef,
    AuthorityBoundary,
    AuthorityDerivationTrace,
    GyComparisonAdmission,
    PromotionFailClosedReason,
    PromotionObligationClass,
    PromotionObligationRecord,
    PromotionObligationStatus,
    PromotionRiskSpendRecord,
    SearchTerminalKind,
    build_gy_comparison_projection_plan,
    gy_content_hash,
    gy_recorded_content_hash,
    promotion_obligation_instance_id,
)
from polisyos.pdc._impl.layer2_design_search import (
    Layer2S6BlindSpotPostureInput,
    Layer2S7DelegationPostureInput,
    Layer2S8ValuePostureInput,
)
from polisyos.runtime.quality.confidence_ledger import (
    ConfidenceLedgerCheck,
    ConfidenceLedgerError,
    ConfidenceLedgerSession,
    ConfidenceRiskBudgetScope,
    OwnerCertificateEvidence,
    OwnerCertificateVerification,
    PredictableClaimSpec,
    project_n9_promotion_certificate,
    recompute_confidence_owner_evidence_hash,
    recompute_confidence_owner_projection_hash,
    validate_confidence_ledger_receipt,
)
from polisyos.runtime.quality.credal_reference import (
    CREDAL_REFERENCE_LEGACY_SCHEMA_VERSION,
    CREDAL_REFERENCE_SCHEMA_VERSION,
    AdmissibleCompletion,
    CredalReference,
    CredalReferenceCatalogSourceProfile,
    CredalReferenceEdge,
    _component_versions,
    _data_forge_catalog_source_profile_content_hash,
    _reference_hash,
    replace_reference_edge,
)
from polisyos.runtime.quality.data_forge_binding import (
    FabricMeasurementRootBindingError,
    MeasurementRootProducer,
    build_fabric_measurement_requirement,
    resolve_measurement_root_evidence,
    source_requirement_for_catalog_binding,
)
from polisyos.runtime.quality.generation_cycle import (
    CandidateSummary,
    PromotionPortObservation,
    ValueCalibrationReceipt,
    ValueGateReceipt,
    ValueTransportReceipt,
    _apply_promotion_to_summaries,
)
from polisyos.runtime.quality.grounding_bind import (
    GroundingAdmissionStrangleReceipt,
    GroundingBindGate,
    GroundingDecisionCertificate,
    GroundingRiskLedger,
    recompute_grounding_decision_content_hash,
)
from polisyos.runtime.quality.grounding_relation import GroundingRelationEngine
from polisyos.runtime.quality.grounding_risk import GroundingRunAdmission
from polisyos.runtime.quality.open_world_risk import (
    OpenWorldRiskPromotionGate,
    PromotionRuntime,
)
from polisyos.runtime.quality.promotion_sequence import (
    CanonicalN9PromotionPort,
    CanonicalPromotionInput,
    CanonicalPromotionReceipt,
    LegacyPromotionStrangleReceipt,
    N9DesignProblemBinding,
    PromotionCertificateOffer,
    _gate_outcome_hash,
    recompute_authority_trace_hash,
    run_canonical_promotion_sequence,
    validate_canonical_promotion_receipt,
)
from polisyos.runtime.quality.substrate_registry import (
    SubstrateCoverage,
    SubstrateLayer,
    SubstrateRegistration,
    SubstrateRegistryError,
    build_substrate_registry,
    build_substrate_registry_from_existing_catalogs,
    default_substrate_catalog_paths,
    load_l5_catalog_authority,
    load_substrate_registry,
    persist_measurement_root_substrate_registry,
    persist_substrate_registry,
)
from polisyos.runtime.quality.workspace.loop import load_workspace_fixture_manifest

REPO_ROOT = Path(__file__).resolve().parents[4]


def _canonical_loaded_deployment_identity() -> str:
    observation = confidence_ledger_module.capture_loaded_deployment_identity()
    assert observation.status == "established", observation.reason_code
    assert observation.deployment_identity is not None
    return observation.deployment_identity


_CP_SAT_GUIDANCE = (
    "CP-SAT proof dependency is unavailable; install it with "
    "`uv sync --frozen --extra test --extra solvers`"
)


def _cp_sat_prerequisite_issue() -> str | None:
    """Return actionable setup guidance when OR-Tools CP-SAT is absent."""

    try:
        importlib.import_module("ortools.sat.python.cp_model")
    except ImportError:
        return _CP_SAT_GUIDANCE
    return None


_CP_SAT_PREREQUISITE_ISSUE = _cp_sat_prerequisite_issue()
_requires_cp_sat = pytest.mark.skipif(
    _CP_SAT_PREREQUISITE_ISSUE is not None,
    reason=_CP_SAT_PREREQUISITE_ISSUE or _CP_SAT_GUIDANCE,
)


def test_solver_prerequisite_is_declared_not_ambient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every positive CP-SAT test names its optional proof dependency."""

    expected_names = {
        "test_selected_catalog_kref_replays_through_effect_bridge_to_cg2_consumer",
        "test_paged_effect_bridge_resolves_missing_page_then_recovers_before_authority_gate",
        "test_paged_effect_bridge_carries_synthetic_ancestry_as_blocked_outcome",
        "test_effect_obligation_inline_v1_and_v2_sources_replay_with_exact_history",
        "test_paged_effect_obligation_preserves_synthetic_ancestry_and_blocks_authority",
        "test_effect_exact_or_bounded_entailment_satisfies_without_minting",
        "test_production_n9_port_persists_effect_but_refuses_contract_only_cg2",
        "test_verification_n9_port_replays_effect_but_refuses_contract_only_cg2",
        "test_promotion_history_remains_readable_after_exact_v3_to_v6_reissue",
    }
    declared_names = {
        name
        for name, test in globals().items()
        if name.startswith("test_")
        and any(
            mark.name == "skipif" and "--extra solvers" in str(mark.kwargs.get("reason", ""))
            for mark in getattr(test, "pytestmark", ())
        )
    }

    assert declared_names == expected_names
    declared_node_count = 0
    for name in declared_names:
        parametrizations = tuple(
            mark
            for mark in getattr(globals()[name], "pytestmark", ())
            if mark.name == "parametrize"
        )
        declared_node_count += len(parametrizations[0].args[1]) if parametrizations else 1
    assert declared_node_count == 10

    def _missing_cp_sat(name: str, package: str | None = None) -> object:
        del package
        if name == "ortools.sat.python.cp_model":
            raise ModuleNotFoundError(name)
        raise AssertionError(f"unexpected import: {name}")

    monkeypatch.setattr("importlib.import_module", _missing_cp_sat)
    issue = _cp_sat_prerequisite_issue()
    assert issue is not None
    assert "CP-SAT" in issue
    assert "--extra solvers" in issue


def test_solver_prerequisite_skips_an_actual_node_when_extra_is_absent(
    tmp_path: Path,
) -> None:
    """Prove the real collection path reports the missing solver extra."""

    plugin_path = tmp_path / "missing_cp_sat.py"
    plugin_path.write_text(
        """\
import importlib

_real_import_module = importlib.import_module


def _without_cp_sat(name, package=None):
    if name == "ortools.sat.python.cp_model":
        raise ModuleNotFoundError(name)
    return _real_import_module(name, package)


importlib.import_module = _without_cp_sat
""",
        encoding="utf-8",
    )
    environment = os.environ.copy()
    environment["PYTHONPATH"] = os.pathsep.join(
        value
        for value in (str(tmp_path), str(REPO_ROOT), environment.get("PYTHONPATH", ""))
        if value
    )
    environment["PYTEST_PLUGINS"] = ",".join(
        value for value in (environment.get("PYTEST_PLUGINS", ""), "missing_cp_sat") if value
    )
    node_id = (
        "tests/unit/runtime/quality/test_promotion_sequence.py::"
        "test_verification_n9_port_replays_effect_but_refuses_contract_only_cg2"
    )
    timeout_seconds = 120.0
    try:
        result = subprocess.run(  # noqa: S603 - local pytest probe plugin.
            [
                sys.executable,
                "-m",
                "pytest",
                "-o",
                "addopts=",
                "-p",
                "no:cacheprovider",
                node_id,
                "-q",
                "-rs",
            ],
            cwd=REPO_ROOT,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as error:
        pytest.fail(
            "actual CP-SAT prerequisite collection exceeded "
            f"{timeout_seconds:g}s; stdout={error.stdout!r}; stderr={error.stderr!r}",
            pytrace=False,
        )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[0].startswith("s")
    assert "CP-SAT proof dependency is unavailable" in result.stdout
    assert "--extra solvers" in result.stdout


_ROUND1_V5_V2_RECEIPT_ZLIB_B64 = (
    "eNrtfXmPXMeR51d56PljbSy7mffRWgPj8XoE78iSIAn2zgrEQ57NGtbRroOHZX73jch8Z3VVsyWSsqhpYcbsei9fnnH8IjIy8oeL"
    "XXieVq59mba7xWZ9cX1xu1kuwpvN7qr+0ca0W9ys2+B26Wrp3qQtb2/eXK1te7vdrDZ7+Ojqpbx4crF5tU5bfPhfKexLVT+8R+XH"
    "tV295NBGVxwe+2VatX6xjov1DbZ09GYRoTGoJivtaXI5KZOFoNFxRnXyytnMtKAW6uw/CZv1Pq337XO3ew4f7547JtU1Z8FnzYgk"
    "8I9KPCvJfaAsWi4Scd4bpkTwBkqZZCmJGooZkpwP3mqaoYHVJqZlu7tNod2mfHG9PiyXY7Pnp2h7WO8Xq3Q1H9rVPu32Vy/pxdsn"
    "F8HB+KPbp3Z3WK3c9g3OxPiwTML4c42jPT1K9p7/YcVvwhKaXMf0+uKaPLm4SbCADpeuDc/dep2WuCKiLmyd9tdvYPSbbYLyV+zJ"
    "xcvNooWxLVbQWXxEoZLt5lCWuN3t3f6ww/EctlscwEu3hPHNimwO25CwyE1u82KbXrnlclYiLna3m92iUieOPW5etR7fzivqO2Xl"
    "k6P2rvfbQ4KuuuUhjX2qP7fJxTcX/cuYwgJXtL3Zuoi9er64eT68LYQw0Nh7/jfU6peb8AII6eL6+2fQ87TdL/Iixda/wcW/zm65"
    "g87nLdAAtL5Nu+S2ATuFfWvLigylljA1w5QMT/92cFsHZLlOreu4/GK9WSeow0WkYbdduGWdrLr4wyStN3sY9t8OsDCxECKQd9qm"
    "1251u0wjZ7wdpyikxe3+fjHS88iU2pAQr2odN0j3XUXIM0/ewR0JP6vVINfiEi1WhyW+36yXuLi7tASBBHO6Svvnm9jmv61LNYed"
    "W14t1hlGtA7As4t4BSNfR7eN/4rtdsXr51j/fuuQWL9/57ewkosIFAhLGY6m9HazgJXsJ2xzgPmEFsqUbdMtru9677pVWuBsQ0Gg"
    "99cXZXmBDa+/p1cEGjjc3k5+hc1mC6sOo0ZKuniVltkBQzygI24HgugW33U0OD4YC6fX0JM18CawPzS82e4rQQDN+G4NgQNvU135"
    "8sfFYb3Yo8SDpXIwdYddGeR+gb2uL59clMegSm4vrmEc/W9Yvv3idllKlserBdDIBmjJ3aReGK/c6zvPBvXW5iVMCMoDEAfuAOu4"
    "XezfdCyMHbosLV0/fdr38tVmu4xtlftAfTCbc4YX7/kfUurtJqAAZ4Qp+Dlf7om07GUAku5mCSNskV9af4g3CSZn14/21SLuob7v"
    "CVDAW5w7t97h0szYsK81Ag8HnPITAy1s9Wq1rQx1osBpDfQBpmTa5x2sejfnw+N+gaYlhyH1lF1manzfSYFhwEcMkNY3IApHEuzl"
    "W7t3W5xfpI7KCMvFatEtDnSrcMfbOc2fmuhb4B+oNoM+Aoi0bzuC3/gd8jLAgbav4Q4LzemOknH0hzVShQOOfdMOUqHvFDSGkr4F"
    "Geq2bRHS8PwH6OsCWBmew4T0vf9Frf7H0asIISrHIKsU+YGjCw400kg8/rBY4sy+aOuIoRetT7mgiA84xGn1Lu8LKXyo2k8uZy8c"
    "JgiqRzWdYAkFqz1IQ99bR6ecxweder5hpVTrVcjRSR0c5Vl4cxbJHhfMmUZrbUo+OhIzoS4HxQOl0kbOvFFaqhiMI0kTYmIqRkbt"
    "Hy7sokDD+uRlgXi74UWbloubBTDhFBZs07LXuABtiswoALN1+82qHxSpv1wmiTkrFBgRLLICz29oe2IW6sOWGx6lDZ4qI2OKof/g"
    "tOVyVJgKbYOlBibGeeJEsj5ElSTjJqRohYNZIp5Lq3Mkicau8vT6to7so7UC5FyRT9srtRfw6JoHzqJSiVDJTBJyVvKoE0dFdbKW"
    "c6q0IkoS44MxCTqouI06UEegP9nmZBlYaZrbMKu6o2GUehdfsE62Xy7RxvmCDz9ROHyhxi4QCTQEFKesgXYiUSEYRaWmNrIkjVCa"
    "U5kST46CfZid4k4YEhIaldJwrP2vf/6mrx5kDHLkDgzXtmoE/KsjoQLKzhPRswnIxaI/XDyM9E5QbgfP2gRgocdk38Ow2//48qt/"
    "a7/6+o/f/P67r765vt4DfILPFyCXUBWVqall/vrVN1/87/bbL7767kypL/74f9s/ffndH7/5yx+//O5PX33Z/vn3X8+KFiFbSsP8"
    "tF9/9cWf/vCfpcKx5G652V/fLDceYHT50g3lp+0fl3g2DrBK8lTX/J3Du0bZAwbmqijdhwz1zhcPHvb8yx83BXe/vW86pqWLum+n"
    "Fl1nrg2UNViESJm9WTyIR5QVYN/sOzdOEaNvYb63G4+YfAdqYJn2WBQ/RCC03OxAxmw8iFTX2w9gUq4AdSz8YomAu5ZB7FucBCBT"
    "q04pz5a8XSqUUbvFDsRUQFttvWkPa8CCiHtBfgFqB6G6bN3rBYIqoGYY92YLM36D3yBsW6aXxTnRwbdX8ElBWajzcYoLelrAAKCe"
    "NLa2R1qC+tZHA8Cnswc/TH5XjjwzxBHA90+GuQW75HYDFmMz+7RZ7Joy2ZfjNL1EtBqKfp6V7YAlrvPbJ3e7dGp67+lPXxx7MPli"
    "2npfBMdbjSyw4ZLbr1CfpJwRW5/syunJvrc7+MnT8gl2aPyqebXYP2/2z1OdpgbYoanL3HQrO+1xgcrXFwVLD/QAD+5KGaSmmdYH"
    "CwCwKPbz5JDuIa17RtX1tCPmXbPfNK7p62j+isjtzwjcvim4rano69TAzo7kZGfv45F7ett/dtTfsZLmC9X09Ux7139YRjwXoSf7"
    "d4rr7+nX//nuD583YbvZ7S4B5gILTb5Eavn2998ddaizmYc6a4nDeuf2LXoJ2wVA8fWbYhCd6uD9Iuierq43TV+66amrwc/g1wps"
    "t10z1tvATL8EcXqH7043nXr/YP+oSuu4CIPceluE9WL3AlYbdP+2etiXe9fJhM5/gD4RQqFN+H7RgY2wWd1u1ql4GOsn33yH2H4H"
    "4jGWDwhhHSgef46+28GehUmHfw+rwUGLi4XG6h6RePd9UUI48XebXW2Ahzfbo6bpvGn6UZpGK/Sf0iwuA1rz683LtPyndKFae/+M"
    "pvdvbgEix9VHbhsYY7/Zu7KhM9Sq0YG2f75YD4xRAdGaonW26jcd5s7wV50nvBYC6FX4tuO4mUN84teZSsk2u9Vi+eaEsJzaMyh1"
    "i0ipEn+C9MuUTeH+II6mTqV+al6kEy39o1b6j6GK6s0vaPHimpEfY90NVnbepvT3EWGOagUUd+zm57q4BnqYuUvwwq3D88LvM0/y"
    "uCl0tnwFqd2eRRo2eWpztdTEHXGijuuTQzq2AjrEfd3P1az+09Z1oIr67GWkORslqcuWxCxZDsZlDoYtl9GTFGXggigtQmbGiJCc"
    "UYlJ4atfrN+KqRNZkHVtezpRXT/GWUAP3zaNn99xTHbbOGO/53tkP6fjoLfZ25XbI43VHkBvl2ky6mfFT47bzHG0WOrve5wuUmTq"
    "JNFMJh8Tqw33X50c2vEXQVsYTbZZWcJ9MNTghnKijiRjJIE5MC4q7xL1RDHvpy3c51i6W+ihln7f/fMI4IRLq8VNhk08hHH65g3f"
    "fX+mgQeXbPeHujl4XBzl5wrxF4jCYtmA2Ng/d+s2g8QcrMpxs6bfRxq4F3fRcWOz7PNA1aW1uuWDkHoQPuGGw+qu4ybn0eTtR33v"
    "/A3TtjnsQQekujP3/bB6w9bMJYYGgI29+Htd4H7vfPLg1kHZIrsn2qT8Ll26dPBjc1NMXlD8l6OVjlj1xRq4Hf2QZXc4oq3acTXy"
    "+0M8tmi/X4Hw68MOQG/VLYPKfj/WAXz8fXX+/iLcgG7XbnK3rXZJ1CXwC/rhVAu4HmDv7hboDuZ/f9hWewWt2eVyfHRR902yWyxH"
    "Yx6E0mFb7e6jFyCaDlvXGf/zHRt1/fRpfV+szJsb0OOVnsrinf5gUqzowVsXsGCGehZnW+mLlZ6uy2b4EjADmuzhZK9qoR4aQFEM"
    "bIGpAch0ovhQCHu0PKAB2I6MGYE01rvpthgQ6naBDkfEYIcVQqHNq95kgUdQ3WKNLjtk/8Nt7+bEt/x0xcPn1VYffhaGQILsbPi+"
    "/bJXd+I5rnK3Y4a7gFB1vLntujAN7dm9gUGu2vhmDfgs7Hr5MUY/jMjmBreWtqnurd15P9k0HAJ8Lr5VTSGyJoPZh36KphdqzdKt"
    "09XFfAsPUKpbIu0BUEVS1i3A5Z6UJqQ8eToIyW4VNazi+HqyQ9JuFzfP90Xrbhevp8XrC4wsOQC5jFs+OESQvLOi9dGpslNSqp3o"
    "dmYmXQhLgCJV590gOyKuuV1Ux8ewHbvdoEjvZNIQglSWsoax9Bu9tU34YtrULGpoKFHYcFrOvQTmLj4dF0YX5i0olZfF2Tx0uWsy"
    "vU5beJKKW6wrBmtX9pnqvHb9XxUz54eLkT46/TYtC/I3vLi7efx20u7mdqaeQJVAzQM2nEamAX27ajv0tI9BWcURPNJk92aIhXqR"
    "YB1Wt6jdrqvNVYTcq+foKwEeuIH3+HDbJheew6PNokTAIGPu9x1HBeSxrVvDUCh2soiVXnbhgt1UfX60Q94LrnullWr7Yn102FFE"
    "2FFl1XaYTEJHqgXvDEpCXxLzHSHX5f/+35Q04yGVgnVa8XF8x6cwd5vtdC0wJm6YjXUqaGwCZ0dxV+a7iwDs/+6jIGvI4FBi/Kya"
    "txn9bd9f9L7btgMbbe8zBoKeRWteFHJ40yIGO+yG7yc4KgLA3LxZdY7xbhqHvhaLfY+4bb0AEBbaDtyVqMBBkfbMjGx8WA4Qv1+N"
    "nxim+mx0kLUvFsUj3SnZVfUs3wnbG7l2mI6Jl631oFmHIJqCtCqH9DESc5k0bhn3sPdehTYojkFlndYIuinCqOkbuyyNNX3XrwqG"
    "MW3l1InMrw8qI7Zztkf2McA+pchlx6sD5fy9yj/ke5A78bCcfdM/Q56rMZa7ADVvF5sTHw37JCXQF8nxsB7Q+IkODQUrLE77TYtB"
    "jHV3fihV3wxhIQjOE84k8DuiLxj/tHT/+kMLEuRcxBG9coGfMHHoKWqPJ3J3R9GMJXCkjIxtHQu/W8bOv+wWfZxLtCCWwH/rtOtD"
    "Wm63i3VY3M7CgNAjBYy1n8KnslOT6sbQ7eQFdBxjz6YQrodWgybr3wAYwei/stQDHewQqsGjIh2qpP2v2tR6AyywKsGIIDon39Z9"
    "8CJe0HhqXyVsqT2pvCbYZnxYJ6afZdcJrgF7VClTyGPQ8c9+JMP+cDGYjlBT2QE9zcCmGVe7KR1rOja9uniU8r90Kf+230wu2z7r"
    "l5sw3QGyV2Pfdggg1qGLMlo6xKbj6pawQ5jnVQ/2KtY4HsoQnXgxRSR3huTiy8VuA/QxGdLb3t1RrCpY2YKea5jvmdV6dvzJhIMA"
    "EeZF9VWXKvoHwDNrC3YlMC+6Ry6HYT+bx3gBZwzR6mX7vIag3ZT4gjrZxRcwmrzT4yVdbJpoRx07hOxWuX0jLodHl1WiX8OzbtKu"
    "D+5ytVuly0q6lxjhfdkfK4BlqDpxk0v83+awH8yysRNHDgjHQjDOUhVyEPA/WuUYOIN/qMs+82wdU44nHokkytqYvRWMEZsyTyTL"
    "+ZmOUwHqg3SvivWiD1OeGI11FYGzO3IZON75XYeyL+6NSyg0gU28We8dxorfDL25edO+covdbLNgB1/tusDZ3lVfl6b61etSIP/u"
    "CiPHcIVmwvKqr+zq636Nvho6UfexC5vswapCGQkmJpi4X9pmsb497JsSp9gM7uq6vZ9eA3M00Jll3KF97BcRWOdqysoTNI/7m90u"
    "Tme4pxUebgiDuxDGAxq1e7qbTVtvU1b786ZDBlUITkvNR987w/52cGjRjKKh7XkEi7QD67R3C/zL2OLTYYnuNnzaNe2ykNZZFQwT"
    "WnBnPWFUmOxdZpYwQxLjzAkTrNQyCO+pUN7KKGgwSRXv22KNhxNCFxB2ph0vnOYSPjbUkeiCyopZH1ymRmlvaaCM8mCtopxr4IyY"
    "nKfeaM8EtYH5IdS68nyn0jvzewXrX8htutve96rQaT9akgVxibIYNQbfWaYNVzpELpMniQJ3piAdYVpbBYMmVjvJrHIhKM+cvzja"
    "0u85o+ybTfli3YHr9+CLY8q4c6LlL9jA59DkN12g+IQ5vjQdauiCyCd84XYN6KkGuxwHT9EpjvhgUdO/Dtbq1vihjBUlV0DnmjqZ"
    "tdBJJkZ8Vhz4TUvLFVChjEEnZqIknBNgAGs1DTx7bTRlnxZjEU0t9Um46CIHjQfDDlxrogMhXDuajWbRZyKpzTBemrlSCWZDxCSZ"
    "zvocY3UBSzPGmsKdfwpz/WXKWU+aoT/jI4x+w3iybskaXLLG3WxTuo/R3jtm/1eiw7rgtwcympCKUuE5iSy5LE20INWpdIoSq2LM"
    "IcioqaKawEPQYoIFIDhttUhKCR0/LUbTOXJlo5KcWOeAmTJnyYBKtsbbRKOQhhFiaczQpogwL4HExBkJWmujzDlGA+vPrebQ7hSO"
    "/vEsV3wxe0DHYGw9vWu0Pe2NNjED6wj2dlf/tetc+x3jfS66WM1aoBni3fbPAdPe1GjOW7QYd0XToWEByu2zBj4ECIxbOBjVBxZs"
    "M7OFy84JAMnf4NjS78aOdDukvz3JtT/ZmPh1sGlPMQ/lU2oT58AjJGaWpfI0mWxy1sl7o6TKhidjolLGSc6BnrmQLANBBxs1gfef"
    "Fp9KY5mXFtRfBlHjJaYDUBK4M3AeqafwCHBlopSCmccBZArCVIK+BdCIwZNzfBo2h9tljVOYKEXZTp6PDFpmCbp3yGBfL6qnYwie"
    "Ovn2pynLb+uZaHjwNajBr3wXKbdZX008Vf1R9Ak/d/u6xRuxvrku7Ftx6ZeyOVtp04+16QIpep4ObrsFcQT24H5T6gKWHmi4Womf"
    "NV0/LndgPkIVYAMjYQ9ioUEv6U+3D09P6i+Lcaek8kDetcyKkBVNBC1FGgT1kZpAnaHEi8Cl9M74QFQgRnCbolYSaJ4rGo2hjH9a"
    "vMtlhu5zAKdGg4jSMNQcCGMmJ+2BT6PQJILhGAXReMrLpWy8BkvHexBhip3j3e5gw9x/8qLFQ9qL5eroIMN7Mu/n/3n5H81YM3pD"
    "0L/f9Fvdo069ryCyxWFd4lI/a/7wOWsw8KfpWWOIPC/BqmvUw5Xv5oeim3Eqft2MNazvg21EoFkdJI1EWJYBtQGhR8aDcmAKMsa9"
    "4lJzbzKjAvRhpCoRMKrQPyGcUOnTYqtsAaMbz8ASVAaAKvVSOUW448EDL4EVTHlKnGSAAkYChBUChhtsJl6JLPg5tppT24y9MD63"
    "nMztA/nqcacPaDfOQ+I6QNqeONs86wFunrQnQg8HrvzD5//ezBLNFJMSObD/6hK/qvw4wODi8nSgyNaXY+RiA2Nd3Z5EsOdPU/86"
    "IOodyngoY2pNMxNcZ0+Y884BZvOGOQOCHhg24/FdJWC+bA7SyqRoBpPSE5mizwFY7VNjTAcySIDaA7zKBFjJoOWZS9KFmAXJlkiv"
    "gF2NpFyYIEAiUesFi6DZgT/P2pTTUwpHPpz5q4EbMRpyfuypngydrhiWeShSvXOK4qr3g548YHHH0zPpJqDLNSLE7oTwCCyvm7Gq"
    "plYFHJkxhw+ew+rPYLrFqunSkzU4BDCHkVHxsFhJJ1E69llToraauEkVjxb+RpWKy4lzM1Gmgx4+zdtDpy5Lnde9GSZBlOJWVHYA"
    "a5SllDkG5E2ZItp4EM2a55yJSIBwgk/JRgLwRlEBRA6C+Fg0PGDlpzt8J9KPIE1uDzWm7SIvXmO2FJyRyQr1WUmOK+ui+CbeiTLR"
    "uHHthgBbDH10IaRuabtd1npGaDyz8+TufudmjPC+50jOx5vpt5+gyD1i7AfKWzAZstdBKOqcgpkATG2VZJGjF1lxbgwBwCOD9Yxh"
    "EcVi8D4CCuJJuaw+LXlrRfbBmxiM8JElxT1XSlnFlJfEWgo0IoUNQDOaasJk5iwkpUDwwqTAZ+fk7Tyk4R2bUR/JN1DycQG6AbO+"
    "k3ZXfx679c1ms/+6Cx646qII2gwEBfS1704s3Osd+MPvv730Dn1yzVG1TR+U0KTXwMG7J40/7JsvzShL0T3wBuDRsIP+tENYl10m"
    "xQbDGSqaOnQuAzBovrSfNcXj/xWmU/s2TUT/gO4GS6iLjsMFaQYubdD39+s2feak91C2Nwj5Fdg+RAHSoMpq5ZXxADFoiAR3lAhw"
    "KHd4JsMDJ2RmtHMODAcHLFHS3XxCbG/AwvNSO+uCDhodgYxamTMLOSSmYezeRtAXwijBnUsOEFmQIXEpqRLBnmP7klPsXfz+S0NW"
    "2OmPAalq50FUbIAa28N6iMH/GaBV1Fwo4UHdCxkTVZRIC/QmlPMc1LyS0uWUNUmCESBix3wUmTmJyoB4px8ErbrVvoup7iYePIJW"
    "3anWGpIV2xLMFFKJCf10QNV7z/GnCKq6NX8wmqIgM6PVJGPEgZMM1ilFl7IUJAD21C5IB1a+oYQEmMaIdl4kEaw6FbS1n1joQfA2"
    "yJyCliBeKW4zOSMEVRH+UtGBghEcALe0QihA2EAaFoQsJZwJ6HY861bCqOjVkDB1KmBnx/8+SOhb2QVl/cZoTcN79UV5+K36N2zr"
    "W2jq6xom+yfcyZiFwqk+OripPJnidXPn4OHp0IP5scIThwaPjwTeiX2fHen7lTiOjtf+oaznvfMxOG8BukuaJGU28AgoHtgvkRgY"
    "EZEBkkmJMcM4UTyr4OEF5TYK8YmxXmRUQm0mMQOgXPBEFDPW+WSJMBIkT1Y5cbRxmMnZMcIxRAhYMUmNR/vPbpT87bBAM3JxWD1o"
    "n/PHcR2m6bnq3ai7q6NcyVczrD+Lqds0LxebZQmim/QQEclA/5f9uddmTHSMmyhdMt5fb+DpfMkeyi4KGCAwJwKRStIskgC6cDSI"
    "CIIbVFdOQhGumM7chhh5UCZqowMRlAG9m0+LXViiEnQR95ajHcDA0EmMW5o90/AKRo5MkoKTCrgneeAS+FcBygku+iDOsct6s125"
    "7gTUREnp4VDS7KzuR1JWLbR37mzbVFXppuvV5ARxt9nY667jY2u1nrJxclqH3TmPPD9yfHSq+Pjk8Eyh/Tq4cUoRD+XF5IGnGLEC"
    "cJOiTGhFjGQRt7yNQZ8bWOLEc00108pZDVgygTGrIwHOCvwT2+PXImiXvQe2A97DbQwio4jAkaCQszPJ6+CzYDIQnY22nGQTs/AC"
    "FDeJTJ1VXZhtC1NgFqw0OyixIe387Sz5k7sFvRbKafHiQ+uuF/gJe5InaGfa8IQSjrRb4ban4ymupp5LR/2F57FXyJuf1Ri7Ie6t"
    "pCoByxE1XCwG5BBKMwyohgXA42Ki4sD6+n66PhzmqD26RuKXphfnK/5AXgTbVTkenFDMWcc1nscAWKWBCU0w0iuCh4ccgEYFSDPJ"
    "FCUDbmIRzGLq8icW0yojyBUqARFTD0zJaUzRgl7khHMVMFERB1M+cTBgmQEzNSlruIBvsoQBp7P+8N4JNtGJx2eeP6I6NDXkbdd2"
    "p3yHmz7uPaeB2/zfdg8ve6Ouqke/wd39TkeeVoQnDmjfOYB9fGZ6fjz6+PjzsbVnjnTn4xGRCbMPXteHwl+mnZc5AuVLS5k2iZJI"
    "jAMtI2RQlgJ3h+xFYNRwydETDqVAW+WsswyfGJtbQzxVTFlBs8sAIqhWCfQs98DVgWqtY05gTTIhnE3MU5OZ15k5DHqiIT/Y/42B"
    "nezEucT32/IqkaL7pwe8qAYP9KbZacThSOywXYUJW/udpstyCvvJGJv+pOmPxl6OE9rUADJgy0u8NgtZoXjA+zj2ooj7xvuY9fEs"
    "8cfeYBrSMQ6q/udisWFe2um8/Bh9SgG2ReA0FUHTgKrRRkVLI9CcBP2ilUgUCJ6A4vEqGC2oFzkbZzOF3zp9aqccqSUaLE2GrXjG"
    "MgBXB1wHGFbnwJOzEf3kCmSKBAUqA6cJJErUCkCFp7/4w1hXAylO8jWPZDmLMf98qGxydqRO5XhyqyTdLhkrE3Zi1+9YDc8/qwAW"
    "DEgAtIvd87TrNfZliU1ZH+WOPrfjO0j+HISgUujkUoZ1ssaHQGMEOU+AFolnhABZZpGdStZ7KMwCsYQkITQr1xT+4g6NfRj58M7F"
    "/5eHr9qPUcXvvyCfUsQf9NxRaSXYsiq6ZIiwgDJADhBNNHSE2cjBGJYcBIUNTmnjuHe4O5+Fc+6/jYQY3MKFpvCepZ9JQLhkY4iO"
    "CS4cpyC1ZcqOJ+Nz9ioSxY2WPCVhgg42cBJsBkvRG4rR4Tbp/84C4sGL9mPyJLz/enxKJ2AUUZnQxHkCMQemSCLGUqqM09qDecJj"
    "lIYww5W0nHk8xw3WCldJOzBlfM1sNA9lqDnS55ECXYxAd/fg+IieyZ5eKutPh57LUvIYe/phYk8fo08+RvRJuYzrZSo5H7/+TenK"
    "5IziPxoMI8SrGEuijuHu1N82/+t3TRled4dN7BI+N7PjVc00lVvzP5shq3OzQ/uzPP0N+m/Ra/s/ds3vRfM7UHHbBnMtNV8z+9ur"
    "5o+Yjbqp/AP1l9lsFuvi9i1WbPMlpZP4rMsuPmvMgVTM1Onx6uIzhnHm5cbt4d02NZjZbuneXFY1+PbJxd2VqFLyznqgVLks7/pF"
    "SZF5ETTYMJpYmQGtZIG7iJQaL0FyahqDFZlwLbglkfKkAkfEw6gDwUUuTrX+PLnu8spJ2wnT/F4PiJGYrJlkTEcDHcBTvpL7ZAEX"
    "ah2FFCGKFBjVRjjQD/CHMNZS5q0MMYjzzc6vho3ecOlpMJjK2vGgYUxM6JCkIsYnTx2FcqCDLNQbBJGEGKqZMJrm4N3JZnpFeDzA"
    "7iqFPmBRGS48iZEbxTReLCBADwVnElC95zrTnJjnIUFrzLsQE5iS2nkYITXayJNNP/Q++F7tnwg0pBezlFs9ApkmfZtdRzlNmDfT"
    "iaPTYZtuN0WU9Hsfba9Fhz5d1rtdL8cy18NeUgbNF2myQiaY+6REtFI70KGZu2wUp1Y4AAIwhxlmMwuaUlAsC60T05jqperK2SXH"
    "7U/d7HmXO2U+H4ft7WZ3PH2D66v2pN70UR3cfbD0NZTPAEloApGHZoGg0XEg8uSVs5lpUYyiWs3ZBGmcBZ/x8gPi8eJDnhWwEGCc"
    "aLlIxHlvmBIgPPH4fLKURA3FDAHQE7wFAu8vPp6myO0vLB0ebMd0pD8tfeCTnk6PKukXo6ulm5mad7Fmxu9ca/FnkGG1qe7Wjvm1"
    "txbsVIBqmRCdStYd72TIXDNllbKO48WnzgGU1V5gWFKiwoYEKBaAA7SHt+l1cgPz/Z0WGpf4rh8OF5kK6L3CU+IsR4CJmGTfKOUF"
    "WNYxe2K5TAF0oiE56UCSBWEDSEUYZgQ5anE2Gi+iIACKqcY7QhgJ1IMxS6IVKQIKBqHMogYSgTIOBBaQIws6ggjVSfpIUO4WKVuE"
    "+UcX8ZOmPrRY/7ll+VF7s+FIMHqY4i5FpDKgJQdWUUAejUy4GIOBBlMw1sgIwiHi+R1jgqWApVzk1Q2Al8Ft35xL82OEkGgJ2QBr"
    "kKGZZIFsDBgpygWtMc2NNoYR6ozgnhKePEM3J2GROk86Ji7ZZc+KIyB+YrVF2orGMaezcprQUPYphLXROhsTARSdJLNSyOzB1IPV"
    "ZzzbKNnF9Jb4IefrO42UESjXVXynITL5YLjy6QEmy1375z2hdwHHdyjvw1oieHFQCof5dVnlNEA1ZWsOkNLxlJcl5293VmD2KZiM"
    "mARzSCM6vFiMPo3eVl3jLRP12sFiRKxrwmH8Td/2Zih6M1ZY4QXS1uwY53gxTD3ZsJvGXPTv+uiochZ8nPThnpky9WM3u4MORwSL"
    "Z2IyHg6hnDgFosFE5pRAItacm4gXmTAO0pEnYyNwBrBLFlCKWgpCIL3DzjsmzHuMuFMkedbIO2syfnx6fG8T7pEe76HH7BUHpJaS"
    "SUB2SSSQxhaktVJKgzpIGpU3CSUPoJNKuoiJEC1me4gIGS7uXKf3ztFPSh/NwdyvNKuIHldE8C6U6QfTuq4ImhwnXVI3m02v32GG"
    "DgVJf7VKN64dzPWSEQUl8q6zjze5PMNPm/JpSU3b1LkFwx9xZEkUgV6LemxpV+OugEvg+2qGY2qWXZf0AYiucXhecbJrXBbsqtpg"
    "vbugXincdfOX6H4oCff7LrSTLpQ76qZO2knO+un1VUNLXZ7q03qeKsw85jOxQQhvFRNZKA3Y1xEQB9ESIfHMLYAAq6QX2jOQngTQ"
    "hxEZNFc647HofeIf3sad5kI/VcP5Y3kzq/hEDx9mTg8fjkf5HmpTP5q2j6bte5q2P69pkBfLblwxZXdY7jHbP0z7DgizhgweFz7q"
    "TvZCKB5cShTIxwWweh1GOaWYmM1ae04Jk54xtMSk8mAIJ0kx8jqD7fizWSofWD0WS/1sf6MhmilFCHKF8R6ewd8xSyqtATMaWAuj"
    "rnW2sH4AzTSwHfMezErnVPShbJWiqiwWVVW43W21vS6oRuTLGpqIQ8CgRrxPvhT+mD0br9r6qaL+Z2WmeuNalXxrW073jXcKTDN4"
    "PF2bdmqLTm6HHZMojPbk0w4TPu19DoZ57okznGmuRE6Oe0UCcKqA5zlLIjQFDQvSkNLAMPSeRgDeFOOcA3GTzmaoNm3xWpr9ZE82"
    "4uUJHgxMA7zDSEgcls1qF/AYgwLKBzbMIRHthAD0GQGS4q5sIHiBbDjaCP3ZTfN6l8RM4ExqBwA0Hp/5EVb8cCjo3Ut3x94C9Nkx"
    "R9Uu72uNlfe1v3M6O0txl9P6sRPTz/H3rHBp4HK92U8S8fb3ddTGp5tIpY5xwS8/PLWWQwmvoNrNq1PLBOu879bgY0qjj68tJzQO"
    "KnKxXpwYCMGEoEE6Tb2kBmQQV8okPM3mtXYwHq2lpglmjwSB3BhVlAQwEvUZtKS4wyBH1StkYi8Nh3UgUjABvaSSwCCE4Zg1CA+7"
    "e0UzJxagvYJyJsfMCAAxU/TfxzDjB8UNYgtvYgJb7PV9Jv59G9RnTPj3cAq8h/nfjR1oqtwldCdz2bBck4jobt6ablavm1NfVRQ9"
    "uSSpkyrHDNJd7jOa2+Mk1io6dh5k15G/4jzHWUqBDTg32iTjvGPKGoRV1GGoPUgElTTVRlHQqyQD/I8avfbRsEyBcwa30/kWiHNA"
    "eUIysDsJofD/IgamvTMyR7zqW3tPQuZ4OpRKY5ME+0CYxBw3VJZEYO8CMQAoCVNR+azwtDU2aQg+ysFrMC+ENNFrDlYssJcAHqQy"
    "cq0VI4yBaCt+wAegKvZgVPW+HfqVoSpUDQinioooTs/pZvWgF+/4RI8xlQZRKagBAcqjixJ0laTeglGZjCXWaqFBK+jowQogQkXM"
    "LiSoYpJhHlVS5N69mAqG5YSjwhGZ4B/BE9OJgdaREaSphcXUgoDqsA50hwK7IwI5oy/Zcu/gg9OY6sO7k0+Ap7Opf36S93mCo+5f"
    "s18KihoH9G4QNSn7QTHUB6DOuxjq1Eo9CEq9vwj6ZUApRYPOQgEs8jFIDY88TC6oDscZmP6C4NaPAbUkMXcywFhllTMBxpxATQn2"
    "DijlYSFg9IRybiUJCrqHPlAXFAAqkQ2n2YNgDJiWOimXHKg+6VOEqlOKxD5CqfeCUveJrXdDqvu+/qdDK0poEICmtKZgNwFjGUBa"
    "FqwbmU3kzkoJyjMEF2Q0iVKdc1TURcQ+uEvM3g2tDAUd7L1mJmSdJCOOZwpkb2N2KUeplMO9JU7xvIYFYyn5HFj0hCjHSJIPgFbA"
    "u8BfIBkywAIwBrnIChACtwkVoQE5lw30gXGAjFACjEdgTLzAEVOba1djoesmTvFdPfqIHn1Ejz6iRx/Ro4/o0Uf06CN69BF9MB/R"
    "o6Pk0VHy6Ch5dJQ8OkoeHSWPjpJHR8kHdpQ8mx1m+Xjukg8X//sYsPurCdhNMoN1JqxLiK+yBdSbQfFnDNY3udyDTZ2NeGsbUrMH"
    "/RmI4FF4yzng6hqwW/MftJNLabFxt32DZNb/3SUusVcDaLiCH6uUpkGv5Vwziq1yEXS57Q/T3mKmLiBGF0sWMJRss2BMHOLK1ZSV"
    "sKT99zV3WHehTH+4FBo7rG8ObosVh+dudTveIohC8tmQu2IYTolYPJLtJSkZCsgu4eH1RZ9c96KLHu2shSEByU+LI302SWXyYoGM"
    "ezFN/DJcg3iDqQUxm1p8udhtYLbHuZpmQ/Fut9jhqgx51TC8sEtptkow4Dhex+FQS1wt1jltS5QwrNoVJrWA1Yz/Si/KkfvRtTUk"
    "WhndLlgClhCmLr12SKe7LmU+tgeU82IN4r1dLlaL2oW30zDjCKi8XkyMqW4wBrpTEwg3O5V+RM1B+SCBdqnniLlQWAJuiYCKwLjM"
    "QihPARl5jrhQuyCcB0sQkBZI7xyURtuhNHWEtrqQ4E5r1rQ63QwNw78+e+0Losdzb589qck0Tx/+e+/sj33t3cKOPtF3rOz0tN3S"
    "rWvYwp1LNTHtDqqQdrwTc0wCMbmZs0RSd9kAu+c9W3anamsU+5Nyb+Z4TdRDv+qD1D9G3Pvb/w/Dkkb4"
)


@pytest.mark.parametrize("legacy_field", ["admissibility", "effective_independence"])
def test_current_input_rejects_legacy_caller_gate_predicates(legacy_field: str) -> None:
    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        _promotion_input(**{legacy_field: True})


def test_fixed_time_n8_calibration_is_ledger_refused_and_stays_shadow(
    tmp_path: Path,
) -> None:
    promotion_input = _promotion_input()
    grounding_decision = promotion_input.grounding_decision_certificate
    assert grounding_decision is not None
    assert grounding_decision.synthetic is True
    assert grounding_decision.production_promotable is False

    binding = promotion_input.design_problem_binding
    risk_scope = ConfidenceRiskBudgetScope(
        scope_owner_ref=promotion_sequence_module.PROMOTION_SEQUENCE_REF,
        authority_purpose="n9_promotion",
        owner_scope_key=f"design-problem:{binding.design_problem_id}",
        owner_projection_hash=binding.problem_content_hash,
        epoch_ref=None,
        model_ref=binding.model_spec_ref,
        rule_ref=promotion_sequence_module.CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION,
        schema_ref=binding.problem_schema_version,
    )
    canonical_scope_dir = REPO_ROOT / ".polisyos/runtime/confidence_ledger"
    scope_hex = risk_scope.scope_id.rsplit(":", 1)[-1]
    canonical_scope_files = tuple(
        canonical_scope_dir / f"{scope_hex}{suffix}"
        for suffix in (".head.json", ".append.wal", ".scope.json", ".lock")
    )
    assert all(not path.exists() for path in canonical_scope_files)

    monitored = {
        "from_repo": ConfidenceLedgerSession.from_repo.__func__.__code__,
        "build_artifact_store": confidence_ledger_module.build_artifact_store.__code__,
        "initialize": ConfidenceLedgerSession._initialize.__code__,
        "initialize_or_validate_root": (
            ConfidenceLedgerSession._initialize_or_validate_root.__code__
        ),
    }
    entries: list[str] = []
    monitoring = sys.monitoring
    tool_id = next(
        (candidate for candidate in range(6) if monitoring.get_tool(candidate) is None), None
    )
    assert tool_id is not None, "no local sys.monitoring tool slot is available"

    def record_call(code: object, _instruction_offset: int) -> None:
        for label, held_code in monitored.items():
            if code is held_code:
                entries.append(label)

    monitoring.use_tool_id(tool_id, "n8-canonical-refusal-test")
    monitoring.register_callback(tool_id, monitoring.events.PY_START, record_call)
    for code in monitored.values():
        monitoring.set_local_events(tool_id, code, monitoring.events.PY_START)
    try:
        with pytest.raises(ConfidenceLedgerError) as refused:
            ConfidenceLedgerSession.from_repo(REPO_ROOT, risk_scope=risk_scope)
    finally:
        for code in monitored.values():
            monitoring.set_local_events(tool_id, code, 0)
        monitoring.register_callback(tool_id, monitoring.events.PY_START, None)
        monitoring.free_tool_id(tool_id)
    assert entries == ["from_repo"]
    assert refused.value.code == "n6_census_issuer_not_appointed", (
        refused.value.code,
        refused.value.detail,
        {
            key: value
            for key, value in sys.__dict__.get("_polisyos_loaded_host_v1", {})
            .get("last_owner_diagnostic", {})
            .items()
            if key in {"failure", "failure_detail", "capture_failure", "owner_observation_state"}
        },
    )
    assert all(not path.exists() for path in canonical_scope_files)

    state_root = tmp_path / "verification-state"
    cas_root = tmp_path / "verification-cas"
    session = ConfidenceLedgerSession._for_verification(
        REPO_ROOT,
        risk_scope=risk_scope,
        artifact_store=FileSystemCAS(cas_root),
        state_root=state_root,
    )
    receipt = promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
        promotion_input,
        confidence_ledger_session=session,
    )

    assert receipt.promoted is False
    assert receipt.status == "shadow"
    assert receipt.promotion_lane == "contract_testing"
    assert receipt.consumer_promotable is False
    assert receipt.confidence_ledger_projection.authority_provenance == "verification"
    assert receipt.non_promotable_reason == "verification_only_replay"
    assert receipt.authority_derivation_trace is None
    assert receipt.risk_spend.total_declared_delta == 0.0
    assert receipt.risk_spend.within_budget is True
    calibration = _obligation(receipt, PromotionObligationClass.CALIBRATION)
    assert calibration.status == PromotionObligationStatus.FAILED
    assert "non_anytime_valid" in calibration.detail
    assert calibration.risk_spend is not None
    assert calibration.risk_spend.n11_confidence_ledger_ref
    check = next(
        item
        for item in session.receipt().checks
        if item.obligation_class == PromotionObligationClass.CALIBRATION
    )
    assert check.execution_status == "refused"
    assert check.refusal_code == "non_anytime_valid"
    assert check.spend_decimal == "0"
    assert receipt.confidence_ledger_receipt_id == session.receipt().receipt_id
    assert receipt.confidence_ledger_projection.ledger_receipt_id == session.receipt().receipt_id
    effect = _obligation(receipt, PromotionObligationClass.EFFECT)
    assert effect.status == PromotionObligationStatus.UNKNOWN
    assert effect.reason.value == "unknown"
    assert effect.semantic_scope == "real_semantics"
    assert _obligation(receipt, PromotionObligationClass.MEASUREMENT).status == (
        PromotionObligationStatus.SCOPE_INSUFFICIENT
    )
    assert validate_canonical_promotion_receipt(receipt) == (
        {"code": "confidence_ledger_authority_provenance_invalid"},
    )
    issues = promotion_sequence_module._validate_canonical_promotion_receipt_for_verification(
        receipt, repo_root=REPO_ROOT, confidence_ledger_session=session
    )
    assert issues == (), issues
    ledger_receipt = session.receipt()
    config_path = tmp_path / "n8-verification-restart.json"
    config_path.write_text(
        json.dumps(
            {
                "scope": risk_scope.model_dump(mode="json"),
                "state_root": str(state_root),
                "cas_root": str(cas_root),
                "receipt_id": ledger_receipt.receipt_id,
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    restart_probe = REPO_ROOT / "tests/unit/runtime/quality/confidence_ledger_n8_restart_probe.py"
    host_session = sys.__dict__.get("_polisyos_loaded_host_v1")
    assert type(host_session) is dict, "N8 restart check requires the controlled test host"
    selector = host_session.get("external_source_selector")
    wheel_directory = getattr(selector, "_wheel_directory", None)
    read_limit = getattr(selector, "_read_limit_bytes", None)
    assert isinstance(wheel_directory, Path) and wheel_directory.is_dir()
    assert type(read_limit) is int and read_limit > 0
    restarted = subprocess.run(
        [
            str(REPO_ROOT / "tools/authority"),
            "--wheel-dir",
            str(wheel_directory),
            "--native-profile",
            "locked-wheel-providers",
            "--local-wheel-read-mib",
            str(read_limit // (1024 * 1024)),
            "test",
            "--noconftest",
            "--assert=plain",
            "-q",
            "-s",
            "-p",
            "tests.unit.runtime.quality.confidence_ledger_n8_restart_probe",
            "--n8-restart-config",
            str(config_path),
            f"{restart_probe}::test_reopened_n8_refusal_is_unchanged",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=240,
    )
    assert restarted.returncode == 0, restarted.stdout + restarted.stderr
    assert f"reopened-n8 {ledger_receipt.receipt_id}" in restarted.stdout.splitlines(), (
        restarted.stdout
    )


@pytest.mark.parametrize(
    ("status", "code"),
    [
        ("limited", "deployment_scope_limited"),
        ("not_established", "deployment_scope_not_established"),
    ],
)
def test_canonical_promotion_freezes_on_open_world_risk(
    status: str,
    code: str,
) -> None:
    gate = _open_world_gate(status=status, code=code)
    receipt = _run(_promotion_input(open_world_gate=gate))

    assert receipt.promoted is False
    assert f"open_world_risk:{code}" in receipt.refusal_reasons
    assert receipt.owner_projection.open_world_gate == gate


def test_canonical_promotion_freezes_on_scope_not_established() -> None:
    gate = _open_world_gate(
        status="not_established",
        code="deployment_scope_not_established",
    )
    receipt = _run(_promotion_input(open_world_gate=gate))

    assert receipt.status == "shadow"
    assert receipt.gate_outcome_hash == _gate_outcome_hash(
        receipt.obligations,
        open_world_gate=gate,
    )


def test_owner_projection_round_trips_exact_open_world_vector_identity() -> None:
    gate = _open_world_gate(
        status="not_established",
        code="deployment_scope_not_established",
    )

    receipt = _run(_promotion_input(open_world_gate=gate))
    restored = CanonicalPromotionReceipt.model_validate(receipt.model_dump(mode="json"))

    assert restored.owner_projection.open_world_gate == gate
    assert restored.gate_outcome_hash == receipt.gate_outcome_hash


def test_legacy_v3_history_is_exactly_readable_but_not_current_authority() -> None:
    from tests.unit.runtime.quality.historical_artifacts import (
        historical_generation_cycle_v1,
    )

    frozen = historical_generation_cycle_v1()
    payload = frozen["generation_cycle_run"]["promotion_port"]["receipts"][0]
    owner = payload["owner_projection"]

    parsed = promotion_sequence_module.parse_canonical_promotion_history_receipt(payload)

    assert isinstance(parsed, promotion_sequence_module._LegacyCanonicalPromotionReceiptV3)
    assert owner["projection_hash"] == gy_content_hash(
        {key: value for key, value in owner.items() if key != "projection_hash"}
    )
    with pytest.raises(ValueError):
        CanonicalPromotionReceipt.model_validate(payload)
    assert validate_canonical_promotion_receipt(payload)[0]["code"] == (
        "legacy_open_world_gate_authority_not_admitted"
    )
    hybrid = deepcopy(payload)
    hybrid["owner_projection"]["open_world_gate"] = None
    with pytest.raises(ValueError):
        promotion_sequence_module.parse_canonical_promotion_history_receipt(hybrid)


def _historical_json_bytes(value: object) -> bytes:
    """Serialize float-bearing promotion JSON independently of its DTOs."""

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _historical_corpus_artifact_content_binding(
    record: dict[str, Any],
) -> tuple[int, str] | None:
    """Return a byte-bound identity artifact record from supported custody shapes."""

    if record.get("encoding") == "identity" and record.get("roles"):
        byte_count = record.get("stored_bytes")
        digest = record.get("stored_sha256")
        decoded_bytes = record.get("decoded_bytes")
        decoded_digest = record.get("decoded_sha256")
    elif record.get("lossless_utf8_json") is False:
        byte_count = record.get("bytes")
        digest = record.get("sha256")
        decoded_bytes = record.get("decoded_bytes")
        decoded_digest = record.get("decoded_sha256")
    else:
        return None
    if (
        isinstance(byte_count, int)
        and not isinstance(byte_count, bool)
        and isinstance(decoded_bytes, int)
        and not isinstance(decoded_bytes, bool)
        and isinstance(digest, str)
        and len(digest) == 64
        and isinstance(decoded_digest, str)
        and len(decoded_digest) == 64
        and byte_count == decoded_bytes
        and digest == decoded_digest
    ):
        return byte_count, digest
    return None


def _parse_historical_corpus_json_document(
    raw: bytes,
    *,
    source_path: Path,
    output_stream_bindings: dict[Path, set[tuple[str, int, str]]],
) -> object | None:
    """Classify only a custody-bound empty process stream as a non-document."""

    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        if raw:
            raise
        digest = hashlib.sha256(raw).hexdigest()
        if any(
            role in {"stdout", "stderr"} and byte_count == 0 and expected_digest == digest
            for role, byte_count, expected_digest in output_stream_bindings.get(source_path, set())
        ):
            return None
        raise


def test_historical_corpus_classifier_rejects_marker_bearing_malformed_output() -> None:
    """Keep malformed supplied source invalid even when its output role is declared."""

    schema_prefix = "policyos.policy_design_case.layer3_gy.n9_promotion."
    raw = f'{{"schema_version":"{schema_prefix}v6",'.encode()
    assert schema_prefix.encode() in raw
    source_path = Path("synthetic/canonical-input.json")
    output_stream_bindings = {
        source_path: {
            ("stdout", len(raw), hashlib.sha256(raw).hexdigest()),
        }
    }

    with pytest.raises(json.JSONDecodeError):
        _parse_historical_corpus_json_document(
            raw,
            source_path=source_path,
            output_stream_bindings=output_stream_bindings,
        )


def test_historical_receipt_corpus_replays_without_current_authority() -> None:
    """Replay every complete tracked N9 receipt and classify comparison excerpts."""

    repository_root = REPO_ROOT.parent
    listing = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.json"],
        cwd=repository_root,
        check=True,
        capture_output=True,
    )
    tracked_json = tuple(
        sorted(Path(os.fsdecode(item)) for item in listing.stdout.split(b"\0") if item)
    )
    assert tracked_json, "the tracked JSON corpus was not enumerated"
    assert len(tracked_json) == len(set(tracked_json))

    schema_prefix = "policyos.policy_design_case.layer3_gy.n9_promotion."
    full_receipt_fields = frozenset(
        {
            "schema_version",
            "candidate_id",
            "status",
            "promoted",
            "terminal_kind",
            "obligations",
            "risk_spend",
            "computed_authority_boundary",
            "gate_outcome_hash",
        }
    )
    comparison_envelope_fields = frozenset(
        {
            "comparison_admission_manifest",
            "comparison_content_hash",
            "comparison_rule_version",
        }
    )
    comparison_excerpt_fields = frozenset(
        {
            "candidate_id",
            "status",
            "promoted",
            "terminal_kind",
            "obligations",
            "risk_spend",
            "owner_projection",
            "confidence_ledger_projection",
        }
    )
    v1_schema = promotion_sequence_module._LEGACY_PROMOTION_SEQUENCE_V1_SCHEMA_VERSION
    v3_schema = promotion_sequence_module.GY_PROMOTION_SEQUENCE_SCHEMA_VERSION
    v6_schema = promotion_sequence_module._LEGACY_PROMOTION_SEQUENCE_V6_SCHEMA_VERSION
    v8_schema = schema_prefix + "v8"
    assert v8_schema == promotion_sequence_module.CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION
    expected_marker_counts = {v1_schema: 7, v3_schema: 17, v6_schema: 17, v8_schema: 3}
    marker_counts: dict[str, int] = {}
    receipt_counts: dict[str, int] = {}
    comparison_counts = {"envelope": 0, "projection_excerpt": 0}
    complete_receipts: list[tuple[str, str, dict[str, Any]]] = []
    unclassified_markers: list[str] = []
    tracked_json_set = set(tracked_json)
    artifact_rows_by_reference: dict[str, list[tuple[Path, int, str]]] = {}
    output_refs: list[tuple[str, str, int | None, str | None]] = []
    malformed_json_paths: list[Path] = []
    parsed_json_count = 0
    for relative_path in tracked_json:
        raw = (repository_root / relative_path).read_bytes()
        try:
            document = json.loads(raw)
        except json.JSONDecodeError:
            malformed_json_paths.append(relative_path)
            continue
        parsed_json_count += 1
        pending: list[tuple[str, object]] = [("", document)]
        while pending:
            pointer, value = pending.pop()
            if isinstance(value, dict):
                original_path = value.get("original_path")
                destination = value.get("path")
                if isinstance(original_path, str) and isinstance(destination, str):
                    content_binding = _historical_corpus_artifact_content_binding(value)
                    if content_binding is not None:
                        artifact_bytes, artifact_digest = content_binding
                        artifact_ref = (
                            Path(destination),
                            artifact_bytes,
                            artifact_digest,
                        )
                        for reference in {original_path, destination}:
                            artifact_rows_by_reference.setdefault(reference, []).append(
                                artifact_ref
                            )
                is_process_receipt = (
                    isinstance(value.get("argv"), list)
                    and isinstance(value.get("exit_code"), int)
                    and not isinstance(value.get("exit_code"), bool)
                    and isinstance(value.get("cwd"), str)
                )
                for output_role in ("stdout", "stderr"):
                    output = value.get(output_role)
                    if isinstance(output, dict):
                        output_path = output.get("path")
                        output_bytes = output.get("bytes")
                        output_digest = output.get("sha256")
                        if (
                            isinstance(output_path, str)
                            and isinstance(output_bytes, int)
                            and not isinstance(output_bytes, bool)
                            and isinstance(output_digest, str)
                            and len(output_digest) == 64
                        ):
                            output_refs.append(
                                (output_role, output_path, output_bytes, output_digest)
                            )
                    elif isinstance(output, str) and is_process_receipt:
                        output_refs.append((output_role, output, None, None))
                schema = value.get("schema_version")
                if isinstance(schema, str) and schema.startswith(schema_prefix):
                    marker_counts[schema] = marker_counts.get(schema, 0) + 1
                    identity = f"{relative_path.as_posix()}#{pointer or '/'}"
                    if full_receipt_fields <= value.keys():
                        complete_receipts.append((identity, schema, value))
                        receipt_counts[schema] = receipt_counts.get(schema, 0) + 1
                    elif comparison_envelope_fields <= value.keys():
                        comparison_counts["envelope"] += 1
                    elif (
                        comparison_excerpt_fields <= value.keys()
                        and isinstance(value.get("owner_projection"), dict)
                        and "projection_hash" not in value["owner_projection"]
                    ):
                        # Comparison projections are a separate corpus. This test
                        # does not claim their compatibility or send them to the
                        # full-receipt parser.
                        comparison_counts["projection_excerpt"] += 1
                    else:
                        unclassified_markers.append(identity + f" ({schema})")
                pending.extend(
                    (
                        f"{pointer}/{str(key).replace('~', '~0').replace('/', '~1')}",
                        child,
                    )
                    for key, child in value.items()
                )
            elif isinstance(value, list):
                pending.extend((f"{pointer}/{index}", child) for index, child in enumerate(value))

    output_stream_bindings: dict[Path, set[tuple[str, int, str]]] = {}
    for role, reference, output_bytes, output_digest in output_refs:
        for (
            destination,
            artifact_bytes,
            artifact_digest,
        ) in artifact_rows_by_reference.get(reference, []):
            if destination not in tracked_json_set:
                continue
            if output_bytes is not None and output_bytes != artifact_bytes:
                continue
            if output_digest is not None and output_digest != artifact_digest:
                continue
            output_stream_bindings.setdefault(destination, set()).add(
                (role, artifact_bytes, artifact_digest)
            )

    classified_empty_streams: set[Path] = set()
    for relative_path in malformed_json_paths:
        classified = _parse_historical_corpus_json_document(
            (repository_root / relative_path).read_bytes(),
            source_path=relative_path,
            output_stream_bindings=output_stream_bindings,
        )
        assert classified is None, relative_path
        classified_empty_streams.add(relative_path)
    assert parsed_json_count + len(classified_empty_streams) == len(tracked_json)

    assert marker_counts == expected_marker_counts, (
        f"tracked N9 schema-marker denominator changed: {marker_counts}"
    )
    assert receipt_counts == {v1_schema: 7, v3_schema: 14, v6_schema: 11, v8_schema: 3}
    assert comparison_counts == {"envelope": 3, "projection_excerpt": 6}
    assert len(complete_receipts) == 35
    assert not unclassified_markers, "unclassified N9 schema-marker objects: " + "; ".join(
        sorted(unclassified_markers)
    )

    supported_full_receipt_schemas = (
        promotion_sequence_module._HISTORICAL_PROMOTION_SEQUENCE_SCHEMA_VERSIONS
        | {promotion_sequence_module.CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION}
    )
    unexpected_full_epochs = sorted(
        {
            schema
            for _, schema, _ in complete_receipts
            if schema not in supported_full_receipt_schemas
        }
    )
    assert not unexpected_full_epochs, "unclassified full N9 receipt epochs: " + ", ".join(
        unexpected_full_epochs
    )

    expected_types = {
        v1_schema: promotion_sequence_module._LegacyCanonicalPromotionReceiptV1Captured,
        v3_schema: promotion_sequence_module._LegacyCanonicalPromotionReceiptV3,
        v6_schema: promotion_sequence_module._LegacyCanonicalPromotionReceiptV6,
        v8_schema: CanonicalPromotionReceipt,
    }
    current_contract = (
        "policy-engine/architecture/policy_design_case/layer3_gy_promotion_contract.json"
    )
    assert {identity for identity, schema, _ in complete_receipts if schema == v8_schema} == {
        f"{current_contract}#/{section}"
        for section in (
            "contract_lane_anytime_refusal",
            "non_promotable_contract_stamp",
            "production_honest_shadow",
        )
    }
    v3_example: dict[str, Any] | None = None
    for identity, schema, payload in sorted(complete_receipts):
        parsed = promotion_sequence_module.parse_canonical_promotion_history_receipt(payload)
        assert type(parsed) is expected_types[schema], identity
        replayed = parsed.historical_projection()
        assert _historical_json_bytes(replayed) == _historical_json_bytes(payload), identity

        refusal_code = promotion_sequence_module._historical_promotion_non_admission_code(schema)
        if schema == v8_schema:
            assert refusal_code is None, identity
            assert parsed.status == "shadow", identity
            assert parsed.promoted is False and parsed.consumer_promotable is False, identity
            continue
        assert refusal_code is not None, identity
        assert validate_canonical_promotion_receipt(payload) == ({"code": refusal_code},), identity
        with pytest.raises(ValueError):
            CanonicalPromotionReceipt.model_validate(payload)
        if schema == v3_schema and v3_example is None:
            v3_example = payload

    assert v3_example is not None
    non_slug_history = deepcopy(v3_example)
    historical_owner = non_slug_history["owner_projection"]
    non_slug_operation_id = "legacy operation / invocation:17"
    historical_owner["operation_invocation_id"] = non_slug_operation_id
    historical_owner["projection_hash"] = gy_content_hash(
        {key: value for key, value in historical_owner.items() if key != "projection_hash"}
    )
    parsed_non_slug = promotion_sequence_module.parse_canonical_promotion_history_receipt(
        non_slug_history
    )
    assert parsed_non_slug.owner_projection.operation_invocation_id == non_slug_operation_id


def test_pinned_git_history_receipts_replay_without_current_authority() -> None:
    """Replay N9 receipts in every pinned Git JSON carrier used by owners."""

    from tests.unit.runtime.quality import historical_artifacts
    from tools.quality.validation import (
        check_layer3_gy_promotion_contract as promotion_checker,
    )
    from tools.quality.validation import (
        check_layer3_gy_second_domain_pack as second_domain,
    )

    pinned = {
        name: value
        for name, value in vars(historical_artifacts).items()
        if name.endswith("_BLOB") and isinstance(value, str)
    }
    assert set(pinned) == {
        "GENERATION_CYCLE_V1_BLOB",
        "PROMOTION_CONTRACT_V6_BLOB",
        "PROMOTION_EMITTER_BASE_BLOB",
    }
    assert second_domain.N10A_PROOF_HEAD_COMMIT == ("d8a8cf076da6233c66b0a90010647c0d437e81c4")
    pinned_paths = {
        "PROMOTION_CONTRACT_BASE": (
            "504f995cd203f2efebee8566363b8987092e1e34",
            f"policy-engine/{promotion_checker.OUTPUT_PATH}",
        ),
        "N10A_CENSUS": (
            second_domain.N10A_PROOF_HEAD_COMMIT,
            f"policy-engine/{second_domain.CENSUS_OUTPUT}",
        ),
        "N10A_PACK": (
            second_domain.N10A_PROOF_HEAD_COMMIT,
            f"policy-engine/{second_domain.PACK_OUTPUT}",
        ),
        "N10A_CYCLE_TRACE": (
            second_domain.N10A_PROOF_HEAD_COMMIT,
            f"policy-engine/{second_domain.CYCLE_TRACE_OUTPUT}",
        ),
    }
    assert len(pinned_paths) == 4
    carriers: dict[str, bytes] = {
        name: historical_artifacts.historical_owner_bytes(blob) for name, blob in pinned.items()
    }
    for name, (commit, path) in pinned_paths.items():
        carrier = subprocess.run(
            ["git", "show", f"{commit}:{path}"],
            cwd=REPO_ROOT.parent,
            check=True,
            capture_output=True,
        )
        carriers[name] = carrier.stdout

    non_json: set[str] = set()
    complete: list[tuple[str, dict[str, Any]]] = []
    carrier_counts: dict[str, int] = {}
    for name, raw in sorted(carriers.items()):
        try:
            document = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            non_json.add(name)
            continue
        carrier_counts[name] = 0
        pending: list[tuple[str, object]] = [("", document)]
        while pending:
            pointer, value = pending.pop()
            if isinstance(value, dict):
                schema = value.get("schema_version")
                if (
                    isinstance(schema, str)
                    and schema.startswith("policyos.policy_design_case.layer3_gy.n9_promotion.")
                    and {
                        "candidate_id",
                        "status",
                        "promoted",
                        "terminal_kind",
                        "obligations",
                        "risk_spend",
                        "computed_authority_boundary",
                        "gate_outcome_hash",
                    }
                    <= value.keys()
                ):
                    complete.append((f"{name}#{pointer or '/'}", value))
                    carrier_counts[name] += 1
                pending.extend((f"{pointer}/{key}", child) for key, child in value.items())
            elif isinstance(value, list):
                pending.extend((f"{pointer}/{index}", child) for index, child in enumerate(value))

    assert non_json == {"PROMOTION_EMITTER_BASE_BLOB"}
    assert carrier_counts == {
        "GENERATION_CYCLE_V1_BLOB": 2,
        "PROMOTION_CONTRACT_V6_BLOB": 3,
        "N10A_CENSUS": 0,
        "N10A_CYCLE_TRACE": 1,
        "N10A_PACK": 0,
        "PROMOTION_CONTRACT_BASE": 3,
    }
    assert len(complete) == 9
    expected_types = {
        promotion_sequence_module._LEGACY_PROMOTION_SEQUENCE_V1_SCHEMA_VERSION: (
            promotion_sequence_module._LegacyCanonicalPromotionReceiptV1Captured
        ),
        promotion_sequence_module.GY_PROMOTION_SEQUENCE_SCHEMA_VERSION: (
            promotion_sequence_module._LegacyCanonicalPromotionReceiptV3
        ),
        promotion_sequence_module._LEGACY_PROMOTION_SEQUENCE_V6_SCHEMA_VERSION: (
            promotion_sequence_module._LegacyCanonicalPromotionReceiptV6
        ),
    }
    schema_counts: dict[str, int] = {}
    for identity, payload in complete:
        schema = payload["schema_version"]
        schema_counts[schema] = schema_counts.get(schema, 0) + 1
        parsed = promotion_sequence_module.parse_canonical_promotion_history_receipt(payload)
        assert type(parsed) is expected_types[schema], identity
        replayed = parsed.historical_projection()
        assert _historical_json_bytes(replayed) == (_historical_json_bytes(payload)), identity
        refusal_code = promotion_sequence_module._historical_promotion_non_admission_code(schema)
        assert refusal_code is not None, identity
        assert validate_canonical_promotion_receipt(payload) == ({"code": refusal_code},), identity
    assert schema_counts == {
        promotion_sequence_module._LEGACY_PROMOTION_SEQUENCE_V1_SCHEMA_VERSION: 1,
        promotion_sequence_module.GY_PROMOTION_SEQUENCE_SCHEMA_VERSION: 2,
        promotion_sequence_module._LEGACY_PROMOTION_SEQUENCE_V6_SCHEMA_VERSION: 6,
    }


def test_v1_flat_history_receipts_round_trip_without_current_authority() -> None:
    depth_n_path = REPO_ROOT / (
        "architecture/policy_design_case/layer3_gy_depth_n_universality_contract.json"
    )
    frozen_depth_n_bytes = depth_n_path.read_bytes()
    document = json.loads(frozen_depth_n_bytes)
    expected_pointers = {
        *(
            "architecture/policy_design_case/layer3_gy_depth_n_universality_contract.json#"
            "/proof_recordings/education/authority_source_migration_receipt/"
            "historical_recording/compiled_run/recursive_run/nodes/0/cycle_run/"
            f"promotion_port/receipts/{index}"
            for index in range(4)
        ),
        *(
            "architecture/policy_design_case/layer3_gy_depth_n_universality_contract.json#"
            "/proof_recordings/first_vertical/authority_source_migration_receipt/"
            "historical_recording/compiled_run/recursive_run/nodes/0/cycle_run/"
            f"promotion_port/receipts/{index}"
            for index in range(3)
        ),
    }
    discovered: dict[str, dict[str, Any]] = {}
    pending: list[tuple[str, object]] = [("", document)]
    while pending:
        pointer, value = pending.pop()
        if isinstance(value, dict):
            if value.get("schema_version") == (
                promotion_sequence_module._LEGACY_PROMOTION_SEQUENCE_V1_SCHEMA_VERSION
            ):
                discovered[f"{depth_n_path.relative_to(REPO_ROOT).as_posix()}#{pointer or '/'}"] = (
                    value
                )
            pending.extend(
                (
                    f"{pointer}/{str(key).replace('~', '~0').replace('/', '~1')}",
                    child,
                )
                for key, child in value.items()
            )
        elif isinstance(value, list):
            pending.extend((f"{pointer}/{index}", child) for index, child in enumerate(value))

    assert set(discovered) == expected_pointers
    assert len(discovered) == 7
    captured = next(iter(discovered.values()))
    original_shape = deepcopy(captured)
    for field in promotion_sequence_module._V1_CAPTURE_EXTENSION_FIELDS:
        original_shape.pop(field)
    original = promotion_sequence_module.parse_canonical_promotion_history_receipt(original_shape)
    assert type(original) is promotion_sequence_module._LegacyCanonicalPromotionReceiptV1
    assert _historical_json_bytes(original.historical_projection()) == (
        _historical_json_bytes(original_shape)
    )

    absent_default = deepcopy(original_shape)
    absent_default.pop("value_receipt_ref")
    parsed_absent_default = promotion_sequence_module.parse_canonical_promotion_history_receipt(
        absent_default
    )
    historical_projection = parsed_absent_default.historical_projection()
    ordinary_dump = parsed_absent_default.model_dump(mode="json")
    assert "value_receipt_ref" not in historical_projection
    assert ordinary_dump["value_receipt_ref"] is None
    assert _historical_json_bytes(historical_projection) == _historical_json_bytes(absent_default)
    assert _historical_json_bytes(ordinary_dump) != _historical_json_bytes(absent_default)

    # The original Pydantic model accepts coercible JSON, but its historical
    # projection changes those bytes. The generic epoch parser must reject both
    # the original and captured v1 shapes on that divergence.
    v1_profiles = (
        (original_shape, promotion_sequence_module._LegacyCanonicalPromotionReceiptV1),
        (
            captured,
            promotion_sequence_module._LegacyCanonicalPromotionReceiptV1Captured,
        ),
    )
    for source, model_type in v1_profiles:
        coercible = deepcopy(source)
        coercible["risk_spend"]["total_declared_delta"] = str(
            coercible["risk_spend"]["total_declared_delta"]
        )
        directly_parsed = model_type.model_validate(coercible)
        assert _historical_json_bytes(directly_parsed.historical_projection()) != (
            _historical_json_bytes(coercible)
        )
        with pytest.raises(ValueError, match="promotion_history_payload_not_lossless"):
            promotion_sequence_module.parse_canonical_promotion_history_receipt(coercible)

    partial_extension = deepcopy(captured)
    partial_extension.pop("cg2_resolution_reason")
    with pytest.raises(ValueError):
        promotion_sequence_module.parse_canonical_promotion_history_receipt(partial_extension)

    malformed = deepcopy(captured)
    malformed["owner_projection"] = {}
    with pytest.raises(ValueError):
        promotion_sequence_module.parse_canonical_promotion_history_receipt(malformed)
    assert depth_n_path.read_bytes() == frozen_depth_n_bytes


def test_historical_summary_intake_rejects_lossy_normalization() -> None:
    """Historical markers cannot authorize defaulting, coercion, or extra keys."""

    fixture = json.loads(
        (
            REPO_ROOT / "architecture/policy_design_case/layer3_gy_generation_cycle_contract.json"
        ).read_bytes()
    )
    source = deepcopy(fixture["generation_cycle_run"]["promotion_port"]["receipts"][0])
    assert source["schema_version"] == ("policyos.policy_design_case.layer3_gy.n9_promotion.v6")
    assert source["owner_projection"]["schema_version"] == (
        "policyos.policy_design_case.layer3_gy.n9_owner_projection.v3"
    )

    # The same generic historical parser guard covers outer receipt values as
    # well as the versioned owner summary. Remove it and this v6 wrong-type
    # mutation is silently normalized by Pydantic.
    coercible_receipt = deepcopy(source)
    coercible_receipt["risk_spend"]["budget_delta"] = str(
        coercible_receipt["risk_spend"]["budget_delta"]
    )
    with pytest.raises(ValueError, match="promotion_history_payload_not_lossless"):
        promotion_sequence_module.parse_canonical_promotion_history_receipt(coercible_receipt)

    malformed_payloads = []
    missing_default = deepcopy(source)
    missing_default["owner_projection"]["candidate_summary"].pop("grounding_source")
    malformed_payloads.append(missing_default)

    coercible_type = deepcopy(source)
    summary = coercible_type["owner_projection"]["candidate_summary"]
    summary["cycle_index"] = str(summary["cycle_index"])
    malformed_payloads.append(coercible_type)

    unknown_field = deepcopy(source)
    unknown_field["owner_projection"]["candidate_summary"]["unreviewed_extra"] = "kept"
    malformed_payloads.append(unknown_field)

    for payload in malformed_payloads:
        owner = payload["owner_projection"]
        owner["projection_hash"] = gy_content_hash(
            {key: value for key, value in owner.items() if key != "projection_hash"}
        )
        # Keep valid epoch/owner markers and hash the supplied bytes. Refusal
        # must come from lossless intake before normalization reaches owner hashing.
        with pytest.raises(
            ValueError,
            match="n9_historical_candidate_summary_payload_not_lossless",
        ):
            promotion_sequence_module.parse_canonical_promotion_history_receipt(payload)


def _committed_v6_comparison_custody_payload() -> dict[str, Any]:
    """Build a current-schema fixture from a committed, non-authoritative v6 receipt."""

    from tools.quality.validation.check_layer3_gy_promotion_contract import (
        _translate_n9_v6_receipt_epoch,
    )

    fixture_path = REPO_ROOT / (
        "architecture/policy_design_case/layer3_gy_generation_cycle_contract.json"
    )
    fixture = json.loads(fixture_path.read_bytes())
    source = fixture["generation_cycle_run"]["promotion_port"]["receipts"][0]
    assert source["schema_version"] == (
        promotion_sequence_module._LEGACY_PROMOTION_SEQUENCE_V6_SCHEMA_VERSION
    )
    payload, identity_map = _translate_n9_v6_receipt_epoch(source)
    assert identity_map
    assert payload["schema_version"] == (
        promotion_sequence_module.CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION
    )
    # Comparison custody only; this fixture does not establish production authority.
    assert payload["promoted"] is False
    assert payload["consumer_promotable"] is False
    assert payload["owner_projection"]["candidate_summary"]["grounding_issue_codes"] == []
    assert payload["owner_projection"]["candidate_summary"]["grounding_report_ref"] is None
    assert payload["owner_projection"]["candidate_summary"]["source_content_hash"] is None
    return deepcopy(payload)


@pytest.mark.parametrize("summary_profile", ["p0", "p1", "p2"])
def test_synthetic_v7_history_profiles_replay_and_project_but_are_not_authority(
    summary_profile: str,
) -> None:
    """Exercise v7 profiles from frozen custody bytes, never a live producer run."""

    payload = _committed_v6_comparison_custody_payload()
    source_schema = payload["schema_version"]
    v7 = "policyos.policy_design_case.layer3_gy.n9_promotion.v7"
    payload["schema_version"] = v7
    owner = payload["owner_projection"]
    assert isinstance(owner, dict)
    owner["schema_version"] = "policyos.policy_design_case.layer3_gy.n9_owner_projection.v3"
    summary = owner["candidate_summary"]
    assert isinstance(summary, dict)
    if summary_profile in {"p0", "p1"}:
        summary.pop("source_content_hash")
    if summary_profile == "p0":
        summary.pop("grounding_issue_codes")
        summary.pop("grounding_report_ref")
    expected_profile_type = {
        "p0": promotion_sequence_module._HistoricalCandidateSummaryP0,
        "p1": promotion_sequence_module._HistoricalCandidateSummaryP1,
        "p2": promotion_sequence_module._HistoricalCandidateSummaryP2,
    }[summary_profile]

    boundaries = [payload["computed_authority_boundary"]]
    for posture_name in ("s7_delegation_posture", "s8_value_posture"):
        posture = owner.get(posture_name)
        if isinstance(posture, dict) and isinstance(posture.get("authority_boundary"), dict):
            boundaries.append(posture["authority_boundary"])
    for boundary in boundaries:
        assert isinstance(boundary, dict)
        boundary["rule_version_refs"] = [
            v7 if item == source_schema else item for item in boundary["rule_version_refs"]
        ]
    owner["projection_hash"] = gy_content_hash(
        {key: item for key, item in owner.items() if key != "projection_hash"}
    )

    semantic_raw = payload["confidence_ledger_semantic_projection"]
    assert isinstance(semantic_raw, dict)
    assert semantic_raw["checks"]
    semantic = confidence_ledger_module.N9PromotionSemanticLedgerProjection.model_validate(
        semantic_raw
    )
    v7_risk_scope_payload = deepcopy(semantic_raw["risk_scope"])
    v7_risk_scope_payload["rule_ref"] = v7
    v7_risk_scope = ConfidenceRiskBudgetScope.model_validate(v7_risk_scope_payload)
    root_values = confidence_ledger_module._n9_semantic_ledger_root_values(
        receipt=semantic,
        risk_scope=v7_risk_scope,
    )
    root_hash = confidence_ledger_module._content_hash(root_values)
    head_hash = root_hash
    filtration_by_request: dict[str, str] = {}
    projected_events = []
    current_checks: dict[str, Any] = {}
    for event in semantic.events:
        request_key = event.check.request_key
        if event.event_type == "prepared" or (
            request_key not in filtration_by_request and event.check.outcome == "preflight_refusal"
        ):
            assert request_key not in filtration_by_request
            filtration_by_request[request_key] = head_hash
        check = event.check.model_copy(
            update={"filtration_projection_hash": filtration_by_request[request_key]}
        )
        check = check.model_copy(
            update={
                "claim_execution_projection_hash": (
                    confidence_ledger_module._semantic_claim_execution_projection_hash_from_projection(
                        check
                    )
                )
            }
        )
        check = check.model_copy(
            update={
                "check_projection_hash": confidence_ledger_module._content_hash(
                    check.model_dump(mode="json", exclude={"check_projection_hash"})
                )
            }
        )
        event_payload = {
            "event_type": event.event_type,
            "revision": event.revision,
            "parent_event_projection_hash": head_hash,
            "check": check.model_dump(mode="json"),
        }
        event_payload["event_projection_hash"] = confidence_ledger_module._content_hash(
            event_payload
        )
        projected_event = confidence_ledger_module.ConfidenceLedgerSemanticEvent.model_validate(
            event_payload
        )
        projected_events.append(projected_event)
        current_checks[request_key] = check
        head_hash = projected_event.event_projection_hash

    semantic_payload = semantic.model_dump(mode="json")
    semantic_payload.update(
        {
            "risk_scope": v7_risk_scope.model_dump(mode="json"),
            "root_projection_hash": root_hash,
            "events": [event.model_dump(mode="json") for event in projected_events],
            "checks": [
                current_checks[request_key].model_dump(mode="json")
                for request_key in sorted(current_checks)
            ],
            "head_event_projection_hash": head_hash,
        }
    )
    semantic_payload["projection_hash"] = confidence_ledger_module._content_hash(
        {key: value for key, value in semantic_payload.items() if key != "projection_hash"}
    )
    rebound_semantic = confidence_ledger_module.N9PromotionSemanticLedgerProjection.model_validate(
        semantic_payload
    )
    payload["confidence_ledger_semantic_projection"] = rebound_semantic.model_dump(mode="json")

    certificate = payload["confidence_ledger_projection"]
    certificate["risk_scope"]["rule_ref"] = v7
    certificate["projection_hash"] = confidence_ledger_module._content_hash(
        {key: item for key, item in certificate.items() if key != "projection_hash"}
    )

    parsed = promotion_sequence_module.parse_canonical_promotion_history_receipt(payload)
    assert type(parsed) is promotion_sequence_module._LegacyCanonicalPromotionReceiptV7
    assert type(parsed.owner_projection) is (
        promotion_sequence_module._LegacyCanonicalPromotionOwnerProjectionV3History
    )
    assert type(parsed.owner_projection.candidate_summary) is expected_profile_type
    assert parsed.historical_projection() == payload
    assert validate_canonical_promotion_receipt(payload) == (
        {"code": "legacy_promotion_epoch_v7_authority_not_admitted"},
    )
    with pytest.raises(ValueError):
        CanonicalPromotionReceipt.model_validate(payload)
    with pytest.raises(
        ValueError,
        match="legacy_promotion_epoch_v7_authority_not_admitted",
    ):
        promotion_sequence_module.canonical_promotion_receipt_semantic_projection(payload)

    registry = (
        promotion_sequence_module.canonical_promotion_verification_comparison_owner_rule_registry()
    )
    v7_rule = registry[
        promotion_sequence_module.CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V7_HISTORY_RULE
    ]
    comparison_projection = v7_rule.projector(payload)
    assert comparison_projection["schema_version"] == v7
    assert (
        comparison_projection["confidence_ledger_semantic_projection"]
        == (payload["confidence_ledger_semantic_projection"])
    )
    assert comparison_projection["confidence_ledger_projection"]["risk_scope"]["rule_ref"] == v7
    assert comparison_projection["owner_projection"]["candidate_summary"] == summary
    assert comparison_projection["confidence_ledger_projection"]["promotion_rows"]

    if summary_profile == "p2":
        lossy = deepcopy(payload)
        lossy_owner = lossy["owner_projection"]
        lossy_summary = lossy_owner["candidate_summary"]
        lossy_summary.pop("grounding_report_ref")
        lossy_owner["projection_hash"] = gy_content_hash(
            {key: item for key, item in lossy_owner.items() if key != "projection_hash"}
        )
        assert lossy["schema_version"] == v7
        assert lossy_owner["schema_version"].endswith(".v3")
        with pytest.raises(
            ValueError,
            match="n9_historical_candidate_summary_payload_not_lossless",
        ):
            promotion_sequence_module.parse_canonical_promotion_history_receipt(lossy)


def test_current_p2_owner_projection_remains_a_property_preserving_control() -> None:
    payload = _committed_v6_comparison_custody_payload()
    owner = payload["owner_projection"]
    summary = owner["candidate_summary"]

    # Current-schema parsing preserves p2 fields in comparison custody.
    assert payload["schema_version"] == (
        promotion_sequence_module.CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION
    )
    assert owner["schema_version"] == (
        promotion_sequence_module.CANONICAL_PROMOTION_OWNER_PROJECTION_SCHEMA_VERSION
    )
    assert {
        "source_content_hash",
        "grounding_issue_codes",
        "grounding_report_ref",
    } <= summary.keys()
    stored_hash = owner["projection_hash"]
    assert stored_hash == gy_content_hash(
        {key: value for key, value in owner.items() if key != "projection_hash"}
    )
    assert (
        type(promotion_sequence_module.parse_canonical_promotion_history_receipt(payload))
        is CanonicalPromotionReceipt
    )
    restored = CanonicalPromotionReceipt.model_validate(payload)
    assert restored.model_dump(mode="json") == payload
    assert restored.historical_projection() == payload
    assert payload["promoted"] is False
    assert payload["consumer_promotable"] is False

    summary_changes = {
        "source_content_hash": "sha256:" + "0" * 64,
        "grounding_issue_codes": ["independent_review"],
        "grounding_report_ref": "artifact://current-p2-control",
    }
    for field, replacement in summary_changes.items():
        changed = deepcopy(payload)
        changed_owner = changed["owner_projection"]
        old_value = changed_owner["candidate_summary"][field]
        if replacement == old_value:
            replacement = "sha256:" + "1" * 64
        changed_owner["candidate_summary"][field] = replacement
        changed_owner["projection_hash"] = gy_content_hash(
            {key: value for key, value in changed_owner.items() if key != "projection_hash"}
        )
        assert changed_owner["projection_hash"] != stored_hash
        changed_receipt = CanonicalPromotionReceipt.model_validate(changed)
        observed = getattr(
            changed_receipt.owner_projection.candidate_summary,
            field,
        )
        if field == "grounding_issue_codes":
            assert observed == tuple(replacement)
        else:
            assert observed == replacement


def test_v4_v1_history_is_readable_but_cannot_be_current_authority() -> None:
    receipt = _run(_promotion_input())

    assert receipt.schema_version == "policyos.policy_design_case.layer3_gy.n9_promotion.v8"
    payload = _legacy_v4_history_payload(receipt)
    summary_type = promotion_sequence_module._HistoricalCandidateSummaryP0
    summary = payload["owner_projection"]["candidate_summary"]
    assert set(summary) == promotion_sequence_module._historical_summary_wire_keys(summary_type)
    parsed = promotion_sequence_module.parse_canonical_promotion_history_receipt(payload)

    assert isinstance(parsed, promotion_sequence_module._LegacyCanonicalPromotionReceiptV4)
    assert parsed.historical_projection() == payload

    explicit_null = deepcopy(payload)
    explicit_null_owner = explicit_null["owner_projection"]
    explicit_null_summary = explicit_null_owner["candidate_summary"]
    explicit_null_summary["grounding_disposition"] = None
    explicit_null_owner["projection_hash"] = gy_content_hash(
        {key: value for key, value in explicit_null_owner.items() if key != "projection_hash"}
    )
    parsed_explicit_null = promotion_sequence_module.parse_canonical_promotion_history_receipt(
        explicit_null
    )
    assert parsed_explicit_null.historical_projection() == explicit_null

    absent = deepcopy(explicit_null)
    absent_owner = absent["owner_projection"]
    absent_owner["candidate_summary"].pop("grounding_disposition")
    absent_owner["projection_hash"] = gy_content_hash(
        {key: value for key, value in absent_owner.items() if key != "projection_hash"}
    )
    with pytest.raises(ValueError, match="n9_historical_candidate_summary_payload_not_lossless"):
        promotion_sequence_module.parse_canonical_promotion_history_receipt(absent)

    injected = deepcopy(payload)
    injected_owner = injected["owner_projection"]
    injected_owner["candidate_summary"]["source_content_hash"] = None
    injected_owner["projection_hash"] = gy_content_hash(
        {key: value for key, value in injected_owner.items() if key != "projection_hash"}
    )
    with pytest.raises(ValueError, match="n9_historical_candidate_summary_payload_not_lossless"):
        promotion_sequence_module.parse_canonical_promotion_history_receipt(injected)
    with pytest.raises(ValueError):
        CanonicalPromotionReceipt.model_validate(payload)
    assert validate_canonical_promotion_receipt(payload) == (
        {"code": "legacy_obligation_scope_v1_authority_not_admitted"},
    )


def test_frozen_v6_capture_preserves_history_and_refuses_current_admission() -> None:
    from polisyos.pdc import build_gy_comparison_projection_plan_from_manifest
    from tools.quality.validation.check_layer3_gy_promotion_contract import (
        _comparison_content_hash,
    )

    path = (
        REPO_ROOT / "tests/repo_quality/tools/fixtures/layer3_gy_promotion_contract_credal_v1.json"
    )
    raw = path.read_bytes()
    frozen = json.loads(raw)
    old_rule = promotion_sequence_module.CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V6_HISTORY_RULE
    registry = (
        promotion_sequence_module.canonical_promotion_verification_comparison_owner_rule_registry()
    )
    manifest = frozen["comparison_admission_manifest"]
    plan = build_gy_comparison_projection_plan_from_manifest(
        frozen,
        manifest=manifest,
        owner_rule_registry=registry,
    )
    assert _comparison_content_hash(frozen, plan) == frozen["comparison_content_hash"]

    pinned_bytes = subprocess.run(
        [
            "git",
            "show",
            "504f995cd:policy-engine/architecture/policy_design_case/layer3_gy_promotion_contract.json",
        ],
        cwd=REPO_ROOT.parent,
        check=True,
        capture_output=True,
    ).stdout
    pinned = json.loads(pinned_bytes)
    pinned_manifest = pinned["comparison_admission_manifest"]
    pinned_plan = build_gy_comparison_projection_plan_from_manifest(
        pinned,
        manifest=pinned_manifest,
        owner_rule_registry=registry,
    )
    assert _comparison_content_hash(pinned, pinned_plan) == pinned["comparison_content_hash"]
    pinned_v6_entries = tuple(entry for entry in pinned_manifest if entry["owner_rule"] == old_rule)
    assert len(pinned_v6_entries) == 3

    def receipt_at_pointer(document: object, pointer: str) -> dict[str, Any]:
        current = document
        for raw_segment in pointer.removeprefix("/").split("/"):
            segment = raw_segment.replace("~1", "/").replace("~0", "~")
            current = current[int(segment)] if isinstance(current, list) else current[segment]
        assert isinstance(current, dict)
        return current

    absent_endpoint_receipt: dict[str, Any] | None = None
    for entry in pinned_v6_entries:
        receipt = receipt_at_pointer(pinned, entry["json_pointer"])
        assert (
            receipt["schema_version"]
            == promotion_sequence_module._LEGACY_PROMOTION_SEQUENCE_V6_SCHEMA_VERSION
        )
        parsed = promotion_sequence_module.parse_canonical_promotion_history_receipt(receipt)
        assert parsed.historical_projection() == receipt
        source_outer = receipt["owner_projection"]["value_receipt"]["value_outer_set"]
        projected = registry[old_rule].projector(receipt)
        projected_outer = projected["owner_projection"]["value_receipt"]["value_outer_set"]
        for field_name in ("statistical_lower", "statistical_upper"):
            assert (field_name in projected_outer) is (field_name in source_outer)
            if field_name in source_outer:
                assert projected_outer[field_name] == source_outer[field_name]
        if absent_endpoint_receipt is None and "statistical_lower" not in source_outer:
            absent_endpoint_receipt = receipt
    assert absent_endpoint_receipt is not None

    changed_pinned = deepcopy(pinned)
    changed_receipt = receipt_at_pointer(
        changed_pinned,
        next(entry["json_pointer"] for entry in pinned_v6_entries),
    )
    changed_owner = changed_receipt["owner_projection"]
    changed_owner["operation_invocation_id"] += ".content-rebound-negative"
    changed_owner["projection_hash"] = gy_content_hash(
        {key: value for key, value in changed_owner.items() if key != "projection_hash"}
    )
    changed_plan = build_gy_comparison_projection_plan_from_manifest(
        changed_pinned,
        manifest=changed_pinned["comparison_admission_manifest"],
        owner_rule_registry=registry,
    )
    assert (
        _comparison_content_hash(changed_pinned, changed_plan) != pinned["comparison_content_hash"]
    )

    from_manifest = {entry["json_pointer"] for entry in manifest if entry["owner_rule"] == old_rule}
    discovered = {}
    pending = [("", frozen)]
    while pending:
        pointer, value = pending.pop()
        if isinstance(value, dict):
            if (
                value.get("schema_version")
                == "policyos.policy_design_case.layer3_gy.n9_promotion.v6"
            ):
                discovered[pointer] = value
            pending.extend((f"{pointer}/{key}", child) for key, child in value.items())
        elif isinstance(value, list):
            pending.extend((f"{pointer}/{index}", child) for index, child in enumerate(value))
    assert set(discovered) == from_manifest
    assert discovered
    explicit_null_control_checked = False
    for pointer, payload in discovered.items():
        parsed = promotion_sequence_module.parse_canonical_promotion_history_receipt(payload)
        assert parsed.historical_projection() == payload
        outer_set = payload["owner_projection"]["value_receipt"]["value_outer_set"]
        assert "statistical_lower" not in outer_set
        assert "statistical_upper" not in outer_set
        ordinary_outer_set = parsed.model_dump(mode="json")["owner_projection"]["value_receipt"][
            "value_outer_set"
        ]
        assert ordinary_outer_set["statistical_lower"] is None
        assert ordinary_outer_set["statistical_upper"] is None
        if not explicit_null_control_checked:
            explicit_null = deepcopy(payload)
            explicit_outer_set = explicit_null["owner_projection"]["value_receipt"][
                "value_outer_set"
            ]
            explicit_outer_set["statistical_lower"] = None
            explicit_owner = explicit_null["owner_projection"]
            explicit_owner["projection_hash"] = gy_content_hash(
                {key: item for key, item in explicit_owner.items() if key != "projection_hash"}
            )
            parsed_explicit_null = (
                promotion_sequence_module.parse_canonical_promotion_history_receipt(explicit_null)
            )
            explicit_projection = parsed_explicit_null.historical_projection()
            explicit_projection_outer = explicit_projection["owner_projection"]["value_receipt"][
                "value_outer_set"
            ]
            assert explicit_projection_outer["statistical_lower"] is None
            assert "statistical_upper" not in explicit_projection_outer
            explicit_default_dump = parsed_explicit_null.model_dump(mode="json")[
                "owner_projection"
            ]["value_receipt"]["value_outer_set"]
            assert explicit_default_dump["statistical_lower"] is None
            assert explicit_default_dump["statistical_upper"] is None
            tampered_explicit_null = deepcopy(explicit_null)
            tampered_explicit_null["owner_projection"]["operation_invocation_id"] += ".tampered"
            with pytest.raises(ValueError, match="n9_owner_projection_hash_mismatch"):
                promotion_sequence_module.parse_canonical_promotion_history_receipt(
                    tampered_explicit_null
                )
            explicit_null_control_checked = True
        assert type(parsed) is promotion_sequence_module._LegacyCanonicalPromotionReceiptV6
        assert validate_canonical_promotion_receipt(payload) == (
            {"code": "legacy_obligation_scope_v3_authority_not_admitted"},
        )
        with pytest.raises(ValueError):
            CanonicalPromotionReceipt.model_validate(payload)
        with pytest.raises(ValueError, match="legacy_obligation_scope_v3"):
            promotion_sequence_module.canonical_promotion_receipt_semantic_projection(payload)
        projection = registry[old_rule].projector(payload)
        assert projection["schema_version"] == payload["schema_version"]
        print(f"v6-history {pointer} preserved; current-admission refused")
    assert explicit_null_control_checked
    assert path.read_bytes() == raw


def test_round1_v5_v2_receipt_round_trips_but_cannot_regain_current_authority() -> None:
    raw = zlib.decompress(base64.b64decode(_ROUND1_V5_V2_RECEIPT_ZLIB_B64))

    assert len(raw) == 48_568
    assert hashlib.sha256(raw).hexdigest() == (
        "dba4a1ab7f374ea04044b171b0e163c6b0b1390089197fc64f96c2f0e86983c9"
    )
    payload = json.loads(raw)
    parsed = promotion_sequence_module.parse_canonical_promotion_history_receipt(payload)

    assert isinstance(parsed, promotion_sequence_module._LegacyCanonicalPromotionReceiptV5)
    assert parsed.schema_version.endswith(".v5")
    assert parsed.owner_projection.schema_version.endswith(".v3")
    assert _historical_json_bytes(parsed.historical_projection()) == _historical_json_bytes(payload)
    owner = payload["owner_projection"]
    assert owner["projection_hash"] == gy_content_hash(
        {key: value for key, value in owner.items() if key != "projection_hash"}
    )
    assert validate_canonical_promotion_receipt(payload) == (
        {"code": "legacy_obligation_scope_v2_authority_not_admitted"},
    )


def test_round1_v5_authority_receipt_cannot_enter_historical_comparison() -> None:
    raw = zlib.decompress(base64.b64decode(_ROUND1_V5_V2_RECEIPT_ZLIB_B64))
    payload = json.loads(raw)
    frozen_payload = deepcopy(payload)

    owner = (
        promotion_sequence_module.CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V5_HISTORY_OWNER_RULE
    )
    with pytest.raises(ValueError, match="promotion_comparison_requires_verification_receipt"):
        owner.projector(payload)

    assert owner.action == "project"
    assert owner.predicate_provenance == "recomputed"
    assert payload == frozen_payload


def test_promotion_comparison_owner_registry_covers_every_receipt_epoch() -> None:
    registry = (
        promotion_sequence_module.canonical_promotion_verification_comparison_owner_rule_registry()
    )

    assert tuple(registry) == (
        promotion_sequence_module.CANONICAL_PROMOTION_VERIFICATION_COMPARISON_LEGACY_RULE,
        promotion_sequence_module.CANONICAL_PROMOTION_VERIFICATION_COMPARISON_HISTORY_RULE,
        promotion_sequence_module.CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V4_HISTORY_RULE,
        promotion_sequence_module.CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V5_HISTORY_RULE,
        promotion_sequence_module.CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V6_HISTORY_RULE,
        promotion_sequence_module.CANONICAL_PROMOTION_VERIFICATION_COMPARISON_V7_HISTORY_RULE,
        promotion_sequence_module.CANONICAL_PROMOTION_VERIFICATION_COMPARISON_RULE,
    )


def test_v1_scope_rows_cannot_be_restamped_as_current_authority() -> None:
    session, receipt = _verify_obligation_receipt(_promotion_input())
    payload = _current_receipt_with_v1_scope_rows(receipt)
    restamped = CanonicalPromotionReceipt.model_validate(payload)

    assert {issue["code"] for issue in _validate_verified_receipt(session, restamped)} == {
        "obligation_instance_scope_mismatch"
    }


def test_current_owner_projection_requires_the_physical_open_world_key() -> None:
    receipt = _run(_promotion_input())
    payload = receipt.owner_projection.model_dump(mode="json")
    payload.pop("open_world_gate")

    with pytest.raises(ValueError):
        promotion_sequence_module.CanonicalPromotionOwnerProjection.model_validate(payload)

    assert receipt.schema_version == (
        promotion_sequence_module.CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION
    )
    assert receipt.owner_projection.schema_version == (
        promotion_sequence_module.CANONICAL_PROMOTION_OWNER_PROJECTION_SCHEMA_VERSION
    )
    assert "open_world_gate" in receipt.owner_projection.model_dump(mode="json")


def test_decision_front_rejects_unbound_open_world_receipt() -> None:
    gate = _open_world_gate(
        status="not_established",
        code="deployment_scope_not_established",
    )
    session, receipt = _verify_obligation_receipt(_promotion_input(open_world_gate=gate))

    issues = _validate_verified_receipt(session, receipt)

    assert "open_world_resolver_not_established" in {str(issue["code"]) for issue in issues}


def test_decision_front_predicate_is_owned_by_canonical_promotion_sequence() -> None:
    promotion_input = _promotion_input()
    receipt = _run(promotion_input)
    promotion = PromotionPortObservation(
        status="not_promoted",
        reason="contract lane remains non-authoritative",
        receipts=(receipt.model_dump(mode="json"),),
    )

    canonical = promotion_sequence_module.promotion_receipt_allows_decision_front(
        promotion,
        promotion_input.candidate_summary,
        design_problem=None,
    )
    delegated = generation_cycle_module._promotion_receipt_allows_decision_front(
        promotion,
        promotion_input.candidate_summary,
        problem=None,
    )
    forged = promotion.model_copy(
        update={
            "receipts": (
                {
                    **receipt.model_dump(mode="json"),
                    "consumer_promotable": True,
                    "promotion_lane": "production",
                },
            )
        }
    )

    assert canonical is False and delegated is canonical
    assert (
        promotion_sequence_module.promotion_receipt_allows_decision_front(
            forged,
            promotion_input.candidate_summary,
            design_problem=None,
        )
        is False
    )


def test_n9_emits_additive_decisive_instances_with_deterministic_identity() -> None:
    promotion_input = _promotion_input()
    receipt = _run(promotion_input)

    class_gate_rows = [row for row in receipt.obligations if row.obligation_role == "class_gate"]
    decisive_rows = [
        row for row in receipt.obligations if row.obligation_role == "decisive_predicate"
    ]
    slot_rows = [
        row
        for row in receipt.obligations
        if row.obligation_class == PromotionObligationClass.SLOT
        and row.gate_id.value == "n8_transport"
    ]

    assert tuple(row.obligation_class for row in class_gate_rows) == tuple(PromotionObligationClass)
    assert [row.source_obligation_ref for row in decisive_rows] == [
        (
            "polisyos.runtime.quality.promotion_sequence."
            "run_canonical_promotion_sequence#effective_independence"
        ),
        (
            "polisyos.runtime.quality.generation_cycle.ValueGateReceipt#"
            "transport_wmr_hash_equals_receipt_wmr_hash"
        ),
        (
            "polisyos.runtime.quality.generation_cycle.ValueGateReceipt#"
            "outer_set_wmr_ref_equals_receipt_wmr_hash"
        ),
    ]
    assert len(slot_rows) == 3
    assert len(receipt.obligations) == 18
    assert len({row.obligation_instance_id for row in receipt.obligations}) == 18
    assert {row.identity_provenance for row in receipt.obligations} == {"recomputed"}

    expected_scope_hash = gy_content_hash(
        {
            "rule_version": "polisyos.policy_design_case.layer3_gy.n9_obligation_scope.v4",
            "promotion_rule_version": promotion_input.schema_version,
            "design_problem_id": promotion_input.design_problem_binding.design_problem_id,
            "problem_content_hash": (promotion_input.design_problem_binding.problem_content_hash),
            "candidate_id": promotion_input.candidate_summary.candidate_id,
            "candidate_content_hash": promotion_input.candidate_summary.content_hash,
            "operation_invocation_id": promotion_input.operation_invocation_id,
        }
    )
    assert {row.instance_scope_content_hash for row in receipt.obligations} == {expected_scope_hash}


def test_decisive_obligation_omission_keeps_class_totality_and_turns_authority_red() -> None:
    session, receipt = _verify_obligation_receipt(_promotion_input())
    target = next(
        row
        for row in receipt.obligations
        if row.obligation_role == "decisive_predicate"
        and row.source_obligation_ref.endswith("#transport_wmr_hash_equals_receipt_wmr_hash")
    )
    obligations = tuple(
        row
        for row in receipt.obligations
        if row.obligation_instance_id != target.obligation_instance_id
    )
    class_gate_rows = tuple(row for row in obligations if row.obligation_role == "class_gate")
    edited = receipt.model_copy(
        update={
            "obligations": obligations,
            "gate_outcome_hash": _gate_outcome_hash(obligations),
        }
    )

    assert tuple(row.obligation_class for row in class_gate_rows) == tuple(PromotionObligationClass)
    assert _validate_verified_receipt(session, edited) == (
        {
            "code": "decisive_obligation_omitted",
            "obligation_instance_id": target.obligation_instance_id,
        },
    )


def test_n9_obligation_identity_replay_rejects_tamper_duplicate_and_substitution() -> None:
    promotion_input = _promotion_input()
    session, receipt = _verify_obligation_receipt(promotion_input)
    replay = _run(promotion_input)
    assert [row.obligation_instance_id for row in replay.obligations] == [
        row.obligation_instance_id for row in receipt.obligations
    ]
    target = next(row for row in receipt.obligations if row.obligation_role == "decisive_predicate")

    tampered = target.model_copy(update={"source_obligation_content_hash": _hash("f")})
    tampered_rows = tuple(
        tampered if row.obligation_instance_id == target.obligation_instance_id else row
        for row in receipt.obligations
    )
    tampered_receipt = receipt.model_copy(
        update={
            "obligations": tampered_rows,
            "gate_outcome_hash": _gate_outcome_hash(tampered_rows),
        }
    )
    assert {issue["code"] for issue in _validate_verified_receipt(session, tampered_receipt)} == {
        "obligation_instance_identity_mismatch",
        "decisive_obligation_substituted",
    }

    duplicate_rows = (*receipt.obligations, target)
    duplicate_receipt = receipt.model_copy(
        update={
            "obligations": duplicate_rows,
            "gate_outcome_hash": _gate_outcome_hash(duplicate_rows),
        }
    )
    assert _validate_verified_receipt(session, duplicate_receipt) == (
        {
            "code": "duplicate_obligation_instance_id",
            "obligation_instance_id": target.obligation_instance_id,
        },
    )

    forged_source_ref = f"{target.source_obligation_ref}.forged"
    forged_id = gy_content_hash(
        {
            "rule_version": (
                "polisyos.policy_design_case.layer3_gy.n9_obligation_instance_identity.v1"
            ),
            "obligation_role": target.obligation_role,
            "obligation_class": target.obligation_class.value,
            "gate_id": target.gate_id.value,
            "source_obligation_ref": forged_source_ref,
            "source_obligation_content_hash": target.source_obligation_content_hash,
            "instance_scope_content_hash": target.instance_scope_content_hash,
        }
    )
    forged = target.model_copy(
        update={
            "source_obligation_ref": forged_source_ref,
            "obligation_instance_id": forged_id,
        }
    )
    forged_rows = tuple(
        forged if row.obligation_instance_id == target.obligation_instance_id else row
        for row in receipt.obligations
    )
    forged_receipt = receipt.model_copy(
        update={
            "obligations": forged_rows,
            "gate_outcome_hash": _gate_outcome_hash(forged_rows),
        }
    )
    assert {issue["code"] for issue in _validate_verified_receipt(session, forged_receipt)} == {
        "decisive_obligation_omitted",
        "unexpected_decisive_obligation_instance",
    }


def test_non_calibration_probabilistic_offer_is_ledger_accounted_and_refused() -> None:
    promotion_input = _promotion_input()
    session, receipt = _verify_obligation_receipt(promotion_input)

    data = _obligation(receipt, PromotionObligationClass.DATA)
    assert data.status == PromotionObligationStatus.FAILED
    assert data.risk_spend is not None
    assert data.risk_spend.instrument == "owner_verified_e_process"
    check = next(
        item
        for item in session.receipt().checks
        if item.obligation_class == PromotionObligationClass.DATA
    )
    assert check.outcome == "preflight_refusal"
    assert check.refusal_code == "owner_theorem_unavailable"
    assert check.spend.fraction == 0
    assert _validate_verified_receipt(session, receipt) == ()


def test_registered_non_calibration_route_cannot_be_omitted_from_ledger() -> None:
    promotion_input = _promotion_input()
    session, receipt = _verify_obligation_receipt(promotion_input)

    data = _obligation(receipt, PromotionObligationClass.DATA)
    assert data.status == PromotionObligationStatus.FAILED
    assert data.risk_spend is not None
    assert data.risk_spend.instrument == "owner_verified_e_process"
    checks = [
        item
        for item in session.receipt().checks
        if item.obligation_class == PromotionObligationClass.DATA
    ]
    assert len(checks) == 1
    assert checks[0].certificate_class == "n8_data_trust_promotion_candidate"
    assert checks[0].refusal_code == "owner_theorem_unavailable"
    assert _validate_verified_receipt(session, receipt) == ()


def test_caller_offer_is_only_an_equality_assertion_over_owner_recomputation() -> None:
    promotion_input = _promotion_input()
    registry = promotion_sequence_module.load_confidence_ledger_registry(
        REPO_ROOT / promotion_sequence_module.DEFAULT_REGISTRY_RELATIVE_PATH
    )
    expected = promotion_sequence_module._promotion_certificate_offers(
        promotion_input,
        registry=registry,
    )
    asserted = promotion_input.model_copy(update={"certificate_offers": (expected[-1],)})

    recomputed = promotion_sequence_module._promotion_certificate_offers(
        asserted,
        registry=registry,
    )

    assert recomputed == expected


def test_caller_offer_cannot_substitute_for_owner_recomputation() -> None:
    promotion_input = _promotion_input()
    registry = promotion_sequence_module.load_confidence_ledger_registry(
        REPO_ROOT / promotion_sequence_module.DEFAULT_REGISTRY_RELATIVE_PATH
    )
    expected = promotion_sequence_module._promotion_certificate_offers(
        promotion_input,
        registry=registry,
    )
    forged = expected[-1].model_copy(update={"owner_projection_hash": "sha256:" + "9" * 64})
    asserted = promotion_input.model_copy(update={"certificate_offers": (forged,)})

    with pytest.raises(ConfidenceLedgerError) as exc_info:
        promotion_sequence_module._promotion_certificate_offers(
            asserted,
            registry=registry,
        )

    assert exc_info.value.code == "promotion_certificate_offer_assertion_mismatch"


def test_two_registered_instruments_over_one_owner_get_distinct_ledger_rows() -> None:
    promotion_input = _promotion_input()
    registry = promotion_sequence_module.load_confidence_ledger_registry(
        REPO_ROOT / promotion_sequence_module.DEFAULT_REGISTRY_RELATIVE_PATH
    )
    payload = registry.source_payload()
    payload["certificate_class_routes"].append(
        {
            "certificate_class": "n8_data_trust_sequential_test_candidate",
            "instrument_id": "owner_verified_sequential_test",
            "obligation_class": "data",
            "certificate_role": "promotion",
            "claim_polarity": "false_accept",
            "owner_ref": "polisyos.core.contracts.value_outer_set.DataTrust",
            "verifier_kernel_id": "n8_data_trust_recompute_v1",
            "verifier_ref": "polisyos.runtime.quality.promotion_sequence._data_obligation",
        }
    )
    session = _verification_ledger_session(
        binding=promotion_input.design_problem_binding,
        registry_source=payload,
    )

    offers = promotion_sequence_module._promotion_certificate_offers(
        promotion_input,
        registry=session.registry,
    )
    data_offers = [item for item in offers if item.claim.data_window_ref == "data-trust://unit"]
    assert len(data_offers) == 2
    assert len({item.certificate_ref for item in data_offers}) == 1
    assert len({item.owner_projection_hash for item in data_offers}) == 1
    assert len({item.request_key for item in data_offers}) == 2

    promotion_sequence_module._run_promotion_sequence_with_bound_session(
        promotion_input,
        confidence_ledger_session=session,
    )

    validated_ledger = validate_confidence_ledger_receipt(
        session.receipt(),
        session=session,
    )
    data_checks = [
        item
        for item in validated_ledger.checks
        if item.obligation_class == PromotionObligationClass.DATA
    ]
    assert len(data_checks) == 2
    assert len({item.instrument_id for item in data_checks}) == 2
    assert len({item.request_key for item in data_checks}) == 2


def test_registered_promotion_route_without_owner_producer_fails_before_spend() -> None:
    promotion_input = _promotion_input()
    registry = promotion_sequence_module.load_confidence_ledger_registry(
        REPO_ROOT / promotion_sequence_module.DEFAULT_REGISTRY_RELATIVE_PATH
    )
    payload = registry.source_payload()
    payload["certificate_class_routes"].append(
        {
            "certificate_class": "future_promotion_route_without_n9_owner_producer",
            "instrument_id": "owner_verified_e_process",
            "obligation_class": "data",
            "certificate_role": "promotion",
            "claim_polarity": "false_accept",
            "owner_ref": (
                "tools.quality.validation.layer3_gy_n13a_acquisition_census."
                "extract_route_projection"
            ),
            "verifier_kernel_id": "n10_route_projection_recompute_v1",
            "verifier_ref": (
                "tools.quality.validation."
                "check_layer3_gy_depth_n_universality_contract.validate_payload"
            ),
        }
    )
    session = _verification_ledger_session(
        binding=promotion_input.design_problem_binding,
        registry_source=payload,
    )

    with pytest.raises(ConfidenceLedgerError) as exc_info:
        promotion_sequence_module._run_promotion_sequence_with_bound_session(
            promotion_input,
            confidence_ledger_session=session,
        )

    assert exc_info.value.code == "promotion_certificate_offer_owner_recomputation_unavailable"
    assert session.receipt().events == ()
    assert session.receipt().checks == ()
    assert session.receipt().total_spend.fraction == 0


def test_removing_code_owned_data_trust_route_fails_before_spend() -> None:
    promotion_input = _promotion_input()
    registry = promotion_sequence_module.load_confidence_ledger_registry(
        REPO_ROOT / promotion_sequence_module.DEFAULT_REGISTRY_RELATIVE_PATH
    )
    payload = registry.source_payload()
    payload["certificate_class_routes"] = [
        item
        for item in payload["certificate_class_routes"]
        if item["certificate_class"] != "n8_data_trust_promotion_candidate"
    ]
    session = _verification_ledger_session(
        binding=promotion_input.design_problem_binding,
        registry_source=payload,
    )

    with pytest.raises(ConfidenceLedgerError) as exc_info:
        promotion_sequence_module._run_promotion_sequence_with_bound_session(
            promotion_input,
            confidence_ledger_session=session,
        )

    assert exc_info.value.code == "promotion_certificate_route_missing_for_owner_producer"
    assert exc_info.value.detail == "n8_data_trust_recompute_v1"
    assert session.receipt().events == ()
    assert session.receipt().checks == ()
    assert session.receipt().total_spend.fraction == 0


@pytest.mark.parametrize(
    ("field", "forged_value"),
    [
        ("owner_ref", "attacker.FakeOwner"),
        ("verifier_ref", "attacker.FakeVerifier"),
        ("obligation_class", "value"),
    ],
)
def test_relabelled_code_owned_owner_and_verifier_fail_before_spend(
    field: str,
    forged_value: str,
) -> None:
    promotion_input = _promotion_input()
    registry = promotion_sequence_module.load_confidence_ledger_registry(
        REPO_ROOT / promotion_sequence_module.DEFAULT_REGISTRY_RELATIVE_PATH
    )
    payload = registry.source_payload()
    data_route = next(
        item
        for item in payload["certificate_class_routes"]
        if item["certificate_class"] == "n8_data_trust_promotion_candidate"
    )
    data_route["instrument_id"] = "deterministic_owner_proof"
    data_route[field] = forged_value
    forged_owner_ref = str(data_route["owner_ref"])
    forged_verifier_ref = str(data_route["verifier_ref"])
    calls = {"resolver": 0, "verifier": 0}
    owner_projection = promotion_sequence_module._data_trust_owner_projection(promotion_input)

    def resolve(check: ConfidenceLedgerCheck) -> OwnerCertificateEvidence:
        calls["resolver"] += 1
        return OwnerCertificateEvidence(
            certificate_ref=check.certificate_ref,
            instrument_id=check.instrument_id,
            obligation_class=check.obligation_class,
            certificate_role=check.certificate_role,
            claim_polarity=check.claim_polarity,
            owner_ref=forged_owner_ref,
            owner_projection=owner_projection,
            certificate_class=check.certificate_class,
            claim_execution_binding_hash=check.claim_execution_binding_hash,
        )

    def verify(evidence: OwnerCertificateEvidence) -> OwnerCertificateVerification:
        calls["verifier"] += 1
        return OwnerCertificateVerification(
            verifier_ref=forged_verifier_ref,
            verifier_projection={
                "owner_projection_hash": recompute_confidence_owner_projection_hash(
                    evidence.owner_projection
                ),
                "claim_execution_binding_hash": evidence.claim_execution_binding_hash,
            },
            certificate_evidence_hash=recompute_confidence_owner_evidence_hash(evidence),
            claim_execution_binding_hash=evidence.claim_execution_binding_hash,
            supports_obligation=True,
        )

    session = _verification_ledger_session(
        binding=promotion_input.design_problem_binding,
        registry_source=payload,
        resolver=resolve,
        verifier=verify,
    )

    with pytest.raises(ConfidenceLedgerError) as exc_info:
        promotion_sequence_module._run_promotion_sequence_with_bound_session(
            promotion_input,
            confidence_ledger_session=session,
        )

    assert exc_info.value.code == "promotion_certificate_route_owner_contract_mismatch"
    assert calls == {"resolver": 0, "verifier": 0}
    assert session.receipt().events == ()
    assert session.receipt().checks == ()
    assert session.receipt().total_spend.fraction == 0


def test_same_class_unrelated_claim_cannot_satisfy_compiled_obligation() -> None:
    promotion_input = _promotion_input()
    session, receipt = _verify_obligation_receipt(promotion_input)
    data_check = next(
        item
        for item in session.receipt().checks
        if item.obligation_class == PromotionObligationClass.DATA
    )
    unrelated = data_check.model_copy(
        update={
            "certificate_ref": "future-owner://unrelated/certificate",
            "execution_status": "executed",
            "outcome": "supported",
            "anytime_valid": True,
            "supports_obligation": True,
            "eligible_for_promotion": True,
        }
    )
    compiled = promotion_sequence_module._data_obligation(promotion_input.value_receipt)

    bound = promotion_sequence_module._bind_certificate_checks_to_obligations(
        promotion_input,
        session.registry,
        (compiled,),
        (unrelated,),
        risk_spend=receipt.risk_spend,
    )

    assert bound[0].status == PromotionObligationStatus.FAILED
    assert "does not bind" in bound[0].detail


def test_multiple_eligible_offers_execute_before_next_offer_is_prepared() -> None:
    registry = promotion_sequence_module.load_confidence_ledger_registry(
        REPO_ROOT / promotion_sequence_module.DEFAULT_REGISTRY_RELATIVE_PATH
    )
    payload = registry.source_payload()
    instrument = next(
        item
        for item in payload["instruments"]
        if item["instrument_id"] == "constant_unit_e_process"
    )
    instrument["certificate_roles"] = ["promotion_conformance", "promotion"]
    payload["certificate_class_routes"].extend(
        {
            "certificate_class": f"test_eligible_route_{index}",
            "instrument_id": "constant_unit_e_process",
            "obligation_class": obligation_class.value,
            "certificate_role": "promotion",
            "claim_polarity": "false_accept",
            "owner_ref": f"test-owner://{index}",
            "verifier_kernel_id": "n8_data_trust_recompute_v1",
            "verifier_ref": "test-verifier://closed-constant-e-process",
        }
        for index, obligation_class in enumerate(
            (PromotionObligationClass.DATA, PromotionObligationClass.VALUE),
            start=1,
        )
    )
    session = _verification_ledger_session(registry_source=payload)
    offers = tuple(
        PromotionCertificateOffer(
            request_key=f"test://eligible-offer/{index}",
            certificate_class=f"test_eligible_route_{index}",
            certificate_ref=f"test-certificate://{index}",
            owner_projection_hash="sha256:" + str(index) * 64,
            claim=PredictableClaimSpec(
                claim_ref=f"test-claim://{index}",
                null_ref=f"test-null://{index}",
                claim_scope_ref=f"test-scope://{index}",
                data_window_ref="test-window://frozen",
                certificate_role="promotion",
                claim_polarity="false_accept",
            ),
        )
        for index in (1, 2)
    )

    checks = promotion_sequence_module._execute_promotion_certificate_offers(session, offers)

    assert tuple(item.execution_ordinal for item in checks) == (0, 1)
    assert all(item.outcome == "not_supported" for item in checks)
    events = session.receipt().events
    # Starting binds the risk ordinal. A separate event under the same
    # execution ID elects the sole owner before that invocation can finish.
    assert (
        tuple(event.event_type for event in events)
        == ("prepared", "started", "started", "completed") * 2
    )
    for check, batch in zip(checks, (events[:4], events[4:]), strict=True):
        prepared, started, claimed, completed = batch
        assert all(event.check.request_key == check.request_key for event in batch)
        assert prepared.event_id == check.prepared_event_id
        assert started.event_id == check.started_event_id
        assert started.check.owner_invocation_claim_id is None
        assert claimed.check.owner_invocation_claim_id is not None
        assert claimed.check.execution_id == started.check.execution_id == check.execution_id
        assert completed.check == check


def test_supported_owner_bound_offer_round_trips_through_generic_validator() -> None:
    promotion_input = _promotion_input()
    assert promotion_input.value_receipt is not None
    unicode_trust = promotion_input.value_receipt.value_outer_set.data_trust.model_copy(
        update={"authority_ref": "data-trust://unit/дані"}
    )
    promotion_input = promotion_input.model_copy(
        update={
            "value_receipt": promotion_input.value_receipt.model_copy(
                update={
                    "value_outer_set": (
                        promotion_input.value_receipt.value_outer_set.model_copy(
                            update={"data_trust": unicode_trust}
                        )
                    )
                }
            )
        }
    )
    registry = promotion_sequence_module.load_confidence_ledger_registry(
        REPO_ROOT / promotion_sequence_module.DEFAULT_REGISTRY_RELATIVE_PATH
    )
    payload = registry.source_payload()
    data_route = next(
        item
        for item in payload["certificate_class_routes"]
        if item["certificate_class"] == "n8_data_trust_promotion_candidate"
    )
    data_route["instrument_id"] = "deterministic_owner_proof"
    data_owner_projection = promotion_sequence_module._data_trust_owner_projection(promotion_input)
    assert isinstance(data_owner_projection, dict)

    def resolve(check: ConfidenceLedgerCheck) -> OwnerCertificateEvidence:
        return OwnerCertificateEvidence(
            certificate_ref=check.certificate_ref,
            instrument_id=check.instrument_id,
            obligation_class=check.obligation_class,
            certificate_role=check.certificate_role,
            claim_polarity=check.claim_polarity,
            owner_ref="polisyos.core.contracts.value_outer_set.DataTrust",
            owner_projection=data_owner_projection,
            certificate_class=check.certificate_class,
            claim_execution_binding_hash=check.claim_execution_binding_hash,
        )

    def verify(evidence: OwnerCertificateEvidence) -> OwnerCertificateVerification:
        return OwnerCertificateVerification(
            verifier_ref="polisyos.runtime.quality.promotion_sequence._data_obligation",
            verifier_projection={
                "owner_projection_hash": recompute_confidence_owner_projection_hash(
                    evidence.owner_projection
                ),
                "claim_execution_binding_hash": evidence.claim_execution_binding_hash,
            },
            certificate_evidence_hash=recompute_confidence_owner_evidence_hash(evidence),
            claim_execution_binding_hash=evidence.claim_execution_binding_hash,
            supports_obligation=True,
        )

    session = _verification_ledger_session(
        binding=promotion_input.design_problem_binding,
        registry_source=payload,
        resolver=resolve,
        verifier=verify,
    )
    receipt = promotion_sequence_module._run_promotion_sequence_with_bound_session(
        promotion_input,
        confidence_ledger_session=session,
    )

    data = _obligation(receipt, PromotionObligationClass.DATA)
    data_check = next(
        item
        for item in session.receipt().checks
        if item.obligation_class == PromotionObligationClass.DATA
    )
    assert data.status == PromotionObligationStatus.SATISFIED, data.model_dump(mode="json")
    assert data_check.owner_binding is not None
    assert data_check.owner_binding.owner_projection_hash == (
        recompute_confidence_owner_projection_hash(data_owner_projection)
    )
    assert data.risk_spend is not None
    assert data.risk_spend.deterministic_proof is True
    assert receipt.owner_projection.epoch_validity_projection is None
    assert (
        promotion_sequence_module._validate_promotion_receipt_with_bound_session(
            receipt,
            repo_root=REPO_ROOT,
            candidate_summary=None,
            design_problem=None,
            value_receipt=None,
            open_world_resolver=None,
            epoch_validity_resolver=None,
            promotion_evidence_resolver=None,
            confidence_ledger_session=session,
            expected_authority_provenance="verification",
        )
        == ()
    )


def test_owner_content_change_rebinds_offer_even_when_owner_ref_is_stable() -> None:
    original = _promotion_input()
    assert original.value_receipt is not None
    original_trust = original.value_receipt.value_outer_set.data_trust
    changed_trust = original_trust.model_copy(
        update={"trust_cap": 0.8, "trust_multiplier": 0.8, "promotion_floor": 0.7}
    )
    changed_outer = original.value_receipt.value_outer_set.model_copy(
        update={"data_trust": changed_trust}
    )
    changed_receipt = original.value_receipt.model_copy(update={"value_outer_set": changed_outer})
    changed = original.model_copy(update={"value_receipt": changed_receipt})
    registry = promotion_sequence_module.load_confidence_ledger_registry(
        REPO_ROOT / promotion_sequence_module.DEFAULT_REGISTRY_RELATIVE_PATH
    )

    original_offer = next(
        item
        for item in promotion_sequence_module._promotion_certificate_offers(
            original,
            registry=registry,
        )
        if item.certificate_class == "n8_data_trust_promotion_candidate"
    )
    changed_offer = next(
        item
        for item in promotion_sequence_module._promotion_certificate_offers(
            changed,
            registry=registry,
        )
        if item.certificate_class == "n8_data_trust_promotion_candidate"
    )

    assert original_offer.certificate_ref == changed_offer.certificate_ref
    assert original_offer.owner_projection_hash != changed_offer.owner_projection_hash
    assert original_offer.claim.claim_scope_ref != changed_offer.claim.claim_scope_ref
    session = _verification_ledger_session(binding=original.design_problem_binding)
    promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
        original, confidence_ledger_session=session
    )

    promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
        changed, confidence_ledger_session=session
    )

    data_checks = [
        item
        for item in session.receipt().checks
        if item.obligation_class == PromotionObligationClass.DATA
    ]
    assert len(data_checks) == 2
    assert len({item.request_key for item in data_checks}) == 2
    assert len({item.request_fingerprint for item in data_checks}) == 2


def test_candidate_content_change_rebinds_offer_even_when_candidate_id_is_stable() -> None:
    original = _promotion_input()
    changed_summary = original.candidate_summary.model_copy(update={"content_hash": _hash("7")})
    changed = original.model_copy(update={"candidate_summary": changed_summary})
    registry = promotion_sequence_module.load_confidence_ledger_registry(
        REPO_ROOT / promotion_sequence_module.DEFAULT_REGISTRY_RELATIVE_PATH
    )

    original_offers = promotion_sequence_module._promotion_certificate_offers(
        original,
        registry=registry,
    )
    changed_offers = promotion_sequence_module._promotion_certificate_offers(
        changed,
        registry=registry,
    )
    assert all(
        original_offer.claim.claim_scope_ref != changed_offer.claim.claim_scope_ref
        for original_offer, changed_offer in zip(original_offers, changed_offers, strict=True)
    )
    session = _verification_ledger_session(binding=original.design_problem_binding)
    promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
        original, confidence_ledger_session=session
    )

    promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
        changed, confidence_ledger_session=session
    )

    checks = session.receipt().checks
    assert len(checks) == 4
    assert len({item.request_key for item in checks}) == 4
    assert len({item.request_fingerprint for item in checks}) == 4


def test_unknown_non_calibration_offer_fail_closes_before_spend() -> None:
    offer = _probabilistic_offer(PromotionObligationClass.DATA).model_copy(
        update={"certificate_class": "unregistered_future_certificate_class"}
    )
    promotion_input = _promotion_input(certificate_offers=(offer,))
    session = _verification_ledger_session(binding=promotion_input.design_problem_binding)

    with pytest.raises(ConfidenceLedgerError, match="certificate_class_route_missing"):
        promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
            promotion_input,
            confidence_ledger_session=session,
        )

    assert session.receipt().total_spend.fraction == 0
    assert session.receipt().checks == ()


def test_n9_receipt_authorizes_only_narrow_projection_and_current_head() -> None:
    receipt = _run(_promotion_input())
    payload = receipt.model_dump(mode="json")

    assert "confidence_ledger_receipt" not in payload
    assert receipt.confidence_ledger_scope_ref == (receipt.confidence_ledger_projection.scope_id)
    assert receipt.confidence_ledger_head_id == (receipt.confidence_ledger_projection.head_event_id)
    assert receipt.confidence_ledger_head_ref == (
        receipt.confidence_ledger_projection.head_event_ref
    )


def test_n9_owner_replay_projection_round_trips_through_json() -> None:
    session, receipt = _verify_obligation_receipt(_promotion_input())

    restored = CanonicalPromotionReceipt.model_validate(receipt.model_dump(mode="json"))

    assert restored == receipt
    assert _validate_verified_receipt(session, restored) == ()


def test_ungrounded_candidate_stays_shadow_by_real_grounding_owner() -> None:
    receipt = _run(
        _promotion_input(
            summary=_summary(current_valid=False, grounding_status="grounded_shadow"),
        )
    )

    assert receipt.promoted is False
    assert "identification:single_obligation_fail" in receipt.refusal_reasons


def test_uncalibrated_candidate_stays_shadow() -> None:
    value = _value_receipt(calibration_status="blocked")
    receipt = _run(_promotion_input(value_receipt=value))

    assert receipt.promoted is False
    assert "calibration:single_obligation_fail" in receipt.refusal_reasons


def test_untransportable_candidate_stays_shadow() -> None:
    value = _value_receipt(transport_status="blocked")
    receipt = _run(_promotion_input(value_receipt=value))

    assert receipt.promoted is False
    assert "slot:single_obligation_fail" in receipt.refusal_reasons


def test_timeout_knob_cannot_decide_effect_or_fabricate_block() -> None:
    receipt = _run(_promotion_input(force_proof_timeout=True))

    assert receipt.promoted is False
    assert receipt.status == "shadow"
    effect = _obligation(receipt, PromotionObligationClass.EFFECT)
    assert effect.status == PromotionObligationStatus.UNKNOWN
    assert effect.reason == PromotionFailClosedReason.UNKNOWN
    assert effect.semantic_scope == "real_semantics"
    assert "effect:unknown" in receipt.refusal_reasons


def test_lower_boundary_wins_over_optimistic_declared_transform() -> None:
    receipt = _run(
        _promotion_input(
            declared_authority_transform={
                "requested_evidence_kind": "measurement",
                "requested_decision_grade": "decision_admissible",
            }
        )
    )

    assert receipt.promoted is False
    assert receipt.computed_authority_boundary.decision_grade == "advisory_admissible"
    assert receipt.authority_derivation_trace is None
    assert "calibration:single_obligation_fail" in receipt.refusal_reasons


def test_no_self_promotion_rejected_by_trace_guard() -> None:
    artifact = ArtifactRef(
        artifact_id="n9.self.promotion",
        artifact_type="runtime.quality.n9_promotion_receipt",
        content_hash=_hash("1"),
        schema_ref="policyos.policy_design_case.layer3_gy.n9_promotion.v2",
        uri="pdc://n9/self",
        version="v1",
    )

    with pytest.raises(ValueError, match="authority_transform hints cannot self-promote"):
        AuthorityDerivationTrace(
            operation_invocation_id="n9.self",
            output_artifact_ref=artifact,
            declared_authority_transform={
                "requested_evidence_kind": "measurement",
                "requested_decision_grade": "decision_admissible",
            },
            computed_evidence_kind="transport",
            computed_decision_grade="advisory_admissible",
            producer_root_classes=["llm_candidate"],
            method_classification="source_flip_probe",
            applicability_result_ref="n9://probe",
            resulting_authority_boundary_ref="n9.self.boundary",
            transform_mismatch_disposition="upgraded",
        )


@_requires_cp_sat
def test_selected_catalog_kref_replays_through_effect_bridge_to_cg2_consumer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.runtime.quality.promotion_sequence import (
        CredalReferencePromotabilityProjection,
        _input_from_owner_projection,
        _owner_projection_from_input,
        _resolve_cg2_owner_promotability,
    )
    from tests.unit.runtime.quality.test_credal_reference import (
        _build_n4_reference_from_selected_catalog,
        _selected_n4_catalog_source,
        _write_n4_catalog,
    )

    catalog_root = (tmp_path / "catalog-root").resolve()
    selected_rows = (
        ("selected-a", "tax", "policy.tax_rate", "a", 0.92, "A canonical", False, 0.0),
        (
            "selected-a",
            "raw unknown",
            "unmapped.canonical",
            "a",
            0.89,
            "A other",
            False,
            0.0,
        ),
    )
    snapshot_root = catalog_root / "snapshots" / "catalog-a"
    database_path = snapshot_root / "datasets" / "graph" / "dataset_catalog.duckdb"
    _write_n4_catalog(database_path, selected_rows)
    source = _selected_n4_catalog_source(catalog_root, snapshot_root)
    selected_reference = _build_n4_reference_from_selected_catalog(
        monkeypatch,
        catalog_root,
        source,
    )
    source_profile = selected_reference.data_forge_catalog_source_profile
    assert source_profile is not None

    legacy_fixture = _credal_reference()
    edges = {**legacy_fixture.essential_edges, **selected_reference.essential_edges}
    components = _component_versions(
        edges,
        world_model_record_hash=selected_reference.component_versions["WMR"],
        l2_source_profile_hash=selected_reference.component_versions.get("L2_SOURCE_PROFILE"),
        data_forge_catalog_profile_hash=source_profile.content_hash,
    )
    reference_hash = _reference_hash(
        component_versions=components,
        edge_index=edges,
        as_of=selected_reference.as_of,
        schema_version=CREDAL_REFERENCE_SCHEMA_VERSION,
    )
    reference = CredalReference(
        schema_version=CREDAL_REFERENCE_SCHEMA_VERSION,
        reference_epoch="kref:" + reference_hash.removeprefix("sha256:")[:16],
        reference_hash=reference_hash,
        as_of=selected_reference.as_of,
        component_versions=components,
        essential_edges=edges,
        data_forge_catalog_source_profile=source_profile,
    )
    _, decision = _cg2_contract_bind(reference)
    promotion_input = _promotion_input(
        credal_reference=reference,
        grounding_decision_certificate=decision,
    )
    repository = promotion_sequence_module.N9PromotionEvidenceBridgeRepository(
        store=FileSystemCAS(tmp_path / "cas")
    )
    bound = promotion_sequence_module._bind_production_promotion_evidence(
        promotion_input,
        context={"effect_obligation_writer_input": _effect_writer_input(promotion_input)},
        repository=repository,
    )
    effect_refs = tuple(
        ref for ref in bound.producer_root_refs if ref.artifact_type == "N9EffectObligationBridge"
    )
    assert len(effect_refs) == 1

    owner_projection = _owner_projection_from_input(bound)
    replay_input = _input_from_owner_projection(owner_projection, repo_root=None)
    assert type(replay_input.credal_reference) is CredalReferencePromotabilityProjection
    assert _resolve_cg2_owner_promotability(replay_input).resolution is None

    resolution, replayed_reference = repository.resolve_with_credal_reference(
        bridge_ref=effect_refs[0],
        promotion_input=replay_input,
        evidence_kind="effect_obligation",
    )
    assert resolution.status == "established"
    assert replayed_reference == reference
    assert replayed_reference is not None
    assert replayed_reference.data_forge_catalog_source_profile == source_profile

    session, receipt = _verify_obligation_receipt(replay_input, resolver=repository)
    effect = _obligation(receipt, PromotionObligationClass.EFFECT)
    assert effect.status == PromotionObligationStatus.SATISFIED
    assert type(receipt.owner_projection.credal_reference) is CredalReferencePromotabilityProjection
    assert (
        _validate_verified_receipt(session, receipt, promotion_evidence_resolver=repository) == ()
    )

    empty_repository = promotion_sequence_module.N9PromotionEvidenceBridgeRepository(
        store=FileSystemCAS(tmp_path / "empty-cas")
    )
    missing_resolution, missing_reference = empty_repository.resolve_with_credal_reference(
        bridge_ref=effect_refs[0],
        promotion_input=replay_input,
        evidence_kind="effect_obligation",
    )
    assert missing_resolution.status == "not_established"
    assert missing_reference is None


def _paged_effect_bridge_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    synthetic_edge: bool = False,
) -> tuple[
    CredalReference, Any, ArtifactRef, CanonicalPromotionInput, CanonicalPromotionInput, Any
]:
    from polisyos.runtime.quality import credal_reference as credal_reference_owner
    from tests.unit.runtime.quality.test_credal_reference import (
        _build_n4_reference_from_selected_catalog,
        _selected_n4_catalog_source,
        _write_n4_catalog,
    )

    monkeypatch.setenv("POLISYOS_RUNTIME_KREF_INDEX_MEMORY_BYTES", "0")
    catalog_root = (tmp_path / "catalog-root").resolve()
    selected_rows = (
        ("selected-a", "tax", "policy.tax_rate", "a", 0.92, "A canonical", False, 0.0),
        ("selected-a", "raw unknown", "unmapped.canonical", "a", 0.89, "A other", False, 0.0),
    )
    snapshot_root = catalog_root / "snapshots" / "catalog-a"
    database_path = snapshot_root / "datasets" / "graph" / "dataset_catalog.duckdb"
    _write_n4_catalog(database_path, selected_rows)
    selected_reference = _build_n4_reference_from_selected_catalog(
        monkeypatch,
        catalog_root,
        _selected_n4_catalog_source(catalog_root, snapshot_root),
    )
    profile = selected_reference.data_forge_catalog_source_profile
    assert profile is not None
    edges = {
        **_credal_reference().essential_edges,
        **selected_reference.essential_edges,
    }
    if synthetic_edge:
        edge = next(iter(edges.values()))
        edges[edge.key] = replace(
            edge,
            provenance={**edge.provenance, "synthetic": True},
            content_hash="",
        ).with_content_hash()
    components = _component_versions(
        edges,
        world_model_record_hash=selected_reference.component_versions["WMR"],
        l2_source_profile_hash=selected_reference.component_versions.get("L2_SOURCE_PROFILE"),
        data_forge_catalog_profile_hash=profile.content_hash,
    )
    reference_hash = _reference_hash(
        component_versions=components,
        edge_index=edges,
        as_of=selected_reference.as_of,
        schema_version=CREDAL_REFERENCE_SCHEMA_VERSION,
    )
    index_builder = credal_reference_owner._CredalReferenceEdgeIndexBuilder(
        credal_reference_owner.resolve_credal_reference_index_storage_policy()
    )
    try:
        for edge in edges.values():
            index_builder.add(edge)
        assert (
            index_builder.reference_hash(
                component_versions=components,
                as_of=selected_reference.as_of,
                schema_version=CREDAL_REFERENCE_SCHEMA_VERSION,
            )
            == reference_hash
        )
        disk_edges = index_builder.seal()
    finally:
        index_builder.close()
    reference = CredalReference(
        schema_version=CREDAL_REFERENCE_SCHEMA_VERSION,
        reference_epoch="kref:" + reference_hash.removeprefix("sha256:")[:16],
        reference_hash=reference_hash,
        as_of=selected_reference.as_of,
        component_versions=components,
        essential_edges=disk_edges,
        data_forge_catalog_source_profile=profile,
    )
    _, decision = _cg2_contract_bind(reference)
    promotion_input = _promotion_input(
        credal_reference=reference,
        grounding_decision_certificate=decision,
    )
    repository = promotion_sequence_module.N9PromotionEvidenceBridgeRepository(
        store=FileSystemCAS(tmp_path / "cas")
    )
    bound = promotion_sequence_module._bind_production_promotion_evidence(
        promotion_input,
        context={"effect_obligation_writer_input": _effect_writer_input(promotion_input)},
        repository=repository,
    )
    effect_refs = tuple(
        ref for ref in bound.producer_root_refs if ref.artifact_type == "N9EffectObligationBridge"
    )
    assert len(effect_refs) == 1
    owner_projection = promotion_sequence_module._owner_projection_from_input(bound)
    replay_input = promotion_sequence_module._input_from_owner_projection(
        owner_projection,
        repo_root=None,
    )
    source_core_ref = core_artifacts.ArtifactRef(
        artifact_id=core_artifacts.ArtifactID(effect_refs[0].artifact_id),
        kind=promotion_sequence_module._PROMOTION_EVIDENCE_BRIDGE_KIND,
        media_type="application/vnd.polisyos.chronology+json",
        manifest_profile_sha256=effect_refs[0].manifest_profile_sha256,
    )
    source_input = repository._store.get_manifest(source_core_ref).inputs[0]
    source_ref = core_artifacts.ArtifactRef(
        artifact_id=source_input.artifact_id,
        kind=promotion_sequence_module._EFFECT_OBLIGATION_SOURCE_KIND,
        media_type="application/vnd.polisyos.chronology+json",
        manifest_profile_sha256=source_input.manifest_profile_sha256,
    )
    source_manifest = repository._store.get_manifest(source_ref)
    source = repository._read_effect_obligation_source(source_ref, source_manifest)
    return reference, repository, effect_refs[0], promotion_input, replay_input, source


@_requires_cp_sat
def test_paged_effect_bridge_resolves_missing_page_then_recovers_before_authority_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.runtime.quality.credal_replay import CredalReplayPages

    reference, repository, bridge_ref, _promotion_input_value, replay_input, source = (
        _paged_effect_bridge_fixture(tmp_path, monkeypatch)
    )
    assert type(source.credal_reference) is CredalReplayPages
    assert (
        source.schema_version == promotion_sequence_module._EFFECT_OBLIGATION_SOURCE_SCHEMA_VERSION
    )
    assert source.synthetic is None
    edge_statuses = {edge.status for edge in reference.iter_edges_sorted(order_by="key")}
    assert "confirmed" in edge_statuses
    assert "incomplete" in edge_statuses
    bridge_core_ref = core_artifacts.ArtifactRef(
        artifact_id=core_artifacts.ArtifactID(bridge_ref.artifact_id),
        kind=promotion_sequence_module._PROMOTION_EVIDENCE_BRIDGE_KIND,
        media_type="application/vnd.polisyos.chronology+json",
        manifest_profile_sha256=bridge_ref.manifest_profile_sha256,
    )
    source_input = repository._store.get_manifest(bridge_core_ref).inputs[0]
    source_ref = core_artifacts.ArtifactRef(
        artifact_id=source_input.artifact_id,
        kind=promotion_sequence_module._EFFECT_OBLIGATION_SOURCE_KIND,
        media_type="application/vnd.polisyos.chronology+json",
        manifest_profile_sha256=source_input.manifest_profile_sha256,
    )
    assert repository._store.get_manifest(source_ref).inputs == list(
        source.credal_reference.input_refs()
    )

    resolution, replayed_reference = repository.resolve_with_credal_reference(
        bridge_ref=bridge_ref,
        promotion_input=replay_input,
        evidence_kind="effect_obligation",
    )
    assert resolution.status == "established"
    assert replayed_reference == reference

    first_page = source.credal_reference.page_refs[0]
    read_bytes = repository._store.get_bytes
    with monkeypatch.context() as page_loss:

        def _without_first_page(selector):
            selected_id = getattr(selector, "artifact_id", selector)
            if str(selected_id) == str(first_page.artifact_id):
                raise FileNotFoundError("credal replay page missing")
            return read_bytes(selector)

        page_loss.setattr(repository._store, "get_bytes", _without_first_page)
        missing_resolution, missing_reference = repository.resolve_with_credal_reference(
            bridge_ref=bridge_ref,
            promotion_input=replay_input,
            evidence_kind="effect_obligation",
        )
        assert missing_resolution.status == "not_established"
        assert missing_reference is None

    recovered_resolution, recovered_reference = repository.resolve_with_credal_reference(
        bridge_ref=bridge_ref,
        promotion_input=replay_input,
        evidence_kind="effect_obligation",
    )
    assert recovered_resolution.status == "established"
    assert recovered_reference == reference


@_requires_cp_sat
def test_paged_effect_bridge_carries_synthetic_ancestry_as_blocked_outcome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.runtime.quality.credal_replay import CredalReplayPages

    reference, repository, bridge_ref, promotion_input, _replay_input, source = (
        _paged_effect_bridge_fixture(tmp_path, monkeypatch, synthetic_edge=True)
    )
    assert type(source.credal_reference) is CredalReplayPages
    assert source.credal_reference.synthetic is True
    assert source.synthetic is True
    resolution, replayed_reference = repository.resolve_with_credal_reference(
        bridge_ref=bridge_ref,
        promotion_input=promotion_input,
        evidence_kind="effect_obligation",
    )
    assert resolution.status == "refused"
    assert resolution.limitation_code == "synthetic_evidence_cannot_grant_authority"
    assert replayed_reference == reference


@_requires_cp_sat
def test_effect_obligation_inline_v1_and_v2_sources_replay_with_exact_history(
    tmp_path: Path,
) -> None:
    from polisyos.runtime.quality.promotion_sequence import (
        _EFFECT_OBLIGATION_OWNER_REF,
        _EFFECT_OBLIGATION_SOURCE_KIND,
        _EFFECT_OBLIGATION_V1_SCHEMA_VERSION,
        _EFFECT_OBLIGATION_V2_SCHEMA_VERSION,
        _PROMOTION_EVIDENCE_BRIDGE_KIND,
        _EffectObligationProducerRecord,
    )

    promotion_input = _promotion_input()
    reference = promotion_input.credal_reference
    assert isinstance(reference, CredalReference)
    repository = promotion_sequence_module.N9PromotionEvidenceBridgeRepository(
        store=FileSystemCAS(tmp_path / "cas")
    )
    current_bridge = repository.persist_effect_obligation(
        promotion_input=promotion_input,
        **_effect_writer_input(promotion_input),
    )
    current_resolution, current_reference = repository.resolve_with_credal_reference(
        bridge_ref=current_bridge,
        promotion_input=promotion_input,
        evidence_kind="effect_obligation",
    )
    assert current_resolution.status in {"established", "refused"}
    assert current_reference == reference

    bridge_core_ref = core_artifacts.ArtifactRef(
        artifact_id=core_artifacts.ArtifactID(current_bridge.artifact_id),
        kind=_PROMOTION_EVIDENCE_BRIDGE_KIND,
        media_type="application/vnd.polisyos.chronology+json",
        manifest_profile_sha256=current_bridge.manifest_profile_sha256,
    )
    source_input = repository._store.get_manifest(bridge_core_ref).inputs[0]
    source_ref = core_artifacts.ArtifactRef(
        artifact_id=source_input.artifact_id,
        kind=_EFFECT_OBLIGATION_SOURCE_KIND,
        media_type="application/vnd.polisyos.chronology+json",
        manifest_profile_sha256=source_input.manifest_profile_sha256,
    )
    source_record = promotion_sequence_module._read_model(
        store=repository._store,
        ref=source_ref,
        model=_EffectObligationProducerRecord,
        kind=_EFFECT_OBLIGATION_SOURCE_KIND,
    )
    assert type(source_record) is _EffectObligationProducerRecord
    assert source_record.schema_version == _EFFECT_OBLIGATION_V2_SCHEMA_VERSION
    assert repository._store.get_manifest(source_ref).inputs == []

    historical_payload = source_record.model_dump(mode="json")
    historical_payload["schema_version"] = _EFFECT_OBLIGATION_V1_SCHEMA_VERSION
    historical_payload.pop("synthetic", None)
    historical_source = _EffectObligationProducerRecord.model_validate(historical_payload)
    assert "synthetic" not in historical_source.model_dump(mode="json")
    historical_ref, historical_semantic_hash, _raw = promotion_sequence_module._persist_model(
        store=repository._store,
        value=historical_source,
        kind=_EFFECT_OBLIGATION_SOURCE_KIND,
        selected_profile=True,
    )
    historical_bridge = repository._persist_bridge(
        promotion_input=promotion_input,
        evidence_kind="effect_obligation",
        source_owner_ref=_EFFECT_OBLIGATION_OWNER_REF,
        source_ref=historical_ref,
        source_artifact_kind=_EFFECT_OBLIGATION_SOURCE_KIND,
        source_semantic_hash=historical_semantic_hash,
        source_schema_ref=_EFFECT_OBLIGATION_V1_SCHEMA_VERSION,
        source_root_ref=None,
        disposition=historical_source.disposition,
        limitation_code=historical_source.limitation_code,
    )
    historical_resolution, historical_reference = repository.resolve_with_credal_reference(
        bridge_ref=historical_bridge,
        promotion_input=promotion_input,
        evidence_kind="effect_obligation",
    )
    assert historical_resolution.status == current_resolution.status
    assert historical_reference == reference


@_requires_cp_sat
def test_paged_effect_obligation_preserves_synthetic_ancestry_and_blocks_authority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.runtime.quality.credal_replay import CredalReplayPages

    base = _credal_reference()
    selected = next(iter(base.essential_edges.values()))
    synthetic_edge = replace(
        selected,
        provenance={**selected.provenance, "synthetic": True},
        content_hash="",
    ).with_content_hash()
    edges = {**base.essential_edges, synthetic_edge.key: synthetic_edge}
    components = _component_versions(
        edges,
        world_model_record_hash=base.component_versions["WMR"],
    )
    reference_hash = _reference_hash(
        component_versions=components,
        edge_index=edges,
        as_of=base.as_of,
        schema_version=base.schema_version,
    )
    synthetic_reference = CredalReference(
        schema_version=base.schema_version,
        reference_epoch="kref:" + reference_hash.removeprefix("sha256:")[:16],
        reference_hash=reference_hash,
        as_of=base.as_of,
        component_versions=components,
        essential_edges=edges,
    )
    monkeypatch.setenv("POLISYOS_RUNTIME_KREF_INDEX_MEMORY_BYTES", "0")
    _, decision = _cg2_contract_bind(synthetic_reference)
    promotion_input = _promotion_input(
        credal_reference=synthetic_reference,
        grounding_decision_certificate=decision,
    )
    repository = promotion_sequence_module.N9PromotionEvidenceBridgeRepository(
        store=FileSystemCAS(tmp_path / "cas")
    )
    bridge_ref = repository.persist_effect_obligation(
        promotion_input=promotion_input,
        **_effect_writer_input(promotion_input),
    )
    bridge_core_ref = core_artifacts.ArtifactRef(
        artifact_id=core_artifacts.ArtifactID(bridge_ref.artifact_id),
        kind=promotion_sequence_module._PROMOTION_EVIDENCE_BRIDGE_KIND,
        media_type="application/vnd.polisyos.chronology+json",
        manifest_profile_sha256=bridge_ref.manifest_profile_sha256,
    )
    source_input = repository._store.get_manifest(bridge_core_ref).inputs[0]
    source_ref = core_artifacts.ArtifactRef(
        artifact_id=source_input.artifact_id,
        kind=promotion_sequence_module._EFFECT_OBLIGATION_SOURCE_KIND,
        media_type="application/vnd.polisyos.chronology+json",
        manifest_profile_sha256=source_input.manifest_profile_sha256,
    )
    source_manifest = repository._store.get_manifest(source_ref)
    source = repository._read_effect_obligation_source(source_ref, source_manifest)
    assert type(source) is promotion_sequence_module._EffectObligationProducerRecord
    assert type(source.credal_reference) is CredalReplayPages
    assert source.credal_reference.synthetic is True
    assert source.synthetic is True
    resolution, replayed_reference = repository.resolve_with_credal_reference(
        bridge_ref=bridge_ref,
        promotion_input=promotion_input,
        evidence_kind="effect_obligation",
    )
    assert resolution.status == "refused"
    assert resolution.limitation_code == "synthetic_evidence_cannot_grant_authority"
    assert replayed_reference == synthetic_reference


def test_v3_owner_projection_keeps_kref_narrow_until_full_record_resolves() -> None:
    from polisyos.runtime.quality.promotion_sequence import (
        CredalReferencePromotabilityProjection,
        _input_from_owner_projection,
        _owner_projection_from_input,
        _resolve_cg2_owner_promotability,
    )

    marker = CredalReferencePromotabilityProjection(
        schema_version=CREDAL_REFERENCE_SCHEMA_VERSION,
        reference_epoch="kref:selected-v3-marker",
        reference_hash=_hash("8"),
        as_of="2026-10-14",
    )
    owner_input = _promotion_input(credal_reference=marker)
    projection = _owner_projection_from_input(owner_input)
    replay = _input_from_owner_projection(projection, repo_root=None)

    assert type(replay.credal_reference) is CredalReferencePromotabilityProjection
    assert _resolve_cg2_owner_promotability(replay).resolution is None


def test_no_cg2_owner_grant_stays_shadow() -> None:
    receipt = _run(
        _promotion_input(
            grounding_decision_certificate=None,
            credal_reference=None,
        )
    )

    assert receipt.promoted is False
    assert "identification:single_obligation_fail" in receipt.refusal_reasons
    assert (
        "resolve_grounding_decision_promotability"
        in _obligation(
            receipt,
            PromotionObligationClass.IDENTIFICATION,
        ).owner_ref
    )


def test_cg2_open_admissibility_obligation_keeps_promotion_red() -> None:
    from tests.unit.runtime.quality.test_grounding_bind import _reference
    from tests.unit.runtime.quality.test_grounding_relation import _synonym_probe

    proposal = _synonym_probe()
    # Declared legal associations fail earlier at the robust support gate.
    declared = _credal_reference()
    unsupported = GroundingBindGate(declared).certificate_for(
        GroundingRelationEngine(declared).certificate_for(
            proposal, proposal_id="n9-cg2-declared-law"
        )
    )
    assert unsupported.decisive_reason == "robust_singleton_empty"
    assert unsupported.safe_t.safe_atom_ids == ()
    assert unsupported.open_obligations == ("admissibility_closed",)
    assert not unsupported.production_promotable
    unsupported_receipt = _run(
        _promotion_input(grounding_decision_certificate=unsupported, credal_reference=declared)
    )
    assert not unsupported_receipt.promoted
    assert "identification:single_obligation_fail" in unsupported_receipt.refusal_reasons
    assert (
        _obligation(unsupported_receipt, PromotionObligationClass.IDENTIFICATION).status
        == PromotionObligationStatus.FAILED
    )

    # Isolate the independent admissibility refusal with a supported singleton.
    reference = _reference(include_legal_associations=False)
    engine = GroundingRelationEngine(reference)
    cg1 = engine.certificate_for(
        proposal,
        proposal_id="n9-cg2-open-admissibility",
    )
    decision = GroundingBindGate(reference).certificate_for(cg1)

    receipt = _run(
        _promotion_input(
            grounding_decision_certificate=decision,
            credal_reference=reference,
        )
    )

    assert decision.authority_scope == "production"
    assert decision.synthetic is False
    assert decision.production_promotable is False
    assert decision.run_admission is not None
    assert decision.run_admission.synthetic is False
    assert decision.decision == "abstain"
    # CG2 replays a reconstructed proposal against its live candidate basis, so the
    # replay has its own content address. Assert the gate's semantic replay predicates
    # rather than equating two different CG1 artifact identities.
    assert (
        cg1.selected_relation,
        cg1.proposal_signature["hypotheses"][0]["signature"]["admissibility"],
        decision.decisive_reason,
        decision.revalidation.status,
        decision.revalidation.replayed,
        decision.revalidation.replayed_selected_relation,
        decision.revalidation.selected_relation_reproduced,
        decision.revalidation.selected_atom_reproduced,
        decision.revalidation.critical_contradictions_reproduced,
        decision.revalidation.critical_contradiction_tuple_reproduced,
        decision.revalidation.not_more_permissive_than_full,
        decision.revalidation.currentness_reasons,
        decision.revalidation.replayed_content_hash is not None,
    ) == (
        "certified-specialization",
        "candidate_unverified",
        "open_obligation",
        "passed",
        True,
        "certified-specialization",
        True,
        True,
        True,
        True,
        True,
        (),
        True,
    )
    assert decision.safe_t.robust_singleton is True
    assert decision.open_obligations == ("admissibility_closed",)
    assert receipt.promoted is False
    identification = _obligation(receipt, PromotionObligationClass.IDENTIFICATION)
    assert identification.status == PromotionObligationStatus.FAILED
    assert "identification:single_obligation_fail" in receipt.refusal_reasons
    assert "not_bind_decision" in identification.detail


def test_contract_testing_bind_receipt_is_intrinsically_non_promotable() -> None:
    receipt = _run(_promotion_input())

    assert receipt.promoted is False
    assert receipt.promotion_lane == "contract_testing"
    assert receipt.consumer_promotable is False
    assert receipt.cg2_resolution_reason == "synthetic_input_cannot_grant_authority"
    assert receipt.non_promotable_reason == "verification_only_replay"


def test_scope_insufficient_obligation_does_not_vacuously_pass() -> None:
    session, receipt = _verify_obligation_receipt(_promotion_input(g4_governed_promotion_ref=None))

    assert receipt.promoted is False
    assert receipt.consumer_promotable is False
    param = _obligation(receipt, PromotionObligationClass.PARAM)
    assert param.status == PromotionObligationStatus.SCOPE_INSUFFICIENT
    assert param.semantic_scope == "scope_insufficient"
    vacuous_value = param.model_copy(
        update={
            "status": PromotionObligationStatus.SATISFIED,
            "reason": None,
            "semantic_scope": "scope_insufficient",
        }
    )
    obligations = tuple(
        vacuous_value
        if item.obligation_role == "class_gate"
        and item.obligation_class == PromotionObligationClass.PARAM
        else item
        for item in receipt.obligations
    )
    gate_outcome_hash = _gate_outcome_hash(obligations)
    edited = receipt.model_copy(
        update={
            "obligations": obligations,
            "gate_outcome_hash": gate_outcome_hash,
        }
    )

    issues = _validate_verified_receipt(session, edited)

    assert {issue["code"] for issue in issues} == {"obligation_class_vacuously_passed"}


def test_scope_insufficient_cannot_mint_production_authority() -> None:
    session, receipt = _verify_obligation_receipt(_promotion_input())
    edited = receipt.model_copy(
        update={
            "promoted": True,
            "promotion_lane": "production",
            "consumer_promotable": True,
        }
    )

    issues = _validate_verified_receipt(session, edited)

    assert "scope_insufficient_authority_laundering" in {issue["code"] for issue in issues}


def test_unseen_non_panel_value_receipt_flows_unchanged() -> None:
    value = _value_receipt(
        method_fqn="frontier.unseen.scenario_set@1", representation="scenario_set"
    )
    receipt = _run(_promotion_input(value_receipt=value))

    assert receipt.promoted is False
    assert receipt.value_method_family == "frontier.unseen.scenario_set@1"
    assert receipt.value_receipt_ref == value.value_ref


def test_forged_g4_ref_is_refused_by_owner_resolution() -> None:
    receipt = _run(_promotion_input(g4_governed_promotion_ref="pdc://fake/g4/not-resolved"))

    assert receipt.promoted is False
    param = _obligation(receipt, PromotionObligationClass.PARAM)
    assert param.status == PromotionObligationStatus.FAILED
    assert "governed_promotion_record_not_found" in param.detail


def test_gyk_witness_pointer_is_not_a_supported_input() -> None:
    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        _promotion_input(entailment_witness_ref="gyk://forged-witness")


def test_invented_measurement_marker_does_not_supply_authority() -> None:
    value = _value_receipt()
    marked_value = value.value_outer_set.model_copy(
        update={"calibration_scope": {"measurement_status": "pass"}}
    )
    receipt = _run(
        _promotion_input(value_receipt=value.model_copy(update={"value_outer_set": marked_value}))
    )
    measurement = _obligation(receipt, PromotionObligationClass.MEASUREMENT)
    assert measurement.status == PromotionObligationStatus.SCOPE_INSUFFICIENT
    assert measurement.owner_ref.endswith("MeasurementRootProducer.produce_from_fabric_fetch")
    assert "evidence_not_established" in measurement.detail


def _independence_portfolio_design() -> dict[str, object]:
    return {
        "schema_version": "policyos.runtime.policy_design_case.evidence_portfolio_design.v1",
        "portfolio_id": "portfolio-n9-dependent",
        "claim_ids": ["claim-n9"],
        "predeclared": True,
        "declared_at": "2026-08-30T08:00:00+00:00",
        "declared_before_producer_execution": True,
        "authority_level": "production",
        "strands": [
            {
                "strand_id": "literature-strand",
                "claim_id": "claim-n9",
                "authority_level": "production",
                "candidate_data_source_families": ["academic_evidence"],
                "candidate_method_families": ["quasi_experimental_panel"],
                "defensible_specification_space": {"primary_estimand": "ATT"},
                "inclusion_rules": ["Include independently produced studies."],
                "exclusion_rules": ["Exclude duplicate reports of one study."],
                "disconfirming_lines": [{"line_id": "counter-required", "required": True}],
                "synthesis_rules": {"strategy": "effective_independence"},
                "stopping_rules": {"minimum_effective_independent_evidence_count": 2},
                "cost_proportionality": {"budget_tier": "standard"},
            }
        ],
        "candidate_data_source_families": ["academic_evidence"],
        "candidate_method_families": ["quasi_experimental_panel"],
        "inclusion_rules": ["Prefer production evidence."],
        "exclusion_rules": ["Reject raw-count inflation."],
        "disconfirming_lines": ["counter-required"],
        "synthesis_rules": {"strategy": "effective_independence"},
        "stopping_rules": {"minimum_effective_independent_evidence_count": 2},
        "cost_proportionality": {"budget_tier": "standard"},
        "cas_ref": _hash("a"),
        "runtime_event_ref": _hash("b"),
    }


def _independence_line(line_id: str, *, primary_source: str) -> dict[str, Any]:
    return {
        "schema_version": "policyos.runtime.policy_design_case.evidence_line.v1",
        "line_id": line_id,
        "portfolio_id": "portfolio-n9-dependent",
        "portfolio_strand_id": "literature-strand",
        "claim_id": "claim-n9",
        "evidence_strand": "literature",
        "polarity": "support",
        "quality_score": 1.0,
        "source_refs": [f"source:{line_id}"],
        "primary_source": primary_source,
        "retrieval_path": f"scholar-search:{line_id}",
        "source_lineage": {
            "source_id": primary_source,
            "source_ref": f"source:{line_id}",
            "lineage_refs": [f"lineage:{line_id}"],
            "corpus_id": "dataset-n9",
            "corpus_ancestry": ["dataset-n9"],
            "snapshot_id": "snapshot-n9",
            "preprocessing": "prep-n9",
            "transformation_lineage": ["transform:dataset-n9:prep-n9"],
            "retrieval_path": f"scholar-search:{line_id}",
        },
        "underlying_study_id": "study-shared-n9",
        "legal_authority": ["research-use-permit-2026"],
        "author_ids": ["author:n9"],
        "institution_ids": ["institution:n9"],
        "sponsor_ids": ["sponsor:n9"],
        "dataset_id": "dataset-n9",
        "corpus_ancestry": ["dataset-n9"],
        "snapshot_id": "snapshot-n9",
        "subject_pool": "msme-credit-applicants",
        "preprocessing_pipeline_id": "prep-n9",
        "transformation_lineage": ["transform:dataset-n9:prep-n9"],
        "method_id": f"foundry.did.{line_id}",
        "method_family": "difference_in_differences",
        "method_assumptions": ["parallel-trends", "no-anticipation"],
        "identification_strategy_id": "did-identification",
        "shared_failure_modes": ["selection-on-unobservables"],
        "proof_reuse_status": "fresh_proof",
        "llm_generation_path": {
            "model": "none",
            "prompt_ref": "deterministic-producer",
            "retrieval_ref": f"scholar-search:{line_id}",
        },
        "simulation_dgp": {
            "dgp_ref": "not_simulated",
            "calibration_ref": "not_applicable",
            "assumption_family": "not_applicable",
        },
        "participation_sample_frame": "not_participation_evidence",
        "concept_spine_refs": ["concept-spine:msme-credit"],
        "jurisdiction": "UA",
        "time_roles": {
            "publication_time": "2025-01-01",
            "retrieval_time": "2026-08-30T09:00:00+00:00",
            "legal_valid_time": "2026-01-01/2026-12-31",
        },
        "specification_id": f"spec:{line_id}",
        "producer_identity": {
            "component": "polisyos.scholar.evidence",
            "version": "2026.08.30",
            "owner": "team-science-quality",
        },
        "execution_context": {
            "run_id": "run-n9",
            "job_id": f"job:{line_id}",
            "tenant_id": "tenant-prod",
            "trace_id": f"trace:{line_id}",
        },
        "evidence_ref": _hash("c"),
        "runtime_event_ref": _hash("d"),
    }


def test_n9_fresh_repository_replays_tenant_owned_verifier_without_claiming_it(
    tmp_path: Path,
) -> None:
    from polisyos.core.artifacts.ownership import ArtifactOwnershipError
    from polisyos.core.security.tenant_context import tenant_scope

    cas_path = tmp_path / "cas"
    first_store = FileSystemCAS(cas_path, ownership_enforced=True, ownership_requires_scope=False)
    first = promotion_sequence_module.N9PromotionEvidenceBridgeRepository(store=first_store)
    input_a = CanonicalPromotionInput(
        design_problem_binding=_problem_binding(), candidate_summary=_summary()
    )
    input_b = input_a.model_copy(
        update={"candidate_summary": _summary().model_copy(update={"candidate_id": "candidate-b"})}
    )

    def produce(
        repository: Any, promotion_input: CanonicalPromotionInput, name: str
    ) -> ArtifactRef:
        return repository.persist_effective_independence(
            promotion_input=promotion_input,
            evidence_lines=(_independence_line(name, primary_source=name),),
            portfolio_designs=(_independence_portfolio_design(),),
            graph_id=f"effective-independence:{name}",
        )

    def resolve(
        repository: Any, bridge: ArtifactRef, promotion_input: CanonicalPromotionInput
    ) -> Any:
        return repository.resolve_with_credal_reference(
            bridge_ref=bridge,
            promotion_input=promotion_input,
            evidence_kind="effective_independence",
        )[0]

    with tenant_scope(None, tenant_id="tenant-a"):
        bridge_a = produce(first, input_a, "source-a")
        assert resolve(first, bridge_a, input_a).status == "established"
    with tenant_scope(None, tenant_id="tenant-b"):
        bridge_b = produce(first, input_b, "source-b")
        assert resolve(first, bridge_b, input_b).status == "established"
        assert resolve(first, bridge_a, input_a).status == "not_established"

    # Reopen the same durable ownership index with no active tenant.
    second_store = FileSystemCAS(cas_path, ownership_enforced=True, ownership_requires_scope=False)
    second = promotion_sequence_module.N9PromotionEvidenceBridgeRepository(store=second_store)
    for tenant, bridge, promotion_input in (
        ("tenant-a", bridge_a, input_a),
        ("tenant-b", bridge_b, input_b),
    ):
        with tenant_scope(None, tenant_id=tenant):
            assert resolve(second, bridge, promotion_input).status == "established"
    with tenant_scope(None, tenant_id="tenant-a"):
        assert resolve(second, bridge_b, input_b).status == "not_established"
    with pytest.raises(ArtifactOwnershipError):
        second_store.put_bytes(
            promotion_sequence_module._PROMOTION_EVIDENCE_VERIFIER_BYTES,
            core_artifacts.ArtifactWriteOptions(
                kind=promotion_sequence_module._PROMOTION_EVIDENCE_VERIFIER_KIND,
                media_type="text/plain",
            ),
        )

    # A v3-shaped record omits the new field and replays with default-owner checks.
    selector_a = core_artifacts.ArtifactRef(
        artifact_id=core_artifacts.ArtifactID(bridge_a.artifact_id),
        kind=promotion_sequence_module._PROMOTION_EVIDENCE_BRIDGE_KIND,
        media_type="application/vnd.polisyos.chronology+json",
        manifest_profile_sha256=bridge_a.manifest_profile_sha256,
    )
    with tenant_scope(None, tenant_id="tenant-a"):
        payload_a = json.loads(second_store.get_bytes(selector_a))
        legacy_payload = dict(payload_a)
        legacy_payload["schema_version"] = (
            "policyos.policy_design_case.layer3_gy.n9_evidence_bridge.v3"
        )
        legacy_payload.pop("verifier_provenance_manifest_profile_sha256")
        legacy = promotion_sequence_module.N9PromotionEvidenceBridgeRecord.model_validate(
            legacy_payload
        )
        assert legacy.model_dump(mode="json", exclude_none=True) == legacy_payload
        legacy_semantic = legacy.model_dump(mode="json")
        assert "verifier_provenance_manifest_profile_sha256" not in legacy_semantic
        source_inputs = second_store.get_manifest(selector_a).inputs
        legacy_ref, _, _ = promotion_sequence_module._persist_model(
            store=second_store,
            value=legacy,
            kind=promotion_sequence_module._PROMOTION_EVIDENCE_BRIDGE_KIND,
            inputs=source_inputs,
            selected_profile=True,
        )
        assert json.loads(second_store.get_bytes(legacy_ref)) == legacy_payload
        old_bridge = bridge_a.model_copy(
            update={
                "artifact_id": str(legacy_ref.artifact_id),
                "uri": f"cas://{legacy_ref.artifact_id}",
                "content_hash": gy_content_hash(legacy_semantic),
                "schema_ref": legacy_payload["schema_version"],
                "version": "v3",
                "manifest_profile_sha256": legacy_ref.manifest_profile_sha256,
            }
        )
        assert resolve(second, old_bridge, input_a).status == "established"
        with pytest.raises(ValueError, match="evidence_bridge_verifier_profile_missing"):
            promotion_sequence_module.N9PromotionEvidenceBridgeRecord.model_validate(
                {
                    key: value
                    for key, value in payload_a.items()
                    if key != "verifier_provenance_manifest_profile_sha256"
                }
            )
        wrong_profile = promotion_sequence_module.N9PromotionEvidenceBridgeRecord.model_validate(
            {**payload_a, "verifier_provenance_manifest_profile_sha256": _hash("f")}
        )
        wrong_ref, _, _ = promotion_sequence_module._persist_model(
            store=second_store,
            value=wrong_profile,
            kind=promotion_sequence_module._PROMOTION_EVIDENCE_BRIDGE_KIND,
            inputs=source_inputs,
            selected_profile=True,
        )
        wrong_bridge = bridge_a.model_copy(
            update={
                "artifact_id": str(wrong_ref.artifact_id),
                "uri": f"cas://{wrong_ref.artifact_id}",
                "content_hash": gy_content_hash(wrong_profile.model_dump(mode="json")),
                "manifest_profile_sha256": wrong_ref.manifest_profile_sha256,
            }
        )
        assert resolve(second, wrong_bridge, input_a).status == "not_established"

    # Both bridges retain their own selected view of the same verifier bytes.
    selector = core_artifacts.ArtifactRef(
        artifact_id=core_artifacts.ArtifactID(bridge_b.artifact_id),
        kind=promotion_sequence_module._PROMOTION_EVIDENCE_BRIDGE_KIND,
        media_type="application/vnd.polisyos.chronology+json",
        manifest_profile_sha256=bridge_b.manifest_profile_sha256,
    )
    with tenant_scope(None, tenant_id="tenant-b"):
        payload = json.loads(second_store.get_bytes(selector))
        profile = payload["verifier_provenance_manifest_profile_sha256"]
        verifier_id = core_artifacts.ArtifactID(payload["verifier_provenance_ref"])
        assert verifier_id == core_artifacts.ArtifactID(
            promotion_sequence_module._raw_hash(
                promotion_sequence_module._PROMOTION_EVIDENCE_VERIFIER_BYTES
            )
        )
        second_store._manifest_path_for_ref(verifier_id, profile).unlink()
        assert resolve(second, bridge_b, input_b).status == "not_established"


def test_real_dependent_independence_graph_refuses_legacy_true(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        _promotion_input(effective_independence=True)

    promotion_input = _promotion_input()
    repository = promotion_sequence_module.N9PromotionEvidenceBridgeRepository(
        store=FileSystemCAS(tmp_path / "cas")
    )
    bridge_ref = repository.persist_effective_independence(
        promotion_input=promotion_input,
        evidence_lines=(
            _independence_line("publication-1", primary_source="journal"),
            _independence_line("publication-2", primary_source="working-paper"),
        ),
        portfolio_designs=(_independence_portfolio_design(),),
        graph_id="effective-independence:n9-dependent",
    )
    bridged_input = promotion_input.model_copy(update={"producer_root_refs": (bridge_ref,)})

    _, receipt = _verify_obligation_receipt(bridged_input, resolver=repository)
    rows = tuple(
        row
        for row in receipt.obligations
        if row.source_obligation_ref.endswith("#effective_independence")
    )

    assert len(rows) == 1
    assert rows[0].status == PromotionObligationStatus.FAILED
    assert rows[0].owner_ref.endswith("build_effective_independence_graph")
    assert "dependent_evidence_collapsed" in rows[0].detail
    assert "data:single_obligation_fail" in promotion_sequence_module._refusal_reasons(
        receipt.obligations,
        risk_spend=receipt.risk_spend,
    )


def test_empty_independence_graph_cannot_establish_promotion_evidence(
    tmp_path: Path,
) -> None:
    promotion_input = _promotion_input()
    repository = promotion_sequence_module.N9PromotionEvidenceBridgeRepository(
        store=FileSystemCAS(tmp_path / "cas")
    )
    bridge_ref = repository.persist_effective_independence(
        promotion_input=promotion_input,
        evidence_lines=(),
        portfolio_designs=(),
        graph_id="effective-independence:n9-empty",
    )
    bridged_input = promotion_input.model_copy(update={"producer_root_refs": (bridge_ref,)})

    _, receipt = _verify_obligation_receipt(bridged_input, resolver=repository)
    row = next(
        item
        for item in receipt.obligations
        if item.source_obligation_ref.endswith("#effective_independence")
    )

    assert row.status == PromotionObligationStatus.FAILED
    assert "no_support_evidence" in row.detail


def test_n9_measurement_refuses_catalog_metadata_without_fabric_custody(
    tmp_path: Path,
) -> None:
    """A catalog-only envelope cannot establish the current measurement obligation."""

    store = FileSystemCAS(tmp_path / "cas")
    catalog = build_slice0_fixture_catalog_graph(tmp_path)
    envelope = MeasurementRootProducer(artifact_store=store).produce_from_catalog(
        load_workspace_fixture_manifest("ua_msme_credit_worldbank_measurement"), catalog
    )
    promotion_input = _promotion_input()
    repository = promotion_sequence_module.N9PromotionEvidenceBridgeRepository(
        store=store,
        measurement_catalog=catalog,
    )
    roots = ()
    with suppress(ValueError):
        roots = (
            repository.persist_measurement_root(promotion_input=promotion_input, envelope=envelope),
        )
    current = promotion_input.model_copy(update={"producer_root_refs": roots})
    _, receipt = _verify_obligation_receipt(current, resolver=repository)
    measurement = _obligation(receipt, PromotionObligationClass.MEASUREMENT)
    assert measurement.status != PromotionObligationStatus.SATISFIED
    assert receipt.consumer_promotable is False


@pytest.fixture
def fabric_measurement_owner(tmp_path: Path):
    from tests._helpers.measurement_execution_binding import (
        measurement_execution_binding,
    )
    from tests.unit.fabric.test_retrieval_fetch_custody import (
        build_worldbank_fetch_owner,
    )

    with build_worldbank_fetch_owner(tmp_path) as owner:
        owner.problem = _d1_worldbank_problem(owner)
        owner.measurement_execution_binding = measurement_execution_binding(tmp_path)
        yield owner


@pytest.fixture
def controlled_measurement_owner(tmp_path: Path):
    from tests._helpers.measurement_execution_binding import (
        measurement_execution_binding,
    )
    from tests.unit.fabric.test_retrieval_fetch_custody import build_real_fetch_owner

    with build_real_fetch_owner(tmp_path) as owner:
        owner.measurement_execution_binding = measurement_execution_binding(tmp_path)
        yield owner


def _d1_worldbank_problem(owner):
    """Declare the recorded fixture's actual scope without scientific promotion."""

    from tests.unit.runtime.quality.test_generation_cycle import _problem

    raw_rows = [row for page in owner.http_responses.values() for row in page[1]]
    countries = sorted({row["countryiso3code"] for row in raw_rows})
    years = sorted({str(row["date"]) for row in raw_rows})
    assert countries == sorted(set(owner.frame["country_code"]))
    assert years == sorted({str(year) for year in owner.frame["year"]})
    assert len(raw_rows) == len(owner.frame)
    context = _problem(f"gy_d1_worldbank_{uuid4().hex}")
    payload = context.model_dump(mode="json")
    statement = (
        f"Read annual GDP in current US dollars for {', '.join(countries)} "
        f"during {', '.join(years)}; this controlled fixture confers no policy authority."
    )
    payload.update(
        {
            "problem_statement": statement,
            "domain": "national_accounts",
            "nl_provenance": {
                "raw_request": statement,
                "source_surface": "gy_d1_recorded_http_fixture",
            },
            "jurisdiction_time": {
                "region": ";".join(countries),
                "valid_time": ";".join(years),
                "as_of": "2024-01-01",
                "policy_time": ";".join(years),
                "data_time": ";".join(years),
            },
            "stakeholders": [
                {
                    "stakeholder_id": country.lower(),
                    "name": country,
                    "role": "recorded_observation_population",
                }
                for country in countries
            ],
            "objectives": [
                {
                    "objective_id": "gdp",
                    "description": "Read recorded annual GDP",
                    "metric_id": "gdp",
                    "direction": "maintain_range",
                }
            ],
            "outcome_of_interest": {
                "target_variable": "gdp",
                "metric_id": "gdp",
                "estimand": "recorded_annual_current_usd",
                "direction": "maintain_range",
            },
            "evidence_acquisition_needs": {
                "needs": [
                    {
                        "need_id": "gdp_source",
                        "question": "Do the returned rows agree with the registered WDI source?",
                        "required_for": "measurement_custody",
                        "status": "required",
                    }
                ]
            },
        }
    )
    return type(context).model_validate(payload)


def _fabric_measurement_envelope(
    owner, *, include_requirement=True, selected_plan: core_contracts.FetchPlan | None = None
):
    """Build measurement custody from the fixture's declared acquisition route."""

    from polisyos.core.contracts.control import DataNeed, DataResolveRequest
    from polisyos.data_forge.domains.catalog.selection import (
        validate_catalog_run_profile,
    )
    from polisyos.data_forge.read_api import catalog as catalog_read_api

    run_profile = validate_catalog_run_profile("prod_full")
    binding = owner.graph.resolve_metric_bindings(owner.plan.metric_id, top_k=1)[0]
    source_policy = catalog_read_api.load_catalog_source_registry().source_by_id(binding.source)
    assert source_policy is not None
    assert source_policy.enabled
    assert source_policy.connector_id == binding.connector_id == owner.plan.connector_id
    assert source_policy.included_in_run_profile(run_profile)
    if selected_plan is None:
        resolved = owner.service.resolve(
            DataResolveRequest(
                data_needs=[DataNeed(metric=owner.plan.metric_id)],
                mode="fastlane",
                catalog_run_profile=run_profile,
            ),
        )
        plans = list(resolved.fetch_plans)
    else:
        # The recorded owner already binds this exact plan to its graph. Its
        # temporary catalog carries no publisher release for automatic selection.
        plans = [selected_plan]
    outcome = owner.service.execute_fetch_plans(
        plans, persist_payload=True, allow_fallback=selected_plan is None
    )
    executed = outcome.previews[0]
    assert executed.fetch_receipt_ref is not None
    if not hasattr(owner, "problem"):
        from tests.unit.runtime.quality.test_generation_cycle import _problem

        owner.problem = _problem(f"gy_d1_measurement_{uuid4().hex}")
    requirement = (
        build_fabric_measurement_requirement(
            catalog=owner.graph,
            catalog_binding=owner.graph.bind_fetch_target(
                metric_id=owner.plan.metric_id,
                connector_id=executed.metric.connector_id,
                request_dataset_id=executed.metric.dataset_id,
                profile_id=owner.plan.profile_id,
                filters=owner.plan.filters,
            ),
            design_problem=owner.problem,
        )
        if include_requirement
        else None
    )
    return MeasurementRootProducer(
        artifact_store=owner.store,
        execution_scope_binding=owner.measurement_execution_binding,
    ).produce_from_fabric_fetch(
        fetch_receipt_ref=executed.fetch_receipt_ref,
        catalog=owner.graph,
        providers=owner.providers,
        design_problem=owner.problem,
        source_requirement=requirement,
    )


def _assert_fetch_payload_custody_contract(owner, evidence):
    """Assert the exact receipt-to-payload CAS contract used by ACQ-01."""

    from polisyos.fabric.retrieval.custody import FabricFetchReceipt

    receipt = FabricFetchReceipt.model_validate(
        canon.from_canonical_bytes(owner.store.get_bytes(evidence.fetch_receipt_ref.artifact_id))
    )
    result_ref = receipt.result.data
    assert isinstance(result_ref, core_artifacts.ArtifactRef)
    assert result_ref == evidence.payload.payload_ref
    assert result_ref.kind == "fabric.fetch_payload"
    assert result_ref.media_type == "application/vnd.apache.arrow.stream"
    assert receipt.payload_encoding == "pandas_arrow_ipc"

    payload_manifest = owner.store.get_manifest(result_ref.artifact_id)
    assert payload_manifest.kind == result_ref.kind
    assert payload_manifest.media_type == result_ref.media_type
    assert payload_manifest.artifact_schema == core_artifacts.SchemaInfo(
        name="polisyos.fabric.fetch_payload.v1",
        version="1.0.0",
    )
    assert payload_manifest.producer == core_artifacts.ProducerInfo(
        component="polisyos.fabric.retrieval.executor.FetchExecutor",
        version="1.0.0",
    )
    assert payload_manifest.inputs == []

    receipt_manifest = owner.store.get_manifest(evidence.fetch_receipt_ref.artifact_id)
    assert receipt_manifest.kind == "fabric.fetch_receipt"
    assert receipt_manifest.media_type == "application/json"
    assert receipt_manifest.artifact_schema == core_artifacts.SchemaInfo(
        name="polisyos.fabric.fetch_receipt.v1",
        version="1.0.0",
    )
    assert receipt_manifest.producer == payload_manifest.producer
    assert receipt_manifest.inputs == [
        core_artifacts.input_ref_from_artifact_ref(result_ref, role="fetched_payload"),
        core_artifacts.input_ref_from_artifact_ref(
            evidence.catalog_binding_ref, role="catalog_binding"
        ),
    ]
    assert receipt.result.data.artifact_id == evidence.payload.payload_ref.artifact_id
    return result_ref


def _future_substrate_registration(l5):
    return SubstrateRegistration(
        source_id="acquisition:test_future_source",
        family_id="future_observation_family",
        layer=SubstrateLayer.L4,
        coverage=SubstrateCoverage(
            coverage_score=0.42,
            coverage_kind="acquisition_receipt.coverage",
            coverage_rule_ref="receipt://acquisition/test-future-source#coverage",
            dataset_count=1,
            metric_binding_count=1,
        ),
        trust_tier=l5.trust_tiers["weak_anchor"],
        identification_mode="bounds_only",
        schema_regime=l5.latest_schema_regime(),
        data_version="future-source-v1",
        snapshot_id="future-source-snapshot-v1",
        source_snapshot_id="future-source-snapshot-v1",
        provenance_refs=("receipt://acquisition/test-future-source",),
        authority_refs=("repo://measurement_registry.json",),
    )


def test_n9_measurement_refuses_all_null_observations(fabric_measurement_owner):
    owner = fabric_measurement_owner
    complete_rows = [row for page in owner.http_responses.values() for row in page[1]]
    assert len(complete_rows) == len(owner.frame)
    for row in complete_rows:
        row["value"] = None
    _assert_invalid_recorded_observations_refused(owner, "all-null values")


def test_n9_measurement_refuses_out_of_contract_observations(fabric_measurement_owner):
    from polisyos.fabric.connectors.sources._contracts.world_bank_contracts import (
        WDI_GENERIC_CONTRACT,
    )

    owner = fabric_measurement_owner
    temporal = next(
        field
        for field in WDI_GENERIC_CONTRACT.schema.fields
        if field.name == WDI_GENERIC_CONTRACT.schema.time_dimension
    )
    source_path = next(
        mapping.source_path
        for mapping in WDI_GENERIC_CONTRACT.field_mappings
        if mapping.target_field == temporal.name
    )
    minimum, _maximum = temporal.bounds
    assert minimum is not None
    complete_rows = [row for page in owner.http_responses.values() for row in page[1]]
    assert len(complete_rows) == len(owner.frame)
    for row in complete_rows:
        assert row["value"] is not None
        row[source_path] = str(int(minimum) - 1)
    _assert_invalid_recorded_observations_refused(
        owner, "complete values outside declared temporal bounds"
    )


def _assert_invalid_recorded_observations_refused(owner, condition):
    from polisyos.fabric.retrieval.custody import FabricFetchCustodyError
    from polisyos.runtime.quality.data_forge_binding import (
        FabricMeasurementRootBindingError,
    )

    initial = _promotion_input(
        design_problem_binding=N9DesignProblemBinding.from_problem(owner.problem)
    )
    repository = promotion_sequence_module.N9PromotionEvidenceBridgeRepository(
        store=owner.store,
        execution_scope_binding=owner.measurement_execution_binding,
        measurement_catalog=owner.graph,
        measurement_providers=owner.providers,
    )
    try:
        envelope = _fabric_measurement_envelope(owner, selected_plan=owner.plan)
        bridge = repository.persist_measurement_root(promotion_input=initial, envelope=envelope)
        supplied = initial.model_copy(update={"producer_root_refs": (bridge,)})
    except (FabricFetchCustodyError, FabricMeasurementRootBindingError) as exc:
        print(f"Recorded source ({condition}) refused by owner: {exc.code}")
        supplied = initial
    receipt = promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
        supplied,
        confidence_ledger_session=_verification_ledger_session(
            binding=supplied.design_problem_binding
        ),
        promotion_evidence_resolver=repository,
    )
    measurement = _obligation(receipt, PromotionObligationClass.MEASUREMENT)
    assert measurement.status != PromotionObligationStatus.SATISFIED
    print(
        f"Recorded source ({condition}) retains catalog and schema markers; MEASUREMENT={measurement.status.value}"
    )


def test_measurement_root_refuses_changed_authority_times_before_n9(
    fabric_measurement_owner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The root owner refuses changed emission times before N9 ledger replay."""

    writer_owner = importlib.import_module("polisyos.runtime.http.services.control.artifacts")
    owner = fabric_measurement_owner
    real_write = writer_owner.write_authority_artifact
    mutated_root_times: list[tuple[str, str]] = []

    def write_wrong_time(store, payload, opts, **kwargs):
        if opts.kind == "policyos.gy.measurement_root_payload":
            kwargs["generated_at"] = kwargs["as_of_time"] = "2020-01-01T00:00:00Z"
            mutated_root_times.append((kwargs["generated_at"], kwargs["as_of_time"]))
        return real_write(store, payload, opts, **kwargs)

    monkeypatch.setattr(writer_owner, "write_authority_artifact", write_wrong_time)
    envelope = _fabric_measurement_envelope(owner, selected_plan=owner.plan)
    assert mutated_root_times == [("2020-01-01T00:00:00Z", "2020-01-01T00:00:00Z")]
    initial = _promotion_input(
        design_problem_binding=N9DesignProblemBinding.from_problem(owner.problem)
    )
    repository = promotion_sequence_module.N9PromotionEvidenceBridgeRepository(
        store=owner.store,
        execution_scope_binding=owner.measurement_execution_binding,
        measurement_catalog=owner.graph,
        measurement_providers=owner.providers,
    )
    with pytest.raises(ValueError, match="authority identity mismatch"):
        repository.persist_measurement_root(promotion_input=initial, envelope=envelope)


@pytest.mark.parametrize("mutation", ["phase", "profile", "problem", "time", "authority_role"])
def test_n9_measurement_recomputes_full_authority_identity(
    fabric_measurement_owner,
    monkeypatch,
    mutation,
):
    writer_owner = importlib.import_module("polisyos.runtime.http.services.control.artifacts")

    owner = fabric_measurement_owner
    real_write = writer_owner.write_authority_artifact
    mutated_root_times: list[tuple[str, str]] = []

    def write_wrong_identity(store, payload, opts, **kwargs):
        if opts.kind == "policyos.gy.measurement_root_payload":
            if mutation == "phase":
                kwargs["phase"] = "GY-F2"
            elif mutation == "profile":
                kwargs["effective_execution_profile"] = "gy_slice0"
            elif mutation == "problem":
                kwargs["run_id"] = "run-unrelated-problem"
                kwargs["same_input_closure"] = {
                    **kwargs["same_input_closure"],
                    "run_id": kwargs["run_id"],
                }
            elif mutation == "time":
                kwargs["generated_at"] = kwargs["as_of_time"] = "2020-01-01T00:00:00Z"
                mutated_root_times.append((kwargs["generated_at"], kwargs["as_of_time"]))
            else:
                kwargs["authority_role"] = "projection_only"
        return real_write(store, payload, opts, **kwargs)

    monkeypatch.setattr(writer_owner, "write_authority_artifact", write_wrong_identity)
    envelope = _fabric_measurement_envelope(owner, selected_plan=owner.plan)
    if mutation == "time":
        assert mutated_root_times == [("2020-01-01T00:00:00Z", "2020-01-01T00:00:00Z")]
    initial = _promotion_input(
        design_problem_binding=N9DesignProblemBinding.from_problem(owner.problem)
    )
    repository = promotion_sequence_module.N9PromotionEvidenceBridgeRepository(
        store=owner.store,
        execution_scope_binding=owner.measurement_execution_binding,
        measurement_catalog=owner.graph,
        measurement_providers=owner.providers,
    )
    expected_refusal = (
        "measurement_root_source_manifest_invalid"
        if mutation == "problem"
        else "authority identity mismatch"
    )
    with pytest.raises(ValueError, match=expected_refusal):
        repository.persist_measurement_root(promotion_input=initial, envelope=envelope)
    _, receipt = _verify_obligation_receipt(initial, resolver=repository)
    assert (
        _obligation(receipt, PromotionObligationClass.MEASUREMENT).status
        != PromotionObligationStatus.SATISFIED
    )
    print(f"Valid CAS with changed {mutation} and intact root/source markers: current N9 refused.")


@pytest.mark.parametrize("mutation", ["naive", "non_utc", "future"])
def test_measurement_verification_time_cannot_claim_invalid_custody(
    fabric_measurement_owner, mutation
):
    from datetime import timedelta, timezone

    from polisyos.runtime.quality import data_forge_binding as binding_owner

    owner = fabric_measurement_owner
    envelope = _fabric_measurement_envelope(owner, selected_plan=owner.plan)
    payload = binding_owner.FabricMeasurementRootPayload.model_validate(
        canon.from_canonical_bytes(
            owner.store.get_bytes(core_artifacts.ArtifactID(envelope.payload_ref))
        )
    )
    values = payload.model_dump(mode="python")
    if mutation == "naive":
        values["source_agreement_checked_at"] = payload.source_agreement_checked_at.replace(
            tzinfo=None
        )
    elif mutation == "non_utc":
        values["source_agreement_checked_at"] = payload.source_agreement_checked_at.astimezone(
            timezone(timedelta(hours=2))
        )
    else:
        values["source_agreement_checked_at"] = payload.source_agreement_checked_at + timedelta(
            days=1
        )
    if mutation != "future":
        with pytest.raises(ValueError, match="verification_time_requires_utc"):
            binding_owner.FabricMeasurementRootPayload.model_validate(values)
        return
    future = binding_owner.FabricMeasurementRootPayload.model_validate(values)
    source_ref = MeasurementRootProducer(
        artifact_store=owner.store,
        execution_scope_binding=owner.measurement_execution_binding,
    )._persist_payload(
        future.model_dump(mode="json"),
        fabric_fetch_ref=future.fetch_receipt_ref,
        source_checked_at=future.source_agreement_checked_at,
        execution_scope_binding=owner.measurement_execution_binding,
    )
    assert source_ref.manifest_profile_sha256 is not None
    with pytest.raises(ValueError, match="verification_time_in_future"):
        binding_owner.resolve_fabric_measurement_root(
            store=owner.store,
            source_artifact_id=str(source_ref.artifact_id),
            manifest_profile_sha256=source_ref.manifest_profile_sha256,
            catalog=owner.graph,
            providers=owner.providers,
            execution_scope_binding=owner.measurement_execution_binding,
        )


def test_fabric_measurement_repeated_verification_emits_honest_event_identity(
    fabric_measurement_owner,
):
    from time import sleep

    from polisyos.runtime.quality import data_forge_binding as binding_owner

    owner = fabric_measurement_owner
    first = _fabric_measurement_envelope(owner, selected_plan=owner.plan)
    first_payload = binding_owner.FabricMeasurementRootPayload.model_validate(
        canon.from_canonical_bytes(
            owner.store.get_bytes(
                core_artifacts.ArtifactRef(
                    artifact_id=core_artifacts.ArtifactID(first.payload_ref),
                    kind="policyos.gy.measurement_root_payload",
                    media_type="application/json",
                    manifest_profile_sha256=first.payload_manifest_profile_sha256,
                )
            )
        )
    )
    # Cross the existing second-resolution authority timestamp boundary while
    # retaining the exact original fetch receipt, source bytes, and problem.
    sleep(1.01)
    second = MeasurementRootProducer(
        artifact_store=owner.store,
        execution_scope_binding=owner.measurement_execution_binding,
    ).produce_from_fabric_fetch(
        fetch_receipt_ref=first_payload.fetch_receipt_ref,
        catalog=owner.graph,
        providers=owner.providers,
        design_problem=first_payload.design_problem,
        source_requirement=first_payload.source_requirement,
    )
    second_payload = binding_owner.FabricMeasurementRootPayload.model_validate(
        canon.from_canonical_bytes(
            owner.store.get_bytes(
                core_artifacts.ArtifactRef(
                    artifact_id=core_artifacts.ArtifactID(second.payload_ref),
                    kind="policyos.gy.measurement_root_payload",
                    media_type="application/json",
                    manifest_profile_sha256=second.payload_manifest_profile_sha256,
                )
            )
        )
    )
    assert first.payload_manifest_profile_sha256 is not None
    assert second.payload_manifest_profile_sha256 is not None
    with pytest.raises(
        binding_owner.FabricMeasurementRootBindingError,
        match="measurement_root_selected_profile_missing",
    ):
        binding_owner.resolve_fabric_measurement_root(
            store=owner.store,
            source_artifact_id=first.payload_ref,
            manifest_profile_sha256=None,
            catalog=owner.graph,
            providers=owner.providers,
            execution_scope_binding=owner.measurement_execution_binding,
        )
    assert first.payload_ref != second.payload_ref
    assert first_payload.source_agreement_checked_at < second_payload.source_agreement_checked_at
    assert first_payload.model_dump(
        exclude={"source_agreement_checked_at"}
    ) == second_payload.model_dump(exclude={"source_agreement_checked_at"})
    for envelope in (first, second):
        assert (
            binding_owner.resolve_fabric_measurement_root(
                store=owner.store,
                source_artifact_id=envelope.payload_ref,
                manifest_profile_sha256=envelope.payload_manifest_profile_sha256,
                catalog=owner.graph,
                providers=owner.providers,
                execution_scope_binding=owner.measurement_execution_binding,
            )
            == envelope
        )
    print(
        "Two current-source checks: unchanged full fetch/requirement/problem; distinct immutable verification identities."
    )


def test_fabric_measurement_root_cannot_bypass_existing_source_admission(
    fabric_measurement_owner,
):
    owner = fabric_measurement_owner
    with pytest.raises(ValueError, match="measurement_root_source_requirement"):
        _fabric_measurement_envelope(owner, include_requirement=False, selected_plan=owner.plan)


@pytest.mark.parametrize(
    ("selected_frequency", "registry_frequency", "expected_recency"),
    [
        ("annual", "", "annual"),
        ("", "controlled-fixture-only", "controlled-fixture-only"),
        (None, "controlled-fixture-only", None),
        (" monthly ", "controlled-fixture-only", None),
        (" ", "controlled-fixture-only", None),
        (17, "controlled-fixture-only", None),
        ("", None, None),
        ("", 17, None),
        ("", True, None),
        ("", "", None),
        ("", " ", None),
        ("", " monthly ", None),
    ],
)
def test_source_requirement_validates_selected_and_registry_freshness_origins(
    selected_frequency: object,
    registry_frequency: object,
    expected_recency: str | None,
) -> None:
    from polisyos.data_forge.read_api import catalog as catalog_read_api

    selected_payload = {
        "id": "catalog-controlled-fixture",
        "source": "controlled_fixture",
        "connector_type": "files.tabular",
        "dataset_id": "fixture-series",
        "source_dataset_id": "fixture-series",
        "variables": ["value"],
        "update_frequency": selected_frequency,
        "coverage": {},
        "quality": {},
        "access": {},
        "license": "controlled fixture only",
    }
    selected = SimpleNamespace(
        id="catalog-controlled-fixture",
        source="controlled_fixture",
        connector_type="files.tabular",
        model_dump=lambda *, mode: selected_payload,
    )
    registry_payload = {
        "source_id": "controlled_fixture",
        "family": "controlled test fixture",
        "wave": "T",
        "endpoint": "file://controlled-fixture",
        "connector_id": "files.tabular",
        "execution_tier": "transport_ready",
        "run_lane": "empirical",
        "enabled": True,
        "update_frequency": registry_frequency,
    }
    registry_entry = SimpleNamespace(
        model_dump=lambda *, mode: registry_payload,
    )
    registry = SimpleNamespace(
        source_by_id=lambda source_id: registry_entry
        if source_id == "controlled_fixture"
        else None,
    )
    manifest = SimpleNamespace(
        fixture_id="measurement-root-freshness-matrix",
        construct_scope_query="controlled fixture input",
        jurisdiction="UA",
        population="controlled fixture rows",
        time_horizon="fixture-only",
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(catalog_read_api, "load_catalog_source_registry", lambda: registry)
        if expected_recency is None:
            with pytest.raises(
                FabricMeasurementRootBindingError,
                match="measurement_root_source_freshness_not_established",
            ):
                source_requirement_for_catalog_binding(
                    manifest=manifest,
                    selected=selected,
                    distributions=[{"id": "distribution-fixture", "quality_score": 0.8}],
                    connector_type="files.tabular",
                )
        else:
            requirement, _source = source_requirement_for_catalog_binding(
                manifest=manifest,
                selected=selected,
                distributions=[{"id": "distribution-fixture", "quality_score": 0.8}],
                connector_type="files.tabular",
            )
            assert requirement.recency_horizon == expected_recency


def test_fabric_measurement_root_refuses_current_source_connector_mismatch(
    fabric_measurement_owner,
):
    from polisyos.data_forge.read_api import catalog as catalog_read_api

    owner = fabric_measurement_owner
    envelope = _fabric_measurement_envelope(owner, selected_plan=owner.plan)
    registry = catalog_read_api.load_catalog_source_registry()
    binding = owner.graph.resolve_metric_bindings(owner.plan.metric_id, top_k=1)[0]
    source = registry.source_by_id(binding.source)
    assert source is not None
    changed_source = source.model_copy(
        update={"connector_id": f"{owner.plan.connector_id}.unapproved"}
    )
    fixture_registry = registry.model_copy(
        update={
            "sources": tuple(
                changed_source if entry.source_id == source.source_id else entry
                for entry in registry.sources
            )
        }
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            catalog_read_api,
            "load_catalog_source_registry",
            lambda: fixture_registry,
        )
        with pytest.raises(
            FabricMeasurementRootBindingError,
            match="measurement_root_source_requirement_mismatch",
        ):
            resolve_measurement_root_evidence(
                store=owner.store,
                measurement_root=envelope,
                catalog=owner.graph,
                providers=owner.providers,
                execution_scope_binding=owner.measurement_execution_binding,
            )


def test_fabric_measurement_root_refuses_unapproved_registered_connector(tmp_path):
    from polisyos.data_forge.domains.catalog.registry import (
        CatalogSourceRegistryEntry,
        CatalogSourceRegistrySpec,
    )
    from polisyos.data_forge.read_api import catalog as catalog_read_api
    from polisyos.runtime.quality import data_forge_binding as binding_owner
    from tests.unit.fabric.test_retrieval_fetch_custody import (
        build_recorded_file_fetch_owner,
    )

    with build_recorded_file_fetch_owner(tmp_path, with_catalog_profile=True) as owner:
        assert owner.plan.profile_id == "recorded_file_local"
        source = CatalogSourceRegistryEntry(
            source_id="recorded_file",
            family="files",
            wave="T",
            endpoint="file://controlled-recorded-file-fixture",
            connector_id=owner.plan.connector_id,
            profile_id=owner.plan.profile_id,
            execution_tier="transport_ready",
            run_lane="empirical",
            publish_blocking=True,
            update_frequency="recorded-fixture-source-state",
        )
        registry = CatalogSourceRegistrySpec(sources=(source,))
        changed_source = source.model_copy(
            update={"connector_id": f"{owner.plan.connector_id}.unapproved"}
        )
        changed_registry = registry.model_copy(update={"sources": (changed_source,)})
        binding = owner.graph.bind_fetch_target(
            metric_id=owner.plan.metric_id,
            connector_id=owner.plan.connector_id,
            request_dataset_id=owner.plan.dataset_id,
            profile_id=owner.plan.profile_id,
            filters=owner.plan.filters,
        )
        assert binding is not None
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                catalog_read_api, "load_catalog_source_registry", lambda: changed_registry
            )
            with pytest.raises(
                binding_owner.FabricMeasurementRootBindingError,
                match="measurement_root_source_profile_not_current",
            ):
                binding_owner._validate_fabric_measurement_source_selection(
                    catalog=owner.graph,
                    catalog_binding=binding,
                    connector_id=owner.plan.connector_id,
                    profile_id=owner.plan.profile_id,
                    providers=owner.providers,
                )


@pytest.mark.parametrize("mutation", ["requirement", "problem"])
def test_n9_measurement_rechecks_source_requirement_and_problem(fabric_measurement_owner, mutation):
    owner = fabric_measurement_owner
    envelope = _fabric_measurement_envelope(owner, selected_plan=owner.plan)
    initial = _promotion_input(
        design_problem_binding=N9DesignProblemBinding.from_problem(owner.problem)
    )
    repository = promotion_sequence_module.N9PromotionEvidenceBridgeRepository(
        store=owner.store,
        execution_scope_binding=owner.measurement_execution_binding,
        measurement_catalog=owner.graph,
        measurement_providers=owner.providers,
    )
    bridge = repository.persist_measurement_root(promotion_input=initial, envelope=envelope)
    if mutation == "problem":
        unrelated = _promotion_input()
        with pytest.raises(ValueError, match="measurement_root_design_problem_binding_mismatch"):
            repository.persist_measurement_root(promotion_input=unrelated, envelope=envelope)
        result = repository.resolve(
            promotion_input=unrelated,
            evidence_kind="measurement_root",
            bridge_ref=bridge,
        )
        assert result.status == "not_established"
    else:
        from polisyos.runtime.quality import data_forge_binding as binding_owner

        payload = binding_owner.FabricMeasurementRootPayload.model_validate(
            canon.from_canonical_bytes(
                owner.store.get_bytes(core_artifacts.ArtifactID(envelope.payload_ref))
            )
        )
        fabricated = payload.source_requirement.model_dump(mode="json")
        fabricated["metadata"]["gy_source_contract"]["facet_values"]["license"] = "invented-license"
        with pytest.raises(ValueError, match="measurement_root_source_requirement_mismatch"):
            MeasurementRootProducer(
                artifact_store=owner.store,
                execution_scope_binding=owner.measurement_execution_binding,
            ).produce_from_fabric_fetch(
                fetch_receipt_ref=payload.fetch_receipt_ref,
                catalog=owner.graph,
                providers=owner.providers,
                design_problem=owner.problem,
                source_requirement=type(payload.source_requirement).model_validate(fabricated),
            )


@pytest.mark.parametrize(
    "mutation",
    ["catalog_removed", "source_changed", "payload_missing", "contract_changed"],
)
def test_n9_replays_current_measurement_source_at_admission(fabric_measurement_owner, mutation):
    owner = fabric_measurement_owner
    envelope = _fabric_measurement_envelope(owner, selected_plan=owner.plan)
    initial = _promotion_input(
        design_problem_binding=N9DesignProblemBinding.from_problem(owner.problem)
    )
    repository = promotion_sequence_module.N9PromotionEvidenceBridgeRepository(
        store=owner.store,
        execution_scope_binding=owner.measurement_execution_binding,
        measurement_catalog=owner.graph,
        measurement_providers=owner.providers,
    )
    bridge = repository.persist_measurement_root(promotion_input=initial, envelope=envelope)
    current = initial.model_copy(update={"producer_root_refs": (bridge,)})
    _, before = _verify_obligation_receipt(current, resolver=repository)
    assert _obligation(before, PromotionObligationClass.MEASUREMENT).status == (
        PromotionObligationStatus.SATISFIED
    )
    if mutation == "catalog_removed":
        repository = promotion_sequence_module.N9PromotionEvidenceBridgeRepository(
            store=owner.store,
            execution_scope_binding=owner.measurement_execution_binding,
            measurement_providers=owner.providers,
        )
    elif mutation == "source_changed":
        final_page = owner.http_responses[max(owner.http_responses)]
        final_page[1][-1]["value"] = -998.25
    elif mutation == "contract_changed":
        from polisyos.fabric.connectors.contracts import ContractRegistry
        from polisyos.fabric.connectors.sources._contracts.world_bank_contracts import (
            WDI_GENERIC_CONTRACT,
        )

        contracts = ContractRegistry()
        changed = WDI_GENERIC_CONTRACT.model_copy(update={"min_completeness": 0.75})
        assert changed.content_hash != WDI_GENERIC_CONTRACT.content_hash
        contracts.register(changed)
        owner.providers.registry.configure_contracts(contracts, validation_mode="warn")
    else:
        payload = canon.from_canonical_bytes(
            owner.store.get_bytes(core_artifacts.ArtifactID(envelope.payload_ref))
        )
        source_ref = core_artifacts.ArtifactRef.model_validate(payload["payload_ref"])
        owner.store._paths(source_ref.artifact_id)[0].unlink()
    _, after = _verify_obligation_receipt(current, resolver=repository)
    assert _obligation(after, PromotionObligationClass.MEASUREMENT).status != (
        PromotionObligationStatus.SATISFIED
    )
    assert current.producer_root_refs == (bridge,)
    assert after.consumer_promotable is False


def test_n9_measurement_bridge_replays_current_connector_contract(
    fabric_measurement_owner,
) -> None:
    """The bound bridge reopens selected connector custody on each read."""

    from polisyos.fabric.connectors.contracts import (
        ContractRegistry,
        MeasurementObservationRoleMap,
    )
    from polisyos.fabric.connectors.sources._contracts import build_builtin_contract_registry

    owner = fabric_measurement_owner
    envelope = _fabric_measurement_envelope(owner, selected_plan=owner.plan)
    initial = CanonicalPromotionInput(
        design_problem_binding=N9DesignProblemBinding.from_problem(owner.problem),
        candidate_summary=_summary(),
    )

    def open_repository():
        return promotion_sequence_module.N9PromotionEvidenceBridgeRepository(
            store=owner.store,
            execution_scope_binding=owner.measurement_execution_binding,
            measurement_catalog=owner.graph,
            measurement_providers=owner.providers,
        )

    bridge = open_repository().persist_measurement_root(promotion_input=initial, envelope=envelope)
    current = initial.model_copy(update={"producer_root_refs": (bridge,)})

    def read_bridge():
        return open_repository().resolve(
            promotion_input=current, evidence_kind="measurement_root", bridge_ref=bridge
        )

    before = read_bridge()
    assert before.status == "established"
    assert before.limitation_code == "measurement_root_established"
    assert before.predicate_class == "independently_reconciled"
    assert before.evidence_refs[0] == bridge.artifact_id

    registry = owner.providers.registry
    contracts = build_builtin_contract_registry()
    selected = contracts.resolve(owner.plan.connector_id, owner.plan.dataset_id)
    assert selected is not None
    replacement = selected.model_copy(
        update={
            "min_completeness": 0.75,
            "measurement_observation_roles": MeasurementObservationRoleMap(
                value_field="value",
                metric_field="indicator_id",
                metric_value_source="request_dataset_id",
                geography_code_system="iso3166_alpha3",
                unit_field="unit",
                time_role="observation_time",
                period_basis="calendar_year",
            ),
        }
    )
    assert replacement.contract_id == selected.contract_id
    assert replacement.schema_version == selected.schema_version
    assert replacement.content_hash != selected.content_hash
    changed = ContractRegistry()
    changed.register(replacement)
    for contract_registry, reason in (
        (None, "measurement_root_fetch_contract_not_admitted"),
        (changed, "measurement_root_fabric_projection_mismatch"),
    ):
        registry.configure_contracts(contract_registry, validation_mode="warn")
        with pytest.raises(FabricMeasurementRootBindingError, match=reason):
            resolve_measurement_root_evidence(
                store=owner.store,
                measurement_root=envelope,
                catalog=owner.graph,
                providers=owner.providers,
                execution_scope_binding=owner.measurement_execution_binding,
            )
        refused = read_bridge()
        assert refused.status == "not_established"
        assert refused.limitation_code == "measurement_root_evidence_not_established"
        assert not refused.evidence_refs

    registry.configure_contracts(contracts, validation_mode="warn")
    assert read_bridge() == before
    assert {exchange.kind for exchange in owner.http_requests} == {"data", "health"}


@pytest.mark.parametrize("mutation", ["empty", "not_observations", "has_more"])
def test_measurement_root_refuses_unestablished_observations(mutation):
    from polisyos.runtime.quality.data_forge_binding import _fabric_measurement_payload

    if mutation == "empty":
        rows = []
    elif mutation == "not_observations":
        rows = [{"not_observations": True, "row_id": "marker-still-present"}]
    else:
        rows = [{"row_id": "complete-page-row"}]
    code = {
        "empty": "measurement_root_observations_not_established",
        "not_observations": "measurement_root_explicit_non_observations",
        "has_more": "measurement_root_full_fetch_not_established",
    }[mutation]
    with pytest.raises(ValueError, match=code):
        _fabric_measurement_payload(
            SimpleNamespace(
                source_agreement="recomputed",
                result=SimpleNamespace(
                    data=rows,
                    row_count=len(rows),
                    has_more=mutation == "has_more",
                    next_page_token=None,
                    total_count=len(rows),
                ),
            ),
            catalog=None,
            design_problem=None,
            source_requirement=None,
            providers=None,
        )


def test_measurement_root_evidence_replays_canonical_base_dataset_envelope(
    fabric_measurement_owner,
) -> None:
    """The resolver accepts the producer's BaseDataset/MeasurementRoot pair."""

    owner = fabric_measurement_owner
    envelope = _fabric_measurement_envelope(owner, selected_plan=owner.plan)
    evidence = resolve_measurement_root_evidence(
        store=owner.store,
        measurement_root=envelope,
        catalog=owner.graph,
        providers=owner.providers,
        execution_scope_binding=owner.measurement_execution_binding,
    )

    assert evidence.envelope == envelope
    assert evidence.envelope.ref.artifact_type == "BaseDataset"
    assert len(evidence.envelope.producer_roots) == 1
    assert evidence.envelope.producer_roots[0].artifact_type == "MeasurementRoot"
    assert str(evidence.measurement_root_ref.artifact_id) == envelope.payload_ref
    assert evidence.fetch_receipt_ref == evidence.payload.fetch_receipt_ref
    assert evidence.catalog_binding_ref == evidence.payload.catalog_binding_ref

    root_only = envelope.model_copy(
        update={"ref": envelope.producer_roots[0], "producer_roots": []}
    )
    with pytest.raises(ValueError):
        resolve_measurement_root_evidence(
            store=owner.store,
            measurement_root=root_only,
            catalog=owner.graph,
            providers=owner.providers,
            execution_scope_binding=owner.measurement_execution_binding,
        )

    baseline = build_substrate_registry_from_existing_catalogs(REPO_ROOT)
    baseline_ref = persist_substrate_registry(owner.store, baseline)
    l5 = load_l5_catalog_authority(default_substrate_catalog_paths(REPO_ROOT), repo_root=REPO_ROOT)
    admission = persist_measurement_root_substrate_registry(
        owner.store,
        baseline_registry=baseline,
        registration=_future_substrate_registration(l5),
        l5_authority=l5,
        evidence=evidence,
        baseline_registry_ref=baseline_ref,
        execution_scope_binding=owner.measurement_execution_binding,
    )
    assert (
        load_substrate_registry(
            owner.store,
            admission.registry_ref,
            expected_inputs=admission.input_refs,
        )
        == admission.registry
    )


def test_measurement_root_data_snapshot_projects_replayed_payload(
    fabric_measurement_owner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Project resolved measurement custody into a DataSnapshot without replay."""

    from polisyos.core.contracts.fabric import (
        DataSnapshot,
        DataSnapshotRef,
        data_snapshot_owner_input_requirements,
    )
    from polisyos.fabric.retrieval import custody as retrieval_custody
    from polisyos.runtime.quality import data_forge_binding as binding_owner

    owner = fabric_measurement_owner
    envelope = _fabric_measurement_envelope(owner, selected_plan=owner.plan)
    evidence = resolve_measurement_root_evidence(
        store=owner.store,
        measurement_root=envelope,
        catalog=owner.graph,
        providers=owner.providers,
        execution_scope_binding=owner.measurement_execution_binding,
    )

    def _replay_forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("persisting a DataSnapshot must not replay resolved evidence")

    monkeypatch.setattr(binding_owner, "resolve_measurement_root_evidence", _replay_forbidden)
    monkeypatch.setattr(binding_owner, "resolve_fabric_measurement_root", _replay_forbidden)
    monkeypatch.setattr(retrieval_custody, "resolve_persisted_fetch", _replay_forbidden)
    snapshot_payload = DataSnapshot(
        data_ref=evidence.payload.payload_ref,
        stats={
            "snapshot_id": str(evidence.payload.payload_ref.artifact_id),
            "observed_row_count": evidence.payload.observed_row_count,
        },
        notes=[evidence.payload.limitation],
    )
    owner.store.put_json(
        snapshot_payload,
        core_artifacts.PutOptions(
            kind="fabric.data_snapshot",
            media_type="application/json",
            schema=core_artifacts.SchemaInfo(
                name="polisyos.core.DataSnapshot",
                version="0.2.0",
            ),
            inputs=[],
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
    )
    persist = getattr(binding_owner, "persist_measurement_root_data_snapshot", None)
    assert callable(persist), "the ACQ-01 snapshot persistence owner is not implemented"

    snapshot_ref = persist(
        store=owner.store,
        evidence=evidence,
        execution_scope_binding=owner.measurement_execution_binding,
    )

    assert isinstance(snapshot_ref, DataSnapshotRef)
    assert snapshot_ref.manifest_profile_sha256 is not None
    snapshot = DataSnapshot.model_validate(
        canon.from_canonical_bytes(owner.store.get_bytes(snapshot_ref.artifact_id))
    )
    expected_payload_artifact_id = str(evidence.payload.payload_ref.artifact_id)
    assert str(snapshot.data_ref.artifact_id) == expected_payload_artifact_id
    assert snapshot.stats["snapshot_id"] == expected_payload_artifact_id
    assert snapshot.stats["observed_row_count"] == evidence.payload.observed_row_count
    assert snapshot.source_lineage is not None
    assert snapshot.source_lineage.owner == "measurement_root"
    assert snapshot.source_lineage.measurement_root_ref == evidence.measurement_root_ref
    assert snapshot.source_lineage.fetch_receipt_ref == evidence.fetch_receipt_ref
    assert snapshot.source_lineage.catalog_binding_ref == evidence.catalog_binding_ref
    for ref in (
        snapshot_ref,
        snapshot.data_ref,
        evidence.measurement_root_ref,
        evidence.fetch_receipt_ref,
        evidence.catalog_binding_ref,
    ):
        assert ref.manifest_profile_sha256 is not None

    manifest = owner.store.get_manifest_by_profile(
        snapshot_ref.artifact_id,
        snapshot_ref.manifest_profile_sha256,
    )
    assert snapshot_ref.manifest_profile_sha256 == core_artifacts.artifact_manifest_profile_sha256(
        manifest
    )
    assert manifest.kind == "fabric.data_snapshot"
    assert manifest.media_type == "application/json"
    assert manifest.artifact_schema == core_artifacts.SchemaInfo(
        name="polisyos.core.DataSnapshot",
        version="0.3.0",
    )
    assert [(input_ref.role, str(input_ref.artifact_id)) for input_ref in manifest.inputs] == [
        ("fetched_payload", expected_payload_artifact_id),
        ("measurement_root", str(evidence.measurement_root_ref.artifact_id)),
        ("fabric_fetch", str(evidence.fetch_receipt_ref.artifact_id)),
        ("catalog_binding", str(evidence.catalog_binding_ref.artifact_id)),
    ]

    from polisyos.runtime.quality.data_snapshot_lineage import (
        DataSnapshotLineageError,
        validate_data_snapshot_owner_lineage,
    )

    validate_data_snapshot_owner_lineage(owner.store, snapshot_ref, snapshot)

    unselected_receipt_ref = evidence.fetch_receipt_ref.model_copy(
        update={"manifest_profile_sha256": None}
    )
    assert snapshot.source_lineage is not None
    unselected_lineage = snapshot.source_lineage.model_copy(
        update={"fetch_receipt_ref": unselected_receipt_ref}
    )
    unselected_snapshot = snapshot.model_copy(update={"source_lineage": unselected_lineage})
    unselected_inputs = [
        core_artifacts.input_ref_from_artifact_ref(ref, role=role)
        for ref, role in data_snapshot_owner_input_requirements(unselected_snapshot)
    ]
    unselected_snapshot_ref = owner.store.put_json(
        unselected_snapshot,
        core_artifacts.PutOptions(
            kind="fabric.data_snapshot",
            media_type="application/json",
            schema=core_artifacts.SchemaInfo(
                name="polisyos.core.DataSnapshot",
                version="0.3.0",
            ),
            inputs=unselected_inputs,
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    reads: list[object] = []
    verifications: list[object] = []
    store_type = type(owner.store)
    original_get_bytes = store_type.get_bytes
    original_verify = store_type.verify

    def _track_reads(instance, ref):
        if instance is owner.store:
            reads.append(ref)
        return original_get_bytes(instance, ref)

    def _track_verifications(instance, ref):
        if instance is owner.store:
            verifications.append(ref)
        return original_verify(instance, ref)

    monkeypatch.setattr(store_type, "get_bytes", _track_reads)
    monkeypatch.setattr(store_type, "verify", _track_verifications)
    with pytest.raises(DataSnapshotLineageError, match="owner_profile_unselected"):
        validate_data_snapshot_owner_lineage(
            owner.store,
            unselected_snapshot_ref,
            unselected_snapshot,
        )
    assert reads == []
    assert verifications == []
    monkeypatch.setattr(store_type, "get_bytes", original_get_bytes)
    monkeypatch.setattr(store_type, "verify", original_verify)

    legacy_payload = snapshot.model_dump(mode="json")
    legacy_payload.pop("source_lineage")
    legacy_snapshot = DataSnapshot.model_validate(legacy_payload)
    legacy_ref = owner.store.put_json(
        legacy_snapshot,
        core_artifacts.PutOptions(
            kind="fabric.data_snapshot",
            media_type="application/json",
            schema=core_artifacts.SchemaInfo(
                name="polisyos.core.DataSnapshot",
                version="0.2.0",
            ),
            inputs=list(manifest.inputs),
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    validate_data_snapshot_owner_lineage(owner.store, legacy_ref, legacy_snapshot)
    legacy_missing_root_edge = owner.store.put_json(
        legacy_snapshot,
        core_artifacts.PutOptions(
            kind="fabric.data_snapshot",
            media_type="application/json",
            schema=core_artifacts.SchemaInfo(
                name="polisyos.core.DataSnapshot",
                version="0.2.0",
            ),
            inputs=[edge for edge in manifest.inputs if edge.role != "measurement_root"],
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    with pytest.raises(DataSnapshotLineageError, match="owner_source_edges_mismatch"):
        validate_data_snapshot_owner_lineage(owner.store, legacy_missing_root_edge, legacy_snapshot)

    legacy_with_lineage_ref = owner.store.put_json(
        snapshot,
        core_artifacts.PutOptions(
            kind="fabric.data_snapshot",
            media_type="application/json",
            schema=core_artifacts.SchemaInfo(
                name="polisyos.core.DataSnapshot",
                version="0.2.0",
            ),
            inputs=list(manifest.inputs),
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    with pytest.raises(DataSnapshotLineageError, match="legacy_lineage_field_unbound"):
        validate_data_snapshot_owner_lineage(owner.store, legacy_with_lineage_ref, snapshot)

    missing_catalog_ref = owner.store.put_json(
        snapshot,
        core_artifacts.PutOptions(
            kind="fabric.data_snapshot",
            media_type="application/json",
            schema=core_artifacts.SchemaInfo(
                name="polisyos.core.DataSnapshot",
                version="0.3.0",
            ),
            inputs=manifest.inputs[:-1],
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    with pytest.raises(DataSnapshotLineageError, match="parent_inputs_mismatch"):
        validate_data_snapshot_owner_lineage(owner.store, missing_catalog_ref, snapshot)

    forged_lineage = snapshot.source_lineage.model_copy(
        update={"catalog_binding_ref": evidence.measurement_root_ref}
    )
    forged_snapshot = snapshot.model_copy(update={"source_lineage": forged_lineage})
    forged_inputs = [
        core_artifacts.input_ref_from_artifact_ref(ref, role=role)
        for ref, role in data_snapshot_owner_input_requirements(forged_snapshot)
    ]
    forged_catalog_ref = owner.store.put_json(
        forged_snapshot,
        core_artifacts.PutOptions(
            kind="fabric.data_snapshot",
            media_type="application/json",
            schema=core_artifacts.SchemaInfo(
                name="polisyos.core.DataSnapshot",
                version="0.3.0",
            ),
            inputs=forged_inputs,
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    with pytest.raises(DataSnapshotLineageError, match="measurement_root_owner_payload_mismatch"):
        validate_data_snapshot_owner_lineage(owner.store, forged_catalog_ref, forged_snapshot)

    store_type = type(owner.store)
    original_put_json = store_type.put_json
    original_get_manifest = store_type.get_manifest
    profileless_snapshot_returns: list[object] = []
    default_reads_after_profileless_return: list[object] = []

    def _put_json_returning_profileless_snapshot(
        instance,
        obj,
        options,
        canon_spec=None,
        *,
        return_selected_profile=False,
    ):
        ref = original_put_json(
            instance,
            obj,
            options,
            canon_spec,
            return_selected_profile=return_selected_profile,
        )
        if instance is owner.store and options.kind == "fabric.data_snapshot":
            profileless_snapshot_returns.append(ref)
            return ref.model_copy(update={"manifest_profile_sha256": None})
        return ref

    def _track_default_manifest_after_profileless_return(instance, *args, **kwargs):
        if instance is owner.store and profileless_snapshot_returns:
            default_reads_after_profileless_return.append(args[0] if args else None)
        return original_get_manifest(instance, *args, **kwargs)

    monkeypatch.setattr(store_type, "put_json", _put_json_returning_profileless_snapshot)
    monkeypatch.setattr(
        store_type,
        "get_manifest",
        _track_default_manifest_after_profileless_return,
    )
    with pytest.raises(
        binding_owner.FabricMeasurementRootBindingError,
        match="measurement_root_snapshot_profile_unverified",
    ):
        persist(
            store=owner.store,
            evidence=evidence,
            execution_scope_binding=owner.measurement_execution_binding,
        )
    assert len(profileless_snapshot_returns) == 1
    assert default_reads_after_profileless_return == []


def test_generic_nonowner_v02_snapshot_preserves_binary_payload(tmp_path: Path) -> None:
    """The generic 0.2 contract keeps accepting non-Core-JSON data refs."""
    from polisyos.core.contracts.fabric import DataSnapshot
    from polisyos.runtime.quality.data_snapshot_lineage import (
        validate_data_snapshot_owner_lineage,
    )

    store = FileSystemCAS(tmp_path / "generic-snapshot-cas")
    payload = b"\x00external binary payload\xff"
    data_ref = store.put_bytes(
        payload,
        core_artifacts.PutOptions(
            kind="external.binary_payload",
            media_type="application/octet-stream",
            schema=core_artifacts.SchemaInfo(
                name="external.BinaryPayload",
                version="1.0",
            ),
        ),
        return_selected_profile=True,
    )
    snapshot = DataSnapshot(data_ref=data_ref)
    snapshot_ref = store.put_json(
        snapshot,
        core_artifacts.PutOptions(
            kind="fabric.data_snapshot",
            media_type="application/json",
            schema=core_artifacts.SchemaInfo(
                name="polisyos.core.DataSnapshot",
                version="0.2.0",
            ),
            inputs=[core_artifacts.input_ref_from_artifact_ref(data_ref, role="data_ref")],
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )

    validate_data_snapshot_owner_lineage(store, snapshot_ref, snapshot)

    assert store.get_bytes(data_ref) == payload


def test_measurement_root_data_snapshot_rejects_forged_evidence_without_cas_write(
    fabric_measurement_owner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rebound evidence object is refused before DataSnapshot CAS persistence."""

    from polisyos.fabric.retrieval import custody as retrieval_custody
    from polisyos.runtime.quality import data_forge_binding as binding_owner

    owner = fabric_measurement_owner
    envelope = _fabric_measurement_envelope(owner, selected_plan=owner.plan)
    evidence = resolve_measurement_root_evidence(
        store=owner.store,
        measurement_root=envelope,
        catalog=owner.graph,
        providers=owner.providers,
        execution_scope_binding=owner.measurement_execution_binding,
    )
    rebound_payload_ref = "sha256:" + "4" * 64
    forged = replace(
        evidence,
        envelope=binding_owner._fabric_measurement_envelope(
            evidence.payload,
            rebound_payload_ref,
            execution_scope_binding=owner.measurement_execution_binding,
        ),
        measurement_root_ref=core_artifacts.ArtifactRef(
            artifact_id=core_artifacts.ArtifactID(rebound_payload_ref),
            kind="policyos.gy.measurement_root_payload",
            media_type="application/json",
        ),
    )

    def _replay_forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("forged evidence must be rejected before any replay")

    monkeypatch.setattr(binding_owner, "resolve_measurement_root_evidence", _replay_forbidden)
    monkeypatch.setattr(binding_owner, "resolve_fabric_measurement_root", _replay_forbidden)
    monkeypatch.setattr(retrieval_custody, "resolve_persisted_fetch", _replay_forbidden)
    persist = getattr(binding_owner, "persist_measurement_root_data_snapshot", None)
    assert callable(persist), "the ACQ-01 snapshot persistence owner is not implemented"
    cas_before = {
        path.relative_to(owner.store.root): path.read_bytes()
        for path in owner.store.root.rglob("*")
        if path.is_file()
    }
    cas_writes: list[object] = []
    real_put_json = owner.store.put_json

    def _put_json_spy(*args: object, **kwargs: object):
        cas_writes.append((args, kwargs))
        return real_put_json(*args, **kwargs)

    monkeypatch.setattr(owner.store, "put_json", _put_json_spy)

    with pytest.raises(binding_owner.FabricMeasurementRootBindingError):
        persist(
            store=owner.store,
            evidence=forged,
            execution_scope_binding=owner.measurement_execution_binding,
        )

    assert cas_writes == []

    cas_after = {
        path.relative_to(owner.store.root): path.read_bytes()
        for path in owner.store.root.rglob("*")
        if path.is_file()
    }
    assert cas_after == cas_before


def test_measurement_root_data_snapshot_rejects_payload_ref_rebind_before_cas_write(
    fabric_measurement_owner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A self-consistent nested payload-ref rebound cannot select a foreign CAS object."""

    from polisyos.fabric.retrieval import custody as retrieval_custody
    from polisyos.runtime.quality import data_forge_binding as binding_owner

    owner = fabric_measurement_owner
    envelope = _fabric_measurement_envelope(owner, selected_plan=owner.plan)
    evidence = resolve_measurement_root_evidence(
        store=owner.store,
        measurement_root=envelope,
        catalog=owner.graph,
        providers=owner.providers,
        execution_scope_binding=owner.measurement_execution_binding,
    )
    result_ref = _assert_fetch_payload_custody_contract(owner, evidence)
    rebound_payload = evidence.payload.model_copy(
        update={"payload_ref": evidence.fetch_receipt_ref}
    )
    rebound_payload_ref = rebound_payload.payload_ref
    assert rebound_payload_ref != result_ref
    assert rebound_payload_ref.kind == "fabric.fetch_receipt"
    assert rebound_payload_ref.media_type == "application/json"
    rebound_payload_id = str(rebound_payload_ref.artifact_id)
    rebound_envelope = binding_owner._fabric_measurement_envelope(
        rebound_payload,
        rebound_payload_id,
        execution_scope_binding=owner.measurement_execution_binding,
    )
    rebound_measurement_root_ref = core_artifacts.ArtifactRef(
        artifact_id=rebound_payload_ref.artifact_id,
        kind="policyos.gy.measurement_root_payload",
        media_type="application/json",
    )
    rebound_fingerprint = binding_owner._measurement_root_evidence_fingerprint(
        envelope=rebound_envelope,
        payload=rebound_payload,
        measurement_root_ref=rebound_measurement_root_ref,
        fetch_receipt_ref=evidence.fetch_receipt_ref,
        catalog_binding_ref=evidence.catalog_binding_ref,
    )
    forged = replace(
        evidence,
        envelope=rebound_envelope,
        payload=rebound_payload,
        measurement_root_ref=rebound_measurement_root_ref,
        evidence_fingerprint=rebound_fingerprint,
    )
    assert forged.envelope == rebound_envelope
    assert forged.envelope.payload_ref == rebound_payload_id
    assert forged.measurement_root_ref.artifact_id == rebound_payload_ref.artifact_id
    assert forged.evidence_fingerprint == rebound_fingerprint
    assert forged.fetch_receipt_ref == evidence.fetch_receipt_ref
    assert forged.catalog_binding_ref == evidence.catalog_binding_ref

    def _replay_forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("forged evidence must be rejected before any replay")

    monkeypatch.setattr(binding_owner, "resolve_measurement_root_evidence", _replay_forbidden)
    monkeypatch.setattr(binding_owner, "resolve_fabric_measurement_root", _replay_forbidden)
    monkeypatch.setattr(retrieval_custody, "resolve_persisted_fetch", _replay_forbidden)
    persist = getattr(binding_owner, "persist_measurement_root_data_snapshot", None)
    assert callable(persist), "the ACQ-01 snapshot persistence owner is not implemented"
    cas_before = {
        path.relative_to(owner.store.root): path.read_bytes()
        for path in owner.store.root.rglob("*")
        if path.is_file()
    }
    cas_writes: list[object] = []
    real_put_json = owner.store.put_json

    def _put_json_spy(*args: object, **kwargs: object):
        cas_writes.append((args, kwargs))
        return real_put_json(*args, **kwargs)

    monkeypatch.setattr(owner.store, "put_json", _put_json_spy)

    with pytest.raises(binding_owner.FabricMeasurementRootBindingError):
        persist(
            store=owner.store,
            evidence=forged,
            execution_scope_binding=owner.measurement_execution_binding,
        )

    assert cas_writes == []
    cas_after = {
        path.relative_to(owner.store.root): path.read_bytes()
        for path in owner.store.root.rglob("*")
        if path.is_file()
    }
    assert cas_after == cas_before


@pytest.mark.parametrize("corruption", ["missing_payload_blob", "corrupt_payload_manifest"])
def test_measurement_root_data_snapshot_rejects_missing_or_corrupt_payload_custody(
    fabric_measurement_owner,
    monkeypatch: pytest.MonkeyPatch,
    corruption: str,
) -> None:
    """Missing or mismatched payload CAS custody is rejected before snapshot write."""

    from polisyos.runtime.quality import data_forge_binding as binding_owner

    owner = fabric_measurement_owner
    envelope = _fabric_measurement_envelope(owner, selected_plan=owner.plan)
    evidence = resolve_measurement_root_evidence(
        store=owner.store,
        measurement_root=envelope,
        catalog=owner.graph,
        providers=owner.providers,
        execution_scope_binding=owner.measurement_execution_binding,
    )
    result_ref = _assert_fetch_payload_custody_contract(owner, evidence)
    payload_blob, _default_payload_manifest = owner.store._paths(result_ref.artifact_id)
    if corruption == "missing_payload_blob":
        payload_blob.unlink()
    else:
        assert result_ref.manifest_profile_sha256 is not None
        selected_manifest_path = owner.store._manifest_path_for_ref(
            result_ref.artifact_id,
            result_ref.manifest_profile_sha256,
        )
        manifest = owner.store.get_manifest_by_profile(
            result_ref.artifact_id,
            result_ref.manifest_profile_sha256,
        )
        corrupted = manifest.model_copy(update={"kind": "fabric.fetch_receipt"})
        selected_manifest_path.write_bytes(
            json.dumps(
                corrupted.model_dump(mode="json", by_alias=True, exclude_none=True),
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        )

    persist = getattr(binding_owner, "persist_measurement_root_data_snapshot", None)
    assert callable(persist), "the ACQ-01 snapshot persistence owner is not implemented"
    cas_before = {
        path.relative_to(owner.store.root): path.read_bytes()
        for path in owner.store.root.rglob("*")
        if path.is_file()
    }
    cas_writes: list[object] = []
    real_put_json = owner.store.put_json

    def _put_json_spy(*args: object, **kwargs: object):
        cas_writes.append((args, kwargs))
        return real_put_json(*args, **kwargs)

    monkeypatch.setattr(owner.store, "put_json", _put_json_spy)

    with pytest.raises(binding_owner.FabricMeasurementRootBindingError):
        persist(
            store=owner.store,
            evidence=evidence,
            execution_scope_binding=owner.measurement_execution_binding,
        )

    assert cas_writes == []
    cas_after = {
        path.relative_to(owner.store.root): path.read_bytes()
        for path in owner.store.root.rglob("*")
        if path.is_file()
    }
    assert cas_after == cas_before


@pytest.mark.parametrize(
    "mutation",
    [
        "ref_shaped",
        "nonexistent_root",
        "wrong_content",
        "mismatched_fetch",
        "mismatched_catalog",
        "stale_baseline",
        "rebound_evidence",
    ],
)
def test_measurement_root_registry_rejects_unreplayed_or_mismatched_lineage(
    fabric_measurement_owner,
    mutation: str,
) -> None:
    """Registry persistence cannot be reached through a forged custody ref."""

    owner = fabric_measurement_owner
    envelope = _fabric_measurement_envelope(owner, selected_plan=owner.plan)
    evidence = resolve_measurement_root_evidence(
        store=owner.store,
        measurement_root=envelope,
        catalog=owner.graph,
        providers=owner.providers,
        execution_scope_binding=owner.measurement_execution_binding,
    )
    baseline = build_substrate_registry_from_existing_catalogs(REPO_ROOT)
    baseline_ref = persist_substrate_registry(owner.store, baseline)
    cas_before = {path: path.read_bytes() for path in owner.store.root.rglob("*.manifest.json")}
    l5 = load_l5_catalog_authority(default_substrate_catalog_paths(REPO_ROOT), repo_root=REPO_ROOT)
    registration = _future_substrate_registration(l5)
    forged: object
    baseline_for_admission = baseline
    if mutation == "stale_baseline":
        forged = evidence
        baseline_for_admission = build_substrate_registry(
            baseline.entries,
            producer_ref="test.mismatched.baseline",
            source_catalog_refs=("test://different-baseline",),
        )
    elif mutation == "rebound_evidence":
        from polisyos.runtime.quality import data_forge_binding as binding_owner

        rebound_payload_ref = "sha256:" + "4" * 64
        rebound_envelope = binding_owner._fabric_measurement_envelope(
            evidence.payload,
            rebound_payload_ref,
            execution_scope_binding=owner.measurement_execution_binding,
        )
        forged = replace(
            evidence,
            envelope=rebound_envelope,
            measurement_root_ref=core_artifacts.ArtifactRef(
                artifact_id=core_artifacts.ArtifactID(rebound_payload_ref),
                kind="policyos.gy.measurement_root_payload",
                media_type="application/json",
            ),
        )
    elif mutation == "ref_shaped":
        forged = {
            "measurement_root_ref": evidence.measurement_root_ref,
            "fetch_receipt_ref": evidence.fetch_receipt_ref,
            "catalog_binding_ref": evidence.catalog_binding_ref,
        }
    elif mutation == "nonexistent_root":
        forged = replace(
            evidence,
            measurement_root_ref=core_artifacts.ArtifactRef(
                artifact_id=core_artifacts.ArtifactID("sha256:" + "0" * 64),
                kind="policyos.gy.measurement_root_payload",
                media_type="application/json",
            ),
        )
    elif mutation == "wrong_content":
        forged = replace(
            evidence,
            envelope=evidence.envelope.model_copy(
                update={
                    "ref": evidence.envelope.ref.model_copy(
                        update={"content_hash": "sha256:" + "1" * 64}
                    )
                }
            ),
        )
    elif mutation == "mismatched_fetch":
        forged = replace(
            evidence,
            fetch_receipt_ref=core_artifacts.ArtifactRef(
                artifact_id=core_artifacts.ArtifactID("sha256:" + "2" * 64),
                kind="fabric.fetch_receipt",
                media_type="application/json",
            ),
        )
    else:
        forged = replace(
            evidence,
            catalog_binding_ref=core_artifacts.ArtifactRef(
                artifact_id=core_artifacts.ArtifactID("sha256:" + "3" * 64),
                kind="fabric.catalog_fetch_binding",
                media_type="application/json",
            ),
        )

    with pytest.raises(SubstrateRegistryError):
        persist_measurement_root_substrate_registry(
            owner.store,
            baseline_registry=baseline_for_admission,
            registration=registration,
            l5_authority=l5,
            evidence=forged,
            baseline_registry_ref=baseline_ref,
            execution_scope_binding=owner.measurement_execution_binding,
        )
    cas_after = {path: path.read_bytes() for path in owner.store.root.rglob("*.manifest.json")}
    assert cas_after == cas_before
    assert load_substrate_registry(owner.store, baseline_ref) == baseline


def test_real_measurement_root_resolves_and_binds_into_n9(
    fabric_measurement_owner,
) -> None:
    owner = fabric_measurement_owner
    envelope = _fabric_measurement_envelope(owner, selected_plan=owner.plan)
    promotion_input = _promotion_input(
        design_problem_binding=N9DesignProblemBinding.from_problem(owner.problem),
    )
    repository = promotion_sequence_module.N9PromotionEvidenceBridgeRepository(
        store=owner.store,
        execution_scope_binding=owner.measurement_execution_binding,
        measurement_catalog=owner.graph,
        measurement_providers=owner.providers,
    )
    assert envelope.payload_manifest_profile_sha256 is not None
    bridge_ref = repository.persist_measurement_root(
        promotion_input=promotion_input,
        envelope=envelope,
    )
    assert bridge_ref.manifest_profile_sha256 is not None
    bridge_selector = core_artifacts.ArtifactRef(
        artifact_id=core_artifacts.ArtifactID(bridge_ref.artifact_id),
        kind=promotion_sequence_module._PROMOTION_EVIDENCE_BRIDGE_KIND,
        media_type="application/vnd.polisyos.chronology+json",
        manifest_profile_sha256=bridge_ref.manifest_profile_sha256,
    )
    bridge_manifest = owner.store.get_manifest(bridge_selector)
    assert len(bridge_manifest.inputs) == 1
    measurement_input = bridge_manifest.inputs[0]
    assert measurement_input.role == promotion_sequence_module._N9_EVIDENCE_SOURCE_INPUT_ROLE
    assert str(measurement_input.artifact_id) == envelope.payload_ref
    assert measurement_input.manifest_profile_sha256 == envelope.payload_manifest_profile_sha256
    independence_ref = repository.persist_effective_independence(
        promotion_input=promotion_input,
        evidence_lines=(_independence_line("publication-1", primary_source="journal"),),
        portfolio_designs=(_independence_portfolio_design(),),
        graph_id="effective-independence:n9-established",
    )
    bridged_input = promotion_input.model_copy(
        update={"producer_root_refs": (bridge_ref, independence_ref)}
    )

    _, receipt = _verify_obligation_receipt(bridged_input, resolver=repository)

    measurement = _obligation(receipt, PromotionObligationClass.MEASUREMENT)
    assert measurement.status == PromotionObligationStatus.SATISFIED
    assert measurement.owner_ref.endswith("MeasurementRootProducer.produce_from_fabric_fetch")
    assert envelope.payload_ref in measurement.evidence_refs
    independence = next(
        item
        for item in receipt.obligations
        if item.source_obligation_ref.endswith("#effective_independence")
    )
    assert independence.status == PromotionObligationStatus.SATISFIED
    assert independence.owner_ref.endswith("build_effective_independence_graph")

    unresolved = _run(bridged_input)
    unresolved_measurement = _obligation(unresolved, PromotionObligationClass.MEASUREMENT)
    assert unresolved_measurement.status == PromotionObligationStatus.SCOPE_INSUFFICIENT
    assert "evidence_not_established" in unresolved_measurement.detail
    unresolved_independence = next(
        item
        for item in unresolved.obligations
        if item.source_obligation_ref.endswith("#effective_independence")
    )
    assert unresolved_independence.status == PromotionObligationStatus.SCOPE_INSUFFICIENT

    pilot_value = _value_receipt().model_copy(update={"evaluation_mode": "field_pilot"})
    pilot_input = bridged_input.model_copy(update={"value_receipt": pilot_value})
    _, pilot_receipt = _verify_obligation_receipt(pilot_input, resolver=repository)

    for design_class, current in (
        ("data_only", receipt),
        ("field_pilot", pilot_receipt),
    ):
        assert current.promoted is False
        assert current.consumer_promotable is False
        production = tuple(
            promotion_sequence_module._refusal_reasons(
                current.obligations,
                risk_spend=current.risk_spend,
            )
        )
        contract = tuple(
            promotion_sequence_module._refusal_reasons(
                current.obligations,
                risk_spend=current.risk_spend,
                allow_non_authoritative_contract_scope_gaps=True,
            )
        )
        production_scope = tuple(
            reason for reason in production if reason.endswith(":scope_insufficient")
        )
        contract_scope = tuple(
            reason for reason in contract if reason.endswith(":scope_insufficient")
        )
        expected_production_scope = (
            () if design_class == "data_only" else ("eval_safety:scope_insufficient",)
        )
        assert production_scope == expected_production_scope
        assert len(production) == (3 if design_class == "data_only" else 4)
        assert len(contract) == 3
        assert contract_scope == ()
        print(
            f"AFTER CLASS={design_class} "
            f"PRODUCTION={len(production)}/{len(production_scope)} "
            f"CONTRACT={len(contract)}/{len(contract_scope)} "
            f"PRODUCTION_REASONS={'|'.join(production)} "
            f"CONTRACT_REASONS={'|'.join(contract)}"
        )


@pytest.mark.parametrize("selection_matches", [True, False])
def test_owned_source_selection_reaches_default_controller_and_real_n9_writers(
    fabric_measurement_owner,
    monkeypatch: pytest.MonkeyPatch,
    selection_matches: bool,
) -> None:
    """Configured owner inputs must reach producer/replay without an N4 capsule."""

    from tests.unit.runtime.quality.test_generation_cycle import (
        _positive_epoch_admitted_batch,
    )

    owner = fabric_measurement_owner
    summary = _summary()
    selection = promotion_sequence_module.N9PromotionEvidenceSourceSelection(
        design_problem_binding=N9DesignProblemBinding.from_problem(owner.problem),
        candidate_id=summary.candidate_id if selection_matches else "another-candidate",
        candidate_content_hash=summary.content_hash,
        candidate_summary_content_hash=(
            promotion_sequence_module.promotion_candidate_summary_content_hash(summary)
        ),
        effective_independence=promotion_sequence_module._EffectiveIndependenceWriterInput(
            evidence_lines=(
                _independence_line("source-selection-study", primary_source="journal"),
            ),
            portfolio_designs=(_independence_portfolio_design(),),
            graph_id="source-selection-independence",
        ),
        measurement_root=promotion_sequence_module._MeasurementRootWriterInput(
            envelope=_fabric_measurement_envelope(owner, selected_plan=owner.plan),
        ),
        promotion_safety_source_refs=("sha256:" + "f" * 64,),
    )
    source = promotion_sequence_module.N9PromotionEvidenceSource(
        selections=(selection,),
        measurement_catalog=owner.graph,
        measurement_providers=owner.providers,
    )
    runtime = PromotionRuntime(store=owner.store, promotion_evidence_source=source)
    admitted = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=owner.problem,
        summaries=(summary,),
    )
    controller = generation_cycle_module.GenerationCycleController(
        promotion_runtime=runtime,
        measurement_root_execution_binding=owner.measurement_execution_binding,
        repo_root=REPO_ROOT,
    )
    assert controller._source_repository is None
    monkeypatch.setattr(promotion_sequence_module, "_legacy_policy_promotion_callers", lambda _: ())
    _assert_production_n9_refuses_unappointed_issuer(
        controller._promotion_port,
        admitted_batch=admitted,
        problem=owner.problem,
    )
    observation, _session, receipts = _replay_admitted_batch_for_verification(
        controller._promotion_port,
        admitted_batch=admitted,
        problem=owner.problem,
    )
    assert observation.reason == "verification_n9_sequence_non_consumer"
    assert len(receipts) == 1
    receipt = receipts[0]
    independence = next(
        row
        for row in receipt.obligations
        if row.source_obligation_ref.endswith("#effective_independence")
    )
    measurement = _obligation(receipt, PromotionObligationClass.MEASUREMENT)
    expected = (
        PromotionObligationStatus.SATISFIED
        if selection_matches
        else PromotionObligationStatus.SCOPE_INSUFFICIENT
    )
    assert independence.status == expected
    assert measurement.status == expected, measurement.detail
    source_refs = tuple(
        ref
        for ref in receipt.owner_projection.producer_root_refs
        if ref.artifact_type == "N9PromotionEvidenceSourceResolution"
    )
    assert len(source_refs) == 1
    persisted = json.loads(owner.store.get_bytes(source_refs[0].artifact_id))
    assert persisted["inputs_read"]
    assert persisted["unresolved_by_construction"]
    assert persisted["status"] == (
        "selected" if selection_matches else "unresolved_by_construction"
    )
    assert receipt.consumer_promotable is False
    context = controller._promotion_source_context(summary, owner.problem)
    assert context.get("promotion_safety_source_refs", ()) == (
        selection.promotion_safety_source_refs if selection_matches else ()
    )


def test_empty_owned_evidence_source_is_persisted_as_unresolved(tmp_path: Path) -> None:
    """No configured owner is an audited selector boundary, never an invented input."""

    from tests.unit.runtime.quality.test_generation_cycle import _problem

    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    controller = generation_cycle_module.GenerationCycleController(promotion_runtime=runtime)
    context = controller._promotion_source_context(_summary(), _problem())
    assert set(context) == {"producer_root_refs"}
    (source_ref,) = context["producer_root_refs"]
    payload = json.loads(runtime.store.get_bytes(source_ref.artifact_id))
    assert payload["status"] == "unresolved_by_construction"
    assert payload["limitation_code"] == "promotion_evidence_source_unconfigured"
    assert payload["inputs_read"]
    assert "external_evidence_outside_configured_selection" in payload["unresolved_by_construction"]


def test_owned_source_freezes_nested_inputs_and_refuses_summary_or_selection_ambiguity() -> None:
    """Configuration snapshots and complete identity, not mutable markers, select inputs."""

    from tests.unit.runtime.quality.test_generation_cycle import _problem

    problem, summary = _problem(), _summary()
    line = _independence_line("configured-study", primary_source="journal")
    selection = promotion_sequence_module.N9PromotionEvidenceSourceSelection(
        design_problem_binding=N9DesignProblemBinding.from_problem(problem),
        candidate_id=summary.candidate_id,
        candidate_content_hash=summary.content_hash,
        candidate_summary_content_hash=(
            promotion_sequence_module.promotion_candidate_summary_content_hash(summary)
        ),
        effective_independence=promotion_sequence_module._EffectiveIndependenceWriterInput(
            evidence_lines=(line,),
            portfolio_designs=(_independence_portfolio_design(),),
            graph_id="configured-independence",
        ),
    )
    source = promotion_sequence_module.N9PromotionEvidenceSource(selections=(selection,))
    before = source.resolve(summary, problem)
    selection.effective_independence.evidence_lines[0]["primary_source"] = "changed-after-assembly"
    after = source.resolve(summary, problem)
    assert after.selected_configuration_hash == before.selected_configuration_hash
    assert after.selection == before.selection
    changed_summary = summary.model_copy(update={"current_valid": not summary.current_valid})
    assert source.resolve(changed_summary, problem).limitation_code == (
        "promotion_evidence_source_identity_mismatch"
    )
    ambiguous = promotion_sequence_module.N9PromotionEvidenceSource(
        selections=(selection, selection)
    )
    assert (
        ambiguous.resolve(summary, problem).limitation_code == "promotion_evidence_source_ambiguous"
    )
    with pytest.raises(TypeError, match="promotion_evidence_source_selection_must_be_typed"):
        promotion_sequence_module.N9PromotionEvidenceSource(selections=[selection])


def test_injected_posture_flags_are_a_bounded_predicate_not_evidence_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retain the P37 witness without exposing these flags through production selection."""

    s6, s7, s8 = _s6_posture(), _s7_posture(), _s8_posture()
    rows = (
        promotion_sequence_module.evaluate_s6_blind_spot_promotion_gate(s6),
        promotion_sequence_module.evaluate_s7_mandate_delegation_promotion_gate(
            s7,
            blind_spot_posture=s6,
        ),
        promotion_sequence_module.evaluate_s8_value_posture_promotion_gate(s8),
    )
    assert all(row.status == PromotionObligationStatus.SATISFIED for row in rows)
    from tests.unit.runtime.quality.test_generation_cycle import _run_open_world_n9_case

    _, _, _, receipt, _session = _run_open_world_n9_case(tmp_path=tmp_path, monkeypatch=monkeypatch)
    assert receipt.consumer_promotable is False
    assert receipt.refusal_reasons
    print(
        json.dumps(
            {
                "predicate_inputs": [posture.model_dump(mode="json") for posture in (s6, s7, s8)],
                "actual_evaluator_outputs": [row.model_dump(mode="json") for row in rows],
                "canonical_n9_promoted": receipt.promoted,
                "canonical_n9_refusal_reasons": receipt.refusal_reasons,
                "unresolved_by_construction": [
                    "s6_protected_purpose_evidence_to_whole_blind_spot_posture_admission",
                    "s7_signed_human_decision_to_governed_pilot_and_s6_mandate_admission",
                    "s8_signed_schedule_to_whole_value_posture_admission",
                ],
            },
            sort_keys=True,
        )
    )


def test_unconstructed_effect_is_receipt_distinct_from_scope_insufficient() -> None:
    pilot_value = _value_receipt().model_copy(update={"evaluation_mode": "field_pilot"})
    receipt = _run(_promotion_input(value_receipt=pilot_value))

    effect = _obligation(receipt, PromotionObligationClass.EFFECT)
    out_of_scope = _obligation(receipt, PromotionObligationClass.EVAL_SAFETY)

    assert receipt.schema_version == (
        promotion_sequence_module.CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION
    )
    assert effect.status == PromotionObligationStatus.UNKNOWN
    assert effect.reason.value == "unknown"
    assert effect.semantic_scope == "real_semantics"
    assert effect.owner_ref.endswith("persist_effect_obligation")
    assert "effect_obligation_evidence_not_established" in effect.detail
    assert out_of_scope.status == PromotionObligationStatus.SCOPE_INSUFFICIENT
    assert out_of_scope.reason.value == "scope_insufficient"
    assert out_of_scope.semantic_scope == "scope_insufficient"
    assert effect.instance_scope_content_hash != _hash("0")


def test_valid_cg1_shadow_certificate_alone_cannot_satisfy_effect(
    tmp_path: Path,
) -> None:
    promotion_input = _promotion_input()
    reference = promotion_input.credal_reference
    assert reference is not None
    engine = GroundingRelationEngine(reference)
    cg1 = engine.certificate_for(
        _pure_synonym_probe(engine),
        proposal_id="effect-shadow-alone",
    )
    repository = promotion_sequence_module.N9PromotionEvidenceBridgeRepository(
        store=FileSystemCAS(tmp_path / "cas")
    )

    bound = promotion_sequence_module._bind_production_promotion_evidence(
        promotion_input,
        context={"effect_obligation_writer_input": {"grounding_relation_certificate": cg1}},
        repository=repository,
    )
    _, receipt = _verify_obligation_receipt(bound, resolver=repository)
    effect = _obligation(receipt, PromotionObligationClass.EFFECT)

    assert cg1.shadow_only is True
    assert cg1.no_bind_admit_promote is True
    assert not any(
        ref.artifact_type == "N9EffectObligationBridge" for ref in bound.producer_root_refs
    )
    assert effect.status == PromotionObligationStatus.UNKNOWN
    assert "effect_obligation_evidence_not_established" in effect.detail


def test_cg1_derived_atom_cannot_satisfy_effect(tmp_path: Path) -> None:
    row = _run_effect_case(tmp_path, atom_source="cg1_shadow")

    assert row.status == PromotionObligationStatus.FAILED
    assert "effect_atom_binding_shadow_only" in row.detail


def test_effect_without_epsilon_to_estimand_mapping_fails_its_first_conjunct(
    tmp_path: Path,
) -> None:
    row = _run_effect_case(tmp_path, declared_estimand=None)

    assert row.status == PromotionObligationStatus.FAILED
    assert "effect_estimand_mapping_missing" in row.detail


def test_effect_without_causal_path_or_mechanism_fails_its_second_conjunct(
    tmp_path: Path,
) -> None:
    row = _run_effect_case(tmp_path, causal_mechanism_ref=None, remove_effect_path=True)

    assert row.status == PromotionObligationStatus.FAILED
    assert "effect_causal_path_or_mechanism_missing" in row.detail


def test_ungrounded_effect_claim_fails_its_entailment_conjunct(tmp_path: Path) -> None:
    row = _run_effect_case(tmp_path, ungrounded=True)

    assert row.status == PromotionObligationStatus.FAILED
    assert "effect_claim_ungrounded" in row.detail


@pytest.mark.parametrize(
    ("bounded", "limitation_code"),
    [(False, "effect_claim_entailed"), (True, "effect_claim_bounded")],
)
@_requires_cp_sat
def test_effect_exact_or_bounded_entailment_satisfies_without_minting(
    tmp_path: Path,
    bounded: bool,
    limitation_code: str,
) -> None:
    row = _run_effect_case(tmp_path, bounded=bounded)

    assert row.status == PromotionObligationStatus.SATISFIED
    assert limitation_code in row.detail
    assert row.owner_ref.endswith("persist_effect_obligation")


def test_verification_n9_port_replays_and_consumes_dependent_independence_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        promotion_sequence_module,
        "_legacy_policy_promotion_callers",
        lambda repo_root: (),
    )
    from tests.unit.runtime.quality.test_generation_cycle import (
        _positive_epoch_admitted_batch,
        _problem,
    )

    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    problem = _problem(f"n9_independence_writer_{uuid4().hex}")
    summary = _summary()
    admitted_batch = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(summary,),
    )
    port = CanonicalN9PromotionPort(
        context_provider=lambda _summary, _problem: {
            "effective_independence_writer_input": {
                "evidence_lines": (
                    _independence_line("publication-1", primary_source="journal"),
                    _independence_line("publication-2", primary_source="working-paper"),
                ),
                "portfolio_designs": (_independence_portfolio_design(),),
                "graph_id": "effective-independence:n9-production-dependent",
            }
        },
        promotion_runtime=runtime,
        epoch_n9_evidence_resolver=runtime.epoch_n9_evidence_resolver,
        repo_root=REPO_ROOT,
    )

    observation, _session, receipts = _replay_admitted_batch_for_verification(
        port,
        admitted_batch=admitted_batch,
        problem=problem,
    )
    assert observation.reason == "verification_n9_sequence_non_consumer"
    assert len(receipts) == 1
    receipt = receipts[0]
    independence = next(
        item
        for item in receipt.obligations
        if item.source_obligation_ref.endswith("#effective_independence")
    )

    assert independence.status == PromotionObligationStatus.FAILED
    assert "dependent_evidence_collapsed" in independence.detail
    assert any(
        item.artifact_type == "N9EffectiveIndependenceBridge"
        for item in receipt.owner_projection.producer_root_refs
    )


def test_production_n9_port_persists_and_consumes_dependent_independence_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check protected refusal before independently replaying the same owner input."""
    monkeypatch.setattr(
        promotion_sequence_module,
        "_legacy_policy_promotion_callers",
        lambda repo_root: (),
    )
    from tests.unit.runtime.quality.test_generation_cycle import (
        _positive_epoch_admitted_batch,
        _problem,
    )

    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    problem = _problem(f"n9_independence_writer_{uuid4().hex}")
    summary = _summary()
    admitted_batch = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(summary,),
    )
    port = CanonicalN9PromotionPort(
        context_provider=lambda _summary, _problem: {
            "effective_independence_writer_input": {
                "evidence_lines": (
                    _independence_line("publication-1", primary_source="journal"),
                    _independence_line("publication-2", primary_source="working-paper"),
                ),
                "portfolio_designs": (_independence_portfolio_design(),),
                "graph_id": "effective-independence:n9-production-dependent",
            }
        },
        promotion_runtime=runtime,
        epoch_n9_evidence_resolver=runtime.epoch_n9_evidence_resolver,
        repo_root=REPO_ROOT,
    )

    _assert_production_n9_refuses_unappointed_issuer(
        port,
        admitted_batch=admitted_batch,
        problem=problem,
    )
    _, session, receipts = _replay_admitted_batch_for_verification(
        port,
        admitted_batch=admitted_batch,
        problem=problem,
    )
    assert len(receipts) == 1
    receipt = receipts[0]
    independence = next(
        item
        for item in receipt.obligations
        if item.source_obligation_ref.endswith("#effective_independence")
    )

    assert independence.status == PromotionObligationStatus.FAILED
    assert "dependent_evidence_collapsed" in independence.detail
    assert any(
        item.artifact_type == "N9EffectiveIndependenceBridge"
        for item in receipt.owner_projection.producer_root_refs
    )
    assert (
        promotion_sequence_module._validate_canonical_promotion_receipt_for_verification(
            receipt,
            repo_root=REPO_ROOT,
            confidence_ledger_session=session,
            candidate_summary=summary,
            design_problem=problem,
            open_world_resolver=port.open_world_resolver,
            epoch_validity_resolver=port.epoch_validity_resolver,
            promotion_evidence_resolver=port.promotion_evidence_resolver,
        )
        == ()
    )


def test_historical_v2_owner_context_is_refused_before_n9_ledger_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A verified v2 history witness cannot cross the current N9 owner gate."""

    from tests.unit.runtime.quality.test_generation_cycle import (
        _positive_epoch_admitted_batch,
        _problem,
    )

    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    problem = _problem(f"historical_owner_context_{uuid4().hex}")
    admitted = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(_summary(),),
    )

    current_owner, _ = promotion_sequence_module._resolve_pre_n9_batch_owner_binding(
        admitted_batch=admitted,
        promotion_runtime=runtime,
    )
    assert type(current_owner) is epoch_cascade_module.PersistedPromotionOwnerQueryContext
    assert current_owner.serialization_status == "current_serialization"

    statement = current_owner.statement
    projection = epoch_cascade_module._promotion_owner_query_context_projection(
        design_problem_binding_ref=statement.design_problem_binding_ref,
        design_problem_binding_content_hash=statement.design_problem_binding_content_hash,
        authority_purpose=statement.authority_purpose,
        candidate_denominator_ref=statement.candidate_denominator_ref,
        candidate_denominator_content_hash=statement.candidate_denominator_content_hash,
        ordered_candidate_contexts=statement.ordered_candidate_contexts,
    )
    historical_statement = statement.model_copy(
        update={
            "requested_query_context_ref": (
                epoch_cascade_module._promotion_owner_query_v2_post_001b_digest(projection)
            )
        }
    )
    historical_ref, historical_hash, historical_bytes = epoch_cascade_module._persist_model(
        store=runtime.store,
        value=historical_statement,
        profile_record="aggregate_context",
        selected_profile=False,
    )
    exact_history = runtime.context_repository.verify_exact(
        context_ref=historical_ref,
        context_bytes=historical_bytes,
    )
    assert type(exact_history) is epoch_cascade_module.HistoricalPromotionOwnerQueryContext
    assert not hasattr(exact_history, "statement")

    admissions = tuple(
        row.model_copy(
            update={
                "aggregate_context_ref": historical_ref,
                "aggregate_context_content_hash": historical_hash,
            }
        )
        for row in admitted.ordered_admissions
    )
    historical_batch = admitted.model_copy(
        update={
            "aggregate_context_ref": historical_ref,
            "aggregate_context_content_hash": historical_hash,
            "ordered_admissions": admissions,
        }
    )
    historical_batch = historical_batch.model_copy(
        update={
            "batch_content_hash": core_contracts.c4_semantic_digest(
                "pre_n9_admitted_candidate_batch", historical_batch
            )
        }
    )

    original_resolver = runtime.context_repository.resolve_verified
    # Keep the marker current: only the concrete witness-type check rejects this value.
    monkeypatch.setattr(
        runtime.context_repository,
        "resolve_verified",
        lambda **_kwargs: SimpleNamespace(
            statement=exact_history.historical_statement,
            serialization_status="current_serialization",
        ),
    )
    with pytest.raises(
        ValueError,
        match="pre_n9_admitted_batch_aggregate_unresolved",
    ):
        promotion_sequence_module._resolve_pre_n9_batch_owner_binding(
            admitted_batch=historical_batch,
            promotion_runtime=runtime,
        )
    monkeypatch.setattr(runtime.context_repository, "resolve_verified", original_resolver)

    port = CanonicalN9PromotionPort(
        promotion_runtime=runtime,
        epoch_n9_evidence_resolver=runtime.epoch_n9_evidence_resolver,
        repo_root=REPO_ROOT,
    )
    monkeypatch.setattr(port, "deployment_identity_refusal", lambda _identity: None)
    ledger_opened = False

    def reject_ledger_open(_binding: N9DesignProblemBinding) -> ConfidenceLedgerSession:
        nonlocal ledger_opened
        ledger_opened = True
        raise AssertionError("historical owner reached the confidence ledger")

    monkeypatch.setattr(port, "_open_confidence_ledger_session", reject_ledger_open)
    with pytest.raises(
        ValueError,
        match="pre_n9_admitted_batch_aggregate_unresolved",
    ):
        port(
            admitted_batch=historical_batch,
            problem=problem,
            deployment_identity="test-deployment",
        )
    assert ledger_opened is False


@pytest.mark.parametrize(
    ("line_ids", "expected_status", "limitation"),
    [
        ((), "refused", "no_support_evidence"),
        (("journal",), "established", "effective_independence_established"),
        (("journal", "working-paper"), "refused", "dependent_evidence_collapsed"),
    ],
)
def test_independence_bridge_reopens_exact_support_before_ledger_admission(
    tmp_path: Path, line_ids: tuple[str, ...], expected_status: str, limitation: str
) -> None:
    promotion_input = _promotion_input()
    repository = promotion_sequence_module.N9PromotionEvidenceBridgeRepository
    ref = repository(store=FileSystemCAS(tmp_path / "cas")).persist_effective_independence(
        promotion_input=promotion_input,
        evidence_lines=tuple(_independence_line(key, primary_source=key) for key in line_ids),
        portfolio_designs=(_independence_portfolio_design(),),
        graph_id="effective-independence:reopen",
    )
    resolution = repository(store=FileSystemCAS(tmp_path / "cas")).resolve(
        bridge_ref=ref,
        promotion_input=promotion_input,
        evidence_kind="effective_independence",
    )
    assert resolution.status == expected_status
    assert resolution.limitation_code == limitation
    assert resolution.predicate_class == "independently_reconciled"


def test_n9_independence_promotion_requires_recomputed_dependency_status() -> None:
    disposition, limitation = promotion_sequence_module._effective_independence_disposition(
        {
            "raw_evidence_line_count": 2,
            "hard_effective_line_count": 2,
            "mass_report": {
                "independence_status": "not_established",
                "limiting_deficits": [],
            },
        }
    )

    assert disposition == "blocked"
    assert limitation == "independence_not_established"


def test_n9_independence_promotion_does_not_upgrade_advisory_calculus() -> None:
    disposition, limitation = promotion_sequence_module._effective_independence_disposition(
        {
            "raw_evidence_line_count": 2,
            "hard_effective_line_count": 2,
            "mass_report": {
                "independence_status": "recomputed",
                "limiting_deficits": [],
            },
            "graded_calculus": {"authority_posture": "advisory_only"},
        }
    )

    assert disposition == "blocked"
    assert limitation == "independence_authority_not_established"


def test_n9_consumer_surfaces_typed_prior_scope_refusal_without_receipts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        promotion_sequence_module,
        "_legacy_policy_promotion_callers",
        lambda repo_root: (),
    )
    from tests.unit.runtime.quality.test_generation_cycle import (
        _positive_epoch_admitted_batch,
        _problem,
    )

    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    problem = _problem(f"n9_scope_journal_refusal_{uuid4().hex}")
    summary = _summary()
    admitted = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(summary,),
    )
    port = CanonicalN9PromotionPort(
        promotion_runtime=runtime,
        epoch_n9_evidence_resolver=runtime.epoch_n9_evidence_resolver,
        repo_root=REPO_ROOT,
    )
    monkeypatch.setattr(port, "deployment_identity_refusal", lambda _identity: None)

    def reject_journal(
        _binding: N9DesignProblemBinding,
    ) -> ConfidenceLedgerSession:
        raise ConfidenceLedgerError("prior_scope_membership_not_established")

    monkeypatch.setattr(port, "_open_confidence_ledger_session", reject_journal)
    observation = port(
        admitted_batch=admitted,
        problem=problem,
        deployment_identity=_canonical_loaded_deployment_identity(),
    )

    assert observation.status == "not_promoted"
    assert observation.reason == "confidence_ledger_refused:prior_scope_membership_not_established"
    assert observation.certified_candidate_ids == ()
    assert observation.receipts == ()


def test_production_n9_port_persists_and_consumes_measurement_root_evidence(
    fabric_measurement_owner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check protected refusal before independently replaying the same owner input."""
    monkeypatch.setattr(
        promotion_sequence_module,
        "_legacy_policy_promotion_callers",
        lambda repo_root: (),
    )
    from tests.unit.runtime.quality.test_generation_cycle import (
        _positive_epoch_admitted_batch,
    )

    owner = fabric_measurement_owner
    runtime = PromotionRuntime(store=owner.store)
    envelope = _fabric_measurement_envelope(owner, selected_plan=owner.plan)
    problem = owner.problem
    summary = _summary()
    admitted_batch = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(summary,),
    )
    port = CanonicalN9PromotionPort(
        context_provider=lambda _summary, _problem: {
            "measurement_root_writer_input": {"envelope": envelope}
        },
        promotion_runtime=runtime,
        measurement_catalog=owner.graph,
        measurement_providers=owner.providers,
        execution_scope_binding=owner.measurement_execution_binding,
        epoch_n9_evidence_resolver=runtime.epoch_n9_evidence_resolver,
        repo_root=REPO_ROOT,
    )

    _assert_production_n9_refuses_unappointed_issuer(
        port,
        admitted_batch=admitted_batch,
        problem=problem,
    )
    _, session, receipts = _replay_admitted_batch_for_verification(
        port,
        admitted_batch=admitted_batch,
        problem=problem,
    )
    assert len(receipts) == 1
    receipt = receipts[0]
    measurement = _obligation(receipt, PromotionObligationClass.MEASUREMENT)

    assert measurement.status == PromotionObligationStatus.SATISFIED, measurement.detail
    assert envelope.payload_ref in measurement.evidence_refs
    assert any(
        item.artifact_type == "N9MeasurementRootBridge"
        for item in receipt.owner_projection.producer_root_refs
    )
    assert (
        promotion_sequence_module._validate_canonical_promotion_receipt_for_verification(
            receipt,
            repo_root=REPO_ROOT,
            confidence_ledger_session=session,
            candidate_summary=summary,
            design_problem=problem,
            open_world_resolver=port.open_world_resolver,
            epoch_validity_resolver=port.epoch_validity_resolver,
            promotion_evidence_resolver=port.promotion_evidence_resolver,
        )
        == ()
    )


def test_verification_n9_port_replays_and_consumes_measurement_root_evidence(
    fabric_measurement_owner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        promotion_sequence_module,
        "_legacy_policy_promotion_callers",
        lambda repo_root: (),
    )
    from tests.unit.runtime.quality.test_generation_cycle import (
        _positive_epoch_admitted_batch,
    )

    owner = fabric_measurement_owner
    runtime = PromotionRuntime(store=owner.store)
    envelope = _fabric_measurement_envelope(owner, selected_plan=owner.plan)
    problem = owner.problem
    summary = _summary()
    admitted_batch = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(summary,),
    )
    port = CanonicalN9PromotionPort(
        context_provider=lambda _summary, _problem: {
            "measurement_root_writer_input": {"envelope": envelope}
        },
        promotion_runtime=runtime,
        measurement_catalog=owner.graph,
        measurement_providers=owner.providers,
        execution_scope_binding=owner.measurement_execution_binding,
        epoch_n9_evidence_resolver=runtime.epoch_n9_evidence_resolver,
        repo_root=REPO_ROOT,
    )

    observation, _session, receipts = _replay_admitted_batch_for_verification(
        port,
        admitted_batch=admitted_batch,
        problem=problem,
    )
    assert observation.reason == "verification_n9_sequence_non_consumer"
    assert len(receipts) == 1
    receipt = receipts[0]
    measurement = _obligation(receipt, PromotionObligationClass.MEASUREMENT)

    assert measurement.status == PromotionObligationStatus.SATISFIED, measurement.detail
    assert envelope.payload_ref in measurement.evidence_refs
    assert any(
        item.artifact_type == "N9MeasurementRootBridge"
        for item in receipt.owner_projection.producer_root_refs
    )


@_requires_cp_sat
def test_verification_n9_port_replays_effect_but_refuses_contract_only_cg2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        promotion_sequence_module,
        "_legacy_policy_promotion_callers",
        lambda repo_root: (),
    )
    from tests.unit.runtime.quality.test_generation_cycle import (
        _positive_epoch_admitted_batch,
        _problem,
    )

    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    problem = _problem(f"n9_effect_writer_{uuid4().hex}")
    summary = _summary()
    admitted_batch = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(summary,),
    )
    fixture_input = _promotion_input()
    reference = fixture_input.credal_reference
    decision = fixture_input.grounding_decision_certificate
    assert reference is not None and decision is not None
    port = CanonicalN9PromotionPort(
        context_provider=lambda _summary, _problem: {
            "credal_reference": reference,
            "grounding_decision_certificate": decision,
            "effect_obligation_writer_input": _effect_writer_input(fixture_input),
        },
        promotion_runtime=runtime,
        epoch_n9_evidence_resolver=runtime.epoch_n9_evidence_resolver,
        repo_root=REPO_ROOT,
    )

    observation, _session, receipts = _replay_admitted_batch_for_verification(
        port,
        admitted_batch=admitted_batch,
        problem=problem,
    )
    assert observation.reason == "verification_n9_sequence_non_consumer"
    assert len(receipts) == 1
    receipt = receipts[0]
    effect = _obligation(receipt, PromotionObligationClass.EFFECT)

    assert effect.status == PromotionObligationStatus.FAILED
    assert "effect_binding_authority_not_established" in effect.detail
    assert any(
        item.artifact_type == "N9EffectObligationBridge"
        for item in receipt.owner_projection.producer_root_refs
    )


@_requires_cp_sat
def test_production_n9_port_persists_effect_but_refuses_contract_only_cg2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check protected refusal before independently replaying the same owner input."""
    monkeypatch.setattr(
        promotion_sequence_module,
        "_legacy_policy_promotion_callers",
        lambda repo_root: (),
    )
    from tests.unit.runtime.quality.test_generation_cycle import (
        _positive_epoch_admitted_batch,
        _problem,
    )

    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    problem = _problem(f"n9_effect_writer_{uuid4().hex}")
    summary = _summary()
    admitted_batch = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(summary,),
    )
    fixture_input = _promotion_input()
    reference = fixture_input.credal_reference
    decision = fixture_input.grounding_decision_certificate
    assert reference is not None and decision is not None
    port = CanonicalN9PromotionPort(
        context_provider=lambda _summary, _problem: {
            "credal_reference": reference,
            "grounding_decision_certificate": decision,
            "effect_obligation_writer_input": _effect_writer_input(fixture_input),
        },
        promotion_runtime=runtime,
        epoch_n9_evidence_resolver=runtime.epoch_n9_evidence_resolver,
        repo_root=REPO_ROOT,
    )

    _assert_production_n9_refuses_unappointed_issuer(
        port,
        admitted_batch=admitted_batch,
        problem=problem,
    )
    _, session, receipts = _replay_admitted_batch_for_verification(
        port,
        admitted_batch=admitted_batch,
        problem=problem,
    )
    assert len(receipts) == 1
    receipt = receipts[0]
    effect = _obligation(receipt, PromotionObligationClass.EFFECT)

    assert effect.status == PromotionObligationStatus.FAILED
    assert "effect_binding_authority_not_established" in effect.detail
    assert any(
        item.artifact_type == "N9EffectObligationBridge"
        for item in receipt.owner_projection.producer_root_refs
    )
    assert (
        promotion_sequence_module._validate_canonical_promotion_receipt_for_verification(
            receipt,
            repo_root=REPO_ROOT,
            confidence_ledger_session=session,
            candidate_summary=summary,
            design_problem=problem,
            open_world_resolver=port.open_world_resolver,
            epoch_validity_resolver=port.epoch_validity_resolver,
            promotion_evidence_resolver=port.promotion_evidence_resolver,
        )
        == ()
    )


def test_foreign_candidate_and_wrong_verifier_provenance_fail_closed(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    promotion_input = _promotion_input()
    repository = promotion_sequence_module.N9PromotionEvidenceBridgeRepository(store=store)
    bridge_ref = repository.persist_effective_independence(
        promotion_input=promotion_input,
        evidence_lines=(_independence_line("publication-1", primary_source="journal"),),
        portfolio_designs=(_independence_portfolio_design(),),
        graph_id="effective-independence:n9-binding",
    )
    foreign_summary = _summary().model_copy(
        update={"candidate_id": "candidate_foreign", "content_hash": _hash("f")}
    )
    foreign_input = promotion_input.model_copy(
        update={
            "candidate_summary": foreign_summary,
            "producer_root_refs": (bridge_ref,),
        }
    )
    _, foreign_receipt = _verify_obligation_receipt(foreign_input, resolver=repository)
    foreign_row = next(
        item
        for item in foreign_receipt.obligations
        if item.source_obligation_ref.endswith("#effective_independence")
    )
    assert foreign_row.status == PromotionObligationStatus.SCOPE_INSUFFICIENT

    raw_record = json.loads(store.get_bytes(core_artifacts.ArtifactID(bridge_ref.artifact_id)))
    record = promotion_sequence_module.N9PromotionEvidenceBridgeRecord.model_validate(raw_record)
    assert bridge_ref.manifest_profile_sha256 is not None
    bridge_selector = core_artifacts.ArtifactRef(
        artifact_id=core_artifacts.ArtifactID(bridge_ref.artifact_id),
        kind=promotion_sequence_module._PROMOTION_EVIDENCE_BRIDGE_KIND,
        media_type="application/vnd.polisyos.chronology+json",
        manifest_profile_sha256=bridge_ref.manifest_profile_sha256,
    )
    bridge_inputs = store.get_manifest(bridge_selector).inputs
    assert len(bridge_inputs) == 1
    wrong_verifier = store.put_bytes(
        b"attacker-selected verifier\n",
        core_artifacts.ArtifactWriteOptions(
            kind="polisyos.gy.n9_promotion_evidence_verifier",
            media_type="text/plain",
        ),
    )
    forged = record.model_copy(update={"verifier_provenance_ref": str(wrong_verifier.artifact_id)})
    forged_core_ref, _semantic_hash, _raw = promotion_sequence_module._persist_model(
        store=store,
        value=forged,
        kind="polisyos.gy.n9_promotion_evidence_bridge",
        inputs=bridge_inputs,
        selected_profile=True,
    )
    forged_ref = ArtifactRef(
        artifact_id=str(forged_core_ref.artifact_id),
        artifact_type=bridge_ref.artifact_type,
        content_hash=gy_content_hash(forged.model_dump(mode="json")),
        schema_ref=bridge_ref.schema_ref,
        uri=f"cas://{forged_core_ref.artifact_id}",
        version=bridge_ref.version,
        manifest_profile_sha256=forged_core_ref.manifest_profile_sha256,
    )
    forged_input = promotion_input.model_copy(update={"producer_root_refs": (forged_ref,)})
    _, forged_receipt = _verify_obligation_receipt(forged_input, resolver=repository)
    forged_row = next(
        item
        for item in forged_receipt.obligations
        if item.source_obligation_ref.endswith("#effective_independence")
    )
    assert forged_row.status == PromotionObligationStatus.SCOPE_INSUFFICIENT


def test_eval_safety_names_the_missing_promotion_authority_without_reusing_o0() -> None:
    data_only = _run(_promotion_input())
    pilot_value = _value_receipt().model_copy(update={"evaluation_mode": "field_pilot"})
    pilot = _run(_promotion_input(value_receipt=pilot_value))

    data_only_gate = _obligation(data_only, PromotionObligationClass.EVAL_SAFETY)
    pilot_gate = _obligation(pilot, PromotionObligationClass.EVAL_SAFETY)
    assert data_only_gate.status == PromotionObligationStatus.NOT_APPLICABLE_DATA_ONLY
    assert data_only_gate.owner_ref.endswith("_eval_safety_obligation")
    assert pilot_gate.status == PromotionObligationStatus.SCOPE_INSUFFICIENT
    assert pilot_gate.owner_ref == "absent/unallocated"
    assert "producer_missing" in pilot_gate.detail
    assert "forbids promotion use" in pilot_gate.detail


def test_n5_coupling_blocker_refuses_coupling() -> None:
    receipt = _run(
        _promotion_input(
            summary=_summary().model_copy(update={"value_blockers": ("n5_coupling_blocked",)})
        )
    )

    coupling = _obligation(receipt, PromotionObligationClass.COUPLING)
    assert coupling.status == PromotionObligationStatus.FAILED
    assert coupling.owner_ref.endswith("SimulationPortObservation.authority_blockers")
    assert "n5_coupling_blocked" in coupling.evidence_refs
    production_reasons = promotion_sequence_module._refusal_reasons(
        receipt.obligations,
        risk_spend=receipt.risk_spend,
    )
    assert "coupling:single_obligation_fail" in production_reasons


def test_supported_n5_coupling_path_satisfies_coupling() -> None:
    receipt = _run(_promotion_input())

    coupling = _obligation(receipt, PromotionObligationClass.COUPLING)

    assert coupling.status == PromotionObligationStatus.SATISFIED
    assert coupling.owner_ref.endswith("SimulationPortObservation.authority_blockers")


def test_effective_independence_missing_is_explicit_decisive_nonreceipt() -> None:
    _, receipt = _verify_obligation_receipt(_promotion_input())

    rows = tuple(
        row
        for row in receipt.obligations
        if row.obligation_role == "decisive_predicate"
        and row.source_obligation_ref.endswith("#effective_independence")
    )

    assert len(rows) == 1
    assert rows[0].status == PromotionObligationStatus.SCOPE_INSUFFICIENT
    assert rows[0].owner_ref.endswith("build_effective_independence_graph")
    assert "evidence_not_established" in rows[0].detail
    assert "not production-orchestrated" in rows[0].detail
    production_reasons = promotion_sequence_module._refusal_reasons(
        receipt.obligations,
        risk_spend=receipt.risk_spend,
    )
    assert "data:scope_insufficient" in production_reasons


def test_data_trust_typed_fields_fail_data_obligation() -> None:
    value = _value_receipt()
    data_bad = value.value_outer_set.model_copy(
        update={
            "data_trust": DataTrust(
                tier="unit",
                trust_cap=0.2,
                trust_multiplier=1.0,
                promotion_floor=0.5,
                authority_ref="data-trust://unit/insufficient",
            )
        }
    )
    receipt = _run(
        _promotion_input(value_receipt=value.model_copy(update={"value_outer_set": data_bad}))
    )
    assert _obligation(receipt, PromotionObligationClass.DATA).status == (
        PromotionObligationStatus.FAILED
    )


def test_s6_typed_posture_fails_implementation_obligation() -> None:
    s6_bad = _s6_posture().model_copy(
        update={
            "overall_posture": "blocked",
            "limitation_summary": "S6 capacity feasibility owner blocked the candidate.",
        }
    )
    receipt = _run(_promotion_input(s6_blind_spot_posture=s6_bad))
    assert _obligation(receipt, PromotionObligationClass.IMPLEMENTATION).status == (
        PromotionObligationStatus.FAILED
    )


def test_reintroduced_champion_path_turns_strangle_receipt_red() -> None:
    receipt = LegacyPromotionStrangleReceipt.recompute()

    assert receipt.status == "strangled"
    assert receipt.live_policy_champion_callers == ()


def test_hand_edited_confidence_projection_is_rejected() -> None:
    session, receipt = _verify_obligation_receipt(_promotion_input())
    projection = receipt.confidence_ledger_projection.model_copy(
        update={"projection_hash": _hash("9")}
    )
    edited = receipt.model_copy(update={"confidence_ledger_projection": projection})

    issues = _validate_verified_receipt(session, edited)

    assert {issue["code"] for issue in issues} == {"confidence_ledger_projection_drift"}


def test_caller_cannot_supply_authoritative_risk_spends() -> None:
    supplied = PromotionRiskSpendRecord(
        obligation_class=PromotionObligationClass.CALIBRATION,
        certificate_ref="caller://forged-risk-spend",
        instrument="caller_claimed_anytime_valid",
        certificate_role="promotion",
        claim_polarity="false_accept",
        declared_delta_spend=0.0,
        n11_confidence_ledger_ref="confidence-check:sha256:" + "1" * 64,
    )

    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        _promotion_input(risk_spends=(supplied,))


def test_standalone_promotion_requires_non_optional_authority_ledger_session() -> None:
    parameter = signature(run_canonical_promotion_sequence).parameters["confidence_ledger_session"]

    assert parameter.default is Parameter.empty
    assert (
        get_type_hints(run_canonical_promotion_sequence)["confidence_ledger_session"]
        is ConfidenceLedgerSession
    )


def test_n9_rejects_session_bound_to_a_different_design_problem() -> None:
    promotion_input = _promotion_input()
    unrelated_session = _verification_ledger_session(
        binding=_problem_binding(run_ref="unrelated-design-problem")
    )

    with pytest.raises(ValueError, match="confidence_ledger_scope_binding_mismatch"):
        promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
            promotion_input,
            confidence_ledger_session=unrelated_session,
        )


def test_value_receipt_candidate_mismatch_fails_closed_before_accounting() -> None:
    value = _value_receipt().model_copy(update={"candidate_id": "candidate_from_another_owner"})

    with pytest.raises(ValueError, match="promotion_value_candidate_binding_mismatch"):
        _promotion_input(value_receipt=value)


def test_verification_ledger_session_cannot_run_n9_authority_path() -> None:
    with pytest.raises(ValueError, match="confidence_ledger_authority_session_required"):
        run_canonical_promotion_sequence(
            _promotion_input(),
            confidence_ledger_session=_verification_ledger_session(),
        )


def test_private_verification_sequence_stamps_receipt_non_consumer_promotable() -> None:
    promotion_input = _promotion_input()
    session = _verification_ledger_session(binding=promotion_input.design_problem_binding)

    receipt = promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
        promotion_input,
        confidence_ledger_session=session,
    )

    assert receipt.confidence_ledger_projection.authority_provenance == "verification"
    assert receipt.consumer_promotable is False
    assert receipt.non_promotable_reason == "verification_only_replay"


def test_private_verification_boundary_rejects_alternate_registry() -> None:
    promotion_input = _promotion_input()
    canonical_session = _verification_ledger_session(binding=promotion_input.design_problem_binding)
    receipt = promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
        promotion_input,
        confidence_ledger_session=canonical_session,
    )
    alternate_payload = deepcopy(canonical_session.registry.source_payload())
    alternate_payload["schedule_profiles"][0]["mass"]["denominator"] = 2
    alternate_session = _verification_ledger_session(
        binding=promotion_input.design_problem_binding,
        registry_source=alternate_payload,
    )

    with pytest.raises(
        ValueError,
        match="confidence_ledger_verification_registry_invalid",
    ):
        promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
            promotion_input,
            confidence_ledger_session=alternate_session,
        )
    with pytest.raises(
        ValueError,
        match="confidence_ledger_verification_registry_invalid",
    ):
        CanonicalN9PromotionPort._for_verification(
            repo_root=REPO_ROOT,
            confidence_ledger_session=alternate_session,
        )

    assert promotion_sequence_module._validate_canonical_promotion_receipt_for_verification(
        receipt,
        repo_root=REPO_ROOT,
        confidence_ledger_session=alternate_session,
    ) == ({"code": "confidence_ledger_verification_registry_invalid"},)


def test_public_validator_exposes_no_ledger_session_injection() -> None:
    assert (
        "confidence_ledger_session"
        not in signature(validate_canonical_promotion_receipt).parameters
    )


def test_public_validator_rejects_verification_before_opening_authority_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    promotion_input = _promotion_input()
    session = _verification_ledger_session(binding=promotion_input.design_problem_binding)
    receipt = promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
        promotion_input,
        confidence_ledger_session=session,
    )

    def _forbid_authority_open(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise AssertionError("verification receipt touched canonical ledger namespace")

    monkeypatch.setattr(
        promotion_sequence_module,
        "_open_projected_confidence_ledger_session",
        _forbid_authority_open,
    )

    issues = validate_canonical_promotion_receipt(receipt)

    assert issues == ({"code": "confidence_ledger_authority_provenance_invalid"},)


def test_private_verification_revalidator_recomputes_current_head() -> None:
    promotion_input = _promotion_input()
    session = _verification_ledger_session(binding=promotion_input.design_problem_binding)
    receipt = promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
        promotion_input,
        confidence_ledger_session=session,
    )

    issues = promotion_sequence_module._validate_canonical_promotion_receipt_for_verification(
        receipt,
        repo_root=REPO_ROOT,
        candidate_summary=promotion_input.candidate_summary,
        value_receipt=promotion_input.value_receipt,
        confidence_ledger_session=session,
    )

    assert issues == ()


def test_private_verification_revalidator_requires_loaded_owner_repo(
    tmp_path: Path,
) -> None:
    promotion_input = _promotion_input()
    session = _verification_ledger_session(binding=promotion_input.design_problem_binding)
    receipt = promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
        promotion_input,
        confidence_ledger_session=session,
    )

    issues = promotion_sequence_module._validate_canonical_promotion_receipt_for_verification(
        receipt,
        repo_root=tmp_path,
        confidence_ledger_session=session,
    )

    assert issues == ({"code": "verification_owner_repo_root_invalid"},)


def test_verification_projection_is_not_n9_authority_provenance() -> None:
    session, receipt = _verify_obligation_receipt(_promotion_input())

    assert _validate_verified_receipt(session, receipt) == ()
    assert validate_canonical_promotion_receipt(receipt) == (
        {"code": "confidence_ledger_authority_provenance_invalid"},
    )


def test_schedule_slot_is_reserved_before_obligation_outcomes() -> None:
    """Observe the persisted requests at compile entry without replacing ledger code."""
    promotion_input = _promotion_input()
    session = _verification_ledger_session(binding=promotion_input.design_problem_binding)
    reservations: list[ConfidenceLedgerCheck] = []
    compile_code = promotion_sequence_module._compile_obligations.__code__
    monitoring = sys.monitoring
    tool_id = next((i for i in range(6) if monitoring.get_tool(i) is None), None)
    assert tool_id is not None, "no local sys.monitoring tool slot is available"

    def observe_compile(code: object, _offset: int) -> None:
        if code is compile_code:
            # Both registered offers fail preflight. The ledger binds each
            # request directly in its completion event without starting a check.
            events = session.receipt().events
            assert tuple(event.event_type for event in events) == ("completed", "completed")
            reservations.extend(event.check for event in events)
            raise RuntimeError("stop_after_reservation")

    monitoring.use_tool_id(tool_id, "n9-reservation-order-test")
    try:
        monitoring.register_callback(tool_id, monitoring.events.PY_START, observe_compile)
        monitoring.set_local_events(tool_id, compile_code, monitoring.events.PY_START)
        with pytest.raises(RuntimeError, match="stop_after_reservation"):
            promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
                promotion_input,
                confidence_ledger_session=session,
            )
    finally:
        monitoring.set_local_events(tool_id, compile_code, 0)
        monitoring.register_callback(tool_id, monitoring.events.PY_START, None)
        monitoring.free_tool_id(tool_id)

    assert len(reservations) == 2
    assert all(item.prepared_event_id == item.event_id for item in reservations)
    assert all(
        item.outcome == "preflight_refusal"
        and item.started_event_id is None
        and item.execution_ordinal is None
        and item.spend.fraction == 0
        for item in reservations
    )
    assert tuple(item.refusal_code for item in reservations) == (
        "non_anytime_valid",
        "owner_theorem_unavailable",
    )
    assert tuple(item.obligation_class for item in reservations) == (
        PromotionObligationClass.CALIBRATION,
        PromotionObligationClass.DATA,
    )
    assert tuple(item.instrument_id for item in reservations) == (
        "fixed_time_confidence_interval",
        "owner_verified_e_process",
    )
    assert tuple(item.certificate_ref for item in reservations) == (
        "s10://unit",
        "data-trust://unit",
    )


def test_verification_n9_port_rebinds_every_adaptive_receipt_to_one_final_ledger_head(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        promotion_sequence_module,
        "_legacy_policy_promotion_callers",
        lambda repo_root: (),
    )
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    problem_id = f"adaptive_ledger_{uuid4().hex}"
    from tests.unit.runtime.quality.test_generation_cycle import (
        _positive_epoch_admitted_batch,
        _problem,
    )

    problem = _problem(problem_id)
    first = _summary()
    second = first.model_copy(
        update={
            "candidate_id": "candidate_n9_second",
            "content_hash": _hash("8"),
        }
    )

    admitted_batch = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(first, second),
    )
    port = CanonicalN9PromotionPort(
        repo_root=REPO_ROOT,
        promotion_runtime=runtime,
        epoch_n9_evidence_resolver=runtime.epoch_n9_evidence_resolver,
    )
    assert port.epoch_validity_resolver is runtime.epoch_n9_evidence_resolver
    observation, _session, receipts = _replay_admitted_batch_for_verification(
        port,
        admitted_batch=admitted_batch,
        problem=problem,
    )

    assert observation.reason == "verification_n9_sequence_non_consumer"
    assert len(receipts) == 2
    assert len({item.confidence_ledger_head_id for item in receipts}) == 1
    assert len({item.confidence_ledger_receipt_id for item in receipts}) == 1
    check_refs = {item.risk_spend.spend_records[0].n11_confidence_ledger_ref for item in receipts}
    projected_check_refs = {
        row.check_id for row in receipts[0].confidence_ledger_projection.promotion_rows
    }
    assert len(check_refs) == 2
    assert check_refs <= projected_check_refs


def test_n9_port_rebinds_every_adaptive_receipt_to_one_final_ledger_head(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Check protected refusal before independently replaying the same owner input."""
    monkeypatch.setattr(
        promotion_sequence_module,
        "_legacy_policy_promotion_callers",
        lambda repo_root: (),
    )
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    problem_id = f"adaptive_ledger_{uuid4().hex}"
    from tests.unit.runtime.quality.test_generation_cycle import (
        _positive_epoch_admitted_batch,
        _problem,
    )

    problem = _problem(problem_id)
    first = _summary()
    second = first.model_copy(
        update={
            "candidate_id": "candidate_n9_second",
            "content_hash": _hash("8"),
        }
    )

    admitted_batch = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(first, second),
    )
    port = CanonicalN9PromotionPort(
        repo_root=REPO_ROOT,
        promotion_runtime=runtime,
        epoch_n9_evidence_resolver=runtime.epoch_n9_evidence_resolver,
    )
    assert port.epoch_validity_resolver is runtime.epoch_n9_evidence_resolver
    _assert_production_n9_refuses_unappointed_issuer(
        port,
        admitted_batch=admitted_batch,
        problem=problem,
    )
    _, session, receipts = _replay_admitted_batch_for_verification(
        port,
        admitted_batch=admitted_batch,
        problem=problem,
    )

    assert len(receipts) == 2
    assert len({item.confidence_ledger_head_id for item in receipts}) == 1
    assert len({item.confidence_ledger_receipt_id for item in receipts}) == 1
    check_refs = {item.risk_spend.spend_records[0].n11_confidence_ledger_ref for item in receipts}
    projected_check_refs = {
        row.check_id for row in receipts[0].confidence_ledger_projection.promotion_rows
    }
    assert len(check_refs) == 2
    assert check_refs <= projected_check_refs
    assert all(
        promotion_sequence_module._validate_canonical_promotion_receipt_for_verification(
            item,
            repo_root=REPO_ROOT,
            confidence_ledger_session=session,
            open_world_resolver=port.open_world_resolver,
            epoch_validity_resolver=port.epoch_validity_resolver,
        )
        == ()
        for item in receipts
    )


def test_promotion_context_cannot_supply_open_world_gate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        promotion_sequence_module,
        "_legacy_policy_promotion_callers",
        lambda repo_root: (),
    )
    from tests.unit.runtime.quality.test_generation_cycle import (
        _positive_epoch_admitted_batch,
        _problem,
    )

    problem = _problem(f"open_world_context_{uuid4().hex}")
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    admitted_batch = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(_summary(),),
    )
    port = CanonicalN9PromotionPort(
        context_provider=lambda summary, owner_problem: {
            "open_world_gate": (summary, owner_problem)
        },
        promotion_runtime=runtime,
        epoch_n9_evidence_resolver=runtime.epoch_n9_evidence_resolver,
        repo_root=REPO_ROOT,
    )
    assert port.epoch_validity_resolver is runtime.epoch_n9_evidence_resolver

    _assert_production_n9_refuses_unappointed_issuer(
        port,
        admitted_batch=admitted_batch,
        problem=problem,
    )
    session = _verification_ledger_session(binding=N9DesignProblemBinding.from_problem(problem))
    with pytest.raises(ValueError, match="promotion_context_cannot_supply_open_world_gate"):
        port._replay_admitted_batch_for_verification(
            admitted_batch=admitted_batch,
            problem=problem,
            confidence_ledger_session=session,
        )


@pytest.mark.parametrize("legacy_field", ["admissibility", "effective_independence"])
def test_verified_batch_reaches_and_refuses_caller_gate_predicate(legacy_field: str) -> None:
    """Exercise the actual context owner without relying on a production issuer."""
    from tests.unit.runtime.quality.test_generation_cycle import _problem

    problem = _problem(f"verification_context_{legacy_field}_{uuid4().hex}")
    binding = N9DesignProblemBinding.from_problem(problem)
    summary = _summary()
    calls = []

    def provide_context(candidate, owning_problem):
        calls.append((candidate, owning_problem))
        return {legacy_field: True}

    with pytest.raises(ValueError, match="promotion_context_cannot_supply_gate_predicate"):
        promotion_sequence_module._run_n9_promotion_port_batch(
            problem=problem,
            problem_binding=binding,
            summaries=(summary,),
            context_provider=provide_context,
            promotion_runtime=None,
            repo_root=REPO_ROOT,
            confidence_ledger_session=_verification_ledger_session(binding=binding),
        )
    assert calls == [(summary, problem)]


@pytest.mark.parametrize("legacy_field", ["admissibility", "effective_independence"])
def test_promotion_context_cannot_supply_legacy_gate_predicate(
    legacy_field: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        promotion_sequence_module,
        "_legacy_policy_promotion_callers",
        lambda repo_root: (),
    )
    from tests.unit.runtime.quality.test_generation_cycle import (
        _positive_epoch_admitted_batch,
        _problem,
    )

    problem = _problem(f"legacy_gate_context_{legacy_field}_{uuid4().hex}")
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    admitted_batch = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(_summary(),),
    )
    calls = []

    def provide_context(summary, owner_problem):
        calls.append((summary, owner_problem))
        return {legacy_field: (summary, owner_problem)}

    port = CanonicalN9PromotionPort(
        context_provider=provide_context,
        promotion_runtime=runtime,
        epoch_n9_evidence_resolver=runtime.epoch_n9_evidence_resolver,
        repo_root=REPO_ROOT,
    )

    _assert_production_n9_refuses_unappointed_issuer(
        port,
        admitted_batch=admitted_batch,
        problem=problem,
    )
    session = _verification_ledger_session(binding=N9DesignProblemBinding.from_problem(problem))
    with pytest.raises(ValueError, match="promotion_context_cannot_supply_gate_predicate"):
        port._replay_admitted_batch_for_verification(
            admitted_batch=admitted_batch,
            problem=problem,
            confidence_ledger_session=session,
        )
    assert len(calls) == 1


def test_absent_open_world_runtime_freezes_production_promotion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        promotion_sequence_module,
        "_legacy_policy_promotion_callers",
        lambda repo_root: (),
    )
    problem_id = f"missing_open_world_runtime_{uuid4().hex}"
    problem = SimpleNamespace(
        design_problem_id=problem_id,
        model_spec_ref=None,
        schema_version="policyos.runtime.design_problem.test.v1",
        model_dump=lambda **kwargs: {
            "design_problem_id": problem_id,
            "schema_version": "policyos.runtime.design_problem.test.v1",
        },
    )

    result = CanonicalN9PromotionPort(repo_root=REPO_ROOT)(
        admitted_batch=None,  # type: ignore[arg-type]
        problem=problem,  # type: ignore[arg-type]
        deployment_identity=_canonical_loaded_deployment_identity(),
    )

    assert result.status == "not_promoted"
    assert result.receipts == ()
    assert result.reason == "epoch_validity_refused:promotion_runtime_not_established"


def test_verification_port_never_certifies_candidates() -> None:
    problem_id = f"verification_port_{uuid4().hex}"
    problem = SimpleNamespace(
        design_problem_id=problem_id,
        model_spec_ref=None,
        schema_version="policyos.runtime.design_problem.test.v1",
        model_dump=lambda **kwargs: {
            "design_problem_id": problem_id,
            "schema_version": "policyos.runtime.design_problem.test.v1",
        },
    )
    binding = N9DesignProblemBinding.from_problem(problem)  # type: ignore[arg-type]
    session = _verification_ledger_session(binding=binding)
    port = CanonicalN9PromotionPort._for_verification(
        repo_root=REPO_ROOT,
        confidence_ledger_session=session,
    )

    observation = port(summaries=(_summary(),), problem=problem)  # type: ignore[arg-type]
    receipt = CanonicalPromotionReceipt.model_validate(observation.receipts[0])

    assert observation.status == "not_promoted"
    assert observation.certified_candidate_ids == ()
    assert receipt.confidence_ledger_projection.authority_provenance == "verification"
    assert receipt.consumer_promotable is False
    assert receipt.non_promotable_reason == "verification_only_replay"


def test_verification_admitted_replay_rejects_problem_and_ledger_scope_mismatch(
    tmp_path: Path,
) -> None:
    from tests.unit.runtime.quality.test_generation_cycle import (
        _positive_epoch_admitted_batch,
        _problem,
    )

    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    problem = _problem(f"verification_owner_{uuid4().hex}")
    other_problem = _problem(f"verification_foreign_{uuid4().hex}")
    admitted_batch = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(_summary(),),
    )
    port = CanonicalN9PromotionPort(
        promotion_runtime=runtime,
        epoch_n9_evidence_resolver=runtime.epoch_n9_evidence_resolver,
        repo_root=REPO_ROOT,
    )
    foreign_session = _verification_ledger_session(
        binding=N9DesignProblemBinding.from_problem(other_problem)
    )

    with pytest.raises(ValueError, match="pre_n9_admitted_batch_problem_mismatch"):
        port._replay_admitted_batch_for_verification(
            admitted_batch=admitted_batch,
            problem=other_problem,
            confidence_ledger_session=foreign_session,
        )
    with pytest.raises(ValueError, match="confidence_ledger_scope_binding_mismatch"):
        port._replay_admitted_batch_for_verification(
            admitted_batch=admitted_batch,
            problem=problem,
            confidence_ledger_session=foreign_session,
        )


def test_verification_port_requires_loaded_repo_for_non_ledger_owners(
    tmp_path: Path,
) -> None:
    session = _verification_ledger_session()

    with pytest.raises(ValueError, match="verification_owner_repo_root_invalid"):
        CanonicalN9PromotionPort._for_verification(
            repo_root=tmp_path,
            confidence_ledger_session=session,
        )


@pytest.mark.parametrize(
    ("kwarg", "value_factory"),
    [
        pytest.param(
            "confidence_ledger_session_factory",
            lambda _tmp_path: lambda _problem: _verification_ledger_session(),
            id="confidence_ledger_session_factory-<lambda>",
        ),
        pytest.param(
            "confidence_ledger_artifact_store",
            lambda tmp_path: FileSystemCAS(tmp_path / "gy-n11-forbidden-cas"),
            id="confidence_ledger_artifact_store-value1",
        ),
        pytest.param(
            "confidence_ledger_state_root",
            lambda tmp_path: tmp_path / "gy-n11-forbidden-state",
            id="confidence_ledger_state_root-value2",
        ),
    ],
)
def test_n9_port_exposes_no_custom_ledger_namespace_injection(
    tmp_path: Path,
    kwarg: str,
    value_factory: Callable[[Path], object],
) -> None:
    value = value_factory(tmp_path)
    with pytest.raises(TypeError, match="unexpected keyword argument"):
        CanonicalN9PromotionPort(**{kwarg: value})  # type: ignore[arg-type]


def test_n9_port_rejects_epoch_resolver_from_another_runtime(tmp_path: Path) -> None:
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "owner-cas"))
    foreign = PromotionRuntime(store=FileSystemCAS(tmp_path / "foreign-cas"))

    with pytest.raises(ValueError, match="epoch_n9_evidence_resolver_owner_mismatch"):
        CanonicalN9PromotionPort(
            promotion_runtime=runtime,
            epoch_n9_evidence_resolver=foreign.epoch_n9_evidence_resolver,
            repo_root=REPO_ROOT,
        )


def test_probabilistic_certificate_bypassing_ledger_is_rejected() -> None:
    session, receipt = _verify_obligation_receipt(_promotion_input())
    calibration = _obligation(receipt, PromotionObligationClass.CALIBRATION)
    bypass = calibration.model_copy(
        update={
            "status": PromotionObligationStatus.SATISFIED,
            "reason": None,
            "risk_spend": None,
            "detail": "forged fixed-time certificate bypassed N11",
        }
    )
    obligations = tuple(
        bypass if item.obligation_class == PromotionObligationClass.CALIBRATION else item
        for item in receipt.obligations
    )
    edited = receipt.model_copy(
        update={
            "obligations": obligations,
            "gate_outcome_hash": _gate_outcome_hash(obligations),
        }
    )

    issues = _validate_verified_receipt(session, edited)

    assert "probabilistic_certificate_bypassed_confidence_ledger" in {
        issue["code"] for issue in issues
    }


def test_non_calibration_probabilistic_certificate_bypass_is_rejected() -> None:
    session, receipt = _verify_obligation_receipt(_promotion_input())
    data = _obligation(receipt, PromotionObligationClass.DATA)
    bypass = data.model_copy(
        update={
            "status": PromotionObligationStatus.SATISFIED,
            "reason": None,
            "risk_spend": None,
            "detail": "forged sibling probabilistic certificate bypassed N11",
        }
    )
    obligations = tuple(
        bypass if item.obligation_class == PromotionObligationClass.DATA else item
        for item in receipt.obligations
    )
    edited = receipt.model_copy(
        update={
            "obligations": obligations,
            "gate_outcome_hash": _gate_outcome_hash(obligations),
        }
    )

    issues = _validate_verified_receipt(session, edited)

    assert "probabilistic_certificate_bypassed_confidence_ledger" in {
        issue["code"] for issue in issues
    }


def test_rehashed_owner_outcome_relabel_is_rejected_by_owner_recomputation() -> None:
    session, receipt = _verify_obligation_receipt(
        _promotion_input(g4_governed_promotion_ref="pdc://forged/g4/not-resolved")
    )
    obligations = tuple(
        obligation.model_copy(
            update={
                "status": PromotionObligationStatus.SATISFIED,
                "reason": None,
                "semantic_scope": "real_semantics",
            }
        )
        if obligation.obligation_role == "class_gate"
        and obligation.obligation_class == PromotionObligationClass.PARAM
        else obligation
        for obligation in receipt.obligations
    )
    edited = receipt.model_copy(
        update={
            "obligations": obligations,
            "gate_outcome_hash": _gate_outcome_hash(obligations),
            "refusal_reasons": tuple(
                reason for reason in receipt.refusal_reasons if not reason.startswith("param:")
            ),
        }
    )

    issues = _validate_verified_receipt(session, edited)

    assert "promotion_owner_recomputation_drift" in {issue["code"] for issue in issues}


def test_rehashed_computed_boundary_is_rejected_by_owner_recomputation() -> None:
    session, receipt = _verify_obligation_receipt(_promotion_input())
    boundary = receipt.computed_authority_boundary.model_copy(
        update={"boundary_id": "n9.forged.rehashed.boundary"}
    )
    edited = receipt.model_copy(update={"computed_authority_boundary": boundary})

    issues = _validate_verified_receipt(session, edited)

    assert "promotion_owner_recomputation_drift" in {issue["code"] for issue in issues}


def test_rehashed_contract_lane_as_production_is_rejected_by_owner_recomputation() -> None:
    session, receipt = _verify_obligation_receipt(_promotion_input())
    refusal_reasons = promotion_sequence_module._refusal_reasons(
        receipt.obligations,
        risk_spend=receipt.risk_spend,
        allow_non_authoritative_contract_scope_gaps=False,
    )
    edited = receipt.model_copy(
        update={
            "promotion_lane": "production",
            "refusal_reasons": tuple(refusal_reasons),
        }
    )

    issues = _validate_verified_receipt(session, edited)

    assert "promotion_refusal_reasons_drift" in {issue["code"] for issue in issues}


def test_receipt_candidate_id_must_match_replayed_owner_input() -> None:
    session, receipt = _verify_obligation_receipt(_promotion_input())
    edited = receipt.model_copy(update={"candidate_id": "candidate_forged_replay"})

    issues = _validate_verified_receipt(session, edited)

    assert "promotion_owner_recomputation_drift" in {issue["code"] for issue in issues}


def test_rehashed_owner_projection_still_fails_live_candidate_binding() -> None:
    session, receipt = _verify_obligation_receipt(_promotion_input())
    sibling = receipt.owner_projection.candidate_summary.model_copy(
        update={
            "candidate_id": "candidate_sibling_replay",
            "content_hash": _hash("6"),
        }
    )
    projection_payload = receipt.owner_projection.model_dump(
        mode="json",
        exclude={"projection_hash"},
    )
    projection_payload["candidate_summary"] = sibling.model_dump(mode="json")
    projection_payload["projection_hash"] = gy_content_hash(projection_payload)
    owner_projection = type(receipt.owner_projection).model_validate(projection_payload)
    edited = receipt.model_copy(
        update={
            "owner_projection": owner_projection,
            "candidate_id": sibling.candidate_id,
        }
    )

    issues = _validate_verified_receipt(
        session,
        edited,
        candidate_summary=receipt.owner_projection.candidate_summary,
    )

    assert "promotion_candidate_owner_binding_invalid" in {issue["code"] for issue in issues}


def test_empty_ledger_projection_cannot_insure_forged_probabilistic_success() -> None:
    promotion_input = _promotion_input()
    receipt_session = _verification_ledger_session(binding=promotion_input.design_problem_binding)
    receipt = promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
        promotion_input,
        confidence_ledger_session=receipt_session,
    )
    empty_session = _verification_ledger_session(binding=promotion_input.design_problem_binding)
    empty_ledger = empty_session.receipt()
    empty_projection = project_n9_promotion_certificate(
        empty_ledger,
        session=empty_session,
    )
    risk_spend = promotion_sequence_module._risk_spend_summary((), empty_projection)
    calibration = _obligation(receipt, PromotionObligationClass.CALIBRATION)
    forged_calibration = calibration.model_copy(
        update={
            "status": PromotionObligationStatus.SATISFIED,
            "reason": None,
            "risk_spend": None,
            "detail": "forged probabilistic success with an empty N11 projection",
        }
    )
    obligations = tuple(
        forged_calibration
        if item.obligation_class == PromotionObligationClass.CALIBRATION
        else item
        for item in receipt.obligations
    )
    gate_hash = _gate_outcome_hash(obligations)
    trace = promotion_sequence_module._authority_derivation_trace(
        promotion_input,
        obligations=obligations,
        boundary=receipt.computed_authority_boundary,
        gate_hash=gate_hash,
        risk_spend=risk_spend,
        confidence_ledger_receipt=empty_ledger,
        confidence_ledger_projection=empty_projection,
    )
    trace_hash = recompute_authority_trace_hash(trace)
    trace = trace.model_copy(update={"trace_content_hash": trace_hash})
    edited = receipt.model_copy(
        update={
            "status": "grounded_partial_admissible",
            "promoted": True,
            "terminal_kind": SearchTerminalKind.GROUNDED_PARTIAL_ADMISSIBLE,
            "obligations": obligations,
            "risk_spend": risk_spend,
            "confidence_ledger_scope_ref": empty_projection.scope_id,
            "confidence_ledger_head_id": empty_projection.head_event_id,
            "confidence_ledger_head_ref": empty_projection.head_event_ref,
            "confidence_ledger_receipt_id": empty_projection.ledger_receipt_id,
            "confidence_ledger_projection": empty_projection,
            "authority_derivation_trace": trace,
            "gate_outcome_hash": gate_hash,
            "trace_content_hash": trace_hash,
            "refusal_reasons": (),
        }
    )

    issues = promotion_sequence_module._validate_canonical_promotion_receipt_for_verification(
        edited,
        repo_root=REPO_ROOT,
        confidence_ledger_session=empty_session,
    )

    assert "probabilistic_certificate_bypassed_confidence_ledger" in {
        issue["code"] for issue in issues
    }


def test_ledger_claim_scope_is_recomputed_from_candidate_owner() -> None:
    promotion_input = _promotion_input()
    canonical_session = _verification_ledger_session(binding=promotion_input.design_problem_binding)
    canonical = promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
        promotion_input,
        confidence_ledger_session=canonical_session,
    )
    session = _verification_ledger_session(binding=promotion_input.design_problem_binding)
    expected_offers = promotion_sequence_module._promotion_certificate_offers(
        promotion_input,
        registry=session.registry,
    )
    expected = next(
        item
        for item in expected_offers
        if item.certificate_class == "n8_fixed_time_calibration_candidate"
    )
    wrong_claim = PredictableClaimSpec(
        claim_ref=expected.claim.claim_ref,
        null_ref=expected.claim.null_ref,
        claim_scope_ref="n9://candidate-summary/sha256:" + "9" * 64,
        data_window_ref=expected.claim.data_window_ref,
        certificate_role=expected.claim.certificate_role,
        claim_polarity=expected.claim.claim_polarity,
    )
    wrong_offers = tuple(
        item.model_copy(update={"claim": wrong_claim}) if item is expected else item
        for item in expected_offers
    )
    checks = promotion_sequence_module._execute_promotion_certificate_offers(
        session,
        wrong_offers,
    )
    ledger = session.receipt()
    projection = project_n9_promotion_certificate(ledger, session=session)
    risk_spend = promotion_sequence_module._risk_spend_summary(checks, projection)
    edited = canonical.model_copy(
        update={
            "risk_spend": risk_spend,
            "confidence_ledger_scope_ref": projection.scope_id,
            "confidence_ledger_head_id": projection.head_event_id,
            "confidence_ledger_head_ref": projection.head_event_ref,
            "confidence_ledger_receipt_id": projection.ledger_receipt_id,
            "confidence_ledger_projection": projection,
        }
    )

    issues = promotion_sequence_module._validate_canonical_promotion_receipt_for_verification(
        edited,
        repo_root=REPO_ROOT,
        confidence_ledger_session=session,
    )

    assert {(issue["code"], issue.get("reason")) for issue in issues} >= {
        (
            "promotion_expected_ledger_check_invalid",
            "promotion_expected_ledger_check_mismatch",
        )
    }


def test_failed_obligation_cannot_be_relabelled_into_decision_front(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    promotion_input = _promotion_input()
    session, receipt = _verify_obligation_receipt(promotion_input)
    obligations = tuple(
        obligation.model_copy(
            update={
                "status": PromotionObligationStatus.SATISFIED,
                "reason": None,
                "semantic_scope": "real_semantics",
            }
        )
        if obligation.status == PromotionObligationStatus.SCOPE_INSUFFICIENT
        else obligation
        for obligation in receipt.obligations
    )
    assert any(obligation.status == PromotionObligationStatus.FAILED for obligation in obligations)
    gate_hash = _gate_outcome_hash(obligations)
    trace = promotion_sequence_module._authority_derivation_trace(
        promotion_input,
        obligations=obligations,
        boundary=receipt.computed_authority_boundary,
        gate_hash=gate_hash,
        risk_spend=receipt.risk_spend,
        confidence_ledger_receipt=session.receipt(),
        confidence_ledger_projection=receipt.confidence_ledger_projection,
    )
    trace_hash = recompute_authority_trace_hash(trace)
    trace = trace.model_copy(update={"trace_content_hash": trace_hash})
    forged = receipt.model_copy(
        update={
            "obligations": obligations,
            "refusal_reasons": (),
            "promoted": True,
            "status": "grounded_partial_admissible",
            "terminal_kind": SearchTerminalKind.GROUNDED_PARTIAL_ADMISSIBLE,
            "promotion_lane": "production",
            "consumer_promotable": True,
            "non_promotable_reason": None,
            "authority_derivation_trace": trace,
            "trace_content_hash": trace_hash,
            "gate_outcome_hash": gate_hash,
        }
    )

    issue_codes = {issue["code"] for issue in _validate_verified_receipt(session, forged)}
    with pytest.raises(ValueError, match="verification_receipt_cannot_be_consumer_promotable"):
        CanonicalPromotionReceipt.model_validate(forged.model_dump(mode="json"))

    # Keep the failed obligation and the altered promotion outcome in a wire
    # shape the decision-front consumer can parse and pass to its validator.
    wire = forged.model_dump(mode="json")
    wire["consumer_promotable"] = False
    wire["non_promotable_reason"] = receipt.non_promotable_reason
    parsed = CanonicalPromotionReceipt.model_validate(wire)
    assert parsed.obligations == obligations
    original_validate = promotion_sequence_module.validate_canonical_promotion_receipt
    public_refusals: list[tuple[dict[str, Any], ...]] = []

    def observe_refusal(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], ...]:
        issues = original_validate(*args, **kwargs)
        public_refusals.append(issues)
        return issues

    promotion = PromotionPortObservation(
        status="certified_current_valid",
        certified_candidate_ids=(forged.candidate_id,),
        reason="forged decision fields",
        receipts=(wire,),
    )
    with monkeypatch.context() as observe:
        observe.setattr(
            promotion_sequence_module, "validate_canonical_promotion_receipt", observe_refusal
        )
        summaries = _apply_promotion_to_summaries((promotion_input.candidate_summary,), promotion)

    assert public_refusals == [({"code": "confidence_ledger_authority_provenance_invalid"},)]
    assert {
        "promotion_refusal_reasons_drift",
        "promotion_promoted_drift",
        "promotion_status_drift",
        "promotion_terminal_kind_drift",
        "promotion_consumer_promotable_drift",
        "promotion_trace_presence_drift",
    } <= issue_codes
    assert summaries[0].front == "research"
    assert summaries[0].certified_by_n9 is False


@_requires_cp_sat
def test_promotion_history_remains_readable_after_exact_v3_to_v6_reissue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read historical receipts and require the comparison owner to decide each epoch."""
    from tests.unit.runtime.quality.historical_artifacts import (
        historical_generation_cycle_v1,
    )
    from tools.quality.validation import check_layer3_gy_promotion_contract as validator

    historical_contract = historical_generation_cycle_v1()
    historical = historical_contract["generation_cycle_run"]["promotion_port"]["receipts"][0]
    historical_receipt = promotion_sequence_module.parse_canonical_promotion_history_receipt(
        historical
    )
    assert historical_receipt.schema_version == (
        promotion_sequence_module.GY_PROMOTION_SEQUENCE_SCHEMA_VERSION
    )
    with pytest.raises(ValueError, match="schema_version"):
        CanonicalPromotionReceipt.model_validate(historical)
    with pytest.raises(
        ValueError,
        match="legacy_open_world_gate_authority_not_admitted",
    ):
        promotion_sequence_module.canonical_promotion_receipt_semantic_projection(historical)

    frozen_path = REPO_ROOT / validator.OUTPUT_PATH
    original = frozen_path.read_bytes()
    frozen = json.loads(original)
    live, plan = validator._build_payload_with_comparison_plan(REPO_ROOT)
    receipt_keys = (
        "contract_lane_anytime_refusal",
        "production_honest_shadow",
        "non_promotable_contract_stamp",
    )
    for key in receipt_keys:
        live_receipt = CanonicalPromotionReceipt.model_validate(live[key])
        live_projection = promotion_sequence_module.canonical_promotion_receipt_semantic_projection(
            live_receipt.model_dump(mode="json")
        )
        assert set(live_projection) == (
            set(CanonicalPromotionReceipt.model_fields)
            - promotion_sequence_module._PROMOTION_RECEIPT_LINEAGE_FIELDS
        )
        assert set(live_projection["owner_projection"]) == (
            set(promotion_sequence_module.CanonicalPromotionOwnerProjection.model_fields)
            - promotion_sequence_module._PROMOTION_OWNER_PROJECTION_LINEAGE_FIELDS
        )
        assert set(live_projection["confidence_ledger_projection"]) == (
            set(promotion_sequence_module.N9PromotionCertificateProjection.model_fields)
            - promotion_sequence_module._PROMOTION_CERTIFICATE_LINEAGE_FIELDS
        )

    assert validator._comparison_identity_issues(frozen) == []
    live.pop("capture_wall_time_seconds", None)
    validator._set_comparison_identity(live, plan)
    live["contract_content_hash"] = validator._contract_content_hash(live)
    assert validator.validate_payload(live)["status"] == "pass"
    with pytest.raises(validator._PromotionContractReconciliationDriftError) as refusal:
        validator._reconcile_frozen_contract(REPO_ROOT, live, plan)
    assert refusal.value.code == "promotion_legacy_comparison_semantic_mismatch"
    details = refusal.value.details
    assert details["stage"] == "governing_projection"
    assert details["owner_refusal"] == "current_governing_projection_drift"
    assert len(details["compared_receipts"]) == len(receipt_keys)
    assert "contract_lane_anytime_refusal" in details["changed_receipts"]
    assert "non_promotable_contract_stamp" in details["changed_receipts"]
    assert frozen_path.read_bytes() == original

    current_path = tmp_path / "current.json"
    current_path.write_text(json.dumps(live), encoding="utf-8")
    monkeypatch.setattr(validator, "OUTPUT_PATH", str(current_path))
    reconciled = validator._reconcile_frozen_contract(REPO_ROOT, live, plan)
    assert frozen_path.read_bytes() == original

    assert reconciled["comparison_admission_manifest"] == plan.manifest
    assert validator._comparison_identity_issues(reconciled) == []
    assert reconciled["contract_content_hash"] == validator._contract_content_hash(reconciled)
    assert {reconciled[key]["schema_version"] for key in receipt_keys} == {
        promotion_sequence_module.CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION
    }


def test_self_rehashed_detached_n9_projection_cannot_mint_comparison_admission() -> None:
    promotion_input = _promotion_input()
    risk_scope = promotion_sequence_module.confidence_risk_scope_for_problem(
        promotion_input.design_problem_binding
    )
    with TemporaryDirectory(prefix="gy-n9-comparison-admission-") as temp_dir:
        state_root = Path(temp_dir)
        session = ConfidenceLedgerSession._for_verification(
            REPO_ROOT,
            risk_scope=risk_scope,
            artifact_store=FileSystemCAS(state_root / "cas"),
            state_root=state_root / "state",
        )
        receipt = promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
            promotion_input,
            confidence_ledger_session=session,
        )
        proof = promotion_sequence_module.prove_canonical_promotion_receipt_for_comparison(
            receipt,
            repo_root=REPO_ROOT,
            confidence_ledger_session=session,
        )
        admission = promotion_sequence_module.canonical_promotion_comparison_admission_from_proof(
            proof
        )
        assert admission.source_content_hash == gy_recorded_content_hash(
            receipt.model_dump(mode="json")
        )
        forged_public_token = GyComparisonAdmission(
            owner_rule=admission.owner_rule,
            source_content_hash=admission.source_content_hash,
            projector=admission.projector,
            action=admission.action,
            predicate_provenance=admission.predicate_provenance,
        )
        with pytest.raises(AttributeError):
            proof._admission = forged_public_token
        assert (
            promotion_sequence_module.canonical_promotion_comparison_admission_from_proof(proof)
            is admission
        )
        with pytest.raises(
            ValueError,
            match="canonical_promotion_comparison_proof_invalid",
        ):
            promotion_sequence_module.canonical_promotion_comparison_admission_from_proof(
                forged_public_token
            )

        forged_payload = receipt.model_dump(mode="json")
        projection = forged_payload["confidence_ledger_projection"]
        projection["deployment_identity"] = "policy-engine-deployment:sha256:" + "f" * 64
        projection["projection_hash"] = gy_content_hash(
            {key: value for key, value in projection.items() if key != "projection_hash"}
        )
        forged = CanonicalPromotionReceipt.model_validate(forged_payload)
        with pytest.raises(ValueError, match="confidence_ledger_projection_drift"):
            promotion_sequence_module.admit_canonical_promotion_receipt_for_comparison(
                forged,
                repo_root=REPO_ROOT,
                confidence_ledger_session=session,
            )


def test_n9_semantic_ledger_changes_with_governing_owner_input() -> None:
    """The verification projection retains claim and filtration semantics."""

    baseline_input = _promotion_input()
    changed_input = baseline_input.model_copy(
        update={
            "candidate_summary": baseline_input.candidate_summary.model_copy(
                update={"content_hash": _hash("9")}
            )
        }
    )
    receipts: list[CanonicalPromotionReceipt] = []
    sessions: list[ConfidenceLedgerSession] = []
    for promotion_input in (baseline_input, changed_input):
        session = _verification_ledger_session(binding=promotion_input.design_problem_binding)
        sessions.append(session)
        receipts.append(
            promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
                promotion_input,
                confidence_ledger_session=session,
            )
        )

    baseline_semantic = receipts[0].confidence_ledger_semantic_projection
    changed_semantic = receipts[1].confidence_ledger_semantic_projection
    assert baseline_semantic is not None
    assert changed_semantic is not None
    baseline_rows = {
        (row.obligation_class, row.certificate_ref): row for row in baseline_semantic.checks
    }
    changed_rows = {
        (row.obligation_class, row.certificate_ref): row for row in changed_semantic.checks
    }
    assert set(baseline_rows) == set(changed_rows)
    assert all(
        baseline_rows[key].claim_execution_projection_hash
        != changed_rows[key].claim_execution_projection_hash
        for key in baseline_rows
    )

    changed_proof = promotion_sequence_module.prove_canonical_promotion_receipt_for_comparison(
        receipts[1],
        repo_root=REPO_ROOT,
        confidence_ledger_session=sessions[1],
    )
    changed_admission = (
        promotion_sequence_module.canonical_promotion_comparison_admission_from_proof(changed_proof)
    )
    changed_payload = receipts[1].model_dump(mode="json")
    changed_plan = build_gy_comparison_projection_plan(
        changed_payload,
        admissions=(changed_admission,),
    )
    with pytest.raises(ValueError, match="promotion_legacy_comparison_semantic_mismatch"):
        changed_plan.preserve_admitted_blocks(
            receipts[0].model_dump(mode="json"),
            changed_payload,
        )


def test_runtime_admission_proxy_cannot_fabricate_second_deployment_lineage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A monkeypatched runtime identity is not a second verified deployment."""

    promotion_input = _promotion_input()
    baseline_session = _verification_ledger_session(binding=promotion_input.design_problem_binding)
    baseline = promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
        promotion_input,
        confidence_ledger_session=baseline_session,
    )

    admit_loaded_runtime = confidence_ledger_module._admit_loaded_runtime

    def _admit_alternate_deployment(repo_root: Path) -> tuple[object, object, str]:
        baseline_value, quick_fence, _ = admit_loaded_runtime(repo_root)
        return (
            baseline_value,
            quick_fence,
            "policy-engine-deployment:sha256:" + "9" * 64,
        )

    monkeypatch.setattr(
        confidence_ledger_module,
        "_admit_loaded_runtime",
        _admit_alternate_deployment,
    )
    with pytest.raises(ConfidenceLedgerError, match="canonical_loaded_runtime_mismatch"):
        _verification_ledger_session(binding=promotion_input.design_problem_binding)

    assert baseline.confidence_ledger_semantic_projection is not None


def test_promotion_comparison_repairs_current_v6_lineage_only_through_live_owner_proof() -> None:
    """Current v6 custody gains semantic lineage only from the live owner."""

    promotion_input = _promotion_input()
    session = _verification_ledger_session(binding=promotion_input.design_problem_binding)
    receipt = promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
        promotion_input,
        confidence_ledger_session=session,
    )
    proof = promotion_sequence_module.prove_canonical_promotion_receipt_for_comparison(
        receipt,
        repo_root=REPO_ROOT,
        confidence_ledger_session=session,
    )
    admission = promotion_sequence_module.canonical_promotion_comparison_admission_from_proof(proof)
    current = {"receipt": receipt.model_dump(mode="json")}
    legacy = deepcopy(current)
    legacy_receipt = legacy["receipt"]
    semantic = legacy_receipt.pop("confidence_ledger_semantic_projection")
    raw_rows = deepcopy(legacy_receipt["confidence_ledger_projection"]["promotion_rows"])
    plan = build_gy_comparison_projection_plan(current, admissions=(admission,))

    with pytest.raises(ValueError, match="promotion_comparison_semantic_ledger_missing"):
        plan.project(legacy)
    migrated = plan.preserve_admitted_blocks(legacy, current)

    assert migrated["receipt"]["confidence_ledger_projection"]["promotion_rows"] == raw_rows
    assert migrated["receipt"]["confidence_ledger_semantic_projection"] == semantic
    assert plan.project(migrated) == plan.project(current)

    forged_legacy = deepcopy(legacy)
    forged_legacy["receipt"]["owner_projection"]["candidate_summary"]["content_hash"] = _hash("f")
    with pytest.raises(ValueError, match="promotion_legacy_comparison_semantic_mismatch"):
        plan.preserve_admitted_blocks(forged_legacy, current)


def test_promotion_comparison_refuses_v2_without_open_world_owner_fact() -> None:
    promotion_input = _promotion_input()
    session = _verification_ledger_session(binding=promotion_input.design_problem_binding)
    receipt = promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
        promotion_input,
        confidence_ledger_session=session,
    )
    proof = promotion_sequence_module.prove_canonical_promotion_receipt_for_comparison(
        receipt,
        repo_root=REPO_ROOT,
        confidence_ledger_session=session,
    )
    admission = promotion_sequence_module.canonical_promotion_comparison_admission_from_proof(proof)
    current = {"receipt": receipt.model_dump(mode="json")}
    legacy = deepcopy(current)
    legacy_receipt = legacy["receipt"]
    legacy_receipt["schema_version"] = "policyos.policy_design_case.layer3_gy.n9_promotion.v2"
    legacy_owner = legacy_receipt["owner_projection"]
    legacy_owner["schema_version"] = "policyos.policy_design_case.layer3_gy.n9_owner_projection.v1"
    legacy_owner.pop("open_world_gate")
    legacy_owner.pop("epoch_validity_projection")
    legacy_owner["effective_independence"] = True
    legacy_owner["admissibility"] = True
    # A v2 receipt uses the P0 wire shape. Keep the lossy input as a distinct refusal.
    summary_type = promotion_sequence_module._HistoricalCandidateSummaryP0
    summary = legacy_owner["candidate_summary"]
    with pytest.raises(ValueError, match="n9_historical_candidate_summary_payload_not_lossless"):
        promotion_sequence_module._parse_lossless_historical_summary(
            summary, allowed_profiles=(summary_type,)
        )
    keys = promotion_sequence_module._historical_summary_wire_keys(summary_type)
    legacy_owner["candidate_summary"] = summary_type.model_validate(
        {key: summary[key] for key in keys}
    ).model_dump(mode="json")
    legacy_owner["projection_hash"] = gy_content_hash(
        {key: value for key, value in legacy_owner.items() if key != "projection_hash"}
    )
    identity_fields = {
        "obligation_role",
        "source_obligation_ref",
        "source_obligation_content_hash",
        "instance_scope_content_hash",
        "identity_provenance",
        "obligation_instance_id",
    }
    legacy_receipt["obligations"] = [
        {key: value for key, value in row.items() if key not in identity_fields}
        for row in legacy_receipt["obligations"]
        if row["obligation_role"] == "class_gate"
    ]
    legacy_receipt["confidence_ledger_semantic_projection"] = None
    legacy_certificate = legacy_receipt["confidence_ledger_projection"]
    legacy_certificate["risk_scope"]["rule_ref"] = (
        "policyos.policy_design_case.layer3_gy.n9_promotion.v2"
    )
    legacy_certificate["projection_hash"] = confidence_ledger_module._content_hash(
        {key: value for key, value in legacy_certificate.items() if key != "projection_hash"}
    )
    plan = build_gy_comparison_projection_plan(current, admissions=(admission,))

    parsed = promotion_sequence_module.parse_canonical_promotion_history_receipt(legacy_receipt)
    assert parsed.schema_version.endswith(".v2")
    with pytest.raises(ValueError, match="promotion_legacy_comparison_semantic_mismatch"):
        plan.preserve_admitted_blocks(legacy, current)


def _verification_ledger_session(
    *,
    binding: N9DesignProblemBinding | None = None,
    registry_source: object | None = None,
    resolver: Callable[[ConfidenceLedgerCheck], OwnerCertificateEvidence] | None = None,
    verifier: Callable[[OwnerCertificateEvidence], OwnerCertificateVerification] | None = None,
) -> ConfidenceLedgerSession:
    state_base = Path(mkdtemp(prefix="gy-n11-confidence-ledger-"))
    owner_binding = binding or _problem_binding(run_ref="n9-verification")
    risk_scope = ConfidenceRiskBudgetScope(
        scope_owner_ref=promotion_sequence_module.PROMOTION_SEQUENCE_REF,
        authority_purpose="n9_promotion",
        owner_scope_key=f"design-problem:{owner_binding.design_problem_id}",
        owner_projection_hash=owner_binding.problem_content_hash,
        epoch_ref=None,
        model_ref=owner_binding.model_spec_ref,
        rule_ref=promotion_sequence_module.CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION,
        schema_ref=owner_binding.problem_schema_version,
    )
    return ConfidenceLedgerSession._for_verification(
        REPO_ROOT,
        risk_scope=risk_scope,
        artifact_store=FileSystemCAS(state_base / "cas"),
        state_root=state_base / "state",
        registry_source=registry_source,
        certificate_resolver=resolver,
        certificate_verifier=verifier,
    )


def _assert_production_n9_refuses_unappointed_issuer(
    port: Any,
    *,
    admitted_batch: core_contracts.PersistedPreN9AdmittedCandidateBatch,
    problem: Any,
) -> None:
    observation = port(
        admitted_batch=admitted_batch,
        problem=problem,
        deployment_identity=_canonical_loaded_deployment_identity(),
    )

    assert observation.status == "not_promoted"
    assert observation.reason == "confidence_ledger_refused:n6_census_issuer_not_appointed"
    assert observation.certified_candidate_ids == ()
    assert observation.receipts == ()


def _replay_admitted_batch_for_verification(
    port: Any,
    *,
    admitted_batch: core_contracts.PersistedPreN9AdmittedCandidateBatch,
    problem: Any,
) -> tuple[
    PromotionPortObservation, ConfidenceLedgerSession, tuple[CanonicalPromotionReceipt, ...]
]:
    binding = N9DesignProblemBinding.from_problem(problem)
    session = _verification_ledger_session(binding=binding)
    observation = port._replay_admitted_batch_for_verification(
        admitted_batch=admitted_batch,
        problem=problem,
        confidence_ledger_session=session,
    )
    receipts = tuple(
        CanonicalPromotionReceipt.model_validate(item) for item in observation.receipts
    )

    assert observation.status == "not_promoted"
    assert observation.reason == "verification_n9_sequence_non_consumer"
    assert observation.certified_candidate_ids == ()
    assert receipts
    for receipt in receipts:
        assert receipt.confidence_ledger_projection.authority_provenance == "verification"
        assert receipt.promoted is False
        assert receipt.consumer_promotable is False
        assert receipt.non_promotable_reason == "verification_only_replay"
        assert (
            promotion_sequence_module._validate_canonical_promotion_receipt_for_verification(
                receipt,
                repo_root=REPO_ROOT,
                candidate_summary=receipt.owner_projection.candidate_summary,
                design_problem=problem,
                open_world_resolver=port.open_world_resolver,
                epoch_validity_resolver=port.epoch_validity_resolver,
                promotion_evidence_resolver=port.promotion_evidence_resolver,
                confidence_ledger_session=session,
            )
            == ()
        )
        assert validate_canonical_promotion_receipt(receipt) == (
            {"code": "confidence_ledger_authority_provenance_invalid"},
        )
    return observation, session, receipts


def _verify_obligation_receipt(
    promotion_input: CanonicalPromotionInput,
    *,
    resolver: promotion_sequence_module.N9PromotionEvidenceBridgeRepository | None = None,
) -> tuple[ConfidenceLedgerSession, CanonicalPromotionReceipt]:
    """Evaluate evidence against a real isolated ledger with no write authority."""
    session = _verification_ledger_session(binding=promotion_input.design_problem_binding)
    receipt = promotion_sequence_module._run_canonical_promotion_sequence_for_verification(
        promotion_input,
        confidence_ledger_session=session,
        promotion_evidence_resolver=resolver,
    )
    assert receipt.confidence_ledger_projection.authority_provenance == "verification"
    assert receipt.consumer_promotable is False
    assert receipt.non_promotable_reason == "verification_only_replay"
    return session, receipt


def _validate_verified_receipt(
    session: ConfidenceLedgerSession,
    receipt: CanonicalPromotionReceipt,
    *,
    candidate_summary: CandidateSummary | None = None,
    promotion_evidence_resolver: promotion_sequence_module.N9PromotionEvidenceBridgeRepository
    | None = None,
) -> tuple[dict[str, Any], ...]:
    return promotion_sequence_module._validate_canonical_promotion_receipt_for_verification(
        receipt,
        repo_root=REPO_ROOT,
        confidence_ledger_session=session,
        candidate_summary=candidate_summary,
        promotion_evidence_resolver=promotion_evidence_resolver,
    )


def _run(promotion_input: CanonicalPromotionInput) -> CanonicalPromotionReceipt:
    """Run the test input through the real owners in the isolated verification mode."""
    _, receipt = _verify_obligation_receipt(promotion_input)
    return receipt


def _promotion_input(**overrides: object) -> CanonicalPromotionInput:
    summary = overrides.pop("summary", _summary())
    value_receipt = overrides.pop("value_receipt", _value_receipt())
    reference_override = overrides.get("credal_reference")
    decision_override = overrides.get("grounding_decision_certificate")
    if isinstance(reference_override, CredalReference) and decision_override is not None:
        reference, decision = reference_override, decision_override
    else:
        reference, decision = _cg2_contract_bind(
            reference_override if isinstance(reference_override, CredalReference) else None
        )
    kwargs = {
        "design_problem_binding": overrides.pop(
            "design_problem_binding",
            _problem_binding(),
        ),
        "candidate_summary": summary,
        "value_receipt": value_receipt,
        "grounding_decision_certificate": decision,
        "credal_reference": reference,
        "s6_blind_spot_posture": _s6_posture(),
        "s7_delegation_posture": _s7_posture(),
        "s8_value_posture": _s8_posture(),
        "declared_authority_transform": {
            "requested_evidence_kind": "transport",
            "requested_decision_grade": "advisory_admissible",
        },
    }
    kwargs.update(overrides)
    return CanonicalPromotionInput(**kwargs)


def _legacy_v4_history_payload(receipt: CanonicalPromotionReceipt) -> dict[str, object]:
    """Project one current receipt into exact v4/v1 historical coordinates."""

    payload = deepcopy(receipt.model_dump(mode="json"))
    v4 = "policyos.policy_design_case.layer3_gy.n9_promotion.v4"
    current_epoch = promotion_sequence_module.CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION
    payload["schema_version"] = v4
    owner = payload["owner_projection"]
    assert isinstance(owner, dict)
    owner["schema_version"] = "policyos.policy_design_case.layer3_gy.n9_owner_projection.v2"
    owner["effective_independence"] = True
    owner["admissibility"] = True
    historical_summary_type = promotion_sequence_module._HistoricalCandidateSummaryP0
    historical_summary_keys = promotion_sequence_module._historical_summary_wire_keys(
        historical_summary_type
    )
    current_summary = owner["candidate_summary"]
    assert isinstance(current_summary, dict)
    owner["candidate_summary"] = historical_summary_type.model_validate(
        {key: current_summary[key] for key in historical_summary_keys}
    ).model_dump(mode="json")

    boundaries = [payload["computed_authority_boundary"]]
    for posture_name in ("s7_delegation_posture", "s8_value_posture"):
        posture = owner.get(posture_name)
        if isinstance(posture, dict) and isinstance(posture.get("authority_boundary"), dict):
            boundaries.append(posture["authority_boundary"])
    for boundary in boundaries:
        assert isinstance(boundary, dict)
        boundary["rule_version_refs"] = [
            v4 if item == current_epoch else item for item in boundary["rule_version_refs"]
        ]
    owner["projection_hash"] = gy_content_hash(
        {key: value for key, value in owner.items() if key != "projection_hash"}
    )

    binding = owner["design_problem_binding"]
    summary = owner["candidate_summary"]
    assert isinstance(binding, dict)
    assert isinstance(summary, dict)
    scope_hash = gy_content_hash(
        {
            "rule_version": "polisyos.policy_design_case.layer3_gy.n9_obligation_scope.v1",
            "promotion_rule_version": v4,
            "design_problem_id": binding["design_problem_id"],
            "problem_content_hash": binding["problem_content_hash"],
            "candidate_id": summary["candidate_id"],
            "candidate_content_hash": summary["content_hash"],
            "operation_invocation_id": owner["operation_invocation_id"],
        }
    )
    obligations: list[PromotionObligationRecord] = []
    for raw_row in payload["obligations"]:
        assert isinstance(raw_row, dict)
        row = PromotionObligationRecord.model_validate(raw_row)
        instance_id = promotion_obligation_instance_id(
            obligation_role=row.obligation_role,
            obligation_class=row.obligation_class,
            gate_id=row.gate_id,
            source_obligation_ref=row.source_obligation_ref,
            source_obligation_content_hash=row.source_obligation_content_hash,
            instance_scope_content_hash=scope_hash,
        )
        obligations.append(
            row.model_copy(
                update={
                    "instance_scope_content_hash": scope_hash,
                    "obligation_instance_id": instance_id,
                }
            )
        )
    payload["obligations"] = [row.model_dump(mode="json") for row in obligations]
    payload["gate_outcome_hash"] = _gate_outcome_hash(
        obligations,
        open_world_gate=receipt.owner_projection.open_world_gate,
        epoch_validity_projection=receipt.owner_projection.epoch_validity_projection,
    )

    projection = payload["confidence_ledger_projection"]
    assert isinstance(projection, dict)
    risk_scope = projection["risk_scope"]
    assert isinstance(risk_scope, dict)
    risk_scope["rule_ref"] = v4
    projection["projection_hash"] = confidence_ledger_module._content_hash(
        {key: value for key, value in projection.items() if key != "projection_hash"}
    )
    payload["confidence_ledger_semantic_projection"] = None
    return payload


def _current_receipt_with_v1_scope_rows(
    receipt: CanonicalPromotionReceipt,
) -> dict[str, object]:
    """Keep current outer bytes while restamping internally coherent v1 rows."""

    payload = deepcopy(receipt.model_dump(mode="json"))
    owner = payload["owner_projection"]
    assert isinstance(owner, dict)
    binding = owner["design_problem_binding"]
    summary = owner["candidate_summary"]
    assert isinstance(binding, dict)
    assert isinstance(summary, dict)
    scope_hash = gy_content_hash(
        {
            "rule_version": "polisyos.policy_design_case.layer3_gy.n9_obligation_scope.v1",
            "promotion_rule_version": receipt.schema_version,
            "design_problem_id": binding["design_problem_id"],
            "problem_content_hash": binding["problem_content_hash"],
            "candidate_id": summary["candidate_id"],
            "candidate_content_hash": summary["content_hash"],
            "operation_invocation_id": owner["operation_invocation_id"],
        }
    )
    obligations: list[PromotionObligationRecord] = []
    for raw_row in payload["obligations"]:
        assert isinstance(raw_row, dict)
        row = PromotionObligationRecord.model_validate(raw_row)
        instance_id = promotion_obligation_instance_id(
            obligation_role=row.obligation_role,
            obligation_class=row.obligation_class,
            gate_id=row.gate_id,
            source_obligation_ref=row.source_obligation_ref,
            source_obligation_content_hash=row.source_obligation_content_hash,
            instance_scope_content_hash=scope_hash,
        )
        obligations.append(
            row.model_copy(
                update={
                    "instance_scope_content_hash": scope_hash,
                    "obligation_instance_id": instance_id,
                }
            )
        )
    payload["obligations"] = [row.model_dump(mode="json") for row in obligations]
    payload["gate_outcome_hash"] = _gate_outcome_hash(
        obligations,
        open_world_gate=receipt.owner_projection.open_world_gate,
        epoch_validity_projection=receipt.owner_projection.epoch_validity_projection,
    )
    return payload


def _probabilistic_offer(
    obligation_class: PromotionObligationClass,
) -> PromotionCertificateOffer:
    return PromotionCertificateOffer(
        request_key=f"n9://candidate_n9/{obligation_class.value}/future-owner-e-process",
        certificate_class="n8_data_trust_promotion_candidate",
        certificate_ref=f"future-owner://{obligation_class.value}/certificate",
        owner_projection_hash="sha256:" + "8" * 64,
        claim=PredictableClaimSpec(
            claim_ref=f"n9://candidate/candidate_n9/{obligation_class.value}/promotion",
            null_ref=f"n9://null/{obligation_class.value}/not-promotion-valid",
            claim_scope_ref="n9://candidate-summary/future-owner-probe",
            data_window_ref="future-owner://data-window/frozen-before-check",
            certificate_role="promotion",
            claim_polarity="false_accept",
        ),
    )


def _problem_binding(
    *,
    run_ref: str = "n9-promotion-test",
) -> N9DesignProblemBinding:
    problem_id = f"n9_{uuid4().hex}"
    return N9DesignProblemBinding(
        design_problem_id=problem_id,
        problem_content_hash=gy_content_hash(
            {
                "design_problem_id": problem_id,
                "run_ref": run_ref,
                "schema_version": "policyos.runtime.design_problem.test.v1",
            }
        ),
        model_spec_ref=None,
        problem_schema_version="policyos.runtime.design_problem.test.v1",
    )


def _summary(
    *,
    current_valid: bool = True,
    grounding_status: str = "current_valid",
) -> CandidateSummary:
    return CandidateSummary(
        candidate_id="candidate_n9",
        content_hash=_hash("2"),
        cycle_index=0,
        generation_channel="n4_owner",
        proxy_score=0.2,
        voi_estimate=0.1,
        grounding_status=grounding_status,  # type: ignore[arg-type]
        grounding_source="cgf_firewall",
        grounding_disposition="shadow_bound",
        grounding_score=0.95,
        current_valid=current_valid,
        value_status="value_ready",
        value_decision_grade="high",
        value_ref=_hash("3"),
        front="research",
        high_proxy=False,
        low_grounding=False,
    )


def _open_world_gate(*, status: str, code: str) -> OpenWorldRiskPromotionGate:
    def ref(label: str, profile_record: str) -> core_artifacts.ArtifactRef:
        profile = c4_profile(profile_record)
        return core_artifacts.ArtifactRef(
            artifact_id=core_artifacts.ArtifactID(gy_content_hash({"label": label})),
            kind=profile.kind,
            media_type=profile.media_type,
        )

    return OpenWorldRiskPromotionGate(
        status=status,  # type: ignore[arg-type]
        limitation_code=code,
        vector_artifact_ref=ref("open-world-vector", "open_world_risk_vector"),
        raw_cas_hash=gy_content_hash({"label": "open-world-vector"}),
        semantic_hash=gy_content_hash({"label": "open-world-semantic"}),
        requested_query_context_ref=gy_content_hash({"label": "open-world-query"}),
        aggregate_context_ref=ref("open-world-aggregate", "aggregate_context"),
        aggregate_context_content_hash=gy_content_hash({"label": "open-world-aggregate-semantic"}),
        bound_member_ref=ref("open-world-member", "bound_member"),
        bound_member_content_hash=gy_content_hash({"label": "open-world-member-semantic"}),
        candidate_occurrence_ref=ref("open-world-occurrence", "candidate_occurrence"),
        candidate_occurrence_content_hash=gy_content_hash(
            {"label": "open-world-occurrence-semantic"}
        ),
        verifier_provenance_ref=core_artifacts.ArtifactRef(
            artifact_id=core_artifacts.ArtifactID(
                gy_content_hash({"label": "open-world-verifier"})
            ),
            kind="chronology.open_world_risk_verifier",
            media_type="text/plain",
        ),
        predicate_class="independently_reconciled",
    )


def _value_receipt(
    *,
    calibration_status: str = "pass",
    transport_status: str = "direct",
    method_fqn: str = "causal.inference.did.standard@1",
    representation: str = "interval_box",
) -> ValueGateReceipt:
    world_hash = _hash("4")
    data_trust = DataTrust(
        tier="unit",
        trust_cap=1.0,
        trust_multiplier=1.0,
        promotion_floor=0.5,
        authority_ref="data-trust://unit",
    )
    if representation == "scenario_set":
        value_set = ValueOuterSet(
            representation="scenario_set",
            identification_status="partial",
            assumption_status="externally_supported",
            data_trust=data_trust,
            world_model_record_ref=world_hash,
            epoch="2026",
            representation_status="certified",
        )
    else:
        value_set = ValueOuterSet.interval_box(
            coordinates=("welfare",),
            lower=(1.0,),
            upper=(1.0,),
            identification_mode="point",
            assumptions=(),
            assumption_status="externally_supported",
            calibration_scope={"scope": "unit"},
            data_trust=data_trust,
            world_model_record_ref=world_hash,
            epoch="2026",
            representation_status="certified",
        )
    return ValueGateReceipt(
        candidate_id="candidate_n9",
        evaluation_mode="simulate_only",
        selected_method_fqn=method_fqn,
        method_selection_trace=(method_fqn,),
        identification_status=value_set.identification_status,
        value_outer_set=value_set,
        transport_receipt=ValueTransportReceipt(
            status=transport_status,  # type: ignore[arg-type]
            world_model_record_id="wmr_n9",
            world_model_record_content_hash=world_hash,
            transport_result_ref="transport://unit",
            transport_status="identified" if transport_status != "blocked" else "blocked",
            transport_mode="direct",
            identification_engine="unit",
        ),
        calibration_receipt=ValueCalibrationReceipt(
            status=calibration_status,  # type: ignore[arg-type]
            forecast_tier="observable_calibrated",
            calibration_record_ref="s10://unit",
            issue_codes=() if calibration_status == "pass" else ("forecast_calibration_blocked",),
        ),
        world_model_record_id="wmr_n9",
        world_model_record_content_hash=world_hash,
        value_ref=_hash("3"),
        wall_time_ms=1.0,
        wmr_cache_status="built",
        k_world_ref_before=world_hash,
        k_world_ref_after=world_hash,
    )


def _cg2_contract_source(reference: CredalReference) -> GroundingDecisionCertificate:
    engine = GroundingRelationEngine(reference)
    cg1 = engine.certificate_for(_pure_synonym_probe(engine), proposal_id="n9-cg2-bind")
    return GroundingBindGate.for_contract_testing(
        reference,
        calibration_seed_anchor=True,
    ).certificate_for(cg1)


def _cg2_contract_bind(
    reference: CredalReference | None = None,
) -> tuple[CredalReference, GroundingDecisionCertificate]:
    reference = reference or _credal_reference()
    decision = _cg2_contract_source(reference)
    payload = decision.model_dump(mode="json")
    # This constructed bind is a contract-testing stimulus, not evidence that the
    # source relation's detailed obligation rows are closed.
    safe_candidate = next(
        item
        for item in payload["safe_t"]["candidates"]
        if item["relation"] == "exact" and not item["is_adversarial_countercandidate"]
    )
    safe_candidate = {**safe_candidate, "safe": True, "reason": "contract_owner_bind"}
    safe_atom_id = str(safe_candidate["atom_id"])
    payload.update(
        {
            "decision": "bind",
            "decisive_reason": "bind_eligible",
            "selected_relation": "exact",
            "bound_atom_id": safe_atom_id,
            "closed_obligations": tuple(
                sorted(
                    {
                        *payload["closed_obligations"],
                        "unit_scale_consistent",
                    }
                )
            ),
            "open_obligations": (),
            "safe_t": {
                "safe_atom_ids": (safe_atom_id,),
                "candidates": (safe_candidate,),
                "robust_singleton": True,
            },
            "revalidation": {
                **payload["revalidation"],
                "replayed_selected_relation": "exact",
                "replayed_selected_atom_id": safe_atom_id,
                "selected_relation_reproduced": True,
                "selected_atom_reproduced": True,
            },
        }
    )
    admission = GroundingRunAdmission.model_validate(payload["run_admission"])
    risk = GroundingRiskLedger.model_validate(payload["risk_ledger"])
    payload["admission_strangle"] = GroundingAdmissionStrangleReceipt.recompute(
        decision=payload["decision"],
        risk=risk,
        admission=admission,
    ).model_dump(mode="json")
    payload["content_hash"] = recompute_grounding_decision_content_hash(payload)
    payload["certificate_id"] = f"cg2_cert_{payload['content_hash'].removeprefix('sha256:')[:16]}"
    return reference, GroundingDecisionCertificate.model_validate(payload)


@pytest.mark.parametrize("force_unknown", [False, True], ids=["current", "unknown"])
def test_cg2_contract_bind_rejects_stale_and_rehashed_strangle_receipts(
    monkeypatch: pytest.MonkeyPatch, force_unknown: bool
) -> None:
    if force_unknown:
        from polisyos.runtime.quality.grounding_relation import ProposalHypothesis, _SolverResult

        def unknown_attempt(
            _engine: GroundingRelationEngine, _hypothesis: ProposalHypothesis
        ) -> _SolverResult:
            return _SolverResult(
                status="UNKNOWN",
                unsat_core=("cp_sat_timeout_or_unknown",),
                cross_modal_witnesses={"solver": "ortools_cp_sat", "status": "forced-unknown"},
            )

        monkeypatch.setattr(GroundingRelationEngine, "_solve_joint_cross_modal", unknown_attempt)
    reference, certificate = _cg2_contract_bind()
    source = _cg2_contract_source(reference)
    assert source.decision == "abstain"
    obligations = {row.obligation_id: row for row in source.obligations}
    assert obligations["admissibility_closed"].status == "open"
    assert obligations["admissibility_closed"].evidence["admissibility"] == "reference_contested"
    consistency = obligations["l3_l6_consistency"]
    solver = consistency.evidence["solver_status"]
    assert solver in {"SAT", "UNSAT", "UNKNOWN"}
    if force_unknown:
        assert solver == "UNKNOWN"
    established = solver == "SAT" and not consistency.evidence["unsat_core_if_any"]
    assert consistency.status == ("closed" if established else "open")
    assert ("l3_l6_consistency" in source.closed_obligations) is established
    expected_open = {"admissibility_closed"}
    if not established:
        expected_open.add("l3_l6_consistency")
    assert set(source.open_obligations) == expected_open
    assert source.admission_strangle is not None
    assert certificate.obligations == source.obligations
    assert certificate.authority_scope == "contract_testing"
    assert certificate.synthetic is True
    assert certificate.production_promotable is False
    assert certificate.run_admission is not None
    expected = GroundingAdmissionStrangleReceipt.recompute(
        decision=certificate.decision,
        risk=certificate.risk_ledger,
        admission=certificate.run_admission,
    )
    assert certificate.admission_strangle == expected

    def rehash(payload: dict[str, Any]) -> None:
        payload["content_hash"] = recompute_grounding_decision_content_hash(payload)
        payload["certificate_id"] = (
            f"cg2_cert_{payload['content_hash'].removeprefix('sha256:')[:16]}"
        )

    stale = deepcopy(certificate.model_dump(mode="json"))
    stale["admission_strangle"] = source.admission_strangle.model_dump(mode="json")
    rehash(stale)
    with pytest.raises(ValueError, match="grounding_admission_strangle_drift"):
        GroundingDecisionCertificate.model_validate(stale)

    inconsistent = deepcopy(certificate.model_dump(mode="json"))
    inconsistent["admission_strangle"]["observed_attempt_charge"] = 0.01
    rehash(inconsistent)
    with pytest.raises(ValueError, match="grounding_admission_strangle_drift"):
        GroundingDecisionCertificate.model_validate(inconsistent)


def _boundary(*, grade: str = "decision_admissible") -> AuthorityBoundary:
    return AuthorityBoundary(
        boundary_id="n9.test.boundary",
        authoritative_for=["grounded_partial_admissible_policy_design"],
        may_not_use_for=["production_deployment"],
        source_authority="deterministic_producer",
        posture="governed",
        rule_version_refs=[promotion_sequence_module.CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION],
        evidence_kind="measurement",
        decision_grade=grade,  # type: ignore[arg-type]
    )


def _s6_posture() -> Layer2S6BlindSpotPostureInput:
    return Layer2S6BlindSpotPostureInput(
        overall_posture="clear_fail_closed",
        measurability_record_ref="s6://measure",
        aggregation_validity_record_ref="s6://aggregation",
        capacity_feasibility_record_ref="s6://capacity",
        mandate_legitimacy_record_ref="s6://mandate",
        strategic_response_record_ref="s6://strategic",
        system_dynamics_handoff_required=False,
        regime_reissue_required=False,
        limitation_summary="S6 clear for unit contract lane.",
        false_clear_penalty=0.0,
    )


def _s7_posture() -> Layer2S7DelegationPostureInput:
    now = datetime(2026, 7, 8, tzinfo=UTC)
    return Layer2S7DelegationPostureInput(
        delegation_contract_ref="s7://delegation",
        decision_rights_matrix_ref="s7://rights",
        human_decision_request_ref="s7://request",
        human_decision_record_ref="s7://decision",
        decision_class_id="governed_pilot",
        required_role="policy_owner",
        interaction_mode="recorded_decision",
        disposition="recorded_valid_decision",
        available_actions=["approve"],
        decision_action_exercised="approve",
        five_rights_requirement={"required": True},
        five_rights_check={"status": "pass"},
        value_stakes_impact="bounded",
        attention_cost_rank=1,
        responsibility_integrity_status="pass",
        mandate_record_ref="s6://mandate",
        s6_mandate_firewall_disposition="pass",
        requested_at=now,
        decided_at=now,
        voi_rank=1,
        authority_boundary=_boundary(),
        governed_pilot_eligible=True,
        limitation_summary="S7 valid governed-pilot decision.",
    )


def _s8_posture() -> Layer2S8ValuePostureInput:
    return Layer2S8ValuePostureInput(
        value_choice_provenance_ref="s8://value-choice",
        authorized_value_schedule_ref="s8://schedule",
        objective_function_provenance_ref="s8://objective",
        pareto_archive_ref="s8://pareto",
        value_tradeoff_disclosure_ref="s8://tradeoff",
        mandate_record_ref="s6://mandate",
        s6_mandate_firewall_disposition="pass",
        ranking_mode="ranked_with_authorized_values",
        disposition="authorized",
        p20_firewall_status="pass",
        p22_firewall_status="pass",
        value_provenance_completeness=1.0,
        value_authorization_decision_refs=["s8://decision"],
        handoff_rows=[{"handoff": "s8"}],
        limitation_summary="S8 authorized value posture.",
        authority_boundary=_boundary(),
    )


def _obligation(receipt: object, obligation_class: PromotionObligationClass):
    return next(
        item
        for item in receipt.obligations
        if item.obligation_role == "class_gate" and item.obligation_class == obligation_class
    )


def _credal_reference() -> CredalReference:
    edges = [
        _operator_edge("tax_relief_rate", minimum=0.0, maximum=0.5, unit="ratio"),
        _target_edge("tax_relief_rate", "global.tax_rate"),
        _lex_edge("tax_relief_statute", "tax_relief_rate"),
        _operator_edge("budget_allocation_multiplier", minimum=0.0, maximum=2.0, unit="ratio"),
        _target_edge("budget_allocation_multiplier", "government.balance"),
        _lex_edge("budget_law", "budget_allocation_multiplier"),
        _world_slot("global.tax_rate", unit="ratio"),
        _world_slot("government.balance", unit="usd"),
        _world_slot("household_cells.disposable_income", unit="usd"),
        _world_slot("household_cells.transfer_intensity", unit="ratio"),
        _policy_slot("tax_slot", "global.tax_rate"),
        _policy_slot("budget_slot", "government.balance"),
        _policy_slot("transfer_slot", "household_cells.transfer_intensity"),
    ]
    edge_index = {edge.key: edge for edge in edges}
    draft = CredalReference(
        schema_version=CREDAL_REFERENCE_LEGACY_SCHEMA_VERSION,
        reference_epoch="kref:unbound-test-fixture",
        reference_hash=_hash("0"),
        as_of="2026-06-29",
        component_versions={"WMR": "unit-wmr"},
        essential_edges=edge_index,
    )
    return replace_reference_edge(draft, edges[0])


def _operator_edge(
    op: str,
    *,
    minimum: float,
    maximum: float,
    unit: str,
) -> CredalReferenceEdge:
    return CredalReferenceEdge(
        modality="L6_KNOB_OPERATOR",
        edge_id=op,
        status="confirmed",
        admissible_completions=(
            AdmissibleCompletion(
                "fixed",
                {
                    "operator_kind": op,
                    "parameter_domain": {
                        "kind": "range",
                        "max_value": maximum,
                        "min_value": minimum,
                        "unit": unit,
                        "value_type": "float",
                    },
                },
                "unit_test_operator",
            ),
        ),
        provenance={"owner": "L6", "source": "unit"},
    ).with_content_hash()


def _target_edge(op: str, target: str) -> CredalReferenceEdge:
    return CredalReferenceEdge(
        modality="L6_KNOB_WORLD_SLOT",
        edge_id=op,
        status="confirmed",
        admissible_completions=(
            AdmissibleCompletion(
                "fixed",
                {
                    "operator_kind": op,
                    "target_world_slots": [target],
                    "world_model_record_id": "unit-wmr",
                },
                "unit_test_target",
            ),
        ),
        provenance={"owner": "L6", "source": "unit"},
    ).with_content_hash()


def _lex_edge(law_token: str, op: str) -> CredalReferenceEdge:
    return CredalReferenceEdge(
        modality="L6_LEX_INTERVENTION_MAP",
        edge_id=law_token,
        status="confirmed",
        admissible_completions=(
            AdmissibleCompletion(
                "fixed",
                {"law_token": law_token, "knob_id": op},
                "unit_test_lex_map",
            ),
        ),
        provenance={"owner": "L6", "source": "unit"},
    ).with_content_hash()


def _world_slot(slot: str, *, unit: str) -> CredalReferenceEdge:
    return CredalReferenceEdge(
        modality="WMR_WORLD_SLOT",
        edge_id=slot,
        status="confirmed",
        admissible_completions=(
            AdmissibleCompletion("fixed", {"world_slot": slot}, "unit_test_wmr_slot"),
        ),
        provenance={"owner": "WMR", "source": "unit"},
        unit=unit,
    ).with_content_hash()


def _policy_slot(policy_slot: str, world_slot: str) -> CredalReferenceEdge:
    return CredalReferenceEdge(
        modality="WMR_POLICY_SLOT_MAP",
        edge_id=f"{policy_slot}:{world_slot}",
        status="confirmed",
        admissible_completions=(
            AdmissibleCompletion(
                "fixed",
                {"policy_slot": policy_slot, "world_slot": world_slot},
                "unit_test_policy_slot",
            ),
        ),
        provenance={"owner": "WMR", "source": "unit"},
    ).with_content_hash()


def _tax_atom(engine: GroundingRelationEngine) -> object:
    return next(
        item
        for item in engine.reference_atoms
        if item.signature.op == "tax_relief_rate" and "global.tax_rate" in item.signature.X_do
    )


def _pure_synonym_probe(engine: GroundingRelationEngine) -> dict[str, object]:
    atom = _tax_atom(engine)
    signature = atom.signature.model_dump(mode="json")
    signature["op"] = "tax_credit_rate"
    signature["effect_path"] = [
        "tax_credit_rate",
        *list(atom.signature.X_do),
        *list(atom.signature.outcome),
    ]
    signature["modal_claims"] = {
        "NL": {
            "op": "tax_credit_rate",
            "target": atom.signature.X_do[0],
            "outcome": atom.signature.outcome[0],
            "estimand": atom.signature.estimand,
        },
        "L6": {"knob": "tax_relief_rate"},
        "do_AST": {"op": "tax_credit_rate", "target": atom.signature.X_do[0]},
        "method": {
            "treatment_op": "tax_credit_rate",
            "treatment_target": atom.signature.X_do[0],
            "outcome": atom.signature.outcome[0],
            "estimand": atom.signature.estimand,
        },
    }
    return {
        "raw_text": "levy credit-rate alias for the exact same tax relief do-query.",
        "signature": signature,
    }


@lru_cache(maxsize=1)
def _effect_owner_fixture() -> tuple[object, object, object]:
    """Return one real L6-owner atom plus the inputs that reproduce it."""

    from polisyos.runtime.quality.generation_cycle import (
        _build_boundary_world_model_record,
    )
    from polisyos.runtime.quality.intervention_substrate import (
        INTERVENTION_SUBSTRATE_SCHEMA_VERSION,
        InterventionSubstrateBundle,
        _resolve_owner_atom_world_binding,
        intervention_substrate_bundle_content_hash,
    )
    from tests.unit.runtime.quality.test_generation_cycle import (
        _lane0_registry,
        _problem,
    )

    owner_manifest = json.loads(
        (
            REPO_ROOT / "architecture/policy_design_case/layer3_gy_l6_owner_authority_bindings.json"
        ).read_text(encoding="utf-8")
    )
    knob = {
        "tax_relief_rate": {
            "default": 0.0,
            "mechanism_id": "tax_relief_rate",
            "max": 0.5,
            "min": 0.0,
            "param_path": "params.rate",
            "type": "float",
        }
    }
    slot_manifest = {
        "schema_version": "1.0",
        "families": {
            "global": {
                "entity_size_key": None,
                "scope": "global",
                "slots": ["global.tax_rate"],
                "state_prefix": None,
            }
        },
    }
    bundle_fields = {
        "schema_version": INTERVENTION_SUBSTRATE_SCHEMA_VERSION,
        "knob_dictionary": knob,
        "lex_intervention_map": {},
        "observation_manifest": {},
        "policy_scenario_templates": {},
        "slot_family_manifest": slot_manifest,
        "world_mechanism_manifest": {
            "schema_version": "1.0",
            "mechanisms": {
                "tax_relief_rate": owner_manifest["world_mechanism_manifest"]["mechanisms"][
                    "tax_relief_rate"
                ]
            },
        },
        "lex_authority_manifest": {},
        "owner_authority_manifest": {},
        "source_refs": {"intervention_knob_dictionary": "in_memory://effect-owner"},
        "source_content_hashes": {"intervention_knob_dictionary": gy_content_hash(knob)},
    }
    bundle_fields["content_hash"] = intervention_substrate_bundle_content_hash(bundle_fields)
    bundle = InterventionSubstrateBundle.model_validate(bundle_fields)
    problem = _problem("effect_owner")
    registry = _lane0_registry(
        domain="effect_owner",
        source_id="test://effect-owner",
    )
    world_model_record = _build_boundary_world_model_record(
        repo_root=REPO_ROOT,
        problem=problem,
        outcome="global.tax_rate",
        policy_slot_ids=("global.tax_rate",),
        substrate_registry=registry,
        selected_registry_entry_hashes=(registry.entries[0].entry_content_hash,),
    )
    atom, _world_binding = _resolve_owner_atom_world_binding(
        bundle=bundle,
        operator_kind="tax_relief_rate",
        raw_knob=knob["tax_relief_rate"],
        parameter_value=0.1,
        world_model_record=world_model_record,
    )
    return bundle, world_model_record, atom


def _effect_writer_input(
    promotion_input: CanonicalPromotionInput,
    *,
    declared_estimand: str | None = "average_treatment_effect",
    causal_mechanism_ref: str | None = "tax_relief_rate",
    remove_effect_path: bool = False,
    ungrounded: bool = False,
    bounded: bool = False,
    atom_source: str = "l6_owner",
) -> dict[str, object]:
    bundle, world_model_record, atom = _effect_owner_fixture()
    reference = promotion_input.credal_reference
    assert reference is not None
    engine = GroundingRelationEngine(reference)
    if bounded:
        from tests.unit.runtime.quality.test_grounding_relation import (
            _synonym_probe,
        )

        proposal = _synonym_probe()
    elif ungrounded:
        from tests.unit.runtime.quality.test_grounding_relation import (
            _false_analog_probe,
        )

        proposal = _false_analog_probe()
    else:
        proposal = _pure_synonym_probe(engine)
    if remove_effect_path:
        proposal = deepcopy(proposal)
        signature_payload = proposal["signature"]
        assert isinstance(signature_payload, dict)
        signature_payload["effect_path"] = []
    if atom_source == "cg1_shadow":
        cg1 = engine.certificate_for(
            proposal,
            proposal_id="effect-shadow-binding",
        )
        atom = atom.model_copy(
            update={
                "producer_ref": (
                    "polisyos.runtime.quality.design_generation.generate_design_candidates_under_a"
                ),
                "provenance_refs": (cg1.content_hash,),
                "status": "candidate_unverified",
            }
        )
    return {
        "intervention_atom": atom,
        "intervention_substrate": bundle,
        "world_model_record": world_model_record,
        "operator_kind": "tax_relief_rate",
        "parameter_value": 0.1,
        "proposal": proposal,
        "proposal_id": "effect-obligation-proposal",
        "declared_estimand": declared_estimand,
        "causal_mechanism_ref": causal_mechanism_ref,
    }


def _run_effect_case(
    tmp_path: Path,
    **overrides: object,
) -> PromotionObligationRecord:
    promotion_input = _promotion_input()
    repository = promotion_sequence_module.N9PromotionEvidenceBridgeRepository(
        store=FileSystemCAS(tmp_path / "cas")
    )
    bound = promotion_sequence_module._bind_production_promotion_evidence(
        promotion_input,
        context={
            "effect_obligation_writer_input": _effect_writer_input(
                promotion_input,
                **overrides,
            )
        },
        repository=repository,
    )
    session, receipt = _verify_obligation_receipt(bound, resolver=repository)
    assert (
        _validate_verified_receipt(session, receipt, promotion_evidence_resolver=repository) == ()
    )
    return _obligation(receipt, PromotionObligationClass.EFFECT)


def _hash(seed: str) -> str:
    return "sha256:" + seed * 64


@pytest.mark.parametrize(
    "mutation",
    [
        "missing",
        "tenant",
        "cell",
        "job",
        "run",
        "attempt",
        "requested_profile",
        "effective_profile",
    ],
)
def test_n9_measurement_fresh_reader_rejects_missing_or_foreign_admitted_scope(
    fabric_measurement_owner,
    mutation: str,
) -> None:
    from dataclasses import replace

    from polisyos.runtime.quality.data_forge_binding import (
        bind_measurement_root_execution_scope,
    )

    owner = fabric_measurement_owner
    envelope = _fabric_measurement_envelope(owner, selected_plan=owner.plan)
    admission = owner.measurement_execution_binding.admission
    if mutation == "missing":
        foreign_binding = None
    elif mutation == "tenant":
        foreign_scope = replace(admission.scope, tenant_id="tenant-foreign-measurement-test")
        foreign_admission = replace(admission, scope=foreign_scope)
        foreign_job = admission.job
    elif mutation == "cell":
        foreign_scope = replace(admission.scope, cell_id="cell-foreign-measurement-test")
        foreign_admission = replace(admission, scope=foreign_scope)
        foreign_job = admission.job
    else:
        if mutation == "job":
            foreign_job = replace(admission.job, job_id=admission.job.job_id + "-foreign")
        elif mutation == "run":
            foreign_job = replace(admission.job, run_id=admission.job.run_id + "-foreign")
        elif mutation == "attempt":
            foreign_job = replace(admission.job, attempt=admission.job.attempt + 1)
        elif mutation == "requested_profile":
            foreign_job = replace(admission.job, requested_execution_profile="governed")
        else:
            foreign_job = replace(admission.job, effective_execution_profile="governed")
        foreign_scope = admission.scope
        foreign_admission = replace(admission, job=foreign_job, attempt=foreign_job.attempt)
    if mutation != "missing":
        foreign_binding = bind_measurement_root_execution_scope(
            admission=foreign_admission,
            job=foreign_job,
            execution_scope=foreign_scope,
        )
    with pytest.raises(FabricMeasurementRootBindingError):
        resolve_measurement_root_evidence(
            store=owner.store,
            measurement_root=envelope,
            catalog=owner.graph,
            providers=owner.providers,
            execution_scope_binding=foreign_binding,
        )


@pytest.mark.parametrize("sink", ["data_snapshot", "substrate_registry"])
@pytest.mark.parametrize("binding_source", ["missing", "foreign"])
def test_measurement_root_persistence_rechecks_admitted_scope_before_cas_write(
    fabric_measurement_owner,
    sink: str,
    binding_source: str,
) -> None:
    """Downstream persistence rejects missing or foreign scope before any CAS write."""

    from dataclasses import replace as dataclass_replace

    from polisyos.runtime.quality import data_forge_binding as binding_owner
    from polisyos.runtime.quality.data_forge_binding import (
        bind_measurement_root_execution_scope,
        resolve_measurement_root_evidence,
    )
    from polisyos.runtime.quality.substrate_registry import (
        SubstrateRegistryError,
        build_substrate_registry_from_existing_catalogs,
        default_substrate_catalog_paths,
        load_l5_catalog_authority,
        persist_measurement_root_substrate_registry,
        persist_substrate_registry,
    )

    owner = fabric_measurement_owner
    envelope = _fabric_measurement_envelope(owner, selected_plan=owner.plan)
    admitted = owner.measurement_execution_binding
    evidence = resolve_measurement_root_evidence(
        store=owner.store,
        measurement_root=envelope,
        catalog=owner.graph,
        providers=owner.providers,
        execution_scope_binding=admitted,
    )
    if binding_source == "missing":
        selected_binding = None
    else:
        admission = admitted.admission
        foreign_scope = dataclass_replace(
            admission.scope,
            tenant_id="tenant-foreign-measurement-persistence-test",
        )
        foreign_admission = dataclass_replace(admission, scope=foreign_scope)
        selected_binding = bind_measurement_root_execution_scope(
            admission=foreign_admission,
            job=admission.job,
            execution_scope=foreign_scope,
        )

    baseline = None
    baseline_ref = None
    l5 = None
    registration = None
    if sink == "substrate_registry":
        baseline = build_substrate_registry_from_existing_catalogs(REPO_ROOT)
        baseline_ref = persist_substrate_registry(owner.store, baseline)
        l5 = load_l5_catalog_authority(
            default_substrate_catalog_paths(REPO_ROOT), repo_root=REPO_ROOT
        )
        registration = _future_substrate_registration(l5)

    cas_before = {
        path.relative_to(owner.store.root): path.read_bytes()
        for path in owner.store.root.rglob("*")
        if path.is_file()
    }
    if sink == "data_snapshot":
        with pytest.raises(binding_owner.FabricMeasurementRootBindingError):
            binding_owner.persist_measurement_root_data_snapshot(
                store=owner.store,
                evidence=evidence,
                execution_scope_binding=selected_binding,
            )
    else:
        assert baseline is not None and baseline_ref is not None
        assert l5 is not None and registration is not None
        with pytest.raises(SubstrateRegistryError):
            persist_measurement_root_substrate_registry(
                owner.store,
                baseline_registry=baseline,
                registration=registration,
                l5_authority=l5,
                evidence=evidence,
                baseline_registry_ref=baseline_ref,
                execution_scope_binding=selected_binding,
            )
    cas_after = {
        path.relative_to(owner.store.root): path.read_bytes()
        for path in owner.store.root.rglob("*")
        if path.is_file()
    }
    assert cas_after == cas_before


def test_credal_replay_persists_empty_v3_catalog_profile_and_preserves_v2_absence() -> None:
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.promotion_sequence import _CredalReferenceReplayRecord

    edge = CredalReferenceEdge(
        modality="WMR_WORLD_SLOT",
        edge_id="controlled-slot",
        status="incomplete",
        admissible_completions=(AdmissibleCompletion("may_not_exist"),),
        provenance={"owner": "WMR", "source": "controlled_replay_fixture"},
    ).with_content_hash()
    additional_edges = (
        CredalReferenceEdge(
            modality="L2_CAUSAL_EDGE",
            edge_id="controlled-causal-edge",
            status="contested",
            admissible_completions=(
                AdmissibleCompletion(
                    "alternative",
                    {"src": "education.support", "dst": "learning_outcomes"},
                    "owner_conflict",
                ),
            ),
            provenance={"owner": "L2", "source": "controlled_replay_fixture"},
        ).with_content_hash(),
        CredalReferenceEdge(
            modality="L3_REFERENCE_EDGE",
            edge_id="controlled-legal-reference",
            status="incomplete",
            admissible_completions=(AdmissibleCompletion("may_exist"),),
            provenance={"owner": "L3", "source": "controlled_replay_fixture"},
        ).with_content_hash(),
    )
    source_order = tuple(
        sorted((edge, *additional_edges), key=lambda item: item.content_hash, reverse=True)
    )
    edge_index = {item.key: item for item in source_order}
    canonical_hash_order = tuple(sorted(item.content_hash for item in source_order))
    assert tuple(item.content_hash for item in source_order) != canonical_hash_order
    profile_body = {
        "schema_version": ("runtime.quality.credal_reference_data_forge_catalog_source_profile.v1"),
        "selection_owner": "legacy.default_l1_catalog",
        "source_repo_root": "/controlled",
        "source_snapshot_root": "/controlled",
        "source_database_path": "/controlled/catalog/dataset_catalog.duckdb",
        "catalog_run_profile": None,
        "selection_basis": "legacy_default_candidate_only",
        "source_version": "controlled-empty",
        "alignment_table": "ds_variable_alignments",
        "alignment_query_version": "full_primary_key_order_v1",
        "alignment_row_count": 0,
        "alignment_rows_sha256": gy_content_hash(
            {
                "columns": [
                    "dataset_id",
                    "raw_variable",
                    "canonical_var",
                    "method",
                    "confidence",
                    "evidence",
                    "is_proxy",
                    "proxy_penalty",
                ],
                "rows": (),
            }
        ),
        "source_read_prepared_at_utc": "2026-10-14T09:00:00Z",
        "authority_band": "candidate",
        "source_snapshot_authenticity": "not_established",
        "currentness_status": "not_established",
        "time_semantics": "read_transaction_opened_at",
    }
    profile = CredalReferenceCatalogSourceProfile.model_validate(
        {
            **profile_body,
            "content_hash": _data_forge_catalog_source_profile_content_hash(profile_body),
        }
    )
    first_profile_body = profile.model_dump(mode="json", exclude={"content_hash"})
    later_profile_body = {
        **first_profile_body,
        "source_read_prepared_at_utc": "2026-10-14T09:01:00Z",
    }
    later_profile = CredalReferenceCatalogSourceProfile.model_validate(
        {
            **later_profile_body,
            "content_hash": _data_forge_catalog_source_profile_content_hash(later_profile_body),
        }
    )
    assert later_profile.source_read_prepared_at_utc != profile.source_read_prepared_at_utc
    assert later_profile.content_hash == profile.content_hash

    world_hash = "sha256:" + "1" * 64
    components = _component_versions(
        edge_index,
        world_model_record_hash=world_hash,
        data_forge_catalog_profile_hash=profile.content_hash,
    )
    digest = _reference_hash(
        component_versions=components,
        edge_index=edge_index,
        as_of="2026-10-14",
        schema_version=CREDAL_REFERENCE_SCHEMA_VERSION,
    )
    current = CredalReference(
        schema_version=CREDAL_REFERENCE_SCHEMA_VERSION,
        reference_epoch="kref:" + digest.removeprefix("sha256:")[:16],
        reference_hash=digest,
        as_of="2026-10-14",
        component_versions=components,
        essential_edges=edge_index,
        data_forge_catalog_source_profile=profile,
    )
    current_record = _CredalReferenceReplayRecord.from_reference(current)
    current_payload = current_record.model_dump(mode="json")
    assert current_payload["data_forge_catalog_source_profile"]["alignment_row_count"] == 0
    assert current_record.schema_version == CREDAL_REFERENCE_SCHEMA_VERSION
    assert (
        tuple(item.content_hash for item in current_record.essential_edges) == canonical_hash_order
    )
    assert current_record.to_reference() == current

    historical_schema = CREDAL_REFERENCE_LEGACY_SCHEMA_VERSION
    historical_components = _component_versions(edge_index, world_model_record_hash=world_hash)
    historical_digest = _reference_hash(
        component_versions=historical_components,
        edge_index=edge_index,
        as_of="2026-10-14",
        schema_version=historical_schema,
    )
    historical = CredalReference(
        schema_version=historical_schema,
        reference_epoch="kref:" + historical_digest.removeprefix("sha256:")[:16],
        reference_hash=historical_digest,
        as_of="2026-10-14",
        component_versions=historical_components,
        essential_edges=edge_index,
    )
    historical_record = _CredalReferenceReplayRecord.from_reference(historical)
    historical_payload = historical_record.model_dump(mode="json")
    assert "data_forge_catalog_source_profile" not in historical_payload
    assert historical_record.schema_version == historical_schema
    assert (
        tuple(item.content_hash for item in historical_record.essential_edges)
        == canonical_hash_order
    )
    assert historical_record.to_reference() == historical

    unsupported_payload = dict(historical_payload)
    unsupported_payload["schema_version"] = "policyos.runtime.grounding_credal_reference.v999"
    with pytest.raises(ValueError, match="effect_credal_reference_schema_not_supported"):
        _CredalReferenceReplayRecord.model_validate(unsupported_payload)
