from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

import pytest

if TYPE_CHECKING:
    from tools.quality.validation.substrate_source_context import CandidateSubstrateSourceContext

POLICY_ENGINE_ROOT = Path(__file__).resolve().parents[3]
REPOSITORY_ROOT = POLICY_ENGINE_ROOT.parent
_WORKER_RESULT_PREFIX = "POLISYOS_GOVERNED_HISTORY_WITNESS="
_WORKER_MODULE = "tests.repo_quality.tools.test_governed_owner_history_independence"
_LOCAL_SUBSTRATE_PRODUCERS = frozenset({"n10a-second-domain", "depth-n", "n11-confidence-ledger"})


class _HistoryCopyOnWriteUnavailableError(RuntimeError):
    """Raised when a large protected input cannot be cloned without a full copy."""


@dataclass(frozen=True)
class _ProducerCase:
    producer_id: str
    worker_timeout_seconds: int
    expected_receipt_count: int
    minimum_lineage_count: int


_PRODUCER_CASES = (
    _ProducerCase(
        producer_id="n9-promotion",
        worker_timeout_seconds=300,
        expected_receipt_count=3,
        minimum_lineage_count=3,
    ),
    _ProducerCase(
        producer_id="n6-generation-cycle",
        worker_timeout_seconds=300,
        expected_receipt_count=2,
        minimum_lineage_count=2,
    ),
    _ProducerCase(
        producer_id="n10a-second-domain",
        worker_timeout_seconds=600,
        expected_receipt_count=4,
        minimum_lineage_count=5,
    ),
    _ProducerCase(
        producer_id="depth-n",
        worker_timeout_seconds=600,
        expected_receipt_count=3,
        minimum_lineage_count=1,
    ),
    _ProducerCase(
        producer_id="n11-confidence-ledger",
        worker_timeout_seconds=600,
        expected_receipt_count=4,
        minimum_lineage_count=3,
    ),
)


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register arguments for the fresh-process worker invocation."""

    group = parser.getgroup("governed-owner-history-worker")
    group.addoption(
        "--governed-history-worker-kind",
        choices=("fresh", "registry-binding-incompatible"),
        default=None,
    )
    group.addoption("--governed-history-worker-root", default=None)
    group.addoption(
        "--governed-history-education",
        type=Path,
        help="Select a current N10A trace. Otherwise verify the registered trace as-is.",
    )
    group.addoption(
        "--governed-history-depth",
        type=Path,
        help="Select one Depth-N proof for Depth-N and N11. Defaults to the registered proof.",
    )


def _candidate_option(producer_id: str) -> str:
    if producer_id == "n10a-second-domain":
        return "--governed-history-education"
    if producer_id in {"depth-n", "n11-confidence-ledger"}:
        return "--governed-history-depth"
    raise ValueError(f"no_candidate_for_owner:{producer_id}")


def _worker_host_profile() -> tuple[Path, int]:
    """Reuse the active locked wheel profile or an explicit local setting."""

    session = sys.__dict__.get("_polisyos_loaded_host_v1")
    selector = session.get("external_source_selector") if type(session) is dict else None
    wheel_directory = getattr(selector, "_wheel_directory", None)
    read_limit_bytes = getattr(selector, "_read_limit_bytes", None)
    if not isinstance(wheel_directory, Path):
        configured_directory = os.environ.get(
            "POLISYOS_AUTHORITY_WHEEL_DIRECTORY"
        ) or os.environ.get("WHEELS")
        if not configured_directory:
            raise AssertionError("locked wheel directory must be supplied for the worker")
        wheel_directory = Path(configured_directory)
    wheel_directory = wheel_directory.resolve(strict=True)
    if not wheel_directory.is_dir():
        raise AssertionError("locked wheel directory is unavailable")

    if type(read_limit_bytes) is int and read_limit_bytes > 0:
        read_limit_mib = read_limit_bytes // (1024 * 1024)
        if read_limit_mib < 1:
            raise AssertionError("locked wheel byte limit is below one MiB")
    else:
        configured_limit = os.environ.get("POLISYOS_AUTHORITY_LOCAL_WHEEL_READ_MIB", "400")
        if not configured_limit.isdecimal() or int(configured_limit) < 1:
            raise AssertionError("locked wheel MiB limit is invalid")
        read_limit_mib = int(configured_limit)
    return wheel_directory, read_limit_mib


def _tree_digest(root: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    files = sorted(path for path in root.rglob("*") if path.is_file())
    for path in files:
        relative = path.relative_to(root).as_posix().encode("utf-8")
        data = path.read_bytes()
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return "sha256:" + digest.hexdigest(), len(files)


class _HistoryAccess:
    """Observe Python opens of installed journal entries in one worker.

    Matching identities catches aliases. Native code and child processes
    without Python audit events are outside this observation.
    """

    def __init__(self, root: Path) -> None:
        self.root = root.resolve(strict=True)
        self.identities: set[tuple[int, int]] = set()
        for path in (root, *root.rglob("*")):
            info = path.stat()
            self.identities.add((info.st_dev, info.st_ino))
        self.attempts: list[str] = []
        self.active = False

    def __call__(self, event: str, args: tuple[Any, ...]) -> None:
        if not self.active or event not in {
            "open",
            "sqlite3.connect",
            "os.listdir",
            "os.scandir",
        }:
            return
        target = "." if args[0] is None else args[0]
        if event == "sqlite3.connect" and isinstance(target, str) and target.startswith("file:"):
            target = unquote(urlsplit(target).path)
        try:
            if not isinstance(target, int):
                path = Path(os.fsdecode(target))
                if path.absolute().is_relative_to(self.root):
                    self.attempts.append(event)
                    return
            info = os.stat(target)
        except (OSError, ValueError, TypeError):
            if not isinstance(target, int):
                try:
                    if Path(os.fsdecode(target)).resolve().is_relative_to(self.root):
                        self.attempts.append(event)
                except (OSError, RuntimeError, ValueError, TypeError):
                    pass
            return
        if (info.st_dev, info.st_ino) in self.identities:
            self.attempts.append(event)

    def require_unread(self) -> None:
        if self.attempts:
            raise AssertionError(f"installed_history_access:{self.attempts[:3]}")


def _observe_history(root: Path) -> _HistoryAccess:
    """Prove the worker sees a real read before measuring the producer."""

    observer = _HistoryAccess(root)
    probe = next(path for path in root.rglob("*") if path.is_file())
    sys.addaudithook(observer)
    observer.active = True
    try:
        with probe.open("rb") as source:
            source.read(1)
        with pytest.raises(AssertionError, match="installed_history_access"):
            observer.require_unread()
        observer.attempts.clear()
    finally:
        observer.active = False
    return observer


def _first_json_differences(left: object, right: object) -> list[str]:
    differences: list[str] = []

    def walk(left_value: object, right_value: object, path: tuple[str, ...]) -> None:
        if len(differences) >= 12:
            return
        if isinstance(left_value, dict) and isinstance(right_value, dict):
            for key in sorted(set(left_value) | set(right_value)):
                if key not in left_value or key not in right_value:
                    differences.append("/" + "/".join((*path, key)) + ":key_presence")
                else:
                    walk(left_value[key], right_value[key], (*path, key))
            return
        if isinstance(left_value, list) and isinstance(right_value, list):
            if len(left_value) != len(right_value):
                differences.append("/" + "/".join(path) + ":length")
                return
            for index, (left_item, right_item) in enumerate(
                zip(left_value, right_value, strict=True)
            ):
                walk(left_item, right_item, (*path, str(index)))
            return
        if left_value != right_value:
            pointer = "/" + "/".join(path)
            differences.append(f"{pointer}:{left_value!r}!={right_value!r}"[:500])

    walk(left, right, ())
    return differences


def _history_scope() -> Any:
    from polisyos.runtime.quality.confidence_ledger import ConfidenceRiskBudgetScope

    return ConfidenceRiskBudgetScope(
        scope_owner_ref="polisyos.runtime.quality.promotion_sequence",
        authority_purpose="n9_promotion",
        owner_scope_key="design-problem:governed-owner-history-witness",
        owner_projection_hash="sha256:" + "1" * 64,
        epoch_ref=None,
        model_ref=None,
        rule_ref="policyos.layer3.gy.n9.v1",
        schema_ref="policyos.runtime.design_problem.v1",
    )


def _install_durable_history(product_root: Path, history_kind: str) -> str:
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.runtime.quality.confidence_ledger import (
        ConfidenceLedgerError,
        ConfidenceLedgerSession,
        load_confidence_ledger_registry,
    )

    scope = _history_scope()
    registry = load_confidence_ledger_registry(
        product_root / "architecture/production_quality/confidence_ledger.toml"
    )
    registry_source = registry.source_payload()
    artifact_store = FileSystemCAS(product_root / ".polisyos/cas")
    state_root = product_root / ".polisyos/runtime/confidence_ledger"

    if history_kind == "fresh":
        seed = ConfidenceLedgerSession._for_verification(
            product_root,
            risk_scope=scope,
            artifact_store=artifact_store,
            state_root=state_root,
            registry_source=registry_source,
        )
        seed_receipt = seed.receipt()
        assert seed.authority_provenance == "verification"
        assert seed.is_authority_session is False
        assert seed_receipt.events == ()
        assert seed_receipt.checks == ()

        reader = ConfidenceLedgerSession._for_verification(
            product_root,
            risk_scope=scope,
            artifact_store=artifact_store,
            state_root=state_root,
            registry_source=registry_source,
        )
        receipt = reader.receipt()
        assert reader.authority_provenance == "verification"
        assert reader.is_authority_session is False
        assert receipt.events == ()
        assert receipt.checks == ()
        return "fresh_verification_empty_history"

    if history_kind != "registry-binding-incompatible":
        raise AssertionError(f"unknown_history_kind:{history_kind}")

    incompatible_registry_source = registry.source_payload()
    current_profile = incompatible_registry_source["policy"]["default_schedule_profile_id"]
    alternate_profile = next(
        row["profile_id"]
        for row in incompatible_registry_source["schedule_profiles"]
        if row["profile_id"] != current_profile
    )
    incompatible_registry_source["policy"]["default_schedule_profile_id"] = alternate_profile
    incompatible = ConfidenceLedgerSession._for_verification(
        product_root,
        risk_scope=scope,
        artifact_store=artifact_store,
        state_root=state_root,
        registry_source=incompatible_registry_source,
    )
    incompatible_receipt = incompatible.receipt()
    assert incompatible.authority_provenance == "verification"
    assert incompatible.is_authority_session is False
    assert incompatible_receipt.events == ()
    assert incompatible_receipt.checks == ()
    with pytest.raises(ConfidenceLedgerError, match="ledger_scope_binding_mismatch"):
        ConfidenceLedgerSession._for_verification(
            product_root,
            risk_scope=scope,
            artifact_store=artifact_store,
            state_root=state_root,
            registry_source=registry_source,
        )
    return "ledger_scope_binding_mismatch"


def _validated_promotion_receipt_counts(
    raw_receipts: tuple[dict[str, Any], ...],
) -> tuple[int, int, int]:
    from polisyos.runtime.quality.promotion_sequence import CanonicalPromotionReceipt

    verification_count = 0
    non_promotable_count = 0
    lineage_count = 0
    for raw in raw_receipts:
        receipt = CanonicalPromotionReceipt.model_validate(raw)
        assert receipt.confidence_ledger_projection.authority_provenance == "verification"
        assert receipt.consumer_promotable is False
        assert receipt.non_promotable_reason == "verification_only_replay"
        semantic = receipt.confidence_ledger_semantic_projection
        assert semantic is not None
        assert semantic.authority_provenance == "verification"
        verification_count += 1
        non_promotable_count += 1
        lineage_count += 1
    return verification_count, non_promotable_count, lineage_count


def _run_n9_owner(product_root: Path, *, current: bool = False) -> tuple[bytes, int, int, int]:
    from tools.quality.validation import check_layer3_gy_promotion_contract as owner

    build = (
        owner.build_current_verification_json if current else owner.build_contract_json_for_write
    )
    before = (product_root / owner.OUTPUT_PATH).read_bytes()
    output = build(product_root).encode("utf-8")
    assert before == (product_root / owner.OUTPUT_PATH).read_bytes()
    payload = json.loads(output)
    assert owner.validate_payload(payload) == {"status": "pass", "issues": []}
    receipts = tuple(
        payload[key]
        for key in (
            "contract_lane_anytime_refusal",
            "production_honest_shadow",
            "non_promotable_contract_stamp",
        )
    )
    verification, non_promotable, lineage = _validated_promotion_receipt_counts(receipts)
    return output, verification, non_promotable, lineage


def _run_n6_owner(product_root: Path, *, current: bool = False) -> tuple[bytes, int, int, int]:
    from tools.quality.validation import check_layer3_gy_generation_cycle_contract as owner

    if current:
        before = (product_root / owner.OUTPUT_PATH).read_bytes()
        output = owner.build_current_verification_json(product_root).encode("utf-8")
        report = owner.validate_current_verification_json(product_root, output)
        assert report["candidate_validation"]["status"] == "pass", report["candidate_validation"]
        assert report["authority_provenance"] == "verification"
        assert report["consumer_promotable"] is False
        assert report["historical_equivalence"] == "not_established"
        assert before == (product_root / owner.OUTPUT_PATH).read_bytes()
        payload = json.loads(output)
        assert report["current_run_ref"] == owner.gy_content_hash(payload["generation_cycle_run"])
        receipts = tuple(payload["generation_cycle_run"]["promotion_port"]["receipts"])
        return output, *_validated_promotion_receipt_counts(receipts)
    try:
        output = owner.build_contract_json_for_write(product_root).encode("utf-8")
    except owner._N6VerificationReplayUnavailableError as exc:
        measurement = exc.measurement
        gate = measurement.get("n6_gate_observation")
        selector = measurement.get("selector_denominator")
        detail = {
            "code": exc.code,
            "measurement_status": measurement.get("status"),
            "predicate": measurement.get("predicate"),
            "n6_gate_observation": gate if type(gate) is dict else None,
            "selector_denominator": (
                {
                    key: selector.get(key)
                    for key in (
                        "n6_cycles",
                        "n6_candidate_summaries",
                        "n9_callback_attempt_count",
                        "n9_session_open_count",
                        "run_promotion_receipts",
                        "receipt_selection_complete",
                    )
                    if key in selector
                }
                if type(selector) is dict
                else None
            ),
        }
        rendered = json.dumps(detail, sort_keys=True, separators=(",", ":"))
        if len(rendered) > 2800:
            rendered = rendered[:2800] + "…"
        raise AssertionError(f"n6_replay_unavailable:{rendered}") from exc
    payload = json.loads(output)
    assert owner.validate_payload(payload) == {"status": "pass", "issues": []}
    receipts = tuple(payload["generation_cycle_run"]["promotion_port"]["receipts"])
    verification, non_promotable, lineage = _validated_promotion_receipt_counts(receipts)
    return output, verification, non_promotable, lineage


def _run_n10a_owner(product_root: Path) -> tuple[bytes, int, int, int]:
    from polisyos.runtime.quality.design_problem import DesignProblem
    from tools.quality.validation import check_layer3_gy_second_domain_pack as owner

    owner._CYCLE_TRACE_CACHE.clear()
    frozen = owner._load_frozen_bundle(product_root)
    trace = owner._build_cycle_trace(product_root, frozen["smoke_problem"])
    reconciled = {"cycle_trace": trace}
    owner._preserve_frozen_operational_metrics(reconciled, product_root)
    trace = reconciled["cycle_trace"]

    problem = DesignProblem.model_validate(frozen["smoke_problem"]["design_problem"])
    capture = trace["n4_owner_capture"]
    assert capture["recording_source"] == (
        "historical_capture_raw_responses_replayed_through_current_n4_owner"
    )
    assert owner._historical_n4_replay_receipt_issues(capture, problem=problem) == []
    replay_receipt = capture["historical_replay_receipt"]
    assert replay_receipt["schema_version"] == (
        "policyos.policy_design_case.gy_n10.n4_replay_receipt.v1"
    )

    assert isinstance(replay_receipt["call_rebindings"], list)
    return _verified_n10a_result(trace)


def _verified_n10a_result(trace: dict[str, Any]) -> tuple[bytes, int, int, int]:
    from tools.quality.validation import check_layer3_gy_second_domain_pack as owner

    promotion = trace["generation_cycle_run"]["promotion_port"]
    assert promotion["status"] == "not_promoted"
    assert promotion["reason"] == "verification_n9_sequence_non_consumer"
    receipts = tuple(promotion["receipts"])
    verification, non_promotable, receipt_lineage = _validated_promotion_receipt_counts(receipts)
    comparison_plan = owner._cycle_trace_plan_from_manifest(trace)
    assert trace["comparison_content_hash"] == owner._cycle_trace_comparison_content_hash(
        trace,
        comparison_plan,
    )
    output = (owner._canonical_json(comparison_plan.project(trace)) + "\n").encode("utf-8")
    return output, verification, non_promotable, receipt_lineage + 1


def _run_depth_n_owner(product_root: Path) -> tuple[bytes, int, int, int]:
    import asyncio

    from polisyos.pdc import build_gy_comparison_projection_plan
    from tools.quality.validation import (
        check_layer3_gy_depth_n_universality_contract as owner,
    )

    frozen = json.loads((product_root / owner.OUTPUT_PATH).read_text(encoding="utf-8"))
    role = "unseen"
    domain_run, recording, admissions = asyncio.run(
        owner._domain_run_and_normalized_recording(
            product_root,
            role=role,
            recording=frozen["proof_recordings"][role],
            historical_domain_run=frozen["domain_runs"][role],
        )
    )
    assert (
        owner._authority_source_migration_receipt_issues(
            recording,
            replayed_domain_run=domain_run,
        )
        == ()
    )
    migration = recording["authority_source_migration_receipt"]
    assert migration["schema_version"] == (
        "policyos.layer3.gy.n10.authority_source_migration_receipt.v1"
    )
    assert migration["migration_reason"] == ("ambient_canonical_repo_to_isolated_verification")
    assert migration["consumer_effect"] == "non_authorizing_verification_only"
    assert migration["predicate_provenance"] == (owner._authority_source_predicate_provenance())

    promotion = domain_run["stage_trace"]["promotion"]
    assert promotion["authority_provenance"] == ["verification"]
    assert promotion["reason"] == "verification_n9_sequence_non_consumer"
    assert promotion["all_receipts_non_consumer"] is True
    assert promotion["certified_candidate_ids"] == []
    receipt_count = int(promotion["receipt_count"])
    owner_output = {
        "domain_runs": {role: domain_run},
        "proof_recordings": {role: recording},
    }
    comparison_plan = build_gy_comparison_projection_plan(
        owner_output,
        admissions=admissions,
    )
    output = (owner._canonical_json(comparison_plan.project(owner_output)) + "\n").encode("utf-8")
    return output, receipt_count, receipt_count, 1


def _n11_input_paths(product_root: Path) -> tuple[Path, Path]:
    catalog_path = (
        product_root / "production_data/datasets_full_phase3full_20260327_183054/"
        "dataset_catalog.duckdb"
    )
    l5_path = (
        product_root / "production_data/canonical/local_data_20260501/"
        "ukraine_server_support_20260410/runtime_calibration_internals/"
        "calibration/d2/measurement_registry.json"
    )
    return catalog_path, l5_path


def _run_n11_owner(product_root: Path) -> tuple[bytes, int, int, int]:
    from tools.quality.validation import check_layer3_gy_confidence_ledger as owner
    from tools.quality.validation import (
        check_layer3_gy_depth_n_universality_contract as depth_n,
    )
    from tools.quality.validation import layer3_gy_confidence_ledger_contract as adapter
    from tools.quality.validation.layer3_gy_n13b_acquisition_contract import (
        DEFAULT_N13B_CONTRACT,
        N13bAcquisitionExecutorContract,
    )

    capstone = json.loads((product_root / adapter.DEFAULT_N10_CAPSTONE).read_text(encoding="utf-8"))
    assert depth_n.validate_payload(capstone)["status"] == "pass"
    lineage_count = 0
    for role, recording in capstone["proof_recordings"].items():
        assert (
            depth_n._authority_source_migration_receipt_issues(
                recording,
                replayed_domain_run=capstone["domain_runs"][role],
            )
            == ()
        )
        lineage_count += 1

    n13b = N13bAcquisitionExecutorContract.model_validate_json(
        (product_root / DEFAULT_N13B_CONTRACT).read_bytes()
    )
    catalog_path, l5_path = _n11_input_paths(product_root)
    frozen_n10_projection = adapter._project_n10(capstone)
    frozen_n13b_projection = adapter._project_n13b(
        repo_root=product_root,
        catalog_path=catalog_path,
        l5_path=l5_path,
        contract=n13b,
        n10=frozen_n10_projection,
    )
    adapter.clear_owner_bundle_cache()
    try:
        contract = owner.build_live_contract(
            product_root,
            catalog_path=catalog_path,
            l5_path=l5_path,
        )
    finally:
        adapter.clear_owner_bundle_cache()

    assert owner.validate_payload(contract, expected=contract)["status"] == "pass"
    assert contract.owner_bundle_projection.n10 == frozen_n10_projection
    assert contract.owner_bundle_projection.n13b == frozen_n13b_projection
    return _verified_n11_result(contract, lineage_count)


def _verified_n11_result(contract: Any, lineage_count: int) -> tuple[bytes, int, int, int]:
    from tools.quality.validation import check_layer3_gy_confidence_ledger as owner

    projections = (
        contract.real_ledger_projection,
        contract.conformance_ledger_projection,
        contract.n9_promotion_projection,
        contract.n12_epoch_reference_projection,
    )
    assert {projection.authority_provenance for projection in projections} == {"verification"}
    checks = (
        tuple(contract.real_ledger_projection.checks)
        + tuple(contract.conformance_ledger_projection.checks)
        + tuple(contract.n9_promotion_projection.promotion_rows)
    )
    assert checks
    assert all(check.eligible_for_promotion is False for check in checks)
    output = owner.contract_bytes(contract)
    return output, len(checks), len(checks), lineage_count


def _run_current_substrate_owner(
    product_root: Path,
    producer_id: str,
    candidate: Path,
    context: CandidateSubstrateSourceContext,
) -> tuple[bytes, int, int, int]:
    """Replay only the explicitly selected current evidence, never a legacy migration."""

    if producer_id == "n10a-second-domain":
        from tools.quality.validation import check_layer3_gy_second_domain_pack as education

        capture = education._read_json(candidate).get("n4_owner_capture")
        if not isinstance(capture, dict) or not capture:
            raise ValueError("education_n4_current_capture_required")
        journal = capture.get("journal_receipt")
        if not isinstance(journal, dict) or not journal.get("call_evidence_rows"):
            raise ValueError("education_n4_current_journal_required")
        bundle = education.build_live_bundle(
            product_root,
            current_n4_capture=capture,
            source_context=context,
        )
        trace = bundle["cycle_trace"]
        current = trace["n4_owner_capture"]
        assert (
            current["recording_source"] == "live_gateway_journal_replayed_through_current_n4_owner"
        )
        assert "historical_replay_receipt" not in current
        assert current["journal_receipt"]["call_evidence_rows"]
        return _verified_n10a_result(trace)

    from tools.quality.validation import check_layer3_gy_depth_n_universality_contract as depth

    stored = depth._read_json(candidate)
    issues = depth.current_depth_candidate_admission_issues(stored)
    assert not issues, issues
    lineage = set()
    for role, recording in stored["proof_recordings"].items():
        assert not depth._authority_source_admission_issues(
            recording, replayed_domain_run=stored["domain_runs"][role], expected_role=role
        )
        lineage.add(recording["authority_source_admission"]["admission_content_hash"])
    assert len(lineage) == len(stored["proof_recordings"])
    if producer_id == "n11-confidence-ledger":
        from tools.quality.validation import layer3_gy_confidence_ledger_candidate as ledger

        catalog, l5 = _n11_input_paths(product_root)
        contract = ledger.build_current_candidate_contract(
            product_root,
            n10_candidate_path=candidate,
            source_context=context,
            catalog_path=catalog,
            l5_path=l5,
        )
        assert contract.owner_bundle_projection.n10.source_ref == (
            "n10-candidate://sha256/" + hashlib.sha256(candidate.read_bytes()).hexdigest()
        )
        return _verified_n11_result(contract, len(lineage))

    assert producer_id == "depth-n"
    from tools.quality.validation.current_depth_candidate import replay_current_depth_candidate

    live, plan = replay_current_depth_candidate(
        product_root, candidate_path=candidate, source_context=context
    )
    promotion = live["domain_runs"]["unseen"]["stage_trace"]["promotion"]
    assert promotion["authority_provenance"] == ["verification"]
    assert promotion["reason"] == "verification_n9_sequence_non_consumer"
    assert promotion["all_receipts_non_consumer"] is True
    assert promotion["certified_candidate_ids"] == []
    count = int(promotion["receipt_count"])
    output = (depth._canonical_json(plan.project(live)) + "\n").encode("utf-8")
    return output, count, count, len(lineage)


def _run_owner(
    product_root: Path, producer_id: str, *, current: bool, candidate: Path | None
) -> tuple[bytes, int, int, int]:
    if current:
        if producer_id == "n6-generation-cycle":
            return _run_n6_owner(product_root, current=True)
        if producer_id == "n9-promotion":
            return _run_n9_owner(product_root, current=True)
        from tools.quality.validation.substrate_source_context import (
            CandidateSubstrateSourceContext,
        )

        if producer_id not in _LOCAL_SUBSTRATE_PRODUCERS or candidate is None:
            raise ValueError(f"current_verification_unavailable:{producer_id}")
        with TemporaryDirectory(prefix="current-owner-") as scratch:
            context = CandidateSubstrateSourceContext.from_code_root(
                product_root, workspace_root=Path(scratch)
            )
            bound = context.require_workspace_path(context.workspace_root / "candidate.json")
            content = candidate.read_bytes()
            with bound.open("xb") as stream:
                stream.write(content)
            result = _run_current_substrate_owner(product_root, producer_id, bound, context)
            assert bound.read_bytes() == content == candidate.read_bytes()
            context.require_source_owner_root(product_root)
            return result
    runners = {
        "n9-promotion": _run_n9_owner,
        "n6-generation-cycle": _run_n6_owner,
        "n10a-second-domain": _run_n10a_owner,
        "depth-n": _run_depth_n_owner,
        "n11-confidence-ledger": _run_n11_owner,
    }
    return runners[producer_id](product_root)


def _worker_main(
    producer_id: str,
    history_kind: str,
    product_root: Path,
    *,
    current: bool,
    candidate: Path | None,
) -> int:
    started = time.monotonic()
    from polisyos.runtime.quality.confidence_ledger import ConfidenceLedgerSession

    from_repo_code = ConfidenceLedgerSession.from_repo.__func__.__code__
    from_repo_calls: list[str] = []
    monitoring_tool = sys.monitoring.PROFILER_ID
    if sys.monitoring.get_tool(monitoring_tool) is not None:
        raise AssertionError("Python profiler monitoring slot is already in use")

    def observe_from_repo(_code: object, _instruction_offset: int) -> None:
        from_repo_calls.append(f"{producer_id}:{history_kind}")

    sys.monitoring.use_tool_id(monitoring_tool, "gy-def9-from-repo-observer")
    sys.monitoring.register_callback(
        monitoring_tool,
        sys.monitoring.events.PY_START,
        observe_from_repo,
    )
    sys.monitoring.set_local_events(
        monitoring_tool,
        from_repo_code,
        sys.monitoring.events.PY_START,
    )
    try:
        authority_root = product_root / ".polisyos"
        if authority_root.exists() or authority_root.is_symlink():
            raise AssertionError("refusing_to_seed_preexisting_history")
        history_terminal = _install_durable_history(product_root, history_kind)
        digest_before, history_file_count = _tree_digest(authority_root)
        observer = _observe_history(authority_root)
        observer.active = True
        try:
            output, verification_count, non_promotable_count, lineage_count = _run_owner(
                product_root,
                producer_id,
                current=current,
                candidate=candidate,
            )
        finally:
            observer.active = False
        observer.require_unread()
    finally:
        sys.monitoring.set_local_events(monitoring_tool, from_repo_code, 0)
        sys.monitoring.register_callback(
            monitoring_tool,
            sys.monitoring.events.PY_START,
            None,
        )
        sys.monitoring.free_tool_id(monitoring_tool)

    digest_after, final_file_count = _tree_digest(authority_root)
    result = {
        "producer_id": producer_id,
        "history_kind": history_kind,
        "current_verification": current,
        "input_sha256": hashlib.sha256(candidate.read_bytes()).hexdigest() if candidate else None,
        "history_terminal": history_terminal,
        "history_digest_before": digest_before,
        "history_digest_after": digest_after,
        "history_file_count": history_file_count,
        "final_history_file_count": final_file_count,
        "from_repo_calls": from_repo_calls,
        "history_access_attempts": observer.attempts,
        "observed_history_entries": len(observer.identities),
        "output_base64": base64.b64encode(output).decode("ascii"),
        "output_byte_count": len(output),
        "verification_receipt_count": verification_count,
        "non_promotable_receipt_count": non_promotable_count,
        "typed_lineage_count": lineage_count,
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }
    print(_WORKER_RESULT_PREFIX + json.dumps(result, sort_keys=True))
    return 0


def _clone_for_history(clone_root: Path, head: str, *, producer_id: str) -> Path:
    clone = subprocess.run(
        (
            "git",
            "clone",
            "--quiet",
            "--shared",
            "--no-hardlinks",
            "--no-checkout",
            REPOSITORY_ROOT.as_posix(),
            clone_root.as_posix(),
        ),
        check=False,
        capture_output=True,
        text=True,
    )
    assert clone.returncode == 0, clone.stderr
    checkout = subprocess.run(
        ("git", "checkout", "--quiet", "--detach", head),
        cwd=clone_root,
        check=False,
        capture_output=True,
        text=True,
    )
    assert checkout.returncode == 0, checkout.stderr
    product_root = clone_root / "policy-engine"
    _link_producer_history_data(product_root, producer_id)
    (product_root / ".venv").symlink_to(
        (POLICY_ENGINE_ROOT / ".venv").resolve(),
        target_is_directory=True,
    )
    return product_root


def _link_producer_history_data(product_root: Path, producer_id: str) -> None:
    """Give only substrate consumers the isolated protected-data fixture."""

    destination = product_root / "production_data"
    if producer_id in _LOCAL_SUBSTRATE_PRODUCERS:
        _link_history_production_data(product_root)
        return
    production_data = POLICY_ENGINE_ROOT / "production_data"
    destination.symlink_to(production_data.resolve(), target_is_directory=True)


def _copy_verified_read_only(
    source_path: Path,
    destination_path: Path,
    *,
    source_owner_root: Path,
    max_bytes: int,
) -> None:
    """Materialize one protected input as a verified copy or copy-on-write clone."""

    owner_root = source_owner_root.resolve(strict=True)
    source = source_path.resolve(strict=True)
    if not source.is_relative_to(owner_root):
        raise ValueError(f"L6 fixture source escaped its owner root: {source_path}")
    before = source.stat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(f"protected fixture source is not a regular file: {source_path}")
    if os.path.lexists(destination_path):
        raise FileExistsError(destination_path)

    digest: bytes | None = None
    if before.st_size > max_bytes:
        _clone_file_copy_on_write(source, destination_path)
        after = source.stat()
        if _protected_file_identity(before) != _protected_file_identity(after):
            raise ValueError(f"protected fixture source changed while cloning: {source_path}")
    else:
        with source.open("rb") as stream:
            raw = stream.read(max_bytes + 1)
        after = source.stat()
        if (
            len(raw) > max_bytes
            or len(raw) != before.st_size
            or _protected_file_identity(before) != _protected_file_identity(after)
        ):
            raise ValueError(f"protected fixture source changed while reading: {source_path}")
        digest = hashlib.sha256(raw).digest()
        with destination_path.open("xb") as stream:
            stream.write(raw)

    destination_path.chmod(0o444)
    copied_info = destination_path.stat()
    if (
        not stat.S_ISREG(copied_info.st_mode)
        or copied_info.st_nlink != 1
        or copied_info.st_mode & 0o222
        or (after.st_dev, after.st_ino) == (copied_info.st_dev, copied_info.st_ino)
        or copied_info.st_size != before.st_size
    ):
        raise ValueError(
            f"protected fixture copy was not an independent read-only file: {destination_path}"
        )
    if digest is not None:
        with destination_path.open("rb") as stream:
            copied_digest = hashlib.sha256(stream.read(max_bytes + 1)).digest()
        if copied_digest != digest:
            raise ValueError(f"protected fixture copy bytes differ from source: {destination_path}")


def _clone_file_copy_on_write(source: Path, destination: Path) -> None:
    """Clone one large protected file without falling back to a full byte copy."""

    if sys.platform == "darwin":
        import ctypes

        clonefile = getattr(ctypes.CDLL(None, use_errno=True), "clonefile", None)
        if clonefile is None:
            raise _HistoryCopyOnWriteUnavailableError("copy_on_write_clone_unavailable")
        clonefile.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
        clonefile.restype = ctypes.c_int
        if clonefile(os.fsencode(source), os.fsencode(destination), 0) != 0:
            error_number = ctypes.get_errno()
            raise _HistoryCopyOnWriteUnavailableError(
                f"copy_on_write_clone_unavailable:{os.strerror(error_number)}"
            )
        return

    if sys.platform.startswith("linux"):
        import fcntl

        created = False
        try:
            with source.open("rb") as source_stream, destination.open("xb") as target_stream:
                created = True
                fcntl.ioctl(target_stream.fileno(), 0x40049409, source_stream.fileno())
        except OSError as exc:
            if created:
                destination.unlink(missing_ok=True)
            raise _HistoryCopyOnWriteUnavailableError("copy_on_write_clone_unavailable") from exc
        return

    raise _HistoryCopyOnWriteUnavailableError("copy_on_write_clone_unavailable")


def _protected_file_identity(info: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_nlink,
    )


def _protected_history_data_paths() -> tuple[frozenset[Path], int]:
    """Derive the local owner-file denominator from registry and owner manifests."""

    from polisyos.runtime.quality.intervention_substrate import (
        DEFAULT_L6_BUNDLE_ROOT,
        default_l6_bundle_paths,
    )
    from polisyos.runtime.quality.production_data_paths import (
        L6_CONTROL_PATHS,
        L6_MAX_BYTES,
        L6_RELEASE_MANIFEST,
        relative_input_path,
    )
    from polisyos.runtime.quality.substrate_registry import (
        DEFAULT_L2_SCHOLAR_KG_PATH,
        DEFAULT_L3_LEX_KG_PATH,
        default_substrate_catalog_paths,
    )

    source_data_root = POLICY_ENGINE_ROOT / "production_data"
    source_data_owner = source_data_root.resolve(strict=True)
    catalog_paths = default_substrate_catalog_paths(
        POLICY_ENGINE_ROOT,
        source_owner_root=POLICY_ENGINE_ROOT,
    )
    selected_paths = {
        path.relative_to(source_data_root)
        for path in (
            catalog_paths.root_manifest_path,
            catalog_paths.measurement_registry_path,
            catalog_paths.identification_mode_registry_path,
            catalog_paths.schema_regime_registry_path,
            catalog_paths.l1_dcat_path,
            POLICY_ENGINE_ROOT / DEFAULT_L2_SCHOLAR_KG_PATH,
            POLICY_ENGINE_ROOT / DEFAULT_L3_LEX_KG_PATH,
        )
    }

    root_manifest_path = catalog_paths.root_manifest_path
    resolved_manifest = root_manifest_path.resolve(strict=True)
    if not resolved_manifest.is_relative_to(source_data_owner) or not resolved_manifest.is_file():
        raise ValueError("production-data owner manifest escaped its source root")
    if resolved_manifest.stat().st_size > L6_MAX_BYTES:
        raise ValueError("production-data owner manifest is oversized")
    root_manifest = json.loads(resolved_manifest.read_text(encoding="utf-8"))
    bundles = root_manifest.get("bundles") if type(root_manifest) is dict else None
    if type(bundles) is not dict:
        raise ValueError("production-data owner manifest has no bundle map")
    for bundle in bundles.values():
        if type(bundle) is not dict:
            continue
        bundle_relative = relative_input_path(bundle.get("path"))
        required_files = bundle.get("required_files") or []
        if bundle_relative is None or not isinstance(required_files, list):
            raise ValueError("production-data owner manifest has an invalid bundle path")
        for raw_required_path in required_files:
            required_relative = relative_input_path(raw_required_path)
            if required_relative is None:
                raise ValueError("production-data owner manifest has an invalid required path")
            selected_paths.add(bundle_relative / required_relative)

    ukraine_bundle = bundles.get("ukraine_simulation")
    ukraine_relative = (
        relative_input_path(ukraine_bundle.get("path")) if type(ukraine_bundle) is dict else None
    )
    default_l6_release = DEFAULT_L6_BUNDLE_ROOT.parent.parent.relative_to(Path("production_data"))
    if ukraine_relative != default_l6_release:
        raise ValueError("root manifest L6 release differs from the L6 loader default")
    for name, path in default_l6_bundle_paths(POLICY_ENGINE_ROOT).items():
        if name != "owner_authority_bindings":
            selected_paths.add(path.relative_to(source_data_root))
    selected_paths.add(ukraine_relative / L6_RELEASE_MANIFEST)
    selected_paths.update(ukraine_relative / relative for relative in L6_CONTROL_PATHS.values())

    for relative in selected_paths:
        source = source_data_root / relative
        resolved_source = source.resolve(strict=True)
        if not resolved_source.is_relative_to(source_data_owner) or not resolved_source.is_file():
            raise ValueError(f"protected fixture path escapes its source owner: {relative}")
    return frozenset(selected_paths), L6_MAX_BYTES


def _link_history_production_data(product_root: Path) -> None:
    """Materialize the protected input denominator and link unrelated production data."""

    source_data_root = POLICY_ENGINE_ROOT / "production_data"
    selected_paths, max_bytes = _protected_history_data_paths()

    destination_root = product_root / "production_data"
    if os.path.lexists(destination_root):
        raise FileExistsError(destination_root)
    destination_root.mkdir()

    def mirror(source: Path, destination: Path, relative: Path) -> None:
        if relative in selected_paths:
            _copy_verified_read_only(
                source,
                destination,
                source_owner_root=source_data_root,
                max_bytes=max_bytes,
            )
            return
        if not any(selected.is_relative_to(relative) for selected in selected_paths):
            destination.symlink_to(source.absolute(), target_is_directory=source.is_dir())
            return
        if not source.is_dir():
            raise ValueError(f"L6 fixture path descends through a non-directory: {source}")
        destination.mkdir()
        for child in sorted(source.iterdir(), key=lambda item: item.name):
            mirror(child, destination / child.name, relative / child.name)

    for child in sorted(source_data_root.iterdir(), key=lambda item: item.name):
        mirror(child, destination_root / child.name, Path(child.name))


def _load_process_budget() -> Any:
    """Load the owned process-tree cleanup before launching a worker."""

    original_sys_path = list(sys.path)
    sys.path.insert(0, POLICY_ENGINE_ROOT.as_posix())
    try:
        from tools.quality.testing import process_budget
    finally:
        sys.path[:] = original_sys_path
    expected_path = POLICY_ENGINE_ROOT / "tools/quality/testing/process_budget.py"
    if Path(process_budget.__file__).resolve() != expected_path.resolve():
        raise ImportError("process_budget resolved outside the active policy-engine checkout")
    return process_budget


def _run_history_case(
    case: _ProducerCase,
    history_kind: str,
    *,
    product_root: Path,
    current: bool,
    candidate: Path | None,
) -> dict[str, Any]:
    test_name = (
        test_current_governed_owner_bytes_ignore_incompatible_durable_history.__name__
        if current
        else test_real_governed_owner_bytes_ignore_incompatible_durable_history.__name__
    )
    wheel_directory, read_limit_mib = _worker_host_profile()
    test_path = Path(__file__).resolve().relative_to(POLICY_ENGINE_ROOT).as_posix()
    process_budget = _load_process_budget()
    worker_session_id = os.getsid(0)
    worker = subprocess.Popen(
        (
            (product_root / "tools/authority").as_posix(),
            "--wheel-dir",
            wheel_directory.as_posix(),
            "--native-profile",
            "locked-wheel-providers",
            "--local-wheel-read-mib",
            str(read_limit_mib),
            "test",
            "-p",
            _WORKER_MODULE,
            "-s",
            "--assert=plain",
            f"{test_path}::{test_name}[{case.producer_id}]",
            "--governed-history-worker-kind",
            history_kind,
            "--governed-history-worker-root",
            product_root.as_posix(),
            *((_candidate_option(case.producer_id), candidate.as_posix()) if candidate else ()),
        ),
        cwd=product_root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        # Isolate the worker's process group while keeping it in this session,
        # so the enclosing resource guard can still observe the whole tree.
        process_group=0,
    )
    try:
        stdout, stderr = worker.communicate(timeout=case.worker_timeout_seconds)
    except BaseException as exc:
        cleanup_summary = "unavailable"
        stdout = getattr(exc, "stdout", None) or ""
        stderr = getattr(exc, "stderr", None) or ""
        try:
            cleaned, escalations, scans, scanned_pids, unavailable_reason = (
                process_budget._stop_owned_group(
                    worker,
                    worker.pid,
                    worker_session_id,
                )
            )
            cleanup_summary = (
                f"cleaned={cleaned}; escalations={escalations!r}; scans={scans}; "
                f"scanned_pids={scanned_pids}; unavailable_reason={unavailable_reason!r}"
            )
            if cleaned:
                try:
                    stdout, stderr = worker.communicate(timeout=1.0)
                except BaseException as output_error:
                    try:
                        worker.wait(timeout=1.0)
                    except BaseException as reap_error:
                        raise RuntimeError(
                            "cleaned worker could not be reaped after output interruption"
                        ) from reap_error
                    raise RuntimeError(
                        "cleaned worker output could not be collected"
                    ) from output_error
        except BaseException as cleanup_error:
            cleanup_summary = f"failed:{type(cleanup_error).__name__}:{cleanup_error}"
        if not isinstance(exc, subprocess.TimeoutExpired):
            if hasattr(exc, "add_note"):
                exc.add_note(f"governed history worker cleanup: {cleanup_summary}")
            raise
        pytest.fail(
            f"{case.producer_id}:{history_kind} exceeded "
            f"{case.worker_timeout_seconds}s; process cleanup {cleanup_summary}; "
            f"stdout={stdout[-8000:]!r}; stderr={stderr[-8000:]!r}"
        )
    if worker.returncode != 0:
        pytest.fail(
            f"{case.producer_id}:{history_kind} worker failed with "
            f"{worker.returncode}; stdout={stdout[-8000:]!r}; "
            f"stderr={stderr[-8000:]!r}"
        )
    marker_rows = [
        line.removeprefix(_WORKER_RESULT_PREFIX)
        for line in stdout.splitlines()
        if line.startswith(_WORKER_RESULT_PREFIX)
    ]
    assert len(marker_rows) == 1, stdout[-8000:]
    result = json.loads(marker_rows[0])
    result["worker_stdout"] = stdout
    result["worker_stderr"] = stderr
    return result


@pytest.mark.parametrize(
    "case",
    _PRODUCER_CASES,
    ids=lambda case: case.producer_id,
)
def test_real_governed_owner_bytes_ignore_incompatible_durable_history(
    case: _ProducerCase,
    tmp_path: Path,
    pytestconfig: pytest.Config,
) -> None:
    """Keep the archival writer and its original reconciliation requirements."""

    _check_history_pair(case, tmp_path, pytestconfig, current=False)


@pytest.mark.parametrize(
    "case",
    _PRODUCER_CASES,
    ids=lambda case: case.producer_id,
)
def test_current_governed_owner_bytes_ignore_incompatible_durable_history(
    case: _ProducerCase,
    tmp_path: Path,
    pytestconfig: pytest.Config,
) -> None:
    """Compare current verification outputs without claiming archival equivalence."""

    _check_history_pair(case, tmp_path, pytestconfig, current=True)


def _check_history_pair(
    case: _ProducerCase, tmp_path: Path, pytestconfig: pytest.Config, *, current: bool
) -> None:
    candidate = None
    if current and case.producer_id in _LOCAL_SUBSTRATE_PRODUCERS:
        candidate = pytestconfig.getoption(_candidate_option(case.producer_id), default=None)
    worker_kind = getattr(pytestconfig.option, "governed_history_worker_kind", None)
    worker_root = getattr(pytestconfig.option, "governed_history_worker_root", None)
    if worker_kind is not None or worker_root is not None:
        if worker_kind is None or worker_root is None:
            pytest.fail("governed history worker arguments must be supplied together")
        worker_product_root = Path(worker_root).resolve(strict=True)
        if worker_product_root != POLICY_ENGINE_ROOT:
            pytest.fail("governed history worker root differs from its source checkout")
        assert (
            _worker_main(
                case.producer_id,
                worker_kind,
                worker_product_root,
                current=current,
                candidate=candidate,
            )
            == 0
        )
        return

    head = subprocess.run(
        ("git", "rev-parse", "HEAD"),
        cwd=REPOSITORY_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    product_root = _clone_for_history(
        tmp_path / "checkout",
        head,
        producer_id=case.producer_id,
    )
    selected_hash = None
    if current and case.producer_id in _LOCAL_SUBSTRATE_PRODUCERS:
        if candidate is None:
            if case.producer_id == "n10a-second-domain":
                from tools.quality.validation.check_layer3_gy_second_domain_pack import (
                    CYCLE_TRACE_OUTPUT,
                )

                candidate = product_root / CYCLE_TRACE_OUTPUT
            else:
                from tools.quality.validation.check_layer3_gy_depth_n_universality_contract import (
                    OUTPUT_PATH,
                )

                candidate = product_root / OUTPUT_PATH
        candidate = candidate.resolve(strict=True)
        assert candidate.is_file()
        selected_hash = hashlib.sha256(candidate.read_bytes()).hexdigest()
    fresh = _run_history_case(
        case,
        "fresh",
        product_root=product_root,
        current=current,
        candidate=candidate,
    )
    fresh_history = tmp_path / "fresh-verification-history"
    (product_root / ".polisyos").rename(fresh_history)
    assert _tree_digest(fresh_history) == (
        fresh["history_digest_after"],
        fresh["final_history_file_count"],
    )
    incompatible = _run_history_case(
        case,
        "registry-binding-incompatible",
        product_root=product_root,
        current=current,
        candidate=candidate,
    )

    assert fresh["history_terminal"] == "fresh_verification_empty_history"
    assert incompatible["history_terminal"] == "ledger_scope_binding_mismatch"
    assert fresh["history_file_count"] > 0
    assert incompatible["history_file_count"] > 0
    assert fresh["history_digest_before"] != incompatible["history_digest_before"]
    for kind, observed in (("fresh", fresh), ("registry-binding-incompatible", incompatible)):
        assert observed["current_verification"] is current
        assert observed["input_sha256"] == selected_hash
        assert observed["history_kind"] == kind
        assert observed["producer_id"] == case.producer_id
        assert observed["from_repo_calls"] == []
        assert observed["history_access_attempts"] == []
        assert observed["observed_history_entries"] > 0
        assert observed["history_digest_before"] == observed["history_digest_after"]
        assert observed["history_file_count"] == observed["final_history_file_count"]
        assert observed["output_byte_count"] > 0
        assert observed["verification_receipt_count"] == case.expected_receipt_count
        assert observed["non_promotable_receipt_count"] == case.expected_receipt_count
        assert observed["typed_lineage_count"] >= case.minimum_lineage_count
    fresh_output = base64.b64decode(fresh["output_base64"], validate=True)
    incompatible_output = base64.b64decode(incompatible["output_base64"], validate=True)
    assert len(fresh_output) == fresh["output_byte_count"]
    assert len(incompatible_output) == incompatible["output_byte_count"]
    _compare_owner_bytes(fresh_output, incompatible_output)


@pytest.mark.parametrize("capture", [None, {}, {"journal_receipt": {}}])
def test_missing_current_capture_never_selects_education_history(
    tmp_path: Path, capture: dict[str, Any] | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No absent or unjournaled input may enter the archive-enabled default builder."""
    from tools.quality.validation import check_layer3_gy_second_domain_pack as education
    from tools.quality.validation.substrate_source_context import CandidateSubstrateSourceContext

    code = tmp_path / "code"
    (code / "production_data").mkdir(parents=True)
    (code / "production_data/manifest.json").write_text("{}", encoding="utf-8")
    workspace = tmp_path / "scratch"
    workspace.mkdir()
    context = CandidateSubstrateSourceContext.from_code_root(code, workspace_root=workspace)
    path = workspace / "candidate.json"
    path.write_text(json.dumps({"n4_owner_capture": capture}), encoding="utf-8")
    monkeypatch.setattr(
        education, "build_live_bundle", lambda *a, **kw: pytest.fail("unexpected owner call")
    )
    with pytest.raises(ValueError, match=r"education_n4_current_(capture|journal)_required"):
        _run_current_substrate_owner(code, "n10a-second-domain", path, context)


def test_history_observer_detects_unchanged_read_via_alias(tmp_path: Path) -> None:
    """A read without a write must still prevent an independence claim."""

    root = tmp_path / "installed"
    root.mkdir()
    source = root / "ledger"
    source.write_bytes(b"history")
    unrelated = tmp_path / "other"
    unrelated.write_bytes(source.read_bytes())
    alias = tmp_path / "link"
    alias.symlink_to(source)
    import sqlite3

    db = root / "ledger db.sqlite"
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE events (amount INTEGER)")
    connection.close()
    before = _tree_digest(root)
    observer = _observe_history(root)
    observer.active = True
    try:
        assert unrelated.read_bytes() == b"history"
        observer.require_unread()
        assert alias.read_bytes() == b"history"
        with pytest.raises(AssertionError, match="installed_history_access"):
            observer.require_unread()
        observer.attempts.clear()
        with pytest.raises(FileNotFoundError):
            (root / "absent").read_bytes()
        with pytest.raises(AssertionError, match="installed_history_access"):
            observer.require_unread()
        observer.attempts.clear()
        reader = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
        try:
            assert reader.execute("SELECT * FROM events").fetchall() == []
        finally:
            reader.close()
        with pytest.raises(AssertionError, match=r"sqlite3\.connect"):
            observer.require_unread()
    finally:
        observer.active = False
    assert _tree_digest(root) == before


def test_comparison_rejects_changed_owner_payload() -> None:
    """Equal receipt counts must not hide a changed decision."""

    with pytest.raises(AssertionError, match="decision"):
        _compare_owner_bytes(b'{"decision": "blocked"}', b'{"decision": "permitted"}')


def _compare_owner_bytes(fresh_output: bytes, incompatible_output: bytes) -> None:
    assert fresh_output == incompatible_output, _first_json_differences(
        json.loads(fresh_output),
        json.loads(incompatible_output),
    )
