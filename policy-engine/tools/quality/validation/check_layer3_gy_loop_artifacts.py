#!/usr/bin/env python3
"""Validate committed Layer 3 GY loop artifacts and lifecycle registration."""

from __future__ import annotations

from time import perf_counter as _timing_perf_counter

_TIMING_STARTED_AT = _timing_perf_counter()

import argparse
import ast
import contextlib
import difflib
import errno
import hashlib
import importlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import sysconfig
import tempfile
import tomllib
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal
from unittest.mock import patch

from pydantic import BaseModel, ConfigDict, Field

from tools.lib.timing import parse_args_for_timing, run_timed_entrypoint

if TYPE_CHECKING:
    from types import ModuleType

    from polisyos.core.artifacts import ArtifactRef

FAMILY_ID = "policy-design-case-layer3-gy-loop-artifacts"
HISTORY_FAMILY_ID = "policy-design-case-layer3-gy-loop-history-artifacts"
L_PREDECESSOR_REVISION = "8a9b92b416aaf5b2bc68fc6901fc5dbe098ced11"
HISTORICAL_LOOP_OUTPUTS_SHA256 = {
    "architecture/policy_design_case/layer3_gy_outcome_run.json": "sha256:5275653d5addcf48bc0b99948f49bcf44b7dc374322ecfbb6a98d5609004cf8a",
    "architecture/policy_design_case/layer3_gy_outcome_run_v2.json": "sha256:34327f37d69a304856724e12d60c83dba33bea9a73ec1ce304c490f5bc4c7d45",
    "architecture/policy_design_case/layer3_gy_graded_outcome_routing_report.json": "sha256:1a13e4599377fcebdd2e49f1f2c64fad18f294e3d3eadd73579318340ef9a54e",
    "architecture/policy_design_case/layer3_gy_outcome_replay_proof.json": "sha256:e48af10e931c13bc342dc66153d3ba7e315afac9b92d445068d7a35cabe8529f",
}
HISTORICAL_OUTCOME_RUN_SHA256 = (
    "sha256:5275653d5addcf48bc0b99948f49bcf44b7dc374322ecfbb6a98d5609004cf8a"
)
SOURCE_FAMILY_ID = "policy-design-case-layer3-gy-loop-source-artifacts"
MANIFEST_PATH = "architecture/policy_design_case/layer3_gy_slice0_fixture_manifest.json"
PROOFS_PATH = "architecture/policy_design_case/layer3_gy_production_loop_run_proofs.json"
GRADED_OUTCOME_PATH = (
    "architecture/policy_design_case/layer3_gy_graded_outcome_routing_report_v2.json"
)
HISTORICAL_OUTCOME_RUN_PATH = "architecture/policy_design_case/layer3_gy_outcome_run.json"
OUTCOME_RUN_PATH = "architecture/policy_design_case/layer3_gy_outcome_run_v3.json"
OUTCOME_REPLAY_PATH = "architecture/policy_design_case/layer3_gy_outcome_replay_proof_v2.json"
BENCHMARK_PATH = "architecture/policy_design_case/layer3_gy_semantic_benchmark.json"


def declared_outputs() -> list[str]:
    """Return the generated artifacts this validator writes in --write mode."""

    return [
        PROOFS_PATH,
        GRADED_OUTCOME_PATH,
        OUTCOME_RUN_PATH,
        OUTCOME_REPLAY_PATH,
    ]


def validate(
    repo_root: Path,
    *,
    write: bool = False,
    corrupt_field_drift_check: bool = False,
) -> dict[str, Any]:
    issues: list[dict[str, str]] = []
    _ensure_src_path(repo_root)
    generated = tomllib.loads(
        (repo_root / "architecture/generated_artifacts.toml").read_text(encoding="utf-8")
    )
    _validate_loop_epoch_partition(repo_root, generated, issues)
    if issues:
        return {
            "status": "fail",
            "issues": issues,
            "checked_artifacts": [*declared_outputs(), *HISTORICAL_LOOP_OUTPUTS_SHA256],
            "family_id": FAMILY_ID,
            "source_family_id": SOURCE_FAMILY_ID,
            "history_family_id": HISTORY_FAMILY_ID,
            "write": write,
        }
    families = {family.get("id"): family for family in generated.get("family", [])}
    family = families.get(FAMILY_ID)
    if not family:
        issues.append({"code": "layer3_gy_generated_artifacts_family_missing"})
    else:
        outputs = set(family.get("outputs") or [])
        expected_outputs = set(declared_outputs())
        if outputs != expected_outputs:
            issues.append(
                {
                    "code": "layer3_gy_generated_output_scope_drift",
                    "expected": ",".join(sorted(expected_outputs)),
                    "actual": ",".join(sorted(outputs)),
                }
            )
        if family.get("stale_output_behavior") != "fail":
            issues.append({"code": "layer3_gy_stale_output_not_fail_closed"})
        if "--check" not in list(family.get("check_command") or []):
            issues.append({"code": "layer3_gy_check_command_missing_check_mode"})
        regenerate_commands = " ".join(family.get("regenerate_commands") or [])
        if "--write" not in regenerate_commands:
            issues.append({"code": "layer3_gy_regenerate_command_missing_write_mode"})
    source_family = families.get(SOURCE_FAMILY_ID)
    if not source_family:
        issues.append({"code": "layer3_gy_loop_source_family_missing"})
    else:
        source_outputs = set(source_family.get("outputs") or [])
        if source_outputs != {MANIFEST_PATH, BENCHMARK_PATH}:
            issues.append(
                {
                    "code": "layer3_gy_loop_source_output_scope_drift",
                    "expected": ",".join(sorted((MANIFEST_PATH, BENCHMARK_PATH))),
                    "actual": ",".join(sorted(source_outputs)),
                }
            )
        if source_family.get("lifecycle") != "source_committed":
            issues.append({"code": "layer3_gy_loop_source_family_lifecycle_drift"})
        _validate_source_artifact_integrity(repo_root, source_family, issues)

    manifest = _read_json(repo_root / MANIFEST_PATH, issues)
    if manifest:
        fixture_ids = {
            fixture.get("fixture_id")
            for fixture in manifest.get("fixtures", [])
            if isinstance(fixture, dict)
        }
        required = {
            "ua_msme_credit_worldbank_measurement",
            "tourism_local_development_ceiling_probe",
        }
        missing = sorted(required - fixture_ids)
        if missing:
            issues.append(
                {"code": "layer3_gy_slice0_fixture_missing", "missing": ",".join(missing)}
            )
        for fixture in manifest.get("fixtures", []):
            if not isinstance(fixture, dict):
                issues.append({"code": "layer3_gy_fixture_not_object"})
                continue
            for field in (
                "construct_scope_query",
                "expected_terminal",
                "forbidden_terminals",
                "expected_producer_root_kind",
            ):
                if not fixture.get(field):
                    issues.append(
                        {
                            "code": "layer3_gy_fixture_field_missing",
                            "fixture_id": str(fixture.get("fixture_id")),
                            "field": field,
                        }
                    )

    proofs = {} if write else _read_json(repo_root / PROOFS_PATH, issues)
    if proofs and not write:
        proof_items = proofs.get("proofs")
        if not isinstance(proof_items, list):
            issues.append({"code": "layer3_gy_proofs_not_list"})
        elif not proof_items:
            issues.append({"code": "layer3_gy_proofs_empty"})
        else:
            if len(proof_items) < 2:
                issues.append({"code": "layer3_gy_proofs_missing_two_slice0_paths"})
            for index, proof in enumerate(proof_items):
                if not isinstance(proof, dict):
                    issues.append({"code": "layer3_gy_proof_not_object", "index": str(index)})
                    continue
                _validate_production_loop_proof(index, proof, issues)
    graded_report = {} if write else _read_json(repo_root / GRADED_OUTCOME_PATH, issues)
    if graded_report and not write:
        _validate_graded_outcome_report(graded_report, issues)
    outcome_run = {} if write else _read_json(repo_root / OUTCOME_RUN_PATH, issues)
    outcome_replay = {} if write else _read_json(repo_root / OUTCOME_REPLAY_PATH, issues)
    if outcome_run and outcome_replay and not write:
        _validate_outcome_terminal_and_replay(outcome_run, outcome_replay, issues)
        _validate_gx_status_fields(outcome_run, issues)
    benchmark = _read_json(repo_root / BENCHMARK_PATH, issues)
    if benchmark:
        for field in ("label_owner", "expert_author", "reviewer", "provenance", "thresholds"):
            if not benchmark.get(field):
                issues.append({"code": "layer3_gy_benchmark_field_missing", "field": field})
        thresholds = benchmark.get("thresholds") or {}
        pre_decision = thresholds.get("pre_decision") if isinstance(thresholds, dict) else None
        for field in ("precision_at_5", "recall_at_known_seeds"):
            if not isinstance(pre_decision, dict) or field not in pre_decision:
                issues.append({"code": "layer3_gy_benchmark_threshold_missing", "field": field})
        labels = benchmark.get("labels")
        if not isinstance(labels, list) or not labels:
            issues.append({"code": "layer3_gy_benchmark_labels_missing"})
        else:
            for label in labels:
                if not isinstance(label, dict):
                    issues.append({"code": "layer3_gy_benchmark_label_not_object"})
                    continue
                for field in (
                    "owner_expert",
                    "reviewer",
                    "known_admissible_dataset_ids",
                    "negative_control_dataset_ids",
                ):
                    if field not in label:
                        issues.append(
                            {
                                "code": "layer3_gy_benchmark_label_field_missing",
                                "fixture_id": str(label.get("fixture_id")),
                                "field": field,
                            }
                        )

    if any(
        issue.get("code")
        in {
            "layer3_gy_source_output_integrity_drift",
            "layer3_gy_source_output_missing",
            "layer3_gy_source_integrity_digest_missing",
            "layer3_gy_source_integrity_manifest_missing",
        }
        for issue in issues
    ):
        return {
            "status": "fail",
            "issues": issues,
            "checked_artifacts": [
                MANIFEST_PATH,
                PROOFS_PATH,
                GRADED_OUTCOME_PATH,
                OUTCOME_RUN_PATH,
                OUTCOME_REPLAY_PATH,
                BENCHMARK_PATH,
            ],
            "family_id": FAMILY_ID,
            "source_family_id": SOURCE_FAMILY_ID,
            "write": write,
        }

    try:
        live_payloads = build_live_loop_artifacts(repo_root)
    except (ValueError, TypeError, KeyError, OSError, RuntimeError) as error:
        issues.append(
            {
                "code": "layer3_gy_live_recomputation_failed",
                "reason": type(error).__name__ + ":" + str(error),
            }
        )
        return {
            "status": "fail",
            "issues": issues,
            "checked_artifacts": declared_outputs(),
            "family_id": FAMILY_ID,
            "source_family_id": SOURCE_FAMILY_ID,
            "write": write,
        }
    live_proofs = live_payloads[PROOFS_PATH]
    live_graded_report = live_payloads[GRADED_OUTCOME_PATH]
    live_outcome_run = live_payloads[OUTCOME_RUN_PATH]
    live_outcome_replay = live_payloads[OUTCOME_REPLAY_PATH]
    live_proof_items = live_proofs.get("proofs")
    if isinstance(live_proof_items, list):
        for index, proof in enumerate(live_proof_items):
            if isinstance(proof, dict):
                _validate_production_loop_proof(index, proof, issues)
            else:
                issues.append({"code": "layer3_gy_live_proof_not_object", "index": str(index)})
    else:
        issues.append({"code": "layer3_gy_live_proofs_not_list"})
    _validate_graded_outcome_report(live_graded_report, issues)
    validate_outcome_run(live_outcome_run, live_outcome_replay, issues)
    if corrupt_field_drift_check:
        corrupt_issues: list[dict[str, str]] = []
        corrupted = json.loads(json.dumps(live_outcome_run))
        corrupted["search_exit_contract"]["terminal_state"]["reason"] = "corrupt-field-drift-check"
        validate_outcome_run(corrupted, live_outcome_replay, corrupt_issues)
        if any(
            issue.get("code") == "layer3_gy_outcome_replay_output_drift" for issue in corrupt_issues
        ):
            issues.append({"code": "layer3_gy_graded_outcome_corrupt_field_drift_detected"})
        else:
            issues.append({"code": "layer3_gy_graded_outcome_corrupt_field_drift_not_detected"})
    final_payloads = _freeze_final_loop_family(live_payloads)
    if write:
        for relative_path, payload in final_payloads.items():
            output_path = repo_root / relative_path
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(serialize_loop_artifact(payload))
    else:
        _compare_j_current_outputs(
            committed={
                PROOFS_PATH: proofs,
                GRADED_OUTCOME_PATH: graded_report,
                OUTCOME_RUN_PATH: outcome_run,
                OUTCOME_REPLAY_PATH: outcome_replay,
            },
            fresh=live_payloads,
            repo_root=repo_root,
            issues=issues,
        )

    from tools.quality.validation import check_layer3_gy_generated_public_lifecycle_audit

    lifecycle_report = (
        check_layer3_gy_generated_public_lifecycle_audit.validate_gy_lifecycle_registry(repo_root)
    )
    issues.extend(lifecycle_report["issues"])

    return {
        "status": "pass" if not issues else "fail",
        "issues": issues,
        "checked_artifacts": [
            MANIFEST_PATH,
            PROOFS_PATH,
            GRADED_OUTCOME_PATH,
            OUTCOME_RUN_PATH,
            OUTCOME_REPLAY_PATH,
            BENCHMARK_PATH,
        ],
        "family_id": FAMILY_ID,
        "source_family_id": SOURCE_FAMILY_ID,
        "write": write,
    }


class LoopFamilyCustodyError(ValueError):
    """Refuse an unbound, unreadable or changed canonical loop population."""


class CanonicalLoopRequest(BaseModel):
    """Declare one existing producer invocation, including its catalog scope."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    fixture_id: str = Field(min_length=1)
    catalog_mode: Literal["slice0_fixture", "production"]

    def identity(self) -> str:
        """Return the identity of the complete invocation declaration."""
        return (
            "sha256:"
            + hashlib.sha256(serialize_loop_artifact(self.model_dump(mode="json"))).hexdigest()
        )

    def http_request_id(self) -> str:
        """Return the existing real route request id."""
        return f"gy-loop-{self.catalog_mode}-{_slug(self.fixture_id)}"

    def http_body(self, snapshot_ref: ArtifactRef, root_ref: ArtifactRef) -> dict[str, Any]:
        """Return the complete existing request body with its actual CAS input."""
        body: dict[str, Any] = {
            "data_source": {"data_snapshot_ref": snapshot_ref.model_dump(mode="json")},
            "params": {"slice0_fixture_id": self.fixture_id},
        }
        if self.catalog_mode == "production":
            body["production_case_intake_ref"] = root_ref.model_dump(mode="json")
        return body


def canonical_loop_requests() -> tuple[CanonicalLoopRequest, ...]:
    """Return the single source of the existing complete producer population."""
    return (
        CanonicalLoopRequest(
            fixture_id="ua_msme_credit_worldbank_measurement",
            catalog_mode="slice0_fixture",
        ),
        CanonicalLoopRequest(
            fixture_id="tourism_local_development_ceiling_probe",
            catalog_mode="slice0_fixture",
        ),
        CanonicalLoopRequest(
            fixture_id="ua_msme_credit_worldbank_measurement",
            catalog_mode="production",
        ),
    )


def serialize_loop_artifact(payload: object) -> bytes:
    """Serialize the exact bytes shared by canonical writing and GX overlays."""
    return (
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n"
    ).encode("utf-8")


_LIVE_LOOP_ISSUER = object()


def _nonempty_ring2_models(value: object) -> list[BaseModel]:
    """Derive the protected quantity from actual model declarations recursively."""
    found: list[BaseModel] = []
    if isinstance(value, BaseModel):
        if any(
            getattr(value, name) not in (None, [], {})
            for name in getattr(type(value), "ring2_fields", frozenset())
        ):
            found.append(value)
        for name in type(value).model_fields:
            found.extend(_nonempty_ring2_models(getattr(value, name)))
    elif isinstance(value, dict):
        for item in value.values():
            found.extend(_nonempty_ring2_models(item))
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            found.extend(_nonempty_ring2_models(item))
    return found


class _VerifiedWorkspaceExitReadback:
    """Keep the actual execution and reader reconstruction bound to identical bytes."""

    def __init__(
        self, actual: BaseModel, decoded: BaseModel, raw: dict[str, Any], *, issuer: object
    ) -> None:
        if issuer is not _LIVE_LOOP_ISSUER:
            raise LoopFamilyCustodyError("live_loop_exit_readback_not_verified")
        self.__actual = actual
        self.__decoded = decoded
        self.__payload = serialize_loop_artifact(raw)
        self._require_contract(raw)

    def _require_contract(self, raw: dict[str, Any]) -> None:
        if any(
            payload != self.__payload
            for payload in (
                serialize_loop_artifact(raw),
                serialize_loop_artifact(self.__actual.model_dump(mode="json")),
                serialize_loop_artifact(self.__decoded.model_dump(mode="json")),
            )
        ):
            raise LoopFamilyCustodyError("live_loop_verified_exit_changed")

    def _checked_schema_version(self) -> str:
        from polisyos.runtime.quality.workspace.loop import workspace_exit_schema_version

        self._require_contract(json.loads(self.__payload))
        return workspace_exit_schema_version(self.__decoded)


class _LiveLoopExitCapture:
    """Observe real owner calls; caller-created models cannot mint readback custody."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self.__envelopes: list[tuple[BaseModel, bytes]] = []
        self.__contract: tuple[BaseModel, bytes, str] | None = None

    def observe_envelope(self, loop: Any, envelope: BaseModel) -> None:
        from polisyos.pdc import ArtifactEnvelope

        if loop._artifact_store is not self.store or type(envelope) is not ArtifactEnvelope:
            raise LoopFamilyCustodyError("live_loop_verifier_execution_owner_mismatch")
        self.__envelopes.append(
            (envelope, serialize_loop_artifact(envelope.model_dump(mode="json")))
        )

    def observe_contract(self, contract: BaseModel, job_id: str) -> None:
        from polisyos.runtime.quality.workspace.loop import WorkspaceSearchExitContract

        if self.__contract is not None or type(contract) is not WorkspaceSearchExitContract:
            raise LoopFamilyCustodyError("live_loop_contract_execution_not_unique")
        self.__contract = (
            contract,
            serialize_loop_artifact(contract.model_dump(mode="json")),
            job_id,
        )

    def verify(self, raw: dict[str, Any], job_id: str) -> _VerifiedWorkspaceExitReadback:
        from polisyos.runtime.quality.workspace.loop import WorkspaceSearchExitContract

        if self.__contract is None:
            raise LoopFamilyCustodyError("live_loop_actual_contract_execution_unobserved")
        actual, snapshot, observed_job = self.__contract
        if (
            observed_job != job_id
            or serialize_loop_artifact(raw) != snapshot
            or serialize_loop_artifact(actual.model_dump(mode="json")) != snapshot
        ):
            raise LoopFamilyCustodyError("live_loop_actual_contract_execution_drift")
        for envelope, before in self.__envelopes:
            if serialize_loop_artifact(envelope.model_dump(mode="json")) != before:
                raise LoopFamilyCustodyError("live_loop_observed_verifier_object_changed")
        # Substituting a protected parent must never conceal an unobserved
        # protected child, including a nested promotion-result field.
        for protected in _nonempty_ring2_models(actual):
            if not any(protected is envelope for envelope, _ in self.__envelopes):
                raise LoopFamilyCustodyError("live_loop_ring2_verifier_object_unobserved")

        def restore(value: object) -> object:
            if isinstance(value, dict):
                encoded = serialize_loop_artifact(value)
                for envelope, before in self.__envelopes:
                    if encoded == before:
                        return envelope
                return {key: restore(item) for key, item in value.items()}
            if isinstance(value, list):
                return [restore(item) for item in value]
            return value

        # This is a reader: it receives no writer role and cannot mint authority.
        decoded = WorkspaceSearchExitContract.model_validate(restore(json.loads(snapshot)))
        if serialize_loop_artifact(decoded.model_dump(mode="json")) != snapshot:
            raise LoopFamilyCustodyError("live_loop_exit_reader_roundtrip_drift")
        return _VerifiedWorkspaceExitReadback(actual, decoded, raw, issuer=_LIVE_LOOP_ISSUER)


class _VerifiedLoopObservation(dict):
    """Outward JSON view backed by a whole immutable, store-verified snapshot."""

    def __init__(
        self,
        observation: dict[str, Any],
        request: CanonicalLoopRequest,
        custody: dict[str, Any],
        *,
        exit_readback: _VerifiedWorkspaceExitReadback,
        issuer: object,
    ) -> None:
        if issuer is not _LIVE_LOOP_ISSUER:
            raise LoopFamilyCustodyError("live_loop_observation_verifier_not_consulted")
        self.__payload = serialize_loop_artifact(observation)
        self.__request = serialize_loop_artifact(request.model_dump(mode="json"))
        self.__custody = serialize_loop_artifact(custody)
        self.__exit_readback = exit_readback
        exit_readback._require_contract(observation["search_exit_contract"])
        super().__init__(json.loads(self.__payload))

    def _checked_custody(self) -> dict[str, Any]:
        self.__exit_readback._require_contract(json.loads(self.__payload)["search_exit_contract"])
        return json.loads(self.__custody)

    def _checked_snapshot(self) -> tuple[CanonicalLoopRequest, dict[str, Any]]:
        if serialize_loop_artifact(self) != self.__payload:
            raise LoopFamilyCustodyError("live_loop_observation_changed_after_verification")
        frozen = json.loads(self.__payload)
        self.__exit_readback._require_contract(frozen["search_exit_contract"])
        return CanonicalLoopRequest.model_validate_json(self.__request), frozen

    def _checked_exit_readback(self) -> _VerifiedWorkspaceExitReadback:
        self.__exit_readback._require_contract(json.loads(self.__payload)["search_exit_contract"])
        return self.__exit_readback


def _pre_gx_family_bytes(payloads: dict[str, dict[str, Any]]) -> bytes:
    # Deserialize once to a plain immutable-byte-derived snapshot. Independent
    # current GX admission owns exactly these two self-referential fields.
    frozen = json.loads(serialize_loop_artifact(payloads))
    outcome = frozen[OUTCOME_RUN_PATH]
    if not isinstance(outcome, dict):
        raise LoopFamilyCustodyError("live_loop_outcome_member_not_object")
    outcome.pop("gx_validator_status", None)
    outcome.pop("gx_validation", None)
    return serialize_loop_artifact(frozen)


_RECORDED_PRODUCTION_ISSUER = object()


class _VerifiedRecordedProductionRefusalReadback:
    """Bind this invocation's complete rederived refusal family, never live authority."""

    def __init__(
        self,
        payloads: dict[str, Any],
        semantics: dict[str, Any],
        typed: BaseModel,
        *,
        issuer: object,
    ) -> None:
        if issuer is not _RECORDED_PRODUCTION_ISSUER:
            raise LoopFamilyCustodyError("production_recorded_recomputation_not_consulted")
        from polisyos.pdc import RefusedWorkspaceContract
        from polisyos.runtime.quality.workspace.loop import RefusedWorkspaceSearchLedger

        if (
            type(typed.workspace_contract) is not RefusedWorkspaceContract
            or type(typed.search_ledger) is not RefusedWorkspaceSearchLedger
            or typed.terminal_state.kind != "a_spec_gap"
            or _nonempty_ring2_models(typed)
        ):
            raise LoopFamilyCustodyError("production_recorded_capsule_requires_unprotected_refusal")
        self.__typed = typed
        self.__family = _pre_gx_family_bytes(payloads)
        self.__semantics = _pre_gx_family_bytes(semantics)
        self.__contract = serialize_loop_artifact(
            payloads[OUTCOME_RUN_PATH]["search_exit_contract"]
        )
        self.__paired_to_current = False
        self._require_contract(json.loads(self.__contract))

    def _require_contract(self, raw: dict[str, Any]) -> None:
        if (
            serialize_loop_artifact(raw) != self.__contract
            or serialize_loop_artifact(self.__typed.model_dump(mode="json")) != self.__contract
        ):
            raise LoopFamilyCustodyError("production_recorded_refusal_changed")

    def _require_family(self, raw: dict[str, Any]) -> None:
        if not self.__paired_to_current:
            raise LoopFamilyCustodyError("production_recorded_current_comparison_not_consulted")
        if _pre_gx_family_bytes(raw) != self.__family:
            raise LoopFamilyCustodyError("production_recorded_whole_family_changed")
        self._require_contract(raw[OUTCOME_RUN_PATH]["search_exit_contract"])

    def _compare_to_current(
        self,
        current: _VerifiedRecordedProductionRefusalReadback,
        live: _GXCheckedLoopFamily,
    ) -> list[dict[str, str]]:
        if type(current) is not type(self) or type(live) is not _GXCheckedLoopFamily:
            raise LoopFamilyCustodyError("production_recorded_current_family_unverified")
        actual = live._frozen_final_output()
        if current.__family != _pre_gx_family_bytes(actual):
            raise LoopFamilyCustodyError("production_recorded_current_family_mismatch")
        live._checked_exit_readback()._require_contract(
            actual[OUTCOME_RUN_PATH]["search_exit_contract"]
        )
        issues: list[dict[str, str]] = []
        _compare_current_loop_outputs(
            json.loads(self.__semantics), json.loads(current.__semantics), issues
        )
        if not issues:
            self.__paired_to_current = True
        return issues


class _RecordedProductionRecomputation:
    """Observe exactly the current source/S1/replay owners needed by recorded admission."""

    def __init__(self, payloads: dict[str, Any], repo_root: Path, catalog: Any) -> None:
        self.__raw = serialize_loop_artifact(payloads)
        self.__root = repo_root.resolve()
        self.__catalog = catalog
        self.__sources: list[bytes] = []
        self.__s1: list[tuple[bytes, bytes]] = []
        self.__admissions: list[tuple[dict[str, Any], bytes]] = []
        self.__replays: list[tuple[object, bytes, bytes]] = []
        self.__completed = False

    @contextlib.contextmanager
    def observe(self) -> Iterator[None]:
        from polisyos.runtime.quality import authority
        from polisyos.runtime.quality.workspace import loop

        source = loop._verify_production_case_intake
        compose = loop.compose_graded_outcome
        admission = loop._compose_production_case_admission
        replay = authority.build_outcome_replay_proof

        def observe_source(intake: Any, *, repo_root: Path | None = None) -> None:
            source(intake, repo_root=repo_root)
            actual_root = loop._repo_root() if repo_root is None else repo_root.resolve()
            if actual_root != self.__root:
                raise LoopFamilyCustodyError("production_recorded_source_owner_root_mismatch")
            self.__sources.append(serialize_loop_artifact(intake.model_dump(mode="json")))

        def observe_s1(value: Any) -> Any:
            result = compose(value)
            self.__s1.append(
                (
                    serialize_loop_artifact(value.model_dump(mode="json")),
                    serialize_loop_artifact(result.model_dump(mode="json")),
                )
            )
            return result

        def observe_admission(**kwargs: Any) -> Any:
            result = admission(**kwargs)
            if kwargs["catalog"] is not self.__catalog:
                raise LoopFamilyCustodyError("production_recorded_catalog_owner_mismatch")
            self.__admissions.append(
                (
                    {
                        "request_ref": kwargs["request_ref"],
                        "intake": kwargs["intake"].model_dump(mode="json"),
                    },
                    serialize_loop_artifact(result.model_dump(mode="json")),
                )
            )
            return result

        def observe_replay(**kwargs: Any) -> Any:
            # The projected replay has no store. Only the replay over the
            # restored CAS can witness the original producer's execution.
            store = kwargs.get("artifact_store")
            if store is None:
                return replay(**kwargs)
            arguments = serialize_loop_artifact(
                {key: value for key, value in kwargs.items() if key != "artifact_store"}
            )
            result = replay(**kwargs)
            self.__replays.append(
                (store, arguments, serialize_loop_artifact(result.model_dump(mode="json")))
            )
            return result

        with ExitStack() as stack:
            for target, name, wrapper in (
                (loop, "_verify_production_case_intake", observe_source),
                (loop, "compose_graded_outcome", observe_s1),
                (loop, "_compose_production_case_admission", observe_admission),
                (authority, "build_outcome_replay_proof", observe_replay),
            ):
                stack.enter_context(patch.object(target, name, new=wrapper))
            yield
        self.__completed = True

    def finish(
        self,
        semantics: dict[str, Any],
        context: dict[str, Any],
    ) -> _VerifiedRecordedProductionRefusalReadback:
        if not self.__completed:
            raise LoopFamilyCustodyError("production_recorded_execution_not_completed")
        payloads = json.loads(self.__raw)
        outcome = payloads[OUTCOME_RUN_PATH]
        proof = outcome["production_loop_run_proof"]
        raw_admission = context["raw_admission"]
        expected_pairs = [
            (serialize_loop_artifact(value), serialize_loop_artifact(decision))
            for value, decision in zip(
                raw_admission["graded_inputs"], raw_admission["graded_decisions"], strict=True
            )
        ]
        if (
            not expected_pairs
            or self.__s1 != expected_pairs
            or not self.__admissions
            or any(raw != serialize_loop_artifact(raw_admission) for _, raw in self.__admissions)
            or not self.__sources
            or any(
                entry["request_ref"] != outcome["recorded_production_evidence"]["request_ref"]
                or serialize_loop_artifact(entry["intake"]) not in self.__sources
                for entry, _ in self.__admissions
            )
        ):
            raise LoopFamilyCustodyError(
                "production_recorded_source_s1_execution_missing_or_drifted"
            )
        from polisyos.core.canon import from_canonical_bytes

        store = context["store"]
        if (
            type(store) is not _RecordedProductionCAS
            or len(self.__replays) != 1
            or self.__replays[0][0] is not store
        ):
            raise LoopFamilyCustodyError("production_recorded_replay_store_mismatch")
        _, observed, output = self.__replays[0]
        recorded = payloads[OUTCOME_REPLAY_PATH]
        expected = {
            "case_id": recorded["case_id"],
            "input_payloads": {
                ref: from_canonical_bytes(store.get_bytes(ref)) for ref in proof["input_artifacts"]
            },
            "search_exit_contract": outcome["search_exit_contract"],
            "output_cas_refs": [
                ref for ref in proof["output_cas_refs"] if ref != proof["output_replay_proof_ref"]
            ],
            "schema_version": recorded["replay_proof"]["schema_version"],
            "expected_run_id": proof["run_id"],
            "expected_job_id": proof["job_id"],
        }
        if observed != serialize_loop_artifact(expected) or output != serialize_loop_artifact(
            context["typed_replay"].model_dump(mode="json")
        ):
            raise LoopFamilyCustodyError("production_recorded_replay_execution_missing_or_drifted")
        return _VerifiedRecordedProductionRefusalReadback(
            payloads, semantics, context["typed"], issuer=_RECORDED_PRODUCTION_ISSUER
        )


def _j_family_semantics(
    *,
    payloads: dict[str, Any],
    repo_root: Path,
    catalog: Any,
) -> tuple[
    dict[str, Any], dict[str, str], dict[bytes, Any], _VerifiedRecordedProductionRefusalReadback
]:
    # Reconstruct one frozen whole input before delegated actual recomputation;
    # no caller mutation can replace the family whose capsule is minted.
    frozen = json.loads(serialize_loop_artifact(payloads))
    execution = _RecordedProductionRecomputation(frozen, repo_root, catalog)
    with execution.observe():
        frame, references, values, context = _recompute_j_family_semantics(
            payloads=frozen, repo_root=repo_root, catalog=catalog
        )
    return frame, references, values, execution.finish(frame, context)


class _VerifiedLoopFamily(dict):
    """Complete producer projection bound to admitted invocation observations."""

    def __init__(
        self,
        payloads: dict[str, dict[str, Any]],
        *,
        exit_readback: _VerifiedWorkspaceExitReadback | _VerifiedRecordedProductionRefusalReadback,
        issuer: object,
    ) -> None:
        if issuer is not _LIVE_LOOP_ISSUER:
            raise LoopFamilyCustodyError("live_loop_family_producer_not_consulted")
        if type(exit_readback) is _VerifiedRecordedProductionRefusalReadback:
            exit_readback._require_family(payloads)
        self.__payload = _pre_gx_family_bytes(payloads)
        self.__exit_readback = exit_readback
        exit_readback._require_contract(payloads[OUTCOME_RUN_PATH]["search_exit_contract"])
        super().__init__(json.loads(serialize_loop_artifact(payloads)))

    def _checked_snapshot(self) -> dict[str, dict[str, Any]]:
        if _pre_gx_family_bytes(self) != self.__payload:
            raise LoopFamilyCustodyError("live_loop_family_changed_after_verification")
        frozen = json.loads(self.__payload)
        self.__exit_readback._require_contract(frozen[OUTCOME_RUN_PATH]["search_exit_contract"])
        return frozen

    def _checked_exit_readback(
        self,
    ) -> _VerifiedWorkspaceExitReadback | _VerifiedRecordedProductionRefusalReadback:
        self.__exit_readback._require_contract(
            json.loads(self.__payload)[OUTCOME_RUN_PATH]["search_exit_contract"]
        )
        return self.__exit_readback


def _read_actual_cas(store: Any, ref: str | ArtifactRef) -> tuple[bytes, Any, Any]:
    from polisyos.core.canon import from_canonical_bytes

    artifact_id = ref if isinstance(ref, str) else str(ref.artifact_id)
    raw = store.get_bytes(ref)
    manifest = store.get_manifest(ref)
    manifest_raw = store.get_manifest_bytes(ref)
    digest = hashlib.sha256(raw).hexdigest()
    if (
        artifact_id != f"sha256:{digest}"
        or str(manifest.artifact_id) != artifact_id
        or manifest.byte_size != len(raw)
        or manifest.integrity.sha256 != digest
    ):
        raise LoopFamilyCustodyError("observation_cas_identity_or_bytes_drift")
    # The manifest is read back as an actual object and actual bytes. It is not
    # replaced by a ref description or the arguments originally passed to put.
    if not manifest_raw:
        raise LoopFamilyCustodyError("observation_cas_manifest_absent")
    return raw, manifest, from_canonical_bytes(raw)


def _compare_actual_cas_payload(
    store: Any,
    ref: str | ArtifactRef,
    payload: object,
    *,
    kind: str,
    schema: str,
    schema_version: str = "1.0",
) -> tuple[Any, dict[str, Any]]:
    from polisyos.core.canon import CanonSpec, to_canonical_bytes

    raw, manifest, decoded = _read_actual_cas(store, ref)
    if (
        manifest.kind != kind
        or manifest.media_type != "application/json"
        or manifest.artifact_schema is None
        or manifest.artifact_schema.name != schema
        or manifest.artifact_schema.version != schema_version
        or manifest.canon is None
    ):
        raise LoopFamilyCustodyError("observation_cas_contract_identity_drift")
    spec = CanonSpec(**manifest.canon.model_dump())
    if raw != to_canonical_bytes(payload, spec):
        raise LoopFamilyCustodyError("observation_cas_payload_drift")
    return decoded, {
        "artifact_ref": str(manifest.artifact_id),
        "payload_sha256": f"sha256:{hashlib.sha256(raw).hexdigest()}",
        "byte_size": len(raw),
        "kind": manifest.kind,
        "schema": manifest.artifact_schema.model_dump(mode="json"),
    }


class _ProductionDefaultWitness:
    """Observe actual owner calls without replacing source, S1 or terminal semantics."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.frames: list[dict[str, Any]] = []
        self.active: list[dict[str, Any]] = []
        self.reading = 0

    def _event(self, kind: str) -> int:
        position = len(self.events)
        self.events.append(kind)
        return position

    def install(self, stack: ExitStack) -> None:
        from polisyos.runtime.quality.workspace import loop

        compose = loop._compose_production_case_admission
        resolve = loop.resolve_production_case_admission
        s1 = loop.compose_graded_outcome
        terminal = loop.select_search_terminal

        def observe_compose(**kwargs: Any) -> Any:
            frame: dict[str, Any] = {
                "phase": "readback" if self.reading else "emission",
                "begin_event": self._event("begin"),
                "measured": [],
                "s1_events": [],
            }
            self.active.append(frame)
            try:
                result = compose(**kwargs)
                frame["returned"] = result.model_dump(mode="json")
                frame["end_event"] = self._event("end")
                self.frames.append(frame)
                return result
            finally:
                self.active.pop()

        def observe_resolve(**kwargs: Any) -> Any:
            self.reading += 1
            try:
                return resolve(**kwargs)
            finally:
                self.reading -= 1

        def observe_s1(evidence: Any) -> Any:
            result = s1(evidence)
            if not self.active:
                raise LoopFamilyCustodyError("production_s1_outside_actual_admission_frame")
            frame = self.active[-1]
            frame["measured"].append(
                (evidence.model_dump(mode="json"), result.model_dump(mode="json"))
            )
            frame["s1_events"].append(
                {
                    "event": self._event("s1"),
                    "claim_id": evidence.claim_id,
                    "outcome": result.outcome,
                    "publication_effect": result.publication_effect,
                }
            )
            return result

        def observe_terminal(inputs: Any) -> Any:
            self._event("terminal")
            return terminal(inputs)

        stack.enter_context(
            patch.object(loop, "_compose_production_case_admission", observe_compose)
        )
        stack.enter_context(
            patch.object(loop, "resolve_production_case_admission", observe_resolve)
        )
        stack.enter_context(patch.object(loop, "compose_graded_outcome", observe_s1))
        stack.enter_context(patch.object(loop, "select_search_terminal", observe_terminal))

    def checked_snapshot(
        self, admission: Any, *, request_ref: str, admission_ref: str
    ) -> dict[str, Any]:
        if "terminal" not in self.events or self.active:
            raise LoopFamilyCustodyError("production_before_terminal_witness_incomplete")
        first = self.events.index("terminal")
        frames = [frame for frame in self.frames if frame["end_event"] < first]
        expected = list(
            zip(
                [item.model_dump(mode="json") for item in admission.graded_inputs],
                [item.model_dump(mode="json") for item in admission.graded_decisions],
                strict=True,
            )
        )
        if not expected or any(
            frame["measured"] != expected or frame["returned"] != admission.model_dump(mode="json")
            for frame in frames
        ):
            raise LoopFamilyCustodyError("production_actual_s1_execution_does_not_bind_admission")
        witness = {
            "schema_version": "policyos.gy.production_default_witness.v1",
            "request_ref": request_ref,
            "admission_ref": admission_ref,
            "claim_ids": list(admission.requested_constructs),
            "first_terminal_event": first,
            "frames": [
                {key: frame[key] for key in ("phase", "begin_event", "end_event", "s1_events")}
                for frame in frames
            ],
        }
        _validate_production_default_witness(
            witness, admission, request_ref=request_ref, admission_ref=admission_ref
        )
        return witness


def _validate_production_default_witness(
    witness: Any,
    admission: Any,
    *,
    request_ref: str,
    admission_ref: str,
) -> None:
    """Bind the complete persisted witness projection after actual admission replay."""
    keys = {
        "schema_version",
        "request_ref",
        "admission_ref",
        "claim_ids",
        "first_terminal_event",
        "frames",
    }
    if not isinstance(witness, dict) or set(witness) != keys:
        raise LoopFamilyCustodyError("production_default_witness_shape_invalid")
    if (
        witness["schema_version"] != "policyos.gy.production_default_witness.v1"
        or witness["request_ref"] != request_ref
        or witness["admission_ref"] != admission_ref
        or witness["claim_ids"] != list(admission.requested_constructs)
    ):
        raise LoopFamilyCustodyError("production_default_witness_input_identity_drift")
    frames = witness["frames"]
    if not isinstance(frames, list) or not frames:
        raise LoopFamilyCustodyError("production_default_witness_frames_missing")
    expected = [
        {
            "claim_id": item.claim_id,
            "outcome": item.outcome,
            "publication_effect": item.publication_effect,
        }
        for item in admission.graded_decisions
    ]
    cursor, phases = 0, []
    for frame in frames:
        if not isinstance(frame, dict) or set(frame) != {
            "phase",
            "begin_event",
            "end_event",
            "s1_events",
        }:
            raise LoopFamilyCustodyError("production_default_witness_frame_shape_invalid")
        phase = frame["phase"]
        if (
            phase not in {"emission", "readback"}
            or type(frame["begin_event"]) is not int
            or frame["begin_event"] != cursor
        ):
            raise LoopFamilyCustodyError("production_default_witness_phase_or_order_invalid")
        events = frame["s1_events"]
        if not isinstance(events, list) or len(events) != len(expected):
            raise LoopFamilyCustodyError("production_default_witness_claim_population_drift")
        for index, (event, wanted) in enumerate(zip(events, expected, strict=True), 1):
            if (
                not isinstance(event, dict)
                or type(event.get("event")) is not int
                or event != {"event": cursor + index, **wanted}
            ):
                raise LoopFamilyCustodyError("production_default_witness_s1_projection_drift")
        cursor += len(expected) + 1
        if type(frame["end_event"]) is not int or frame["end_event"] != cursor:
            raise LoopFamilyCustodyError("production_default_witness_frame_end_drift")
        cursor += 1
        phases.append(phase)
    if (
        set(phases) != {"emission", "readback"}
        or phases[0] != "emission"
        or phases[-1] != "readback"
        or type(witness["first_terminal_event"]) is not int
        or witness["first_terminal_event"] != cursor
    ):
        raise LoopFamilyCustodyError("production_default_witness_terminal_precedes_admission")


def _verify_live_loop_observation(
    observation: dict[str, Any],
    *,
    request: CanonicalLoopRequest,
    http_request: Any,
    root_ref: ArtifactRef,
    snapshot_ref: ArtifactRef,
    root_payload: dict[str, Any],
    service: Any,
    catalog_graph: Any,
    catalog_before: tuple[Any, ...],
    production_witness: _ProductionDefaultWitness | None = None,
    exit_capture: _LiveLoopExitCapture,
) -> _VerifiedLoopObservation:
    """Reconcile the actual request/job/CAS/replay before the store is closed."""
    from polisyos.core.artifacts import (
        input_ref_from_artifact_ref,
        validate_core_model_json_artifact,
    )
    from polisyos.core.contracts.control import WorkflowRunRequest
    from polisyos.core.contracts.fabric import DataSnapshot

    # isort: split
    from polisyos.runtime.quality.authority import (
        OutcomeReplayProof,
        ProductionLoopRunProof,
        build_outcome_replay_proof,
    )

    frozen = json.loads(serialize_loop_artifact(observation))
    proof = ProductionLoopRunProof.model_validate(frozen["proof"])
    replay = OutcomeReplayProof.model_validate(frozen["outcome_replay_proof"])
    if (
        proof.schema_version != "policyos.policy_design_case.layer3_gy_loop.v2"
        or replay.schema_version != "policyos.runtime.outcome_replay_proof.v2"
    ):
        raise LoopFamilyCustodyError("live_loop_selected_profile_schema_not_current")
    actual_request = WorkflowRunRequest.model_validate(http_request)
    expected_request = request.http_body(snapshot_ref, root_ref)
    if (
        serialize_loop_artifact(http_request) != serialize_loop_artifact(expected_request)
        or actual_request.params != expected_request["params"]
        or frozen["fixture_id"] != request.fixture_id
        or proof.http_request_id != request.http_request_id()
    ):
        raise LoopFamilyCustodyError("live_loop_request_identity_drift")
    job = service._control_store.get_job(proof.job_id)
    if job is None or job.state != "completed" or job.run_id != proof.run_id:
        raise LoopFamilyCustodyError("live_loop_durable_job_unavailable")
    transitions = service._control_store.list_job_state_transitions(proof.job_id)
    if (
        transitions != ["pending", "running", "completed"]
        or transitions != proof.control_store_state_transitions
    ):
        raise LoopFamilyCustodyError("live_loop_durable_transitions_drift")
    for projected, durable in (
        ("proof", "production_loop_run_proof"),
        ("search_exit_contract", "search_exit_contract"),
        ("outcome_replay_proof", "outcome_replay_proof"),
        ("artifacts_index", "artifacts_index"),
    ):
        if durable not in job.progress or serialize_loop_artifact(
            frozen[projected]
        ) != serialize_loop_artifact(job.progress[durable]):
            raise LoopFamilyCustodyError("live_loop_durable_payload_drift:" + durable)
    if catalog_graph._store._fetch_source_identities() != catalog_before:
        raise LoopFamilyCustodyError("live_loop_catalog_changed_during_run")
    store = service._artifact_store
    if not job.payload_ref:
        raise LoopFamilyCustodyError("live_loop_durable_request_missing")
    _, _, job_payload = _read_actual_cas(store, job.payload_ref)
    _compare_actual_cas_payload(
        store,
        job.payload_ref,
        job_payload,
        kind="runtime.control_job_payload.workflow_run",
        schema="polisyos.runtime.ControlJobPayload",
    )
    state = job_payload["state_payload"]
    selected_inputs = {"data_snapshot_ref": snapshot_ref}
    if request.catalog_mode == "production":
        selected_inputs["production_case_intake_ref"] = root_ref
    expected_inputs = {name: ref.model_dump(mode="json") for name, ref in selected_inputs.items()}
    if (
        state["run_id"] != proof.run_id
        or state["params"] != actual_request.params
        or serialize_loop_artifact(state["inputs"]) != serialize_loop_artifact(expected_inputs)
        or job_payload["checkpoint_policy"] != actual_request.checkpoint_policy
        or job.requested_execution_profile != actual_request.execution_profile
    ):
        raise LoopFamilyCustodyError("live_loop_actual_request_payload_drift")
    expected_input_refs = [str(ref.artifact_id) for ref in selected_inputs.values()]
    if proof.input_artifacts != expected_input_refs:
        raise LoopFamilyCustodyError("live_loop_actual_request_input_closure_drift")
    selected_snapshot = validate_core_model_json_artifact(DataSnapshot, store, snapshot_ref)
    if (
        snapshot_ref.manifest_profile_sha256 is None
        or root_ref.manifest_profile_sha256 is None
        or selected_snapshot.data_ref != root_ref
        or store.get_manifest(snapshot_ref).inputs
        != [input_ref_from_artifact_ref(root_ref, role="data_ref")]
    ):
        raise LoopFamilyCustodyError("live_loop_actual_snapshot_source_drift")
    _compare_actual_cas_payload(
        store,
        root_ref,
        root_payload,
        kind="gy.loop.proof.root",
        schema="polisyos.gy.loop.proof.root",
    )
    output_schema_version = "2.0" if request.catalog_mode == "production" else "1.0"
    checks = []
    contract, check = _compare_actual_cas_payload(
        store,
        proof.output_search_exit_contract_ref,
        frozen["search_exit_contract"],
        kind="pdc.gy.search_exit_contract",
        schema="polisyos.pdc.gy.SearchExitContract",
        schema_version=output_schema_version,
    )
    checks.append(check)
    _, check = _compare_actual_cas_payload(
        store,
        frozen["artifacts_index"]["search_ledger_ref"],
        frozen["search_exit_contract"]["search_ledger"],
        kind="pdc.gy.search_ledger",
        schema="polisyos.pdc.gy.SearchLedger",
        schema_version=output_schema_version,
    )
    checks.append(check)
    _, check = _compare_actual_cas_payload(
        store,
        frozen["proof_ref"],
        frozen["proof"],
        kind="pdc.gy.production_loop_run_proof",
        schema="polisyos.runtime.ProductionLoopRunProof",
        schema_version="2.0",
    )
    checks.append(check)
    if proof.output_replay_proof_ref is None:
        raise LoopFamilyCustodyError("live_loop_replay_ref_missing")
    _, check = _compare_actual_cas_payload(
        store,
        proof.output_replay_proof_ref,
        frozen["outcome_replay_proof"],
        kind="pdc.gy.outcome_replay_proof",
        schema="polisyos.runtime.OutcomeReplayProof",
        schema_version="2.0",
    )
    checks.append(check)
    if len(proof.input_artifacts) != len(set(proof.input_artifacts)):
        raise LoopFamilyCustodyError("live_loop_duplicate_input_identity")
    if len(proof.output_cas_refs) != len(set(proof.output_cas_refs)):
        raise LoopFamilyCustodyError("live_loop_duplicate_output_identity")
    inputs = {
        str(ref.artifact_id): _read_actual_cas(store, ref)[2] for ref in selected_inputs.values()
    }
    for ref in proof.output_cas_refs:
        _read_actual_cas(store, ref)
    expected_replay = build_outcome_replay_proof(
        case_id=replay.case_id,
        input_payloads=inputs,
        search_exit_contract=contract,
        output_cas_refs=[
            ref for ref in proof.output_cas_refs if ref != proof.output_replay_proof_ref
        ],
        artifact_store=store,
        expected_run_id=proof.run_id,
        expected_job_id=proof.job_id,
    )
    if expected_replay != replay:
        raise LoopFamilyCustodyError("live_loop_replay_recomputation_drift")
    readback_receipt = frozen.get("http_receipts", {}).get("readback")
    chain_issues = _selected_output_profile_chain_issues(
        contract,
        frozen["proof"],
        frozen["outcome_replay_proof"],
        readback_receipt if isinstance(readback_receipt, Mapping) else None,
        frozen.get("artifacts_index")
        if isinstance(frozen.get("artifacts_index"), Mapping)
        else None,
        artifact_store=store,
    )
    if chain_issues:
        raise LoopFamilyCustodyError(
            "live_loop_selected_profile_chain_invalid:" + json.dumps(chain_issues)
        )
    issues: list[dict[str, str]] = []
    _validate_production_loop_proof(0, frozen["proof"], issues)
    if issues:
        raise LoopFamilyCustodyError("live_loop_packet_verification_failed:" + json.dumps(issues))
    if exit_capture.store is not store:
        raise LoopFamilyCustodyError("live_loop_exit_capture_store_mismatch")
    exit_readback = exit_capture.verify(frozen["search_exit_contract"], proof.job_id)
    if exit_readback._checked_schema_version() != output_schema_version:
        raise LoopFamilyCustodyError("live_loop_output_schema_path_drift")
    production_admission = None
    if request.catalog_mode == "production":
        from polisyos.runtime.quality.workspace.loop import (
            PRODUCTION_CASE_ADMISSION_SCHEMA,
            resolve_production_case_admission,
        )

        members = [
            row
            for row in contract["artifact_envelopes"]
            if row["payload_schema_ref"] == PRODUCTION_CASE_ADMISSION_SCHEMA
        ]
        if len(members) != 1:
            raise LoopFamilyCustodyError("production_case_admission_population_missing")
        verified = resolve_production_case_admission(
            store=store,
            receipt_ref=members[0]["payload_ref"],
            request_ref=root_ref,
            catalog=catalog_graph,
        )
        production_admission = verified.model_dump(mode="json")
        if type(production_witness) is not _ProductionDefaultWitness:
            raise LoopFamilyCustodyError("production_default_has_no_actual_before_terminal_witness")
        frozen["production_default_witness"] = production_witness.checked_snapshot(
            verified,
            request_ref=str(root_ref.artifact_id),
            admission_ref=members[0]["payload_ref"],
        )
        if (
            contract["terminal_state"]["kind"] != "a_spec_gap"
            or contract["authority_boundary"] is not None
        ):
            raise LoopFamilyCustodyError("unestablished_production_admission_cannot_grant_credit")
    custody = {
        "production_admission": production_admission,
        "recorded_production_evidence": (
            _capture_j_recorded_evidence(
                observation=frozen,
                root_payload=root_payload,
                root_ref=root_ref,
                snapshot_ref=snapshot_ref,
                store=store,
            )
            if request.catalog_mode == "production"
            else None
        ),
        "request": request.model_dump(mode="json"),
        "request_identity": request.identity(),
        "http_request": actual_request.model_dump(mode="json"),
        "job_payload_ref": job.payload_ref,
        "checked_cas": checks,
        "catalog_before_and_after": [
            value.model_dump(mode="json") if hasattr(value, "model_dump") else value
            for value in catalog_before
        ],
    }
    return _VerifiedLoopObservation(
        frozen, request, custody, exit_readback=exit_readback, issuer=_LIVE_LOOP_ISSUER
    )


def _assemble_live_loop_family(
    observations: list[_VerifiedLoopObservation],
) -> _VerifiedLoopFamily:
    """Project the complete actual canonical population without re-executing it."""
    requests = canonical_loop_requests()
    expected = [request.identity() for request in requests]
    if not expected or len(expected) != len(set(expected)):
        raise LoopFamilyCustodyError("live_loop_canonical_request_population_invalid")
    by_identity: dict[str, dict[str, Any]] = {}
    exit_readbacks: dict[str, _VerifiedWorkspaceExitReadback] = {}
    verified_by_identity: dict[str, _VerifiedLoopObservation] = {}
    jobs: set[str] = set()
    for observation in observations:
        if type(observation) is not _VerifiedLoopObservation:
            raise LoopFamilyCustodyError("live_loop_observation_not_store_verified")
        request, frozen = observation._checked_snapshot()
        identity = request.identity()
        if identity in by_identity or frozen["proof"]["job_id"] in jobs:
            raise LoopFamilyCustodyError("live_loop_population_duplicate_identity")
        by_identity[identity] = frozen
        verified_by_identity[identity] = _VerifiedLoopObservation(
            frozen,
            request,
            observation._checked_custody(),
            exit_readback=observation._checked_exit_readback(),
            issuer=_LIVE_LOOP_ISSUER,
        )
        exit_readbacks[identity] = observation._checked_exit_readback()
        jobs.add(frozen["proof"]["job_id"])
    if set(by_identity) != set(expected):
        raise LoopFamilyCustodyError("live_loop_population_identity_set_drift")
    slice0_observations = [
        by_identity[request.identity()]
        for request in requests
        if request.catalog_mode == "slice0_fixture"
    ]
    production_observations = [
        verified_by_identity[request.identity()]
        for request in requests
        if request.catalog_mode == "production"
    ]
    # The current artifact contract has one outcome/replay object. Refuse an
    # expanded population instead of silently choosing one member.
    if not slice0_observations or len(production_observations) != 1:
        raise LoopFamilyCustodyError("live_loop_current_family_cardinality_unsupported")
    outcome_observation = production_observations[0]
    proofs = [observation["proof"] for observation in slice0_observations]
    outcome_run = _build_outcome_run(outcome_observation)
    outcome_replay = {
        "schema_version": "policyos.policy_design_case.layer3_gy.outcome_replay_artifact.v2",
        "owner": "team-runtime-quality",
        "proof_source": "production_http_route_recomputed",
        "case_id": "ua-msme-affordable-loans-2022",
        "replay_proof": outcome_observation["outcome_replay_proof"],
    }
    payloads = {
        PROOFS_PATH: {
            "schema_version": "policyos.policy_design_case.layer3_gy.production_loop_run_proofs.v1",
            "owner": "team-runtime-quality",
            "proof_source": "durable_worker_recomputed",
            "proofs": proofs,
        },
        GRADED_OUTCOME_PATH: _build_graded_outcome_report(production_observations),
        OUTCOME_RUN_PATH: outcome_run,
        OUTCOME_REPLAY_PATH: outcome_replay,
    }
    production_request = next(
        request for request in requests if request.catalog_mode == "production"
    )
    exit_readback = exit_readbacks[production_request.identity()]
    _validate_pre_gx_family_members(payloads, exit_readback=exit_readback)
    return _VerifiedLoopFamily(payloads, exit_readback=exit_readback, issuer=_LIVE_LOOP_ISSUER)


def _validate_pre_gx_family_members(
    payloads: dict[str, dict[str, Any]],
    *,
    exit_readback: _VerifiedWorkspaceExitReadback | _VerifiedRecordedProductionRefusalReadback,
) -> None:
    from polisyos.runtime.quality.authority import OutcomeReplayProof, ProductionLoopRunProof

    declared = declared_outputs()
    if len(declared) != len(set(declared)) or set(payloads) != set(declared):
        raise LoopFamilyCustodyError("live_loop_family_output_identity_set_drift")
    if any(not isinstance(value, dict) or not value for value in payloads.values()):
        raise LoopFamilyCustodyError("live_loop_family_unreadable_member")
    proofs = payloads[PROOFS_PATH]["proofs"]
    if not isinstance(proofs, list) or not proofs:
        raise LoopFamilyCustodyError("live_loop_family_empty_or_invalid_proofs")
    for proof in proofs:
        ProductionLoopRunProof.model_validate(proof)
    outcome, replay_artifact = payloads[OUTCOME_RUN_PATH], payloads[OUTCOME_REPLAY_PATH]
    ProductionLoopRunProof.model_validate(outcome["production_loop_run_proof"])
    exit_readback._require_contract(outcome["search_exit_contract"])
    OutcomeReplayProof.model_validate(replay_artifact["replay_proof"])
    issues: list[dict[str, str]] = []
    _validate_graded_outcome_report(payloads[GRADED_OUTCOME_PATH], issues)
    _validate_outcome_terminal_and_replay(outcome, replay_artifact, issues)
    if issues:
        raise LoopFamilyCustodyError("live_loop_family_member_invalid:" + json.dumps(issues))


def capture_admitted_output_family(
    payloads: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Return only the exact sealed basis; never reread the mutable caller after admission.

    Deserialized or caller-constructed packets have no live admission. Existing
    committed validation obtains the basis by rerunning the canonical producer.
    This validates the pre-GX basis only; current GX admission remains separate.
    """
    if type(payloads) not in {_VerifiedLoopFamily, _GXCheckedLoopFamily}:
        raise LoopFamilyCustodyError("live_loop_family_not_canonical_producer_verified")
    frozen = payloads._checked_snapshot()
    _validate_pre_gx_family_members(frozen, exit_readback=payloads._checked_exit_readback())
    return frozen


def validate_pre_gx_output_family(
    payloads: dict[str, dict[str, Any]],
    issues: list[dict[str, str]],
) -> None:
    """Report a refused live basis without minting admission for caller-authored JSON."""
    try:
        capture_admitted_output_family(payloads)
    except (ValueError, TypeError, KeyError) as error:
        issues.append({"code": "layer3_gy_pre_gx_family_custody_failed", "reason": str(error)})


_GX_EXECUTION_ISSUER = object()


def _loop_gx_caller_basis(repo_root: Path) -> dict[str, Any]:
    """Reconcile every current Python path and relevant literal call/reference."""
    import io
    import tokenize

    roots = ("src", "tools", "tests")
    paths = {path for root in roots for path in (repo_root / root).rglob("*.py")}
    independent = {
        Path(directory) / name
        for root in roots
        for directory, _, names in os.walk(repo_root / root)
        for name in names
        if name.endswith(".py")
    }
    if not paths or paths != independent:
        raise ValueError("loop_gx_caller_denominator_unresolved")
    functions = {
        "_assemble_live_loop_family",
        "_attach_post_gx_result",
        "_compose_production_case_admission",
        "_gx_child",
        "_run_durable_workspace_loop_observation",
        "_run_full_gx_on_new_artifacts",
        "_run_workspace_loop_fixture",
        "_run_workspace_production_case",
        "_verify_production_case_intake",
        "build_live_loop_artifacts",
        "compose_graded_outcome",
        "resolve_production_case_admission",
        "run_control_plane_fixture",
        "run_production_case",
        "select_search_terminal",
        "validate_layer3_gx_hardening",
        "validate_outcome_run",
    }
    owner_types = {"WorkspaceLoop"}
    references = []
    snapshots = {}
    ast_terminals, token_terminals = (set(), set())

    def scan(path: Path) -> None:
        relative = path.relative_to(repo_root).as_posix()
        raw = path.read_bytes()
        source = raw.decode("utf-8")
        source_lines = source.splitlines()
        snapshots[relative] = "sha256:" + hashlib.sha256(raw).hexdigest()
        tree = ast.parse(source, filename=relative)
        scopes: list[str] = []
        aliases: list[dict[str, str]] = [{}]

        def resolve(node: ast.AST | None) -> str:
            if isinstance(node, ast.Name):
                for table in reversed(aliases):
                    if node.id in table:
                        return table[node.id]
                return node.id
            if isinstance(node, ast.Attribute):
                return resolve(node.value) + "." + node.attr
            if isinstance(node, ast.Call):
                if (
                    isinstance(node.func, ast.Name)
                    and node.func.id == "getattr"
                    and (len(node.args) >= 2)
                ):
                    member = node.args[1]
                    if isinstance(member, ast.Constant) and isinstance(member.value, str):
                        return resolve(node.args[0]) + "." + member.value
                target = resolve(node.func)
                return target if target.rsplit(".", 1)[-1] in owner_types else "<returned>"
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
                choices = [resolve(node.left), resolve(node.right)]
                return next(
                    (item for item in choices if item.rsplit(".", 1)[-1] in owner_types), "<union>"
                )
            return "<dynamic>"

        def relevant(target: str) -> bool:
            return target.rsplit(".", 1)[-1] in functions or any(
                part in owner_types for part in target.split(".")
            )

        def record(node: ast.AST, target: str, role: str) -> None:
            references.append(
                {
                    "path": relative,
                    "function": ".".join(scopes),
                    "line": node.lineno,
                    "column": node.col_offset,
                    "target": target,
                    "role": role,
                    "star_keyword": isinstance(node, ast.Call)
                    and any(item.arg is None for item in node.keywords),
                }
            )

        class Walk(ast.NodeVisitor):
            def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
                for item in node.names:
                    aliases[-1][item.asname or item.name] = f"{node.module}.{item.name}"

            def visit_Import(self, node: ast.Import) -> None:
                for item in node.names:
                    aliases[-1][item.asname or item.name.split(".")[0]] = (
                        item.name if item.asname else item.name.split(".")[0]
                    )

            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                scopes.append(node.name)
                aliases.append({"self": node.name})
                self.generic_visit(node)
                aliases.pop()
                scopes.pop()

            def visit_FunctionDef(self, node: Any) -> None:
                scopes.append(node.name)
                aliases.append({})
                for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                    target = resolve(arg.annotation)
                    if relevant(target):
                        aliases[-1][arg.arg] = target
                self.generic_visit(node)
                aliases.pop()
                scopes.pop()

            def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
                self.visit_FunctionDef(node)

            def visit_Assign(self, node: ast.Assign) -> None:
                self.generic_visit(node)
                target = resolve(node.value)
                if relevant(target):
                    for item in node.targets:
                        if isinstance(item, ast.Name):
                            aliases[-1][item.id] = target

            def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
                self.generic_visit(node)
                target = resolve(node.annotation) if node.annotation else resolve(node.value)
                if isinstance(node.target, ast.Name) and relevant(target):
                    aliases[-1][node.target.id] = target

            def visit_Call(self, node: ast.Call) -> None:
                target = resolve(node.func)
                if relevant(target):
                    record(node, target, "call")
                self.generic_visit(node)

            def visit_Name(self, node: ast.Name) -> None:
                if node.id in functions | owner_types:
                    ast_terminals.add((relative, node.lineno, node.col_offset, node.id))
                if isinstance(node.ctx, ast.Load) and relevant(resolve(node)):
                    record(node, resolve(node), "reference")

            def visit_Attribute(self, node: ast.Attribute) -> None:
                if node.attr in functions | owner_types:
                    ast_terminals.add(
                        (relative, node.end_lineno, node.end_col_offset - len(node.attr), node.attr)
                    )
                if isinstance(node.ctx, ast.Load) and relevant(resolve(node)):
                    record(node, resolve(node), "reference")
                self.generic_visit(node)

        Walk().visit(tree)
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.NAME and token.string in functions | owner_types:
                token_terminals.add((relative, *token.start, token.string))
        for node in ast.walk(tree):
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.name in functions | owner_types
            ):
                line = source_lines[node.lineno - 1]
                start = line.index(node.name, node.col_offset)
                ast_terminals.add((relative, node.lineno, start, node.name))
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = (
                    set((node.module or "").split("."))
                    if isinstance(node, ast.ImportFrom)
                    else set()
                )
                for item in node.names:
                    names.update(item.name.split("."))
                    if item.asname:
                        names.add(item.asname)
                if names.intersection(functions | owner_types):
                    lines = source_lines[node.lineno - 1 : node.end_lineno]
                    lines[0] = lines[0][node.col_offset :]
                    lines[-1] = lines[-1][
                        : node.end_col_offset - (node.col_offset if len(lines) == 1 else 0)
                    ]
                    for token in tokenize.generate_tokens(io.StringIO("\n".join(lines)).readline):
                        if token.type == tokenize.NAME and token.string in functions | owner_types:
                            ast_terminals.add(
                                (
                                    relative,
                                    node.lineno + token.start[0] - 1,
                                    token.start[1]
                                    + (node.col_offset if token.start[0] == 1 else 0),
                                    token.string,
                                )
                            )

    for path in sorted(paths):
        scan(path)
    if ast_terminals != token_terminals:
        raise ValueError(
            "loop_gx_literal_identity_reconciliation_failed:"
            + repr(
                {
                    "only_ast": sorted(ast_terminals - token_terminals),
                    "only_token": sorted(token_terminals - ast_terminals),
                }
            )
        )
    changed = [
        relative
        for relative, value in snapshots.items()
        if "sha256:" + hashlib.sha256((repo_root / relative).read_bytes()).hexdigest() != value
    ]
    reread = {path for root in roots for path in (repo_root / root).rglob("*.py")}
    if changed or reread != paths:
        raise ValueError("loop_gx_caller_source_changed")
    return {
        "source_denominator": {
            "roots": list(roots),
            "file_type": "all current .py",
            "rglob": len(paths),
            "os_walk": len(independent),
        },
        "literal_identity_reconciliation": {
            "ast": len(ast_terminals),
            "tokenize": len(token_terminals),
        },
        "source_basis_hash": "sha256:"
        + hashlib.sha256(json.dumps(snapshots, sort_keys=True).encode()).hexdigest(),
        "references": sorted(
            references, key=lambda row: (row["path"], row["line"], row["column"], row["role"])
        ),
        "source_changed": [],
        "source_hashes": snapshots,
    }


_LOOP_GX_PREDECESSOR_REVISION = "e2cf7f10f2853b7561034b8e0ba699e6bacd32ba"
_LOOP_GX_OWNER_PATH = "tools/quality/validation/check_layer3_gy_loop_artifacts.py"


def _j_production_default_strangle(
    root: Path,
    parent_receipt: dict[str, Any],
    inputs: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Project this invocation's verified original-demand witness and shared source fence."""
    worker = "src/polisyos/runtime/http/services/control/workspace_loop_transition.py"
    runtime = "src/polisyos/runtime/quality/workspace/loop.py"
    rows = parent_receipt["remaining_callers"]
    expected = (
        (
            worker,
            "ControlPlaneWorkspaceLoopTransitionMixin._execute_workspace_loop_workflow",
            "_run_workspace_production_case",
        ),
        (
            worker,
            "ControlPlaneWorkspaceLoopTransitionMixin._run_workspace_production_case",
            "run_production_case",
        ),
        (runtime, "WorkspaceLoop.run_production_case", "_compose_production_case_admission"),
        (runtime, "WorkspaceLoop.run_production_case", "resolve_production_case_admission"),
        (runtime, "WorkspaceLoop.run_production_case", "select_search_terminal"),
        (runtime, "_compose_production_case_admission", "_verify_production_case_intake"),
        (runtime, "_compose_production_case_admission", "compose_graded_outcome"),
    )
    issues = []
    for path, function, target in expected:
        if not any(
            row["role"] == "call"
            and row["path"] == path
            and row["function"] == function
            and row["target"].rsplit(".", 1)[-1] == target
            for row in rows
        ):
            issues.append(
                {
                    "code": "production_default_owner_edge_missing",
                    "path": path,
                    "function": function,
                    "target": target,
                }
            )
    for row in rows:
        if (
            row["path"].startswith("src/")
            and row["target"].rsplit(".", 1)[-1] == "run_control_plane_fixture"
            and (row["path"], row["function"])
            != (worker, "ControlPlaneWorkspaceLoopTransitionMixin._run_workspace_loop_fixture")
        ):
            issues.append({"code": "unclassified_production_fixture_predecessor", **row})
    local = [
        row["target"].rsplit(".", 1)[-1]
        for row in rows
        if row["role"] == "call"
        and row["path"] == runtime
        and row["function"] == "WorkspaceLoop.run_production_case"
        and row["target"].rsplit(".", 1)[-1]
        in {
            "_compose_production_case_admission",
            "resolve_production_case_admission",
            "select_search_terminal",
        }
    ]
    if local != [
        "_compose_production_case_admission",
        "resolve_production_case_admission",
        "select_search_terminal",
    ]:
        issues.append({"code": "production_default_source_order_changed", "actual": local})
    if issues:
        raise LoopFamilyCustodyError(
            "production_default_not_strangled:" + json.dumps(issues, sort_keys=True)
        )
    outcome = inputs[OUTCOME_RUN_PATH]
    witness = outcome["production_default_witness"]
    # These bytes already passed the actual observation/private-family owner.
    # The complete witness remains in the outcome exactly once and is part of
    # the real pre-GX input; this receipt keeps only its bound reference.
    old = subprocess.check_output(
        [
            "git",
            "show",
            L_PREDECESSOR_REVISION + ":policy-engine/" + worker,
        ],
        cwd=root,
    )
    current = (root / worker).read_bytes()

    def predecessor_lines(raw: bytes) -> list[str]:
        source = raw.decode("utf-8")
        members = [
            node
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.FunctionDef) and node.name == "_execute_workspace_loop_workflow"
        ]
        if len(members) != 1:
            raise LoopFamilyCustodyError("production_predecessor_function_identity_unresolved")
        node = members[0]
        return source.splitlines()[node.lineno - 1 : node.end_lineno]

    left, right = predecessor_lines(old), predecessor_lines(current)
    removed = sum(
        line.startswith("-") and not line.startswith("---")
        for line in difflib.unified_diff(left, right)
    )
    independent = sum(
        i2 - i1
        for tag, i1, i2, _, _ in difflib.SequenceMatcher(None, left, right).get_opcodes()
        if tag in {"replace", "delete"}
    )
    if removed != independent or removed == 0:
        raise LoopFamilyCustodyError("production_fixture_default_deletion_not_reconciled")
    return {
        "schema_version": "policyos.gy.production_default_strangle.v1",
        "pattern_id": "P28",
        "predecessor_ref": worker
        + "@"
        + L_PREDECESSOR_REVISION
        + ":_execute_workspace_loop_workflow",
        "predecessor_source_sha256": "sha256:" + hashlib.sha256(old).hexdigest(),
        "replacement_ref": runtime + ":WorkspaceLoop.run_production_case",
        "disposition": "fenced_default_flipped",
        "default_before": "production_catalog_with_fixture_demand_and_benchmark_path",
        "default_after": "original_pinned_demand_to_actual_source_attempts_and_S1_before_terminal",
        "removed_loc": {"unified_diff": removed, "sequence_opcodes": independent},
        "caller_basis_ref": parent_receipt["caller_basis"]["source_basis_hash"],
        "remaining_callers_ref": "parent_gx_strangle.remaining_callers",
        "remaining_callers_disposition": "Complete shared source census retained once; explicit fixture route remains fenced from the canonical original-demand request.",
        "guard_ref": _LOOP_GX_OWNER_PATH + ":_j_production_default_strangle",
        "witness_ref": OUTCOME_RUN_PATH + "#/production_default_witness",
        "witness_sha256": _gx_digest(serialize_loop_artifact(witness)),
        "request_ref": witness["request_ref"],
        "admission_ref": witness["admission_ref"],
        "predicate_basis": "recomputed",
        "predicate_scope": "original-demand attempt and actual before-terminal S1 custody; no positive scientific admission or useful-design credit",
        "verified_by": [
            "tests/unit/runtime/quality/workspace/test_production_case_admission.py::test_production_attempts_original_requirements_through_s1_before_terminal",
            "tests/unit/runtime/quality/workspace/test_production_case_admission.py::test_production_p28_witness_observes_real_owner_before_terminal",
            "tests/unit/runtime/quality/workspace/test_production_case_admission.py::test_production_p28_witness_rejects_retained_decisions_without_actual_s1",
        ],
    }


def _loop_gx_fence_issues(basis: dict[str, Any]) -> list[dict[str, Any]]:
    """Fence this owner's former pre-output GX default; retain other GX owners."""
    issues = []
    local = [row for row in basis["references"] if row["path"] == _LOOP_GX_OWNER_PATH]
    for row in local:
        target = row["target"].rsplit(".", 1)[-1]
        if target == "validate_layer3_gx_hardening" and row["function"] != "_gx_child":
            issues.append({"code": "layer3_gy_pre_output_gx_reachable", **row})
    expected = (
        ("build_live_loop_artifacts", "_run_durable_workspace_loop_observation"),
        ("build_live_loop_artifacts", "_assemble_live_loop_family"),
        ("build_live_loop_artifacts", "_run_full_gx_on_new_artifacts"),
        ("build_live_loop_artifacts", "_attach_post_gx_result"),
        ("_gx_child", "validate_layer3_gx_hardening"),
    )
    for function, target in expected:
        if not any(
            row["role"] == "call"
            and row["function"] == function
            and row["target"].rsplit(".", 1)[-1] == target
            for row in local
        ):
            issues.append(
                {
                    "code": "layer3_gy_post_output_default_edge_missing",
                    "function": function,
                    "target": target,
                }
            )
    ordered = [
        row["target"].rsplit(".", 1)[-1]
        for row in local
        if row["role"] == "call"
        and row["function"] == "build_live_loop_artifacts"
        and row["target"].rsplit(".", 1)[-1] in {target for _, target in expected}
    ]
    if ordered != [
        target for function, target in expected if function == "build_live_loop_artifacts"
    ]:
        issues.append({"code": "layer3_gy_post_output_default_order_changed", "actual": ordered})
    return issues


class _LoopGXStrangleMeasurement:
    """Keep one complete caller snapshot private until the actual GX returns."""

    def __init__(self, root: Path) -> None:
        self.root = root
        basis = _loop_gx_caller_basis(root)
        self.hashes = basis.pop("source_hashes")
        issues = _loop_gx_fence_issues(basis)
        if issues:
            raise LoopFamilyCustodyError(
                "loop_gx_default_not_strangled:" + json.dumps(issues, sort_keys=True)
            )
        old = subprocess.check_output(
            [
                "git",
                "show",
                _LOOP_GX_PREDECESSOR_REVISION + ":policy-engine/" + _LOOP_GX_OWNER_PATH,
            ],
            cwd=root,
        )
        current = (root / _LOOP_GX_OWNER_PATH).read_bytes()

        def function_lines(raw: bytes) -> list[str]:
            source = raw.decode("utf-8")
            functions = [
                node
                for node in ast.parse(source).body
                if isinstance(node, ast.FunctionDef)
                and node.name == "_run_durable_workspace_loop_observation"
            ]
            if len(functions) != 1:
                raise LoopFamilyCustodyError("loop_gx_predecessor_function_identity_invalid")
            node = functions[0]
            return source.splitlines()[node.lineno - 1 : node.end_lineno]

        old_lines, new_lines = function_lines(old), function_lines(current)
        removed = sum(
            line.startswith("-") and not line.startswith("---")
            for line in difflib.unified_diff(old_lines, new_lines)
        )
        independent = sum(
            i2 - i1
            for tag, i1, i2, _, _ in difflib.SequenceMatcher(
                None, old_lines, new_lines
            ).get_opcodes()
            if tag in {"delete", "replace"}
        )
        if removed != independent or removed == 0:
            raise LoopFamilyCustodyError("loop_gx_predecessor_deletion_not_reconciled")
        self.receipt = {
            "schema_version": "policyos.layer3.gy.post_output_gx_strangle.v1",
            "pattern_id": "P28",
            "predecessor_ref": _LOOP_GX_OWNER_PATH
            + "@"
            + _LOOP_GX_PREDECESSOR_REVISION
            + ":_run_durable_workspace_loop_observation",
            "predecessor_source_sha256": "sha256:" + hashlib.sha256(old).hexdigest(),
            "replacement_ref": _LOOP_GX_OWNER_PATH + ":build_live_loop_artifacts",
            "disposition": "fenced_default_flipped",
            "default_before": "GX_on_prior_artifacts_before_durable_POST",
            "default_after": "complete_durable_request_family_then_actual_full_GX_then_checked_outcome",
            "guard_ref": _LOOP_GX_OWNER_PATH + ":_loop_gx_fence_issues",
            "removed_loc": {"unified_diff": removed, "sequence_opcodes": independent},
            "remaining_callers": basis.pop("references"),
            "caller_basis": basis,
            "remaining_callers_disposition": "All current references are enumerated. This owner's GX caller is the isolated post-output child; other GX owners and native controls retain their own semantics. The compatibility proof helper emits no checked current outcome.",
            "predicate_basis": "recomputed",
            "predicate_scope": "complete_current_source_default_fence; semantic_GX_execution_is_bound_separately",
            "verified_by": [
                "tests/repo_quality/architecture/test_layer3_gy_artifact_lifecycle.py::test_gy_l_full_gx_notices_unproven_positive_only_in_new_output",
                "tests/repo_quality/architecture/test_layer3_gy_artifact_lifecycle.py::test_gy_l_removed_post_output_execution_keeps_markers_but_turns_gate_red",
                "tests/repo_quality/architecture/test_layer3_gy_artifact_lifecycle.py::test_gy_l_asserted_pass_without_current_execution_is_refused",
            ],
            "guard_source_sha256": self.hashes[
                "tests/repo_quality/architecture/test_layer3_gy_artifact_lifecycle.py"
            ],
        }

    def checked_snapshot(self) -> dict[str, Any]:
        roots = ("src", "tools", "tests")
        current = {
            path.relative_to(self.root).as_posix()
            for part in roots
            for path in (self.root / part).rglob("*.py")
        }
        independent = {
            str((Path(directory) / name).relative_to(self.root))
            for part in roots
            for directory, _, names in os.walk(self.root / part)
            for name in names
            if name.endswith(".py")
        }
        if current != independent or current != set(self.hashes):
            raise LoopFamilyCustodyError("loop_gx_strangle_source_population_changed")
        if any(
            "sha256:" + hashlib.sha256((self.root / path).read_bytes()).hexdigest() != digest
            for path, digest in self.hashes.items()
        ):
            raise LoopFamilyCustodyError("loop_gx_strangle_source_bytes_changed")
        return json.loads(serialize_loop_artifact(self.receipt))


class PostOutputGXVerification(BaseModel):
    """Record the actual complete GX run over the newly emitted family."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["policyos.layer3.gy.post_output_gx_verification.v2"]
    proof_source: Literal["complete_gx_owner_on_fresh_output_family"]
    case_id: str = Field(min_length=1)
    verifier_ref: Literal[
        "tools.quality.validation.check_policy_design_case_layer3_gx_hardening:"
        "validate_layer3_gx_hardening"
    ]
    verifier_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    family_owner_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    input_projection_rule: Literal[
        "gy_outcome_v3_excludes_only_gx_validator_status_and_gx_validation_envelope"
    ]
    input_artifact_hashes: dict[str, str]
    complete_input_basis_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    materialized_source_namespace_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    complete_gx_artifact_denominator: int = Field(ge=1)
    complete_gx_python_denominator: int = Field(ge=1)
    status: Literal["pass", "fail", "expected_red"]
    finding_identities: list[str]
    report_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    strangle_receipt: dict[str, Any]


class _GXExecutionResult:
    """A result emitted by this invocation of the full verifier, not JSON admission."""

    def __init__(
        self,
        family: _VerifiedLoopFamily,
        basis: dict[str, dict[str, Any]],
        result: dict[str, Any],
        *,
        issuer: object,
    ) -> None:
        if issuer is not _GX_EXECUTION_ISSUER:
            raise LoopFamilyCustodyError("post_gx_execution_owner_not_consulted")
        self.__family = family
        self.__basis = serialize_loop_artifact(basis)
        self.__result = serialize_loop_artifact(result)

    def _checked_snapshot(self, family: _VerifiedLoopFamily) -> dict[str, Any]:
        if family is not self.__family:
            raise LoopFamilyCustodyError("post_gx_result_from_different_family_invocation")
        if serialize_loop_artifact(capture_admitted_output_family(family)) != self.__basis:
            raise LoopFamilyCustodyError("post_gx_family_changed_during_verification")
        return json.loads(self.__result)


class _GXCheckedOutcome(dict):
    """Carry actual same-process verification with the complete immutable paired replay."""

    def __init__(self, outcome: dict[str, Any], replay: dict[str, Any], *, issuer: object) -> None:
        if issuer is not _GX_EXECUTION_ISSUER:
            raise LoopFamilyCustodyError("post_gx_outcome_verifier_not_consulted")
        self.__outcome = serialize_loop_artifact(outcome)
        self.__replay = serialize_loop_artifact(replay)
        super().__init__(json.loads(self.__outcome))

    def _checked_snapshot(self, replay: dict[str, Any]) -> dict[str, Any]:
        if (
            serialize_loop_artifact(self) != self.__outcome
            or serialize_loop_artifact(replay) != self.__replay
        ):
            raise LoopFamilyCustodyError("post_gx_outcome_or_replay_changed_after_verification")
        return json.loads(self.__outcome)


class _GXCheckedLoopFamily(_VerifiedLoopFamily):
    """Freeze all final output bytes once, after actual full GX result admission."""

    def __init__(
        self,
        payloads: dict[str, dict[str, Any]],
        *,
        exit_readback: _VerifiedWorkspaceExitReadback | _VerifiedRecordedProductionRefusalReadback,
        issuer: object,
        comparison_packet: dict[str, Any] | None = None,
    ) -> None:
        if issuer is not _GX_EXECUTION_ISSUER:
            raise LoopFamilyCustodyError("post_gx_family_verifier_not_consulted")
        super().__init__(payloads, exit_readback=exit_readback, issuer=_LIVE_LOOP_ISSUER)
        self.__j_packet = serialize_loop_artifact(comparison_packet)
        self[OUTCOME_RUN_PATH] = _GXCheckedOutcome(
            self[OUTCOME_RUN_PATH],
            self[OUTCOME_REPLAY_PATH],
            issuer=issuer,
        )
        self.__final_payload = serialize_loop_artifact(self)

    def _j_checked_gx_packet(self) -> dict[str, Any]:
        self._frozen_final_output()
        packet = json.loads(self.__j_packet)
        if not isinstance(packet, dict):
            raise LoopFamilyCustodyError("production_gx_comparison_packet_unavailable")
        return packet

    def _frozen_final_output(self) -> dict[str, dict[str, Any]]:
        if serialize_loop_artifact(self) != self.__final_payload:
            raise LoopFamilyCustodyError("post_gx_final_family_changed_after_verification")
        return json.loads(self.__final_payload)


def _attach_post_gx_result(
    family: _VerifiedLoopFamily,
    result: _GXExecutionResult,
) -> _GXCheckedLoopFamily:
    if type(result) is not _GXExecutionResult:
        raise LoopFamilyCustodyError("post_gx_result_not_actual_owner_execution")
    packet = result._checked_snapshot(family)
    frozen = capture_admitted_output_family(family)
    raw_verification = packet.get("verification")
    if raw_verification is None:
        status, verification = "fail", None
    else:
        typed = PostOutputGXVerification.model_validate(raw_verification)
        expected_hashes = {
            path: _gx_digest(serialize_loop_artifact(payload))
            for path, payload in sorted(frozen.items())
        }
        if typed.input_artifact_hashes != expected_hashes:
            raise LoopFamilyCustodyError("post_gx_verified_new_family_hashes_differ")
        report = packet["report"]
        identities = sorted(
            {
                json.dumps(issue, sort_keys=True, separators=(",", ":"), allow_nan=False)
                for issue in report["issues"]
            }
        )
        if (
            typed.status != report["status"]
            or typed.case_id != report["case_id"]
            or typed.finding_identities != identities
        ):
            raise LoopFamilyCustodyError("post_gx_report_projection_drift")
        if typed.status == "pass" and identities:
            raise LoopFamilyCustodyError("post_gx_pass_with_findings")
        status, verification = typed.status, typed.model_dump(mode="json")
    frozen[OUTCOME_RUN_PATH]["gx_validator_status"] = status
    frozen[OUTCOME_RUN_PATH]["gx_validation"] = verification
    # Deciding command output is retained once. It contains every real finding
    # and custody reference, never a duplicate of the generated artifact bodies.
    print(
        "GY_POST_OUTPUT_GX "
        + json.dumps(
            {key: value for key, value in packet.items() if not key.startswith("_comparison_")},
            sort_keys=True,
            allow_nan=False,
        )
    )
    return _GXCheckedLoopFamily(
        frozen,
        exit_readback=family._checked_exit_readback(),
        issuer=_GX_EXECUTION_ISSUER,
        comparison_packet=packet,
    )


def _validate_gx_status_fields(outcome: dict[str, Any], issues: list[dict[str, str]]) -> None:
    if outcome.get("gx_validator_status") != "pass":
        issues.append(
            {
                "code": "layer3_gy_outcome_gx_not_passed",
                "path": OUTCOME_RUN_PATH,
                "actual": str(outcome.get("gx_validator_status")),
                "field_present": str("gx_validator_status" in outcome),
            }
        )
    raw = outcome.get("gx_validation")
    try:
        typed = PostOutputGXVerification.model_validate(raw)
    except (ValueError, TypeError) as error:
        issues.append(
            {
                "code": "layer3_gy_outcome_gx_verification_invalid",
                "path": OUTCOME_RUN_PATH,
                "reason": str(error),
            }
        )
        return
    if typed.status != "pass" or typed.finding_identities:
        issues.append({"code": "layer3_gy_outcome_gx_report_not_passed", "path": OUTCOME_RUN_PATH})


def _validate_current_gx_admission(
    outcome: dict[str, Any], replay: dict[str, Any], issues: list[dict[str, str]]
) -> None:
    _validate_gx_status_fields(outcome, issues)
    try:
        if type(outcome) is not _GXCheckedOutcome:
            raise LoopFamilyCustodyError("outcome_not_same_process_post_output_gx_verified")
        outcome._checked_snapshot(replay)
    except (ValueError, TypeError, KeyError) as error:
        issues.append(
            {
                "code": "layer3_gy_outcome_gx_execution_custody_failed",
                "path": OUTCOME_RUN_PATH,
                "reason": str(error),
            }
        )


def _freeze_final_loop_family(family: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    if type(family) is not _GXCheckedLoopFamily:
        raise LoopFamilyCustodyError("final_loop_family_has_no_post_output_gx_execution")
    return family._frozen_final_output()


def _compare_current_loop_outputs(
    committed: dict[str, Any],
    fresh: dict[str, dict[str, Any]],
    issues: list[dict[str, str]],
) -> None:
    """Compare every declared output independently, preserving complete finding identities."""
    codes = {
        PROOFS_PATH: "layer3_gy_production_proof_drift",
        GRADED_OUTCOME_PATH: "layer3_gy_graded_outcome_report_drift",
        OUTCOME_RUN_PATH: "layer3_gy_outcome_run_drift",
        OUTCOME_REPLAY_PATH: "layer3_gy_outcome_replay_drift",
    }
    declared = declared_outputs()
    if set(codes) != set(declared) or len(declared) != len(set(declared)):
        raise LoopFamilyCustodyError("current_loop_output_comparison_population_invalid")
    for path in declared:
        if path not in committed or path not in fresh:
            issues.append({"code": codes[path], "path": path, "reason": "output_absent"})
            continue
        try:
            equal = serialize_loop_artifact(committed[path]) == serialize_loop_artifact(fresh[path])
        except (ValueError, TypeError) as error:
            issues.append(
                {"code": codes[path], "path": path, "reason": "output_unreadable:" + str(error)}
            )
            continue
        if not equal:
            issues.append({"code": codes[path], "path": path})


_GX_FORBIDDEN_DOCUMENTS = frozenset({"DEBT-REGISTER.md", "LEDGER.md"})
_GX_OWNER_MODULE = "tools.quality.validation.check_layer3_gy_loop_artifacts"


def _gx_current_owner() -> tuple[ModuleType, ModuleType]:
    from polisyos.runtime.quality.proving_ground import pinned_route_demand_home as data_owner
    from tools.quality.validation import check_policy_design_case_layer3_gx_hardening as gx

    return gx, data_owner


def _gx_digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _gx_file_digest(path: Path) -> str:
    if path.name in _GX_FORBIDDEN_DOCUMENTS:
        raise ValueError("gx_forbidden_document_read")
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError(f"gx_input_not_regular_file:{path}")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _gx_relative_path(value: str | Path) -> str:
    text = os.fspath(value)
    path = PurePosixPath(text)
    if path.is_absolute() or not text or any(part in {"", ".", ".."} for part in text.split("/")):
        raise ValueError(f"gx_owner_path_not_relative:{text}")
    return path.as_posix()


def _gx_raise_walk_error(error: OSError) -> None:
    raise error


def _gx_python_inputs(root: Path, gx: ModuleType) -> set[str]:
    actual = {
        path.relative_to(root).as_posix()
        for path in gx._iter_python_files(root, gx.DEFAULT_SCAN_ROOTS)
    }
    independent = set()
    for relative in gx.DEFAULT_SCAN_ROOTS:
        start = root / relative
        if start.is_file() and start.suffix == ".py":
            independent.add(start.relative_to(root).as_posix())
        elif start.is_dir():
            for directory, _, names in os.walk(
                start, onerror=_gx_raise_walk_error, followlinks=False
            ):
                for name in names:
                    if name.endswith(".py"):
                        independent.add((Path(directory) / name).relative_to(root).as_posix())
    if actual != independent:
        raise ValueError("gx_python_input_identity_sets_not_reconciled")
    return actual


def _gx_artifact_inputs(root: Path, gx: ModuleType) -> tuple[set[str], Any]:
    selection = gx.resolve_layer3_gx_data_home_selection(root, case="ua-msme")
    token = gx._CURRENT_GX_SELECTION.set(selection)
    try:
        actual = {path.as_posix() for path in gx._default_artifact_paths(root)}
    finally:
        gx._CURRENT_GX_SELECTION.reset(token)
    independent = {
        gx._gx_case_path(path, selection=selection).as_posix()
        for path in gx.GX_DATA_HOME_INPUT_PATHS
    }
    # The owner's actual patterns currently share POLICY_DESIGN_CASE_DIR.
    # A future pattern outside this root fails reconciliation, never shrinks it.
    for directory, _, names in os.walk(
        root / gx.POLICY_DESIGN_CASE_DIR, onerror=_gx_raise_walk_error, followlinks=False
    ):
        for name in names:
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            if (
                path.is_file()
                and not name.startswith("layer3_gx_")
                and any(
                    PurePosixPath(relative).match(pattern) for pattern in gx.DEFAULT_ARTIFACT_GLOBS
                )
            ):
                independent.add(relative)
    if actual != independent:
        raise ValueError("gx_artifact_input_identity_sets_not_reconciled")
    return actual, selection


def _gx_input_snapshot(root: Path, gx: ModuleType, data_owner: ModuleType) -> dict[str, Any]:
    artifacts, selection = _gx_artifact_inputs(root, gx)
    python = _gx_python_inputs(root, gx)
    hashes = {relative: _gx_file_digest(root / relative) for relative in sorted(artifacts | python)}
    for relative in sorted(artifacts):
        raw = (root / relative).read_bytes()
        if _gx_digest(raw) != hashes[relative]:
            raise ValueError("gx_input_changed_during_snapshot")
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            # GX itself skips present-null in several scans; it must not be
            # conflated with an empty finding set by this admission instrument.
            raise ValueError(f"gx_input_json_not_object:{relative}")
    native = _gx_relative_path(data_owner.ACADEMIC_SKG_DB_PATH)
    native_path = root / native
    native_state = {"path": native, "state": "absent", "sha256": None}
    try:
        native_path.stat()
    except FileNotFoundError:
        for component in (native_path, *native_path.parents):
            if component.is_symlink():
                component.resolve(strict=True)
            if component == root:
                break
    else:
        native_state = {"path": native, "state": "present", "sha256": _gx_file_digest(native_path)}
    return {
        "case_id": selection.case_id,
        "case_selector": selection.selector_ref,
        "artifacts": sorted(artifacts),
        "python": sorted(python),
        "hashes": hashes,
        "native": native_state,
    }


def _gx_require_native_readable(path: Path) -> None:
    """Refuse a present copied database that the real native reader cannot open.

    The data-home owner deliberately maps an unavailable native database to an
    empty measurement map. This wrapper must distinguish unreadable present
    bytes from genuine absence before accepting GX's resulting input basis.
    Table membership remains the current owner's decision, not a new schema
    requirement or an invented measurement.
    """
    import duckdb

    connection = None
    try:
        connection = duckdb.connect(str(path), read_only=True)
        connection.execute("SELECT table_name FROM information_schema.tables").fetchall()
    except duckdb.Error as error:
        raise ValueError(f"gx_native_input_unreadable:{path}") from error
    finally:
        if connection is not None:
            connection.close()


def _gx_clone_native_input(source: Path, target: Path) -> bool:
    """Clone local macOS storage while preserving independent file identity."""
    if sys.platform != "darwin":
        return False

    import ctypes

    clonefile = getattr(ctypes.CDLL(None, use_errno=True), "clonefile", None)
    if clonefile is None:
        return False
    clonefile.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int)
    clonefile.restype = ctypes.c_int
    if clonefile(os.fsencode(source.resolve(strict=True)), os.fsencode(target), 0) == 0:
        return True
    code = ctypes.get_errno()
    if code in {errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV}:
        return False
    raise OSError(code, os.strerror(code), source)


def _gx_stage_native_input(source: Path, target: Path) -> None:
    """Stage native bytes after checking any configured local disk reserve."""
    if target.exists() or target.is_symlink():
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), os.fspath(target))
    reserve = int(os.environ.get("POLISYOS_GX_MINIMUM_FREE_BYTES", "0"))
    if reserve < 0:
        raise ValueError("gx_native_input_disk_reserve_invalid")
    if reserve and shutil.disk_usage(target.parent).free < reserve:
        raise ValueError("gx_native_input_disk_floor_not_met")
    if _gx_clone_native_input(source, target):
        return
    if reserve:
        free = shutil.disk_usage(target.parent).free
        copy_bytes = source.stat().st_size
        if free - copy_bytes < reserve:
            raise ValueError(
                f"gx_native_input_copy_would_cross_disk_floor:{free}:{copy_bytes}:{reserve}"
            )
    shutil.copyfile(source, target)


def _gx_make_overlay(
    root: Path, view: Path, inputs: dict[str, dict[str, Any]], native: dict[str, Any]
) -> None:
    replace_paths = set(inputs)
    if native["state"] == "present":
        replace_paths.add(native["path"])
    ancestors = {
        parent.as_posix()
        for relative in replace_paths
        for parent in PurePosixPath(relative).parents
        if parent.as_posix() != "."
    }

    def materialize(relative: str = "") -> None:
        source_dir = root / relative
        target_dir = view / relative
        target_dir.mkdir(parents=True, exist_ok=True)
        entries = (
            {entry.name: entry for entry in os.scandir(source_dir)} if source_dir.is_dir() else {}
        )
        required = {
            PurePosixPath(path).relative_to(relative or ".").parts[0]
            for path in replace_paths | ancestors
            if not relative or path.startswith(relative + "/")
        }
        for name in sorted(set(entries) | required):
            if name in _GX_FORBIDDEN_DOCUMENTS:
                continue
            child = f"{relative}/{name}" if relative else name
            target = view / child
            source = root / child
            if child in inputs:
                target.write_bytes(serialize_loop_artifact(inputs[child]))
            elif native["state"] == "present" and child == native["path"]:
                _gx_stage_native_input(source, target)
                original_stat, copied_stat = source.stat(), target.stat()
                if (original_stat.st_dev, original_stat.st_ino) == (
                    copied_stat.st_dev,
                    copied_stat.st_ino,
                ):
                    raise ValueError("gx_native_input_copy_is_hardlink")
                if (
                    _gx_file_digest(target) != native["sha256"]
                    or _gx_file_digest(source) != native["sha256"]
                ):
                    raise ValueError("gx_native_input_copy_changed")
                _gx_require_native_readable(target)
                if (
                    _gx_file_digest(target) != native["sha256"]
                    or _gx_file_digest(source) != native["sha256"]
                ):
                    raise ValueError("gx_native_input_changed_during_readability_check")
            elif child in ancestors:
                materialize(child)
            else:
                # DirEntry includes ignored and broken-link entries. Creating
                # a pointer reads no file body and preserves their live shape.
                target.symlink_to(source, target_is_directory=source.is_dir())

    materialize()


def _gx_materialized_directory_snapshot(
    root: Path, inputs: dict[str, dict[str, Any]], native: dict[str, Any]
) -> dict[str, Any]:
    """Bind namespace entries where the view cannot reflect new siblings live."""
    replaced = set(inputs)
    if native["state"] == "present":
        replaced.add(native["path"])
    ancestors = {
        parent.as_posix() for relative in replaced for parent in PurePosixPath(relative).parents
    }
    result = {}
    for relative in sorted(ancestors):
        directory = root / relative
        try:
            entries = list(os.scandir(directory))
        except FileNotFoundError:
            result[relative] = {"state": "absent"}
            continue
        result[relative] = {
            entry.name: {
                "kind": stat.S_IFMT(entry.stat(follow_symlinks=False).st_mode),
                "link_target": os.readlink(entry.path) if entry.is_symlink() else None,
            }
            for entry in entries
            if entry.name not in _GX_FORBIDDEN_DOCUMENTS
        }
    return result


def _gx_assert_overlay(
    original: dict[str, Any], overlay: dict[str, Any], inputs: dict[str, dict[str, Any]]
) -> None:
    if (
        original["case_id"] != overlay["case_id"]
        or original["case_selector"] != overlay["case_selector"]
    ):
        raise ValueError("gx_overlay_case_changed")
    if set(overlay["artifacts"]) != set(original["artifacts"]) | set(inputs):
        raise ValueError("gx_overlay_artifact_denominator_changed")
    if original["python"] != overlay["python"] or original["native"] != overlay["native"]:
        raise ValueError("gx_overlay_source_denominator_changed")
    expected = {
        **original["hashes"],
        **{path: _gx_digest(serialize_loop_artifact(payload)) for path, payload in inputs.items()},
    }
    if expected != overlay["hashes"]:
        raise ValueError("gx_overlay_unrelated_bytes_changed")


class _GXReadOnlyPythonGuard:
    """Child-only Python audit boundary, not a general native-code sandbox."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.source_root: Path | None = None
        self.recording = False
        self.verifying = False
        self.nested_hash = False
        self.reads: dict[str, str] = {}
        self.json_reads: dict[str, dict[str, Any]] = {}
        self.mapping_reads: set[str] = set()
        self.read_issues: list[dict[str, str]] = []
        self.denied: list[str] = []

    def _read_failure(self, path: str, reason: str) -> None:
        self.read_issues.append({"path": path, "reason": reason})
        raise ValueError(f"gx_actual_json_read_refused:{reason}:{path}")

    def observe_json(self, path: Path, *, require_mapping: bool) -> dict[str, Any]:
        """Bind actual JSON read state without conflating absence with a parsed value."""
        key = str(path.absolute())
        nested = self.nested_hash
        self.nested_hash = True
        try:
            try:
                raw = path.read_bytes()
            except FileNotFoundError:
                # A broken link is a present unreadable source, never absence.
                for component in (path, *path.parents):
                    if component.is_symlink():
                        try:
                            component.resolve(strict=True)
                        except OSError:
                            self._read_failure(key, "unreadable_link")
                    if component in {self.root, self.source_root}:
                        break
                state = {"state": "absent", "sha256": None, "json_type": None}
            except OSError:
                self._read_failure(key, "unreadable_file")
            else:
                digest = _gx_digest(raw)
                try:
                    payload = json.loads(raw)
                except (UnicodeError, json.JSONDecodeError):
                    self.json_reads[key] = {
                        "state": "present_invalid_json",
                        "sha256": digest,
                        "json_type": None,
                    }
                    self._read_failure(key, "invalid_json")
                kind = (
                    "object"
                    if isinstance(payload, dict)
                    else "array"
                    if isinstance(payload, list)
                    else "null"
                    if payload is None
                    else "scalar"
                )
                state = {"state": "present", "sha256": digest, "json_type": kind}
            previous = self.json_reads.get(key)
            if previous is not None and previous != state:
                self._read_failure(key, "read_state_changed")
            self.json_reads[key] = state
            if require_mapping:
                self.mapping_reads.add(key)
                if state["state"] == "present" and state["json_type"] != "object":
                    self._read_failure(key, "mapping_reader_received_" + state["json_type"])
            return dict(state)
        finally:
            self.nested_hash = nested

    def recheck_json_reads(self) -> None:
        """Recheck every observed state, including absent mapping-reader inputs."""
        for path in tuple(self.json_reads):
            self.observe_json(Path(path), require_mapping=path in self.mapping_reads)
        if self.read_issues:
            raise ValueError("gx_actual_json_read_failure_caught_inside_owner")

    def __call__(self, event: str, args: tuple[Any, ...]) -> None:
        if event == "open":
            path, mode, flags = args
            flags = flags or 0
            write = (
                isinstance(mode, str) and any(character in mode for character in "wax+")
            ) or bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
            if write:
                self._deny(f"{event}:{path}")
            if (
                self.recording
                and not self.nested_hash
                and isinstance(path, (str, bytes, os.PathLike))
            ):
                original = Path(os.fsdecode(path))
                if original.name in _GX_FORBIDDEN_DOCUMENTS:
                    self._deny(f"forbidden_document:{original.name}")
                self.nested_hash = True
                try:
                    key = str(original.absolute())
                    repository_read = original.absolute().is_relative_to(self.root) or (
                        self.source_root is not None
                        and original.absolute().is_relative_to(self.source_root)
                    )
                    state = None
                    if repository_read and original.suffix.lower() == ".json":
                        state = self.observe_json(original, require_mapping=False)
                        if state["state"] == "absent":
                            # The actual open still raises normally; its caller
                            # may handle absence, whose state remains bound.
                            return
                    resolved = original.resolve(strict=True)
                    digest = _gx_file_digest(resolved)
                    if key in self.reads and self.reads[key] != digest:
                        self._deny(f"source_changed_between_reads:{key}")
                    self.reads[key] = digest
                    if state is not None and state["sha256"] != digest:
                        self._read_failure(key, "changed_during_actual_open")
                finally:
                    self.nested_hash = False
        elif (
            (
                event.startswith("os.")
                and event
                not in {
                    "os.listdir",
                    "os.scandir",
                    "os.putenv",
                    "os.unsetenv",
                    "os.add_dll_directory",
                }
            )
            or event.startswith("subprocess.")
            or (self.verifying and event.startswith("ctypes."))
        ):
            self._deny(event)

    def _deny(self, reason: str) -> None:
        self.denied.append(reason)
        raise PermissionError(f"gx_read_only_python_boundary:{reason}")


@contextlib.contextmanager
def _gx_json_read_boundary(gx: ModuleType, guard: _GXReadOnlyPythonGuard) -> Iterator[None]:
    """Preserve the actual GX reader while binding every requested mapping input."""
    original = gx._read_json

    def checked(path: Path, *, default: Any) -> Any:
        expected_mapping = isinstance(default, Mapping)
        before = guard.observe_json(path, require_mapping=expected_mapping)
        result = original(path, default=default)
        after = guard.observe_json(path, require_mapping=expected_mapping)
        if before != after:
            guard._read_failure(str(path.absolute()), "mapping_read_state_changed")
        return result

    gx._read_json = checked
    try:
        yield
    finally:
        gx._read_json = original


def _gx_initialize_ctypes() -> None:
    """Initialize the interpreter's process handle before recording owner inputs."""
    stdlib = Path(sysconfig.get_path("stdlib")).resolve(strict=True)
    package = importlib.util.find_spec("ctypes")
    if (
        package is None
        or package.origin is None
        or Path(package.origin).resolve() != stdlib / "ctypes" / "__init__.py"
    ):
        raise ValueError("gx_ctypes_bootstrap_origin_not_stdlib")

    native = importlib.util.find_spec("_ctypes")
    if native is None or native.origin is None:
        raise ValueError("gx_ctypes_bootstrap_native_origin_not_stdlib")
    if native.origin != "built-in":
        native_library_dir = (
            Path(sys.base_prefix).resolve() / "DLLs" if os.name == "nt" else stdlib / "lib-dynload"
        )
        if Path(native.origin).resolve().parent != native_library_dir:
            raise ValueError("gx_ctypes_bootstrap_native_origin_not_stdlib")

    # On a cold interpreter, NumPy's lazy ctypes import opens the existing
    # process handle. The file and subprocess fence is already installed.
    importlib.import_module("ctypes")


def _gx_child(root: Path) -> int:
    # Resolve Python's station scratch before installing the input write fence:
    # its first call tests directory usability by creating and deleting a file.
    # No GX owner or data input is loaded outside the recorded boundary below.
    tempfile.gettempdir()
    guard = _GXReadOnlyPythonGuard(root)
    sys.addaudithook(guard)
    try:
        _gx_initialize_ctypes()
        gx, data_owner = _gx_current_owner()
        guard.source_root = Path(gx.__file__).resolve().parents[3]
        guard.recording = True
        guard.verifying = True
        with _gx_json_read_boundary(gx, guard):
            report = gx.validate_layer3_gx_hardening(root, case="ua-msme", write=False)
        guard.recording = False
        guard.recheck_json_reads()
        if guard.denied:
            raise ValueError("gx_write_attempt_was_caught_inside_owner")
        if any(_gx_file_digest(Path(path)) != digest for path, digest in guard.reads.items()):
            raise ValueError("gx_actual_python_read_changed")
        if not isinstance(report, dict) or not isinstance(report.get("issues"), list):
            raise ValueError("gx_complete_report_not_returned")
        compact = {key: value for key, value in report.items() if key != "artifacts"}
        # The omitted member contains recomputable generated bodies; complete
        # issues, summary, case and rule/status fields stay in this one output.
        source_root = Path(gx.__file__).resolve().parents[3]

        def read_key(path: str) -> str:
            lexical = Path(path)
            if lexical.is_relative_to(root):
                return "overlay://" + lexical.relative_to(root).as_posix()
            if lexical.is_relative_to(source_root):
                return "source://" + lexical.relative_to(source_root).as_posix()
            return "station://" + lexical.as_posix()

        read_refs = {read_key(path): digest for path, digest in guard.reads.items()}
        json_read_states = {
            read_key(path): {**state, "mapping_required": path in guard.mapping_reads}
            for path, state in guard.json_reads.items()
        }
        result = {
            "report": compact,
            "full_report_sha256": _gx_digest(serialize_loop_artifact(report)),
            "_comparison_full_report": report,
            "report_projection": "all_members_except_recomputable_artifacts",
            "actual_python_read_refs": read_refs,
            "actual_json_read_states": json_read_states,
            "actual_json_states_rechecked": True,
            "write_guard": "child_python_audit_not_os_sandbox; native_owner_database_copied",
            "native_owner_ref": _gx_relative_path(data_owner.ACADEMIC_SKG_DB_PATH),
        }
        sys.stdout.write(
            "GY_POST_GX_RESULT "
            + json.dumps(result, sort_keys=True, ensure_ascii=False, allow_nan=False)
            + "\n"
        )
        sys.stdout.flush()
        return 0
    except Exception as error:
        guard.recording = False
        sys.stdout.write(
            "GY_POST_GX_RESULT "
            + json.dumps(
                {
                    "error_type": type(error).__name__,
                    "error": str(error),
                    "denied_events": guard.denied,
                    "actual_json_read_issues": guard.read_issues,
                    "actual_json_read_states": guard.json_reads,
                },
                sort_keys=True,
            )
            + "\n"
        )
        sys.stdout.flush()
        return 2


def _run_full_gx_on_new_artifacts(
    root: Path, payloads: _VerifiedLoopFamily, *, timeout_seconds: float = 600
) -> _GXExecutionResult:
    """Check the exact current family through the unchanged full GX owner."""
    root = root.resolve()
    gx, data_owner = _gx_current_owner()
    inputs = capture_admitted_output_family(payloads)
    strangle = _LoopGXStrangleMeasurement(root)
    before = _gx_input_snapshot(root, gx, data_owner)
    temporary_root = root / "_build/gy-gaps/tmp"
    temporary_root.mkdir(parents=True, exist_ok=True)
    namespace_before = _gx_materialized_directory_snapshot(root, inputs, before["native"])
    with tempfile.TemporaryDirectory(prefix="gy-post-output-gx-", dir=temporary_root) as directory:
        view = Path(directory) / "tree"
        _gx_make_overlay(root, view, inputs, before["native"])
        overlay_before = _gx_input_snapshot(view, gx, data_owner)
        _gx_assert_overlay(before, overlay_before, inputs)
        environment = os.environ.copy()
        environment.update(
            {
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONPATH": f"{root / 'src'}:{root}",
                "PATH": f"{root / '.venv/bin'}:{environment.get('PATH', '')}",
                "TMPDIR": str(temporary_root),
                "POLISYOS_CACHE_HOME": str(root / "_build/gy-gaps/cache"),
            }
        )
        try:
            completed = subprocess.run(  # noqa: S603 - fixed module, current interpreter, owned paths.
                [sys.executable, "-m", _GX_OWNER_MODULE, "--child", str(view)],
                cwd=root,
                env=environment,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
            child_returncode, child_stdout, child_stderr = (
                completed.returncode,
                completed.stdout,
                completed.stderr,
            )
        except subprocess.TimeoutExpired as error:
            child_returncode = 124
            child_stdout = error.stdout or ""
            child_stderr = error.stderr or ""
            if isinstance(child_stdout, bytes):
                child_stdout = child_stdout.decode(errors="replace")
            if isinstance(child_stderr, bytes):
                child_stderr = child_stderr.decode(errors="replace")
        # Reread both complete identity sets and bytes even if GX refused.
        after = _gx_input_snapshot(root, gx, data_owner)
        overlay_after = _gx_input_snapshot(view, gx, data_owner)
        if before != after or overlay_before != overlay_after:
            raise ValueError("gx_input_identity_or_bytes_changed_during_verification")
        if namespace_before != _gx_materialized_directory_snapshot(root, inputs, after["native"]):
            raise ValueError("gx_materialized_source_namespace_changed_during_verification")
        _gx_assert_overlay(after, overlay_after, inputs)
        if child_returncode:
            return _GXExecutionResult(
                payloads,
                inputs,
                {
                    "verification": None,
                    "strangle_receipt": strangle.checked_snapshot(),
                    "child_returncode": child_returncode,
                    "child_stdout": child_stdout,
                    "child_stderr": child_stderr,
                },
                issuer=_GX_EXECUTION_ISSUER,
            )
        prefix = "GY_POST_GX_RESULT "
        packets = [
            line.removeprefix(prefix)
            for line in child_stdout.splitlines()
            if line.startswith(prefix)
        ]
        if len(packets) != 1:
            raise ValueError("gx_child_result_transport_incomplete")
        result = json.loads(packets[0])
        report = result["report"]
        if report.get("case_id") != before["case_id"] or report.get("write") is not False:
            raise ValueError("gx_child_case_or_write_disposition_changed")
        findings = sorted(
            {
                json.dumps(issue, sort_keys=True, separators=(",", ":"), allow_nan=False)
                for issue in report["issues"]
            }
        )
        verification = {
            "schema_version": "policyos.layer3.gy.post_output_gx_verification.v2",
            "proof_source": "complete_gx_owner_on_fresh_output_family",
            "case_id": before["case_id"],
            "verifier_ref": (
                "tools.quality.validation.check_policy_design_case_layer3_gx_hardening:"
                "validate_layer3_gx_hardening"
            ),
            "verifier_sha256": _gx_file_digest(Path(gx.__file__)),
            "family_owner_sha256": _gx_file_digest(Path(__file__)),
            "input_projection_rule": (
                "gy_outcome_v3_excludes_only_gx_validator_status_and_gx_validation_envelope"
            ),
            "input_artifact_hashes": {
                path: _gx_digest(serialize_loop_artifact(payload))
                for path, payload in sorted(inputs.items())
            },
            "complete_input_basis_sha256": _gx_digest(
                serialize_loop_artifact(
                    {
                        "declared_scan_snapshot": overlay_before,
                        "actual_python_read_refs": result["actual_python_read_refs"],
                        "actual_json_read_states": result["actual_json_read_states"],
                    }
                )
            ),
            "materialized_source_namespace_sha256": _gx_digest(
                serialize_loop_artifact(namespace_before)
            ),
            "complete_gx_artifact_denominator": len(overlay_before["artifacts"]),
            "complete_gx_python_denominator": len(overlay_before["python"]),
            "status": report["status"],
            "finding_identities": findings,
            "report_sha256": result["full_report_sha256"],
            "strangle_receipt": strangle.checked_snapshot(),
        }
        verification["strangle_receipt"]["actual_execution_ref"] = {
            "report_sha256": verification["report_sha256"],
            "input_basis_sha256": verification["complete_input_basis_sha256"],
            "status": verification["status"],
            "claim": "Actual complete GX execution; current outcome admission independently requires pass.",
        }
        verification["strangle_receipt"]["successor_strangles"] = [
            _j_production_default_strangle(root, verification["strangle_receipt"], inputs),
        ]
        # Read refs and the deciding report belong in the command receipt, not
        # duplicated inside the governed outcome verification envelope.
        return _GXExecutionResult(
            payloads,
            inputs,
            {
                "verification": verification,
                "report": report,
                "_comparison_full_report": result["_comparison_full_report"],
                "_comparison_input_basis": {
                    "declared_scan_snapshot": overlay_before,
                    "actual_python_read_refs": result["actual_python_read_refs"],
                    "actual_json_read_states": result["actual_json_read_states"],
                },
                "_comparison_namespace": namespace_before,
                "source_refs": overlay_before["hashes"],
                "native_source": before["native"],
                "actual_python_read_refs": result["actual_python_read_refs"],
                "actual_json_read_states": result["actual_json_read_states"],
                "actual_json_states_rechecked": result["actual_json_states_rechecked"],
                "write_guard": result["write_guard"],
                "child_stderr": child_stderr,
                "child_diagnostics": [
                    line for line in child_stdout.splitlines() if not line.startswith(prefix)
                ],
            },
            issuer=_GX_EXECUTION_ISSUER,
        )


def build_live_loop_artifacts(repo_root: Path) -> _GXCheckedLoopFamily:
    """Recompute the complete canonical family once through the durable owner."""
    _ensure_src_path(repo_root)
    observations = [
        _run_durable_workspace_loop_observation(
            fixture_id=request.fixture_id,
            repo_root=repo_root,
            catalog_mode=request.catalog_mode,
        )
        for request in canonical_loop_requests()
    ]
    family = _assemble_live_loop_family(observations)
    result = _run_full_gx_on_new_artifacts(repo_root, family)
    return _attach_post_gx_result(family, result)


class GradedObservationUnmeasurableError(ValueError):
    """A population slot cannot be classified from its actual evidence."""


class _RecordedProductionCAS:
    """Read-only recorded bytes; actual runtime/source owners still decide content."""

    def __init__(self, bodies: dict[str, bytes], manifests: dict[str, bytes]) -> None:
        self._bodies, self._manifests = bodies, manifests

    def get_bytes(self, ref: str | ArtifactRef) -> bytes:
        artifact_id = ref if isinstance(ref, str) else str(ref.artifact_id)
        raw = self._bodies[artifact_id]
        if "sha256:" + hashlib.sha256(raw).hexdigest() != artifact_id:
            raise LoopFamilyCustodyError("recorded_cas_raw_hash_drift")
        return raw

    def get_manifest_bytes(self, ref: str | ArtifactRef) -> bytes:
        return self._manifests[ref if isinstance(ref, str) else str(ref.artifact_id)]

    def get_raw_manifest_bytes(
        self, ref: str | ArtifactRef, *, manifest_profile_sha256: str | None = None
    ) -> bytes:
        from polisyos.core.artifacts import artifact_manifest_profile_sha256

        raw = self.get_manifest_bytes(ref)
        if manifest_profile_sha256 is not None and (
            artifact_manifest_profile_sha256(self.get_manifest(ref)) != manifest_profile_sha256
        ):
            raise LoopFamilyCustodyError("recorded_cas_manifest_profile_drift")
        return raw

    def get_manifest(self, ref: str | ArtifactRef) -> Any:
        from polisyos.core.artifacts import ArtifactManifest

        return ArtifactManifest.model_validate_json(self.get_manifest_bytes(ref))

    def intake_ref_for_admission(self, request_id: str, admission_id: str) -> str | ArtifactRef:
        """Select the intake view carried by the native admission's retained input."""
        from polisyos.core.artifacts import ArtifactRef

        parents = self.get_manifest(admission_id).inputs
        if len(parents) != 1 or parents[0].manifest_profile_sha256 is None:
            return request_id
        request_manifest = self.get_manifest(request_id)
        return ArtifactRef(
            artifact_id=request_manifest.artifact_id,
            kind=request_manifest.kind,
            media_type=request_manifest.media_type,
            manifest_profile_sha256=parents[0].manifest_profile_sha256,
        )


def _capture_j_recorded_evidence(
    *,
    observation: dict[str, Any],
    root_payload: dict[str, Any],
    root_ref: ArtifactRef,
    snapshot_ref: ArtifactRef,
    store: Any,
) -> dict[str, Any]:
    """Retain complete actual CAS closure, reusing already published payload bodies."""
    from polisyos.core.canon import CanonSpec, to_canonical_bytes
    from polisyos.runtime.quality.workspace.loop import PRODUCTION_CASE_ADMISSION_SCHEMA

    contract, proof = observation["search_exit_contract"], observation["proof"]
    request_id = str(root_ref.artifact_id)
    input_views = {str(snapshot_ref.artifact_id): snapshot_ref, request_id: root_ref}
    candidates = _j_payload_candidates(observation, root_payload, request_ref=request_id)
    members = [
        row
        for row in contract["artifact_envelopes"]
        if row["payload_schema_ref"] == PRODUCTION_CASE_ADMISSION_SCHEMA
    ]
    if len(members) != 1:
        raise LoopFamilyCustodyError("production_admission_record_population_invalid")
    queue = [
        *proof["input_artifacts"],
        *proof["output_cas_refs"],
        observation["proof_ref"],
        contract["workspace_contract_ref"],
    ]
    declared_seeds = tuple(queue)
    records: dict[str, Any] = {}
    additional: dict[str, Any] = {}
    while queue:
        ref = str(queue.pop())
        if ref in records:
            continue
        selected = input_views.get(ref, ref)
        raw, manifest, body = _read_actual_cas(store, selected)
        if manifest.canon is None or manifest.media_type != "application/json":
            raise LoopFamilyCustodyError(
                "production_recorded_closure_requires_actual_json_contract"
            )
        spec = CanonSpec(**manifest.canon.model_dump())
        locators = [
            name for name, value in candidates.items() if to_canonical_bytes(value, spec) == raw
        ]
        locator = locators[0] if locators else "additional"
        if not locators:
            additional[ref] = body
        records[ref] = {
            "manifest_json": store.get_manifest_bytes(selected).decode("utf-8"),
            "payload_locator": locator,
        }
        queue.extend(str(parent.artifact_id) for parent in manifest.inputs)
    if set(declared_seeds) - records.keys():
        raise LoopFamilyCustodyError("production_recorded_closure_seed_missing")
    return {
        "schema_version": "policyos.gy.recorded_production_cas.v1",
        "request_ref": request_id,
        "admission_ref": members[0]["payload_ref"],
        "intake_context": {
            key: value for key, value in root_payload.items() if key != "pinned_request"
        },
        "records": records,
        "additional_payloads": additional,
    }


def _classify_production_observation(
    observation: object, snapshot: dict[str, Any]
) -> dict[str, Any]:
    if type(observation) is not _VerifiedLoopObservation:
        raise GradedObservationUnmeasurableError("actual_production_observation_not_verified")
    request, frozen = observation._checked_snapshot()
    if request.catalog_mode != "production" or frozen != snapshot:
        raise GradedObservationUnmeasurableError(
            "fixture_or_changed_observation_not_production_population"
        )
    custody = observation._checked_custody()
    admission = custody["production_admission"]
    if not isinstance(admission, dict):
        raise GradedObservationUnmeasurableError("actual_production_admission_not_verified")
    contract, proof = frozen["search_exit_contract"], frozen["proof"]
    if (
        contract["terminal_state"]["kind"] != "a_spec_gap"
        or contract["authority_boundary"] is not None
    ):
        raise GradedObservationUnmeasurableError(
            "positive_original_construct_admission_owner_missing"
        )
    return {
        "classification": "non_value",
        "fixture_id": frozen["fixture_id"],
        "run_id": proof["run_id"],
        "job_id": proof["job_id"],
        "terminal_state": contract["terminal_state"]["kind"],
        "decision_grade": contract["decision_grade"],
        "evidence_kind": contract["evidence_kind"],
        "evidence_ladder_rung": contract["evidence_ladder_rung"],
        "incompleteness_recorded": True,
        "useful_design_credit": False,
        "admission_state": admission["positive_admission_state"],
    }


def _compare_j_current_outputs(
    *,
    committed: dict[str, Any],
    fresh: _GXCheckedLoopFamily,
    repo_root: Path,
    issues: list[dict[str, str]],
) -> None:
    """Re-admit both complete families before comparing bounded execution coordinates."""
    from polisyos.data_forge import read_api
    from polisyos.runtime.quality.workspace.loop import WorkspaceInvariantError

    if type(fresh) is not _GXCheckedLoopFamily:
        raise LoopFamilyCustodyError("production_comparison_requires_actual_fresh_family")
    declared = declared_outputs()
    if set(committed) != set(declared) or any(
        not isinstance(committed[path], dict) or not committed[path] for path in declared
    ):
        _compare_current_loop_outputs(committed, dict(fresh), issues)
        return
    catalog_dir = repo_root / "production_data/datasets_full_phase3full_20260327_183054"
    graph = read_api.catalog.DatasetCatalogGraph(
        catalog_dir / "dataset_catalog.duckdb", catalog_dir
    )
    try:
        # Both passes resolve the actual original demand and current catalog/S1
        # owners. A recorded label or fabricated CAS graph cannot mint a seal.
        old_semantics, old_refs, old_values, old_readback = _j_family_semantics(
            payloads=committed, repo_root=repo_root, catalog=graph
        )
        new_semantics, new_refs, new_values, new_readback = _j_family_semantics(
            payloads=fresh._frozen_final_output(), repo_root=repo_root, catalog=graph
        )
        pre_issues = old_readback._compare_to_current(new_readback, fresh)
        if pre_issues:
            issues.extend(pre_issues)
            return
        # The recorded family is admitted only after the complete independent
        # source/S1/raw-closure comparison, then GX runs on its original bytes.
        historical_basis = _VerifiedLoopFamily(
            committed, exit_readback=old_readback, issuer=_LIVE_LOOP_ISSUER
        )
        old_result = _run_full_gx_on_new_artifacts(repo_root, historical_basis)
        old_packet = old_result._checked_snapshot(historical_basis)
        print(
            "GY_RECORDED_OUTPUT_GX "
            + json.dumps(
                {
                    key: value
                    for key, value in old_packet.items()
                    if not key.startswith("_comparison_")
                },
                sort_keys=True,
                allow_nan=False,
            )
        )
        expected = old_packet["verification"]
        if (
            not isinstance(expected, dict)
            or committed[OUTCOME_RUN_PATH]["gx_validator_status"] != expected["status"]
            or committed[OUTCOME_RUN_PATH]["gx_validation"] != expected
        ):
            issues.append(
                {"code": "layer3_gy_recorded_gx_actual_replay_drift", "path": OUTCOME_RUN_PATH}
            )
            return
        fresh_packet = fresh._j_checked_gx_packet()
        old_semantics[OUTCOME_RUN_PATH]["gx_validation"] = _j_actual_gx_semantics(
            packet=old_packet,
            references=old_refs,
            values=old_values,
            normalized_family=old_semantics,
            repo_root=repo_root,
        )
        new_semantics[OUTCOME_RUN_PATH]["gx_validation"] = _j_actual_gx_semantics(
            packet=fresh_packet,
            references=new_refs,
            values=new_values,
            normalized_family=new_semantics,
            repo_root=repo_root,
        )
        _compare_current_loop_outputs(old_semantics, new_semantics, issues)
    except (ValueError, KeyError, TypeError, OSError, WorkspaceInvariantError) as exc:
        issues.append(
            {
                "code": "layer3_gy_production_recorded_custody_refused",
                "path": OUTCOME_RUN_PATH,
                "reason": f"{type(exc).__name__}:{exc}",
            }
        )
    finally:
        graph.close()


def _j_production_witness_projection(
    *,
    witness: Any,
    admission: Any,
    request_ref: str,
    admission_ref: str,
    references: dict[str, str],
) -> tuple[dict[str, Any], str, str]:
    """Project the complete replay-bound witness; its digest is explicitly non-CAS."""
    raw = json.loads(serialize_loop_artifact(witness))
    _validate_production_default_witness(
        raw,
        admission,
        request_ref=request_ref,
        admission_ref=admission_ref,
    )
    if request_ref not in references or admission_ref not in references:
        raise LoopFamilyCustodyError("production_witness_reference_closure_missing")
    semantic = _j_reference_projection(raw, references)
    raw_hash = _gx_digest(serialize_loop_artifact(raw))
    semantic_hash = "semantic:" + _gx_digest(serialize_loop_artifact(semantic))
    if raw_hash in references and references[raw_hash] != semantic_hash:
        raise LoopFamilyCustodyError("production_witness_semantic_dependency_conflict")
    return semantic, raw_hash, semantic_hash


def _j_require_production_witness_dependency(
    *,
    verification: dict[str, Any],
    normalized_family: dict[str, Any],
    references: dict[str, str],
    values: dict[bytes, Any],
) -> None:
    """Bind P28's named dependency to the actual full replay-derived witness."""
    witness = normalized_family[OUTCOME_RUN_PATH]["production_default_witness"]
    rows = verification["strangle_receipt"].get("successor_strangles")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise LoopFamilyCustodyError("production_gx_witness_successor_population_invalid")
    selected = [
        row
        for row in rows
        if row.get("schema_version") == "policyos.gy.production_default_strangle.v1"
    ]
    if len(selected) != 1:
        raise LoopFamilyCustodyError("production_gx_witness_successor_identity_unresolved")
    (successor,) = selected
    semantic_hash = "semantic:" + _gx_digest(serialize_loop_artifact(witness))
    raw_members = [raw for raw in values if _gx_digest(raw) == successor.get("witness_sha256")]
    if len(raw_members) != 1 or values[raw_members[0]] != witness:
        raise LoopFamilyCustodyError("production_gx_witness_dependency_drift")
    raw_witness = json.loads(raw_members[0])
    if (
        successor.get("witness_ref") != OUTCOME_RUN_PATH + "#/production_default_witness"
        or references.get(successor.get("witness_sha256")) != semantic_hash
        or successor.get("request_ref") != raw_witness["request_ref"]
        or successor.get("admission_ref") != raw_witness["admission_ref"]
        or _j_reference_projection(raw_witness, references) != witness
    ):
        raise LoopFamilyCustodyError("production_gx_witness_dependency_drift")


def _j_actual_gx_semantics(
    *,
    packet: dict[str, Any],
    references: dict[str, str],
    values: dict[bytes, Any],
    normalized_family: dict[str, Any],
    repo_root: Path,
) -> dict[str, Any]:
    """Consume complete actual GX bodies/bases; never erase opaque hash evidence."""
    verification = packet["verification"]
    if not isinstance(verification, dict):
        raise LoopFamilyCustodyError("production_full_gx_replay_unavailable")
    report = packet["_comparison_full_report"]
    basis = packet["_comparison_input_basis"]
    namespace = packet["_comparison_namespace"]
    if (
        _gx_digest(serialize_loop_artifact(report)) != verification["report_sha256"]
        or _gx_digest(serialize_loop_artifact(basis)) != verification["complete_input_basis_sha256"]
        or _gx_digest(serialize_loop_artifact(namespace))
        != verification["materialized_source_namespace_sha256"]
    ):
        raise LoopFamilyCustodyError("production_gx_actual_private_basis_hash_drift")
    _j_require_production_witness_dependency(
        verification=verification,
        normalized_family=normalized_family,
        references=references,
        values=values,
    )
    full = _j_normalize_verified_values(report, references, values)
    complete_inputs = _j_normalize_verified_values(basis, references, values)
    normalized_inputs = json.loads(serialize_loop_artifact(normalized_family))
    normalized_inputs[OUTCOME_RUN_PATH].pop("gx_validator_status", None)
    normalized_inputs[OUTCOME_RUN_PATH].pop("gx_validation", None)
    semantic_namespace = _gx_materialized_directory_snapshot(
        repo_root, normalized_inputs, packet["native_source"]
    )
    projected = dict(verification)
    projected["input_artifact_hashes"] = {
        path: "semantic:" + _gx_digest(serialize_loop_artifact(body))
        for path, body in sorted(normalized_inputs.items())
    }
    projected["report_sha256"] = "semantic:" + _gx_digest(serialize_loop_artifact(full))
    projected["complete_input_basis_sha256"] = "semantic:" + _gx_digest(
        serialize_loop_artifact(complete_inputs)
    )
    projected["materialized_source_namespace_sha256"] = "semantic:" + _gx_digest(
        serialize_loop_artifact(semantic_namespace)
    )
    projected["finding_identities"] = sorted(
        {serialize_loop_artifact(item).decode("utf-8") for item in full["issues"]}
    )
    strangle = verification["strangle_receipt"]
    actual_execution = strangle["actual_execution_ref"]
    if (
        actual_execution["report_sha256"] != verification["report_sha256"]
        or actual_execution["input_basis_sha256"] != verification["complete_input_basis_sha256"]
        or actual_execution["status"] != verification["status"]
    ):
        raise LoopFamilyCustodyError("production_gx_strangle_execution_dependency_drift")
    dependency_hashes = dict(references)
    for key in (
        "report_sha256",
        "complete_input_basis_sha256",
        "materialized_source_namespace_sha256",
    ):
        original, replacement = verification[key], projected[key]
        if original in dependency_hashes and dependency_hashes[original] != replacement:
            raise LoopFamilyCustodyError("production_gx_semantic_dependency_conflict")
        dependency_hashes[original] = replacement
    projected = _j_normalize_verified_values(projected, dependency_hashes, values)
    # These complete bodies are comparison-local. They are not added to the
    # committed outcome or retained beside their replayable source data.
    return {
        "verification": projected,
        "full_actual_report": full,
        "complete_actual_input_basis": complete_inputs,
        "complete_materialized_namespace": semantic_namespace,
        "semantic_digests_are_cas_addresses": False,
    }


def _j_replay_projection(
    *,
    replay: dict[str, Any],
    input_payloads: dict[str, Any],
    contract: dict[str, Any],
    output_refs: list[str],
    references: dict[str, str],
) -> dict[str, Any]:
    """Compare a verified replay without creating another authority-bearing DTO."""
    from polisyos.runtime.quality.authority import _outcome_replay_digests

    projected = _j_reference_projection(replay, references)
    digests = _outcome_replay_digests(
        input_payloads=input_payloads,
        search_exit_contract=contract,
        output_cas_refs=output_refs,
        selected_profiles=(
            None
            if replay["schema_version"] == "policyos.runtime.outcome_replay_proof.v1"
            else projected["output_cas_manifest_profiles"]
        ),
    )
    projected["input_hashes"] = {
        ref: "semantic:" + digest for ref, digest in digests.input_hashes.items()
    }
    projected["output_hash"] = "semantic:" + digests.output_hash
    for level, (source, result) in zip(
        projected["level_proofs"],
        (
            (digests.deterministic_input, digests.deterministic_output),
            (digests.trace_input, digests.trace_output),
            (digests.audit_input, digests.output_hash),
        ),
        strict=True,
    ):
        level["input_hash"] = "semantic:" + source
        level["output_hash"] = "semantic:" + result
    return projected


def _recompute_j_family_semantics(
    *, payloads: dict[str, dict[str, Any]], repo_root: Path, catalog: Any
) -> tuple[dict[str, Any], dict[str, str], dict[bytes, Any], dict[str, Any]]:
    """Verify full refusal/clock/CAS custody before deriving non-CAS semantics."""
    from polisyos.core.canon import from_canonical_bytes
    from polisyos.runtime.quality.authority import (
        OutcomeReplayProof,
        ProductionLoopRunProof,
        build_outcome_replay_proof,
    )
    from polisyos.runtime.quality.workspace.loop import (
        WorkspaceSearchExitContract,
        resolve_production_case_admission,
        workspace_exit_schema_version,
    )

    outcome, replay = payloads[OUTCOME_RUN_PATH], payloads[OUTCOME_REPLAY_PATH]
    packet, store, _candidates = _restore_j_recorded_evidence(
        outcome=outcome, replay_artifact=replay, repo_root=repo_root
    )
    contract = outcome["search_exit_contract"]
    proof = outcome["production_loop_run_proof"]
    # The recorded GET is independent evidence of the selected view. Bind it
    # to the raw replay before projecting any of its clock-dependent digests.
    current_readback = proof["schema_version"] == "policyos.policy_design_case.layer3_gy_loop.v2"
    if (
        current_readback
        or replay["replay_proof"]["schema_version"] == "policyos.runtime.outcome_replay_proof.v2"
    ):
        readback = outcome["http_receipts"].get("readback")
        index = outcome.get("artifacts_index")
        chain_issues = _selected_output_profile_chain_issues(
            contract,
            proof,
            replay["replay_proof"],
            readback if isinstance(readback, dict) else None,
            index if isinstance(index, dict) else None,
            artifact_store=store,
        )
        if chain_issues:
            raise LoopFamilyCustodyError(
                "production_recorded_profile_chain_drift:" + json.dumps(chain_issues)
            )
    admission = resolve_production_case_admission(
        store=store,
        receipt_ref=packet["admission_ref"],
        request_ref=store.intake_ref_for_admission(packet["request_ref"], packet["admission_ref"]),
        catalog=catalog,
        repo_root=repo_root,
    )
    _validate_production_default_witness(
        outcome.get("production_default_witness"),
        admission,
        request_ref=packet["request_ref"],
        admission_ref=packet["admission_ref"],
    )
    raw_admission = from_canonical_bytes(store.get_bytes(packet["admission_ref"]))
    if admission.model_dump(mode="json") != raw_admission:
        raise LoopFamilyCustodyError("production_recorded_admission_shape_drift")
    typed = WorkspaceSearchExitContract.model_validate(contract)
    if typed.model_dump(mode="json") != contract:
        raise LoopFamilyCustodyError("production_recorded_search_exit_shape_drift")
    output_schema_version = workspace_exit_schema_version(typed)
    for ref, payload, kind, schema in (
        (
            outcome["search_exit_contract_ref"],
            contract,
            "pdc.gy.search_exit_contract",
            "polisyos.pdc.gy.SearchExitContract",
        ),
        (
            outcome["artifacts_index"]["search_ledger_ref"],
            contract["search_ledger"],
            "pdc.gy.search_ledger",
            "polisyos.pdc.gy.SearchLedger",
        ),
    ):
        _compare_actual_cas_payload(
            store,
            ref,
            payload,
            kind=kind,
            schema=schema,
            schema_version=output_schema_version,
        )
    typed_proof = ProductionLoopRunProof.model_validate(proof)
    typed_replay = OutcomeReplayProof.model_validate(replay["replay_proof"])
    if not _runtime_proof_shape_matches_history(typed_proof, proof, by_alias=True) or not (
        _runtime_proof_shape_matches_history(typed_replay, replay["replay_proof"])
    ):
        raise LoopFamilyCustodyError("production_recorded_proof_raw_shape_drift")
    packet_issues: list[dict[str, str]] = []
    _validate_production_loop_proof(0, proof, packet_issues)
    if packet_issues:
        raise LoopFamilyCustodyError(
            "production_recorded_packet_invalid:" + json.dumps(packet_issues)
        )
    if (
        outcome["input_hashes"] != typed_replay.input_hashes
        or outcome["output_hash"] != typed_replay.output_hash
        or outcome["production_case_outcome"]["final_run_hash"] != typed_replay.output_hash
        or outcome["production_case_outcome"]["input_artifact_ref"] != packet["request_ref"]
        or outcome["production_case_outcome"]["outcome_kind"] != contract["terminal_state"]["kind"]
    ):
        raise LoopFamilyCustodyError("production_recorded_outcome_projection_drift")
    expected_replay = build_outcome_replay_proof(
        case_id=replay["case_id"],
        input_payloads={
            ref: from_canonical_bytes(store.get_bytes(ref)) for ref in proof["input_artifacts"]
        },
        search_exit_contract=contract,
        output_cas_refs=[
            ref for ref in proof["output_cas_refs"] if ref != proof["output_replay_proof_ref"]
        ],
        schema_version=typed_replay.schema_version,
        artifact_store=store,
        expected_run_id=typed_proof.run_id,
        expected_job_id=typed_proof.job_id,
    )
    if not _runtime_proof_shape_matches_history(expected_replay, replay["replay_proof"]):
        raise LoopFamilyCustodyError("production_recorded_replay_owner_drift")
    if (
        contract["terminal_state"]["kind"] != "a_spec_gap"
        or contract["authority_boundary"] is not None
        or len(contract["search_ledger"]["events"]) != 1
        or contract["search_ledger"]["events"][0]["timestamp"] != admission.checked_at.isoformat()
        or any(
            row.ttl_expires_at != admission.checked_at
            or row.mandatory_gate_state != "non_overridable"
            for row in admission.graded_inputs
        )
    ):
        raise LoopFamilyCustodyError("production_recorded_clock_or_refusal_context_drift")
    # Only these actual owner-assigned, non-authorizing clock coordinates vary.
    # The mandatory gate is non-overridable, so the S1 TTL never grants a live
    # limitation; its equality to the captured check time was verified above.
    admission_sem = json.loads(serialize_loop_artifact(raw_admission))
    admission_sem["checked_at"] = {"operational_coordinate": "actual_source_and_s1_check"}
    for row in admission_sem["graded_inputs"]:
        row["ttl_expires_at"] = {"operational_coordinate": "same_inactive_blocker_check"}
    raw_bodies = {ref: from_canonical_bytes(store.get_bytes(ref)) for ref in packet["records"]}
    projected: dict[str, Any] = {}
    references: dict[str, str] = {}

    def visit(ref: str, pending: set[str]) -> Any:
        if ref in projected:
            return projected[ref]
        if ref in pending:
            raise LoopFamilyCustodyError("production_recorded_reference_cycle")
        pending = pending | {ref}
        body = raw_bodies[ref]

        def dependencies(item: Any) -> set[str]:
            if isinstance(item, str) and item in raw_bodies:
                return {item}
            if isinstance(item, list):
                return set().union(*(dependencies(x) for x in item)) if item else set()
            if isinstance(item, dict):
                return set().union(*(dependencies(x) for x in item.values())) if item else set()
            return set()

        deps = dependencies(body) | {str(x.artifact_id) for x in store.get_manifest(ref).inputs}
        if ref == proof["output_replay_proof_ref"]:
            deps |= {item for item in proof["output_cas_refs"] if item != ref}
            deps.add(proof["output_search_exit_contract_ref"])
        for dependency in deps:
            visit(dependency, pending)
        if ref == packet["admission_ref"]:
            body = admission_sem
        elif body == contract:
            body = json.loads(serialize_loop_artifact(body))
            body["search_ledger"]["events"][0]["timestamp"] = {
                "operational_coordinate": "actual_source_and_s1_check"
            }
        elif body == contract["search_ledger"]:
            body = json.loads(serialize_loop_artifact(body))
            body["events"][0]["timestamp"] = {
                "operational_coordinate": "actual_source_and_s1_check"
            }
        if ref == proof["output_replay_proof_ref"]:
            # Raw proof, store, selected profiles and every original digest
            # were checked above. A semantic address is deliberately not a
            # PDC artifact reference. Never feed it back into a proof issuer.
            body = _j_replay_projection(
                replay=body,
                input_payloads={
                    references[item]: visit(item, pending) for item in proof["input_artifacts"]
                },
                contract=visit(proof["output_search_exit_contract_ref"], pending),
                output_refs=[references[item] for item in proof["output_cas_refs"] if item != ref],
                references=references,
            )
        normalized = _j_reference_projection(body, references)
        digest = "semantic:" + _gx_digest(serialize_loop_artifact(normalized))
        references[ref] = digest
        projected[ref] = normalized
        return normalized

    for ref in raw_bodies:
        visit(ref, set())
    frame = json.loads(serialize_loop_artifact(payloads))
    # Replace whole verified bodies before walking their derivative references;
    # no field-name heuristic strips unknown/outcome data from those bodies.
    frame[OUTCOME_RUN_PATH]["search_exit_contract"] = projected[
        proof["output_search_exit_contract_ref"]
    ]
    frame[OUTCOME_RUN_PATH]["production_loop_run_proof"] = projected[
        outcome["production_loop_run_proof_ref"]
    ]
    frame[OUTCOME_REPLAY_PATH]["replay_proof"] = projected[proof["output_replay_proof_ref"]]
    compared = frame[OUTCOME_REPLAY_PATH]["replay_proof"]
    run = frame[OUTCOME_RUN_PATH]
    run["input_hashes"] = compared["input_hashes"]
    run["output_hash"] = compared["output_hash"]
    run["production_case_outcome"]["final_run_hash"] = compared["output_hash"]
    if current_readback:
        run["http_receipts"]["readback"]["observed_search_exit_contract_hash"] = compared[
            "output_hash"
        ]
    evidence = frame[OUTCOME_RUN_PATH]["recorded_production_evidence"]
    evidence["additional_payloads"] = {
        ref: projected[ref] for ref in evidence["additional_payloads"]
    }
    for ref, record in evidence["records"].items():
        manifest = json.loads(record["manifest_json"])
        # Each coordinate is retained as an explicit comparison coordinate.
        # Raw hash, byte size and complete manifest were checked first.
        manifest["created_at"] = {"operational_coordinate": "cas_emission_time"}
        manifest["byte_size"] = len(serialize_loop_artifact(projected[ref]))
        manifest["artifact_id"] = references[ref]
        manifest["integrity"]["sha256"] = references[ref]
        record["manifest_json"] = _j_reference_projection(manifest, references)
    frame = _j_reference_projection(frame, references)
    witness_semantics, witness_hash, witness_semantic_hash = _j_production_witness_projection(
        witness=outcome["production_default_witness"],
        admission=admission,
        request_ref=packet["request_ref"],
        admission_ref=packet["admission_ref"],
        references=references,
    )
    frame[OUTCOME_RUN_PATH]["production_default_witness"] = witness_semantics
    references[witness_hash] = witness_semantic_hash
    # Whole-family byte hashes are derivative references used by GX. Retain
    # their full values in the real evidence, but expose semantic counterparts
    # only after all component content and clock relationships were verified.
    for path in declared_outputs():
        raw = json.loads(serialize_loop_artifact(payloads[path]))
        normalized = json.loads(serialize_loop_artifact(frame[path]))
        if path == OUTCOME_RUN_PATH:
            raw.pop("gx_validator_status", None)
            raw.pop("gx_validation", None)
            normalized.pop("gx_validator_status", None)
            normalized.pop("gx_validation", None)
        references[_gx_digest(serialize_loop_artifact(raw))] = "semantic:" + _gx_digest(
            serialize_loop_artifact(normalized)
        )
    values = {serialize_loop_artifact(body): projected[ref] for ref, body in raw_bodies.items()}
    values[serialize_loop_artifact(outcome["production_default_witness"])] = witness_semantics
    for path in declared_outputs():
        raw = json.loads(serialize_loop_artifact(payloads[path]))
        normalized = json.loads(serialize_loop_artifact(frame[path]))
        if path == OUTCOME_RUN_PATH:
            raw.pop("gx_validator_status", None)
            raw.pop("gx_validation", None)
            normalized.pop("gx_validator_status", None)
            normalized.pop("gx_validation", None)
        values[serialize_loop_artifact(raw)] = normalized
    return (
        frame,
        references,
        values,
        {
            "raw_admission": raw_admission,
            "typed": typed,
            "typed_replay": typed_replay,
            "store": store,
        },
    )


def _j_normalize_verified_values(
    value: Any, references: dict[str, str], values: dict[bytes, Any]
) -> Any:
    """Reuse full verified payload semantics wherever the same bytes recur."""
    encoded = serialize_loop_artifact(value)
    if encoded in values:
        return values[encoded]
    if isinstance(value, str):
        return references.get(value, value)
    if isinstance(value, list):
        return [_j_normalize_verified_values(item, references, values) for item in value]
    if isinstance(value, dict):
        return {
            references.get(key, key): _j_normalize_verified_values(item, references, values)
            for key, item in value.items()
        }
    return value


def _j_payload_candidates(
    observation: dict[str, Any], root_payload: dict[str, Any], *, request_ref: str
) -> dict[str, Any]:
    contract = observation["search_exit_contract"]
    return {
        "intake_source": root_payload,
        "search_exit_contract": contract,
        "production_loop_run_proof": observation["proof"],
        "outcome_replay": observation["outcome_replay_proof"],
        "search_ledger": contract["search_ledger"],
        "production_workspace": {
            "request_ref": request_ref,
            "workspace_contract": contract["workspace_contract"],
        },
    }


def _j_reference_projection(value: Any, references: dict[str, str]) -> Any:
    """Substitute only complete content addresses already verified in this closure."""
    if isinstance(value, str):
        return references.get(value, value)
    if isinstance(value, list):
        return [_j_reference_projection(item, references) for item in value]
    if isinstance(value, dict):
        return {
            references.get(key, key): _j_reference_projection(item, references)
            for key, item in value.items()
        }
    return value


def _json_snapshot(value: object) -> object:
    try:
        return json.loads(json.dumps(value, allow_nan=False, ensure_ascii=False))
    except (TypeError, ValueError) as exc:
        raise GradedObservationUnmeasurableError("observation_not_finite_json") from exc


def _required_mapping(value: object, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise GradedObservationUnmeasurableError(f"{path}:expected_object")
    return value


def _required_member(value: Mapping[str, Any], key: str, path: str) -> object:
    if key not in value:
        raise GradedObservationUnmeasurableError(f"{path}.{key}:absent")
    if value[key] is None:
        raise GradedObservationUnmeasurableError(f"{path}.{key}:null")
    return value[key]


def _required_text(value: Mapping[str, Any], key: str, path: str) -> str:
    result = _required_member(value, key, path)
    if not isinstance(result, str) or not result.strip():
        raise GradedObservationUnmeasurableError(f"{path}.{key}:expected_nonempty_text")
    return result


def _restore_j_recorded_evidence(
    *, outcome: dict[str, Any], replay_artifact: dict[str, Any], repo_root: Path
) -> tuple[dict[str, Any], _RecordedProductionCAS, dict[str, Any]]:
    """Resolve the pinned demand and every raw recorded payload before projection."""
    from polisyos.core.artifacts import (
        ArtifactManifest,
        ArtifactRef,
        input_ref_from_artifact_ref,
        validate_core_model_json_artifact,
    )
    from polisyos.core.canon import CanonSpec, to_canonical_bytes
    from polisyos.core.contracts.fabric import DataSnapshot
    from polisyos.runtime.quality.proving_ground.pinned_route_demand_home import (
        LAYER3_GX_PINNED_REQUEST_FILENAME,
        resolve_layer3_gx_data_home_selection,
    )
    from polisyos.runtime.quality.workspace.loop import (
        ProductionCaseIntake,
        _verify_production_case_intake,
    )

    packet = outcome["recorded_production_evidence"]
    if (
        not isinstance(packet, dict)
        or set(packet)
        != {
            "schema_version",
            "request_ref",
            "admission_ref",
            "intake_context",
            "records",
            "additional_payloads",
        }
        or packet["schema_version"] != "policyos.gy.recorded_production_cas.v1"
    ):
        raise LoopFamilyCustodyError("production_recorded_evidence_shape_invalid")
    context = packet["intake_context"]
    selection = resolve_layer3_gx_data_home_selection(repo_root, case=outcome["case_id"])
    source = repo_root / selection.data_home_artifact_path(LAYER3_GX_PINNED_REQUEST_FILENAME)
    intake = ProductionCaseIntake.model_validate(
        {**context, "pinned_request": json.loads(source.read_bytes())}
    )
    _verify_production_case_intake(intake, repo_root=repo_root)
    observation = {
        "search_exit_contract": outcome["search_exit_contract"],
        "proof": outcome["production_loop_run_proof"],
        "proof_ref": outcome["production_loop_run_proof_ref"],
        "outcome_replay_proof": replay_artifact["replay_proof"],
    }
    candidates = _j_payload_candidates(
        observation, intake.model_dump(mode="json"), request_ref=packet["request_ref"]
    )
    records, extra = packet["records"], packet["additional_payloads"]
    if not isinstance(records, dict) or not isinstance(extra, dict):
        raise LoopFamilyCustodyError("production_recorded_closure_not_mapping")
    bodies: dict[str, bytes] = {}
    manifests: dict[str, bytes] = {}
    used_extra = set()
    for ref, record in records.items():
        if not isinstance(record, dict) or set(record) != {"manifest_json", "payload_locator"}:
            raise LoopFamilyCustodyError("production_recorded_manifest_or_locator_invalid")
        raw_manifest = record["manifest_json"].encode("utf-8")
        manifest_payload = json.loads(raw_manifest)
        manifest = ArtifactManifest.model_validate(manifest_payload)
        if manifest.model_dump(mode="json", by_alias=True, exclude_none=True) != manifest_payload:
            raise LoopFamilyCustodyError("production_recorded_manifest_raw_shape_drift")
        if manifest.canon is None:
            raise LoopFamilyCustodyError("production_recorded_canonicalizer_missing")
        locator = record["payload_locator"]
        if locator == "additional":
            body = extra[ref]
            used_extra.add(ref)
        else:
            body = candidates[locator]
        raw = to_canonical_bytes(body, CanonSpec(**manifest.canon.model_dump()))
        if (
            str(manifest.artifact_id) != ref
            or "sha256:" + hashlib.sha256(raw).hexdigest() != ref
            or manifest.byte_size != len(raw)
            or manifest.integrity.sha256 != ref.removeprefix("sha256:")
        ):
            raise LoopFamilyCustodyError("production_recorded_payload_or_manifest_hash_drift")
        bodies[ref], manifests[ref] = raw, raw_manifest
    if used_extra != set(extra):
        raise LoopFamilyCustodyError("production_recorded_extra_payload_population_drift")
    store = _RecordedProductionCAS(bodies, manifests)
    proof = observation["proof"]
    seeds = [
        *proof["input_artifacts"],
        *proof["output_cas_refs"],
        observation["proof_ref"],
        outcome["search_exit_contract"]["workspace_contract_ref"],
    ]
    visited = set()
    queue = list(seeds)
    while queue:
        ref = str(queue.pop())
        if ref in visited:
            continue
        store.get_bytes(ref)
        queue.extend(str(item.artifact_id) for item in store.get_manifest(ref).inputs)
        visited.add(ref)
    if visited != set(records) or packet["request_ref"] not in proof["input_artifacts"]:
        raise LoopFamilyCustodyError("production_recorded_complete_closure_identity_drift")
    snapshot_refs = [ref for ref in proof["input_artifacts"] if ref != packet["request_ref"]]
    if snapshot_refs:
        if len(snapshot_refs) != 1:
            raise LoopFamilyCustodyError("production_recorded_snapshot_source_drift")
        (snapshot_ref,) = snapshot_refs
        snapshot = validate_core_model_json_artifact(DataSnapshot, store, snapshot_ref)
        intake_ref = store.intake_ref_for_admission(packet["request_ref"], packet["admission_ref"])
        if (
            not isinstance(intake_ref, ArtifactRef)
            or snapshot.data_ref != intake_ref
            or store.get_manifest(snapshot_ref).inputs
            != [input_ref_from_artifact_ref(intake_ref, role="data_ref")]
        ):
            raise LoopFamilyCustodyError("production_recorded_snapshot_source_drift")
    return packet, store, candidates


def build_accounted_graded_report(
    observations: Sequence[object],
    *,
    classify_verified_observation: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Account for every declared observation slot after actual owner verification.

    The classifier must resolve the actual worker/CAS/source admission. It
    returns the existing graded or non-value projection with an explicit
    ``classification`` key. It cannot return a Boolean approval. Errors become
    typed population members, never zeros or dropped denominator identities.
    This function owns accounting only, not the evidence-verification policy.
    """
    if not isinstance(observations, (list, tuple)):
        raise TypeError("producer_population_must_be_an_ordered_sequence")
    frozen: list[object] = []
    snapshot_errors: dict[int, str] = {}
    for position, row in enumerate(observations):
        try:
            frozen.append(_json_snapshot(row))
        except GradedObservationUnmeasurableError as exc:
            frozen.append(None)
            snapshot_errors[position] = str(exc)
    members: list[dict[str, Any]] = []
    graded: list[dict[str, Any]] = []
    non_value: list[dict[str, Any]] = []
    unreadable: list[dict[str, Any]] = []
    seen: dict[tuple[str, str], int] = {}
    duplicate_positions: set[int] = set()
    identities: dict[int, tuple[str, str]] = {}
    # Complete first pass prevents a repeated run being credited once before
    # a later duplicate is discovered. Both ambiguous positions remain visible.
    for position, raw in enumerate(frozen):
        try:
            row = _required_mapping(raw, "observation")
            proof = _required_mapping(_required_member(row, "proof", "observation"), "proof")
            identity = (
                _required_text(proof, "run_id", "proof"),
                _required_text(proof, "job_id", "proof"),
            )
        except GradedObservationUnmeasurableError:
            continue
        identities[position] = identity
        if identity in seen:
            duplicate_positions.update((seen[identity], position))
        else:
            seen[identity] = position
    for position, raw in enumerate(frozen):
        member: dict[str, Any] = {"population_position": position}
        if position in identities:
            member.update(zip(("run_id", "job_id"), identities[position], strict=True))
        try:
            if position in snapshot_errors:
                raise GradedObservationUnmeasurableError(snapshot_errors[position])
            if position in duplicate_positions:
                raise GradedObservationUnmeasurableError("duplicate_producer_run_identity")
            row = _required_mapping(raw, "observation")
            proof = _required_mapping(_required_member(row, "proof", "observation"), "proof")
            _required_text(proof, "run_id", "proof")
            _required_text(proof, "job_id", "proof")
            contract = _required_mapping(
                _required_member(row, "search_exit_contract", "observation"), "search_exit_contract"
            )
            terminal = _required_mapping(
                _required_member(contract, "terminal_state", "search_exit_contract"),
                "terminal_state",
            )
            _required_text(terminal, "kind", "terminal_state")
            result = _required_mapping(
                _json_snapshot(classify_verified_observation(deepcopy(dict(row)))),
                "verified_classification",
            )
            disposition = _required_text(result, "classification", "verified_classification")
            if disposition not in {"graded", "non_value"}:
                raise GradedObservationUnmeasurableError("unknown_verified_classification")
            # The verifier's projection must refer to this exact observed run.
            if (result.get("run_id"), result.get("job_id")) != identities[position]:
                raise GradedObservationUnmeasurableError("verified_run_identity_drift")
            projected = {key: value for key, value in result.items() if key != "classification"}
            projected["population_position"] = position
            (graded if disposition == "graded" else non_value).append(projected)
            member["classification"] = disposition
        except (
            GradedObservationUnmeasurableError,
            ValueError,
            TypeError,
            KeyError,
            OSError,
        ) as exc:
            member["classification"] = "unmeasurable"
            unreadable.append({**member, "reason": f"{type(exc).__name__}:{exc}"})
        members.append(member)
    declared = set(range(len(frozen)))
    accounted = [
        row["population_position"] for group in (graded, non_value, unreadable) for row in group
    ]
    if len(accounted) != len(declared) or set(accounted) != declared:
        raise RuntimeError("producer_population_accounting_identity_drift")
    # A zero-population or unreadable-member rate is undefined, never numeric0.
    rate = None if unreadable or not frozen else round(len(graded) / len(frozen), 4)
    return {
        "schema_version": "policyos.policy_design_case.layer3_gy.graded_outcome_routing_report.v2",
        "rule_version": "policyos.layer3.gy.graded_outcome_routing.v2",
        "owner": "team-runtime-quality",
        "proof_source": "durable_worker_recomputed",
        "population": {
            "definition": "canonical_producer_production_observations",
            "period": "report_generation",
            "member_count": len(frozen),
            "members": members,
        },
        "graded_outcomes": graded,
        "honest_non_value_outcomes": non_value,
        "unmeasurable_outcomes": unreadable,
        "summary": {
            "grounded_partial_admissible_count": len(graded),
            "capped_decision_grade_count": sum(
                row.get("decision_grade") in {"descriptive_only", "advisory_admissible"}
                for row in graded
            ),
            "floor_relaxation_used_count": sum(
                row.get("floor_relaxation_used") is True for row in graded
            ),
            "unmeasurable_count": len(unreadable),
            "useful_design_rate": rate,
        },
    }


def _build_outcome_run(observation: dict[str, Any]) -> dict[str, Any]:
    contract = dict(observation["search_exit_contract"])
    proof = dict(observation["proof"])
    replay = dict(observation["outcome_replay_proof"])
    terminal = dict(contract.get("terminal_state") or {})
    return {
        "schema_version": "policyos.policy_design_case.layer3_gy.outcome_run.v3",
        "recorded_production_evidence": (
            observation._checked_custody()["recorded_production_evidence"]
            if type(observation) is _VerifiedLoopObservation
            else None
        ),
        "rule_version": "policyos.layer3.gy.outcome_run.v3",
        "owner": "team-runtime-quality",
        "case_id": "ua-msme-affordable-loans-2022",
        "fixture_id": str(observation["fixture_id"]),
        "proof_source": "production_http_route_recomputed",
        "trigger_kind": str(observation["trigger_kind"]),
        "http_receipts": dict(observation["http_receipts"]),
        "gx_validator_status": str(observation["gx_validator_status"]),
        "production_case_outcome": dict(observation["production_case_outcome"]),
        "production_default_witness": dict(observation["production_default_witness"]),
        "terminal_outcome": str(terminal.get("kind") or ""),
        "useful_design_credit": (
            _classify_production_observation(observation, dict(observation))["useful_design_credit"]
            if type(observation) is _VerifiedLoopObservation
            else None
        ),
        "evidence_kind": contract.get("evidence_kind"),
        "decision_grade": contract.get("decision_grade"),
        "evidence_ladder_rung": contract.get("evidence_ladder_rung"),
        "producer_roots": list(replay.get("producer_roots") or []),
        "incompleteness": dict(contract.get("incompleteness_record") or {}),
        "input_hashes": dict(replay.get("input_hashes") or {}),
        "output_hash": str(replay.get("output_hash") or ""),
        "search_exit_contract_ref": str(proof["output_search_exit_contract_ref"]),
        "production_loop_run_proof_ref": str(observation["proof_ref"]),
        "outcome_replay_proof_ref": str(proof["output_replay_proof_ref"]),
        "cas_resolution_checks": list(observation["cas_resolution_checks"]),
        "artifacts_index": dict(observation["artifacts_index"]),
        "production_loop_run_proof": proof,
        "search_exit_contract": contract,
    }


def _validate_loop_epoch_partition(
    repo_root: Path,
    generated: dict[str, Any],
    issues: list[dict[str, str]],
) -> None:
    """Reconcile complete current/history ownership and immutable v1 bytes."""
    families = generated.get("family")
    if not isinstance(families, list) or any(not isinstance(row, dict) for row in families):
        issues.append({"code": "layer3_gy_loop_epoch_families_invalid"})
        families = []
    for family_id, expected, lifecycle in (
        (FAMILY_ID, declared_outputs(), "generated_committed"),
        (HISTORY_FAMILY_ID, list(HISTORICAL_LOOP_OUTPUTS_SHA256), "source_committed"),
    ):
        matches = [row for row in families if row.get("id") == family_id]
        if len(matches) != 1:
            issues.append(
                {"code": "layer3_gy_loop_epoch_family_identity_invalid", "family": family_id}
            )
        for family in matches:
            outputs = family.get("outputs")
            if (
                not isinstance(outputs, list)
                or any(not isinstance(path, str) for path in outputs)
                or len(outputs) != len(set(outputs))
                or set(outputs) != set(expected)
            ):
                issues.append(
                    {"code": "layer3_gy_loop_epoch_output_population_invalid", "family": family_id}
                )
            if (
                family.get("lifecycle") != lifecycle
                or family.get("stale_output_behavior") != "fail"
            ):
                issues.append({"code": "layer3_gy_loop_epoch_custody_invalid", "family": family_id})
            if family_id == HISTORY_FAMILY_ID:
                if family.get("source_integrity_sha256") != HISTORICAL_LOOP_OUTPUTS_SHA256:
                    issues.append(
                        {
                            "code": "layer3_gy_loop_epoch_history_hash_declaration_invalid",
                            "family": family_id,
                        }
                    )
                if (
                    family.get("workflow")
                    != "tools/quality/validation/check_layer3_gy_loop_artifacts.py"
                ):
                    issues.append(
                        {"code": "layer3_gy_loop_epoch_history_owner_invalid", "family": family_id}
                    )
        for path in expected:
            claimants = [
                str(row.get("id"))
                for row in families
                if isinstance(row.get("outputs"), list) and path in row["outputs"]
            ]
            if claimants != [family_id]:
                issues.append({"code": "layer3_gy_loop_epoch_output_owner_conflict", "path": path})
    for path, expected_hash in HISTORICAL_LOOP_OUTPUTS_SHA256.items():
        try:
            raw = (repo_root / path).read_bytes()
        except (OSError, UnicodeError) as error:
            issues.append(
                {
                    "code": "layer3_gy_loop_epoch_history_unreadable",
                    "path": path,
                    "reason": str(error),
                }
            )
        else:
            if "sha256:" + hashlib.sha256(raw).hexdigest() != expected_hash:
                issues.append({"code": "layer3_gy_loop_epoch_history_changed", "path": path})


def _validate_source_artifact_integrity(
    repo_root: Path,
    family: dict[str, Any],
    issues: list[dict[str, str]],
) -> None:
    integrity = family.get("source_integrity_sha256")
    if not isinstance(integrity, dict):
        issues.append({"code": "layer3_gy_source_integrity_manifest_missing"})
        return
    for output in (MANIFEST_PATH, BENCHMARK_PATH):
        expected = str(integrity.get(output) or "")
        if not expected:
            issues.append({"code": "layer3_gy_source_integrity_digest_missing", "path": output})
            continue
        path = repo_root / output
        if not path.is_file():
            issues.append({"code": "layer3_gy_source_output_missing", "path": output})
            continue
        actual = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != expected:
            issues.append(
                {
                    "code": "layer3_gy_source_output_integrity_drift",
                    "path": output,
                    "expected": expected,
                    "actual": actual,
                }
            )


def _build_graded_outcome_report(observations: list[dict[str, Any]]) -> dict[str, Any]:
    originals = tuple(observations)

    def classify(snapshot: dict[str, Any]) -> dict[str, Any]:
        candidates = [
            row
            for row in originals
            if isinstance(row, dict)
            and isinstance(row.get("proof"), dict)
            and row["proof"].get("run_id") == snapshot["proof"]["run_id"]
            and row["proof"].get("job_id") == snapshot["proof"]["job_id"]
        ]
        if len(candidates) != 1:
            raise GradedObservationUnmeasurableError("production_run_identity_not_unique")
        return _classify_production_observation(candidates[0], snapshot)

    return build_accounted_graded_report(observations, classify_verified_observation=classify)


def resolve_recorded_graded_terminal(repo_root: Path, *, case_id: str) -> dict[str, Any]:
    """Join one committed graded routing row to its verified case, run and exit.

    This read-only projection may cap a W12.D result. It never grants fresh GX
    admission or substitutes a different case or a historical report.
    """
    issues: list[dict[str, str]] = []
    try:
        report = _read_json(repo_root / GRADED_OUTCOME_PATH, issues)
        rows = report.get("graded_outcomes")
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            return {}
        row = rows[0]
        outcome = _read_json(repo_root / OUTCOME_RUN_PATH, issues)
        replay = _read_json(repo_root / OUTCOME_REPLAY_PATH, issues)
        if (
            issues
            or not case_id
            or outcome.get("case_id") != case_id
            or replay.get("case_id") != case_id
        ):
            return {}
        proof = outcome.get("production_loop_run_proof")
        if (
            not isinstance(proof, dict)
            or not isinstance(report.get("summary"), dict)
            or not isinstance(report.get("population"), dict)
            or report["population"].get("member_count") != 1
            or row.get("case_id", case_id) != case_id
            or not outcome.get("fixture_id")
            or row.get("fixture_id") != outcome["fixture_id"]
            or any(not proof.get(key) or row.get(key) != proof[key] for key in ("run_id", "job_id"))
            or row.get("terminal_state") != outcome.get("terminal_outcome")
            or row.get("decision_grade") != outcome.get("decision_grade")
            or row.get("output_search_exit_contract_ref")
            != proof.get("output_search_exit_contract_ref")
            or row.get("output_search_exit_contract_ref") != outcome.get("search_exit_contract_ref")
        ):
            return {}
        _validate_graded_outcome_report(report, issues)
        _validate_outcome_terminal_and_replay(outcome, replay, issues)
        _validate_gx_status_fields(outcome, issues)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}
    return {} if issues else {**row, "case_id": case_id}


def _validate_graded_outcome_report(
    report: dict[str, Any],
    issues: list[dict[str, str]],
) -> None:
    if report.get("schema_version") != (
        "policyos.policy_design_case.layer3_gy.graded_outcome_routing_report.v2"
    ):
        issues.append({"code": "layer3_gy_graded_outcome_schema_version_invalid"})
    outcomes = report.get("graded_outcomes")
    if not isinstance(outcomes, list):
        issues.append({"code": "layer3_gy_graded_outcomes_missing"})
        return
    for index, outcome in enumerate(outcomes):
        if not isinstance(outcome, dict):
            issues.append({"code": "layer3_gy_graded_outcome_not_object", "index": str(index)})
            continue
        if outcome.get("terminal_state") != "grounded_partial_admissible":
            issues.append(
                {
                    "code": "layer3_gy_graded_outcome_terminal_invalid",
                    "index": str(index),
                }
            )
        if outcome.get("conversion_outcome") != "publish-with-limitation":
            issues.append(
                {
                    "code": "layer3_gy_graded_outcome_conversion_invalid",
                    "index": str(index),
                }
            )
        if outcome.get("decision_grade") not in {
            "descriptive_only",
            "advisory_admissible",
        }:
            issues.append(
                {
                    "code": "layer3_gy_graded_outcome_decision_grade_uncapped",
                    "index": str(index),
                }
            )
        if not outcome.get("limitation_refs"):
            issues.append(
                {
                    "code": "layer3_gy_graded_outcome_limitation_missing",
                    "index": str(index),
                }
            )
        may_not_use_for = set(outcome.get("may_not_use_for") or [])
        if not may_not_use_for or "production_decision" not in may_not_use_for:
            issues.append(
                {
                    "code": "layer3_gy_graded_outcome_deny_list_missing",
                    "index": str(index),
                }
            )
        if outcome.get("floor_relaxation_used") is not False:
            issues.append(
                {
                    "code": "layer3_gy_graded_outcome_floor_relaxation_used",
                    "index": str(index),
                }
            )
        ref = str(outcome.get("output_search_exit_contract_ref") or "")
        if not _looks_like_sha256_ref(ref):
            issues.append(
                {
                    "code": "layer3_gy_graded_outcome_contract_ref_invalid",
                    "index": str(index),
                }
            )
    non_value = report.get("honest_non_value_outcomes")
    if not isinstance(non_value, list):
        issues.append({"code": "layer3_gy_honest_non_value_outcomes_missing"})
        return
    for index, outcome in enumerate(non_value):
        if not isinstance(outcome, dict):
            issues.append(
                {"code": "layer3_gy_honest_non_value_outcome_not_object", "index": str(index)}
            )
            continue
        if outcome.get("terminal_state") not in {
            "grounded_abstention",
            "search_ceiling_repair_required",
            "acquisition_required",
            "a_spec_gap",
            "tool_failure",
            "composition_invalid",
            "recursive_blocked",
            "budget_exhausted",
            "human_decision_required",
        }:
            issues.append(
                {"code": "layer3_gy_honest_non_value_terminal_invalid", "index": str(index)}
            )
        if outcome.get("useful_design_credit") is not False:
            issues.append({"code": "layer3_gy_honest_non_value_forced_useful", "index": str(index)})
        if outcome.get("incompleteness_recorded") is not True:
            issues.append(
                {"code": "layer3_gy_honest_non_value_incompleteness_missing", "index": str(index)}
            )
    summary = report.get("summary")
    if isinstance(summary, dict):
        population = report.get("population")
        unreadable = report.get("unmeasurable_outcomes")
        if not isinstance(population, dict) or not isinstance(unreadable, list):
            issues.append({"code": "layer3_gy_graded_population_unaccounted"})
            return
        count = population.get("member_count")
        members = population.get("members")
        if type(count) is not int or count < 0 or not isinstance(members, list):
            issues.append({"code": "layer3_gy_graded_population_invalid"})
            return
        groups = (("graded", outcomes), ("non_value", non_value), ("unmeasurable", unreadable))
        expected_members = []
        for classification, rows in groups:
            for row in rows:
                if not isinstance(row, dict) or type(row.get("population_position")) is not int:
                    issues.append({"code": "layer3_gy_graded_population_member_invalid"})
                    return
                member = {
                    "population_position": row["population_position"],
                    "classification": classification,
                }
                for key in ("run_id", "job_id"):
                    if key in row:
                        member[key] = row[key]
                expected_members.append(member)
        positions = [row["population_position"] for row in expected_members]
        if (
            len(positions) != count
            or set(positions) != set(range(count))
            or sorted(expected_members, key=lambda row: row["population_position"]) != members
        ):
            issues.append({"code": "layer3_gy_graded_population_identity_drift"})
        if any(not isinstance(row.get("reason"), str) or not row["reason"] for row in unreadable):
            issues.append({"code": "layer3_gy_graded_unmeasurable_reason_missing"})
        expected_rate = None if unreadable or count == 0 else round(len(outcomes) / count, 4)
        if summary.get("useful_design_rate") != expected_rate:
            issues.append({"code": "layer3_gy_useful_design_rate_drift"})


def validate_outcome_run(
    outcome: dict[str, Any],
    replay_artifact: dict[str, Any],
    issues: list[dict[str, str]],
) -> None:
    """Require the terminal/replay contract and actual fresh complete GX admission."""
    _validate_outcome_terminal_and_replay(outcome, replay_artifact, issues)
    _validate_current_gx_admission(outcome, replay_artifact, issues)


def _has_finalized_control_store_observation(proof: Mapping[str, Any]) -> bool:
    """Check the worker proof's observed store read without treating it as HTTP evidence."""

    checks = proof.get("surface_reads_checked")
    if not isinstance(checks, list) or any(not isinstance(item, str) for item in checks):
        return False
    required_checks = {
        "control_store_current_execution_completed_job_record",
        "served_control_job_status_not_established",
    }
    if not required_checks.issubset(checks) or "runs_readback" in checks:
        return False
    readbacks = proof.get("surface_readbacks")
    if not isinstance(readbacks, list) or len(readbacks) != 1:
        return False
    readback = readbacks[0]
    if not isinstance(readback, Mapping):
        return False
    expected_ref = proof.get("output_search_exit_contract_ref")
    return (
        readback.get("surface") == "control_plane_store"
        and readback.get("read_method")
        == "ControlPlaneStore.current_execution_completed_job_record"
        and readback.get("requested_endpoint") == proof.get("endpoint")
        and readback.get("job_id") == proof.get("job_id")
        and readback.get("run_id") == proof.get("run_id")
        and readback.get("observed_job_state") == "completed"
        and readback.get("observed_search_exit_contract_ref") == expected_ref
        and readback.get("matched_search_exit_contract_ref") is True
    )


def _selected_output_profile_chain_issues(
    contract: Mapping[str, Any],
    proof: Mapping[str, Any],
    replay: Mapping[str, Any],
    readback: Mapping[str, Any] | None,
    artifacts_index: Mapping[str, Any] | None = None,
    *,
    artifact_store: object | None = None,
) -> list[dict[str, str]]:
    """Require the producer-selected output view to survive proof and fresh GET."""

    from pydantic import ValidationError

    from polisyos.runtime.quality.authority import (
        OutputCASManifestProfileRefusalError,
        output_cas_manifest_profiles_from_contract,
    )

    try:
        selected = output_cas_manifest_profiles_from_contract(
            contract,
            artifact_store=artifact_store,
            require_resolution=True,
            expected_run_id=(proof.get("run_id") if isinstance(proof.get("run_id"), str) else None),
            expected_job_id=(proof.get("job_id") if isinstance(proof.get("job_id"), str) else None),
        )
        expected = [item.model_dump(mode="json") for item in selected]
    except OutputCASManifestProfileRefusalError as exc:
        if exc.code == "measurement_root_selected_profile_missing":
            return [{"code": "layer3_gy_measurement_root_selected_profile_missing"}]
        return [{"code": "layer3_gy_selected_output_profile_contract_invalid"}]
    except (TypeError, ValueError, ValidationError):
        return [{"code": "layer3_gy_selected_output_profile_contract_invalid"}]

    issues: list[dict[str, str]] = []
    if not isinstance(contract.get("artifact_envelopes"), list):
        return [{"code": "layer3_gy_selected_output_profile_contract_invalid"}]
    proof_version = proof.get("schema_version")
    replay_version = replay.get("schema_version")
    proof_profiles = proof.get("output_cas_manifest_profiles")
    replay_profiles = replay.get("output_cas_manifest_profiles")
    if (proof_version == "policyos.policy_design_case.layer3_gy_loop.v2") != (
        replay_version == "policyos.runtime.outcome_replay_proof.v2"
    ):
        issues.append({"code": "layer3_gy_selected_output_profile_schema_pair_drift"})
    if proof_version == "policyos.policy_design_case.layer3_gy_loop.v2":
        if proof_profiles != expected:
            issues.append({"code": "layer3_gy_selected_output_profile_run_proof_drift"})
    elif expected:
        issues.append({"code": "layer3_gy_selected_output_profile_run_proof_version_missing"})
    if replay_version == "policyos.runtime.outcome_replay_proof.v2":
        if replay_profiles != expected:
            issues.append({"code": "layer3_gy_selected_output_profile_replay_drift"})
    elif expected:
        issues.append({"code": "layer3_gy_selected_output_profile_replay_version_missing"})

    if readback is not None:
        if not (
            proof_version == "policyos.policy_design_case.layer3_gy_loop.v2"
            and replay_version == "policyos.runtime.outcome_replay_proof.v2"
        ):
            issues.append({"code": "layer3_gy_selected_output_profile_current_schema_missing"})
        if readback.get("observed_search_exit_contract_ref") != proof.get(
            "output_search_exit_contract_ref"
        ):
            issues.append({"code": "layer3_gy_selected_output_profile_get_contract_ref_drift"})
        if readback.get("observed_search_exit_contract_hash") != replay.get("output_hash"):
            issues.append({"code": "layer3_gy_selected_output_profile_get_contract_hash_drift"})
        if readback.get("observed_output_cas_manifest_profiles") != expected:
            issues.append({"code": "layer3_gy_selected_output_profile_get_projection_drift"})
    elif expected or proof_version == "policyos.policy_design_case.layer3_gy_loop.v2":
        issues.append({"code": "layer3_gy_selected_output_profile_get_receipt_missing"})
    if artifacts_index is not None:
        if artifacts_index.get("output_cas_manifest_profiles") != expected:
            issues.append({"code": "layer3_gy_selected_output_profile_artifacts_index_drift"})
    elif proof_version == "policyos.policy_design_case.layer3_gy_loop.v2":
        issues.append({"code": "layer3_gy_selected_output_profile_artifacts_index_missing"})
    return issues


def _runtime_proof_shape_matches_history(
    model: BaseModel,
    raw_payload: Mapping[str, Any],
    *,
    by_alias: bool = False,
) -> bool:
    """Preserve exact v1 bytes while accepting the additive v2 proof field."""

    dumped = model.model_dump(mode="json", by_alias=by_alias)
    schema_version = raw_payload.get("schema_version")
    if (
        schema_version
        in {
            "policyos.policy_design_case.layer3_gy_loop.v1",
            "policyos.runtime.outcome_replay_proof.v1",
        }
        and "output_cas_manifest_profiles" not in raw_payload
    ):
        dumped.pop("output_cas_manifest_profiles", None)
    return dumped == dict(raw_payload)


def _validate_outcome_terminal_and_replay(
    outcome: dict[str, Any],
    replay_artifact: dict[str, Any],
    issues: list[dict[str, str]],
) -> None:
    """Recompute the GY-L outcome claims from the production run payloads."""

    from pydantic import ValidationError

    from polisyos.core.canon import CanonSpec, to_canonical_bytes
    from polisyos.runtime.quality.authority import (
        OutcomeReplayProof,
        ProductionLoopRunProof,
    )
    from tools.quality.validation.gy_evidence_canon import canonical_evidence_hash

    if outcome.get("trigger_kind") != "http_control_route":
        issues.append({"code": "layer3_gy_outcome_direct_helper_rejected"})
    if outcome.get("proof_source") != "production_http_route_recomputed":
        issues.append({"code": "layer3_gy_outcome_hand_authored_proof_rejected"})
    proof_payload = outcome.get("production_loop_run_proof")
    contract = outcome.get("search_exit_contract")
    replay_payload = replay_artifact.get("replay_proof")
    if not isinstance(proof_payload, dict):
        issues.append({"code": "layer3_gy_outcome_production_proof_missing"})
        return
    if not isinstance(contract, dict):
        issues.append({"code": "layer3_gy_outcome_search_exit_contract_missing"})
        return
    if not isinstance(replay_payload, dict):
        issues.append({"code": "layer3_gy_outcome_replay_proof_missing"})
        return
    try:
        proof = ProductionLoopRunProof.model_validate(proof_payload)
        replay = OutcomeReplayProof.model_validate(replay_payload)
    except ValidationError:
        issues.append({"code": "layer3_gy_outcome_typed_proof_invalid"})
        return

    receipts = outcome.get("http_receipts")
    launch = receipts.get("launch") if isinstance(receipts, dict) else None
    readback = receipts.get("readback") if isinstance(receipts, dict) else None
    if not isinstance(launch, dict) or (
        launch.get("method") != "POST"
        or launch.get("surface") != "/api/v1/control/runs"
        or launch.get("status_code") != 200
        or launch.get("job_id") != proof.job_id
        or launch.get("run_id") != proof.run_id
    ):
        issues.append({"code": "layer3_gy_outcome_http_launch_receipt_invalid"})
    if not isinstance(readback, dict) or (
        readback.get("method") != "GET"
        or readback.get("status_code") != 200
        or readback.get("observed_state") != "completed"
        or readback.get("surface") != f"/api/v1/control/jobs/{proof.job_id}"
    ):
        issues.append({"code": "layer3_gy_outcome_http_readback_receipt_invalid"})

    terminal = contract.get("terminal_state")
    terminal_kind = terminal.get("kind") if isinstance(terminal, dict) else None
    accepted_terminals = {
        "grounded_partial_admissible",
        "grounded_abstention",
        "search_ceiling_repair_required",
        "acquisition_required",
        "a_spec_gap",
        "tool_failure",
        "composition_invalid",
        "recursive_blocked",
        "budget_exhausted",
        "human_decision_required",
    }
    if terminal_kind not in accepted_terminals:
        issues.append({"code": "layer3_gy_outcome_terminal_invalid"})
    if terminal_kind != outcome.get("terminal_outcome"):
        issues.append({"code": "layer3_gy_outcome_terminal_projection_drift"})
    if terminal_kind in {"grounded_partial_admissible", "grounded_admissible"}:
        issues.append({"code": "layer3_gy_positive_original_construct_admission_owner_missing"})
    elif (
        outcome.get("useful_design_credit") is not False
        and outcome.get("useful_design_credit") is not None
    ):
        issues.append({"code": "layer3_gy_outcome_non_value_credit_rejected"})
    gx_case_outcome = outcome.get("production_case_outcome")
    if not isinstance(gx_case_outcome, dict) or (
        gx_case_outcome.get("case_id") != outcome.get("case_id")
        or gx_case_outcome.get("outcome_kind") != terminal_kind
        or gx_case_outcome.get("useful_design_credit") is not outcome.get("useful_design_credit")
        or not _looks_like_sha256_ref(str(gx_case_outcome.get("final_run_hash") or ""))
        or gx_case_outcome.get("input_artifact_ref") not in replay.input_hashes
    ):
        issues.append({"code": "layer3_gy_outcome_gx_terminal_drift"})
    if not contract.get("incompleteness_record") or not outcome.get("incompleteness"):
        issues.append({"code": "layer3_gy_outcome_incompleteness_missing"})
    boundary = contract.get("authority_boundary")
    expected_evidence_kind = boundary.get("evidence_kind") if isinstance(boundary, dict) else None
    expected_decision_grade = (
        boundary.get("decision_grade") if isinstance(boundary, dict) else "unsupported"
    ) or "unsupported"
    if contract.get("evidence_kind") != expected_evidence_kind:
        issues.append({"code": "layer3_gy_outcome_evidence_kind_drift"})
    if contract.get("decision_grade") != expected_decision_grade:
        issues.append({"code": "layer3_gy_outcome_decision_grade_drift"})
    if contract.get("evidence_ladder_rung") != (expected_evidence_kind or "none"):
        issues.append({"code": "layer3_gy_outcome_ladder_rung_drift"})

    recomputed_output_hash = canonical_evidence_hash(contract)
    if (
        replay.output_hash != recomputed_output_hash
        or outcome.get("output_hash") != recomputed_output_hash
    ):
        issues.append({"code": "layer3_gy_outcome_replay_output_drift"})
    if replay.replay_levels != ["A", "B", "C"] or any(
        level.status != "verified" for level in replay.level_proofs
    ):
        issues.append({"code": "layer3_gy_outcome_replay_levels_invalid"})
    if not replay.input_hashes or replay.input_hashes != outcome.get("input_hashes"):
        issues.append({"code": "layer3_gy_outcome_input_hash_drift"})
    if not replay.producer_roots or replay.producer_roots != outcome.get("producer_roots"):
        issues.append({"code": "layer3_gy_outcome_producer_roots_missing"})

    selected_readback = readback if isinstance(readback, dict) else None
    issues.extend(
        _selected_output_profile_chain_issues(
            contract,
            proof_payload,
            replay_payload,
            selected_readback,
            outcome.get("artifacts_index")
            if isinstance(outcome.get("artifacts_index"), dict)
            else None,
        )
    )

    cas_checks = outcome.get("cas_resolution_checks")
    resolved_refs = {
        str(item.get("artifact_ref"))
        for item in cas_checks or []
        if isinstance(item, dict) and item.get("resolved") is True
    }
    if any(
        item.get("payload_sha256") != item.get("artifact_ref")
        for item in cas_checks or []
        if isinstance(item, dict) and item.get("resolved") is True
    ):
        issues.append({"code": "layer3_gy_outcome_cas_content_hash_drift"})
    if not set(proof.output_cas_refs) <= resolved_refs:
        issues.append({"code": "layer3_gy_outcome_cas_resolution_missing"})
    proof_ref = str(outcome.get("production_loop_run_proof_ref") or "")
    recomputed_proof_ref = (
        "sha256:"
        + hashlib.sha256(
            to_canonical_bytes(proof_payload, CanonSpec(forbid_floats=False))
        ).hexdigest()
    )
    if proof_ref not in resolved_refs or proof_ref != recomputed_proof_ref:
        issues.append({"code": "layer3_gy_outcome_production_proof_content_drift"})
    artifacts_index = outcome.get("artifacts_index")
    if not isinstance(artifacts_index, dict) or any(
        key not in artifacts_index for key in proof.artifacts_index_refs
    ):
        issues.append({"code": "layer3_gy_outcome_artifacts_index_resolution_missing"})
    if proof.output_replay_proof_ref != outcome.get("outcome_replay_proof_ref"):
        issues.append({"code": "layer3_gy_outcome_replay_ref_drift"})
    if proof.control_store_state_transitions != ["pending", "running", "completed"]:
        issues.append({"code": "layer3_gy_outcome_store_transitions_invalid"})
    if not _has_finalized_control_store_observation(proof.model_dump(mode="json", by_alias=True)):
        issues.append({"code": "layer3_gy_outcome_control_store_observation_invalid"})


def _run_durable_workspace_loop_proof(
    *,
    fixture_id: str,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Return only the proof payload for compatibility with older tests."""

    return _run_durable_workspace_loop_observation(
        fixture_id=fixture_id,
        repo_root=(repo_root or Path.cwd()).resolve(),
        catalog_mode="slice0_fixture",
    )["proof"]


def _run_durable_workspace_loop_observation(
    *,
    fixture_id: str,
    repo_root: Path,
    catalog_mode: str,
) -> dict[str, Any]:
    from polisyos.core.artifacts.manifest import SchemaInfo, input_ref_from_artifact_ref
    from polisyos.core.artifacts.store import PutOptions
    from polisyos.core.canon import CanonSpec
    from polisyos.core.contracts.fabric import DataSnapshot
    from polisyos.data_forge.read_api.catalog import build_slice0_fixture_catalog_graph
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.container import RuntimeContainerOverrides
    from polisyos.runtime.http.execution_policy import RuntimeExecutionPolicyResolver
    from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService
    from polisyos.runtime.http.services.control_registry_providers import (
        resolve_control_registry_providers,
    )
    from polisyos.runtime.http.services.control_worker import ControlWorker
    from polisyos.runtime.quality.authority import (
        OutcomeReplayProof,
        ProductionLoopRunProof,
        output_cas_manifest_profiles_from_contract,
    )
    from polisyos.runtime.quality.open_world_risk import PromotionRuntime

    try:
        from fastapi.testclient import TestClient
    except ModuleNotFoundError as exc:  # pragma: no cover - runtime dependency gate
        raise RuntimeError("FastAPI TestClient is required for production-route proof") from exc

    request = CanonicalLoopRequest(fixture_id=fixture_id, catalog_mode=catalog_mode)
    fixed_now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
    uuid_iter = _deterministic_uuid_sequence(f"gy-loop-proof:{catalog_mode}:{fixture_id}")
    if catalog_mode == "production":
        catalog_root = repo_root / "production_data/datasets_full_phase3full_20260327_183054"
        catalog_path = catalog_root / "dataset_catalog.duckdb"
        if not catalog_path.is_file():
            raise RuntimeError("GY-L production catalog prerequisite missing: " + str(catalog_path))
        from polisyos.data_forge.domains.catalog.knowledge.search import DatasetCatalogGraph

        catalog_graph = DatasetCatalogGraph(catalog_path, catalog_root)
        from polisyos.runtime.quality.proving_ground.pinned_route_demand_home import (
            LAYER3_GX_PINNED_REQUEST_FILENAME,
            resolve_layer3_gx_data_home_selection,
        )
        from polisyos.runtime.quality.workspace.loop import (
            ProductionCaseIntake,
            ProductionCaseScope,
            load_workspace_fixture_manifest,
        )

        selection = resolve_layer3_gx_data_home_selection(repo_root, case="ua-msme")
        request_path = repo_root / selection.data_home_artifact_path(
            LAYER3_GX_PINNED_REQUEST_FILENAME
        )
        request_raw = request_path.read_bytes()
        scope = load_workspace_fixture_manifest(fixture_id)
        pinned = json.loads(request_raw)
        root_payload = ProductionCaseIntake(
            pinned_request=pinned,
            scope=ProductionCaseScope(
                case_id=pinned["case_id"],
                construct_scope_query=scope.construct_scope_query,
                jurisdiction=scope.jurisdiction,
                population=scope.population,
                time_horizon=scope.time_horizon,
            ),
            scope_source_fixture_id=fixture_id,
            scope_source_sha256="sha256:"
            + hashlib.sha256((repo_root / MANIFEST_PATH).read_bytes()).hexdigest(),
            requested_posture="governed",
            request_source_path=request_path.relative_to(repo_root).as_posix(),
            request_source_sha256="sha256:" + hashlib.sha256(request_raw).hexdigest(),
        ).model_dump(mode="json")
        gx_validator_status = "not_measured"
    elif catalog_mode == "slice0_fixture":
        catalog_graph = None
        root_payload = {"fixture_id": fixture_id, "root": True}
        gx_validator_status = "not_applicable_slice0_fixture"
    else:
        raise ValueError(f"unsupported catalog_mode: {catalog_mode}")

    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.http.security import build_fixture_identity_claims

    identity = build_fixture_identity_claims()
    with (
        tempfile.TemporaryDirectory(prefix=f"polisyos-gy-loop-proof-{fixture_id}-") as tmp,
        tenant_scope(None, tenant_id=identity.tenant_id, cell_id=identity.cell_id),
    ):
        root = Path(tmp)
        cas_root = root / ".polisyos"
        from polisyos.runtime.http.dependencies import build_runtime_api_context

        runtime_context = build_runtime_api_context(
            cas_root=cas_root, core_runs_root=cas_root / "runs"
        )
        store = runtime_context.store
        root_ref = store.put_json(
            root_payload,
            PutOptions(
                kind="gy.loop.proof.root",
                media_type="application/json",
                schema=SchemaInfo(name="polisyos.gy.loop.proof.root", version="1.0"),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        snapshot_ref = store.put_json(
            DataSnapshot(data_ref=root_ref),
            PutOptions(
                kind=DataSnapshot.ARTIFACT_KIND,
                media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                    version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
                ),
                inputs=[input_ref_from_artifact_ref(root_ref, role="data_ref")],
            ),
            return_selected_profile=True,
        )
        if catalog_graph is None:
            catalog_graph = build_slice0_fixture_catalog_graph(root / "catalog")
        catalog_before = catalog_graph._store._fetch_source_identities()
        http_request = request.http_body(snapshot_ref, root_ref)
        providers = resolve_control_registry_providers(gy_catalog_graph=catalog_graph)
        with ExitStack() as stack:
            production_witness = None
            if catalog_mode == "production":
                production_witness = _ProductionDefaultWitness()
                production_witness.install(stack)
            stack.enter_context(
                patch(
                    "polisyos.core.run.context.new_run_id",
                    return_value=f"run-gy-loop-proof-{fixture_id}",
                )
            )
            for target in (
                "polisyos.runtime.http.services.control.run_lifecycle.uuid.uuid4",
                "polisyos.runtime.http.services.control.workspace_loop_transition.uuid.uuid4",
                "polisyos.runtime.http.services.control_worker.uuid.uuid4",
            ):
                stack.enter_context(patch(target, side_effect=lambda: next(uuid_iter)))
            stack.enter_context(
                patch(
                    "polisyos.runtime.http.services.control_plane_store._utc_now",
                    return_value=fixed_now,
                )
            )
            stack.enter_context(
                patch(
                    "polisyos.runtime.quality.acquisition_planner._utc",
                    return_value=fixed_now,
                )
            )
            stack.enter_context(
                patch(
                    "polisyos.runtime.quality.workspace.loop._utc_now",
                    return_value=fixed_now,
                )
            )
            decision_validity_service = ControlPlaneService.build_decision_validity_owner(store)
            promotion_runtime = PromotionRuntime(
                store=store,
                completed_epoch_batches=decision_validity_service,
                signature_verifier=runtime_context.signature_verifier,
            )
            service = ControlPlaneService(
                cas_root=cas_root,
                core_runs_root=cas_root / "runs",
                artifact_store=store,
                registry_providers=providers,
                decision_validity_service=decision_validity_service,
                promotion_runtime=promotion_runtime,
                repo_root=repo_root.resolve(),
                policy_resolver=RuntimeExecutionPolicyResolver(
                    default_profile="dev",
                    worker_backend="external",
                    state_store_backend="sqlite",
                    sqlite_path=str(root / "control_plane.sqlite3"),
                    postgres_dsn=None,
                ),
            )
            from polisyos.runtime.quality.workspace.loop import WorkspaceLoop

            exit_capture = _LiveLoopExitCapture(store)
            original_verifier = WorkspaceLoop._verifier_certified_envelope
            selected_run_name = (
                "_run_workspace_production_case"
                if catalog_mode == "production"
                else "_run_workspace_loop_fixture"
            )
            original_run = getattr(service, selected_run_name)

            def observe_verifier(loop: Any, *args: Any, **kwargs: Any) -> BaseModel:
                envelope = original_verifier(loop, *args, **kwargs)
                exit_capture.observe_envelope(loop, envelope)
                return envelope

            def observe_run(
                *, job: Any, **kwargs: Any
            ) -> BaseModel | tuple[BaseModel, tuple[object, ...]]:
                # Delegate the complete actual production or fixture arguments.
                # No fixture invocation substitutes for a production request.
                result = original_run(job=job, **kwargs)
                if catalog_mode == "slice0_fixture":
                    contract, _producer_profile_witnesses = result
                else:
                    contract = result
                exit_capture.observe_contract(contract, job.job_id)
                return result

            stack.enter_context(
                patch.object(WorkspaceLoop, "_verifier_certified_envelope", new=observe_verifier)
            )
            stack.enter_context(patch.object(service, selected_run_name, new=observe_run))
            service._worker = ControlWorker(
                store=service._control_store,
                handler=service._process_control_job,
                worker_id=(f"control-worker-gy-loop-proof-{catalog_mode}-{_slug(fixture_id)}"),
            )
            app = create_runtime_api_app(
                cas_root=cas_root,
                core_runs_root=cas_root / "runs",
                enable_security_middlewares=False,
                allow_fixture_identity=True,
                container_overrides=RuntimeContainerOverrides(
                    runtime_api_context=runtime_context,
                    decision_validity_service=decision_validity_service,
                    control_service=service,
                ),
            )
            try:
                with TestClient(app) as client:
                    launch_response = client.post(
                        "/api/v1/control/runs",
                        json=http_request,
                        headers={"X-Request-ID": request.http_request_id()},
                    )
                    if launch_response.status_code != 200:
                        raise RuntimeError(
                            "Production control route rejected GY loop run: "
                            f"{launch_response.status_code} {launch_response.text}"
                        )
                    launch = launch_response.json()
                    if service._worker is None:
                        raise RuntimeError("ControlWorker was not initialized")
                    service._worker.dispatch_once()
                    readback_response = client.get(
                        f"/api/v1/control/jobs/{launch['job_id']}",
                        headers={
                            "X-Request-ID": (f"gy-loop-readback-{catalog_mode}-{_slug(fixture_id)}")
                        },
                    )
                    response_payload = readback_response.json()
                    if response_payload.get("state") != "completed":
                        raise RuntimeError(
                            f"Durable proof job for {fixture_id} did not complete: "
                            f"{response_payload.get('state')}"
                        )
                    progress = dict(response_payload["progress"])
                    served_contract = progress.get("search_exit_contract")
                    proof_payload = progress.get("production_loop_run_proof")
                    proof = ProductionLoopRunProof.model_validate(proof_payload)
                    served_profiles = (
                        output_cas_manifest_profiles_from_contract(
                            served_contract,
                            artifact_store=store,
                            require_resolution=True,
                            expected_run_id=proof.run_id,
                            expected_job_id=proof.job_id,
                        )
                        if isinstance(served_contract, Mapping)
                        else []
                    )
                    contract_payload = progress.get("search_exit_contract")
                    replay_payload = progress.get("outcome_replay_proof")
                    replay = OutcomeReplayProof.model_validate(replay_payload)
                    cas_checks = []
                    proof_ref = str(progress["production_loop_run_proof_ref"])
                    for artifact_ref in [*proof.output_cas_refs, proof_ref]:
                        payload_bytes = store.get_bytes(artifact_ref)
                        cas_checks.append(
                            {
                                "artifact_ref": artifact_ref,
                                "resolved": True,
                                "payload_sha256": "sha256:"
                                + hashlib.sha256(payload_bytes).hexdigest(),
                            }
                        )
                    observation = {
                        "fixture_id": fixture_id,
                        "proof": proof.model_dump(mode="json", by_alias=True),
                        "proof_ref": proof_ref,
                        "outcome_replay_proof": replay.model_dump(mode="json"),
                        "search_exit_contract": (
                            contract_payload if isinstance(contract_payload, dict) else {}
                        ),
                        "artifacts_index": dict(progress.get("artifacts_index") or {}),
                        "cas_resolution_checks": cas_checks,
                        "trigger_kind": "http_control_route",
                        "gx_validator_status": gx_validator_status,
                        "production_case_outcome": {
                            "case_id": str(
                                root_payload["pinned_request"]["case_id"]
                                if catalog_mode == "production"
                                else root_payload.get("case_id") or ""
                            ),
                            "status": "refused"
                            if catalog_mode == "production"
                            else str(root_payload.get("status") or ""),
                            "outcome_kind": str(contract_payload["terminal_state"]["kind"])
                            if catalog_mode == "production"
                            else str(root_payload.get("outcome_kind") or ""),
                            "useful_design_credit": False
                            if catalog_mode == "production"
                            else root_payload.get("useful_design_credit"),
                            "final_run_hash": replay.output_hash
                            if catalog_mode == "production"
                            else str(root_payload.get("final_run_hash") or ""),
                            "input_artifact_ref": str(root_ref.artifact_id),
                        },
                        "http_receipts": {
                            "launch": {
                                "method": "POST",
                                "surface": "/api/v1/control/runs",
                                "status_code": launch_response.status_code,
                                "run_id": launch["run_id"],
                                "job_id": launch["job_id"],
                            },
                            "readback": {
                                "method": "GET",
                                "surface": f"/api/v1/control/jobs/{launch['job_id']}",
                                "status_code": readback_response.status_code,
                                "observed_state": response_payload["state"],
                                "observed_search_exit_contract_ref": progress.get(
                                    "search_exit_contract_ref"
                                ),
                                "observed_search_exit_contract_hash": (
                                    gy_content_hash(served_contract)
                                    if isinstance(served_contract, Mapping)
                                    else None
                                ),
                                "observed_output_cas_manifest_profiles": [
                                    item.model_dump(mode="json") for item in served_profiles
                                ],
                            },
                        },
                    }
                    return _verify_live_loop_observation(
                        observation,
                        request=request,
                        http_request=http_request,
                        root_ref=root_ref,
                        snapshot_ref=snapshot_ref,
                        root_payload=root_payload,
                        service=service,
                        catalog_graph=catalog_graph,
                        catalog_before=catalog_before,
                        production_witness=production_witness,
                        exit_capture=exit_capture,
                    )
            finally:
                service.close()


def _deterministic_uuid_sequence(seed: str) -> Iterator[uuid.UUID]:
    index = 0
    while True:
        yield uuid.uuid5(uuid.NAMESPACE_URL, f"{seed}:{index}")
        index += 1


def _slug(value: str) -> str:
    normalized = "".join(char.lower() if char.isalnum() else "-" for char in value)
    compact = "-".join(part for part in normalized.split("-") if part)
    return compact or "item"


def _ensure_src_path(repo_root: Path) -> None:
    src_path = repo_root / "src"
    if str(src_path) not in sys.path:
        sys.path.insert(0, str(src_path))


def _read_json(path: Path, issues: list[dict[str, str]]) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        issues.append({"code": "layer3_gy_artifact_missing", "path": str(path)})
        return {}
    except json.JSONDecodeError as exc:
        issues.append(
            {"code": "layer3_gy_artifact_invalid_json", "path": str(path), "error": str(exc)}
        )
        return {}
    if not isinstance(payload, dict):
        issues.append({"code": "layer3_gy_artifact_not_object", "path": str(path)})
        return {}
    return payload


def _validate_production_loop_proof(
    index: int,
    proof: dict[str, Any],
    issues: list[dict[str, str]],
) -> None:
    required_fields = (
        "run_id",
        "job_id",
        "endpoint",
        "http_request_id",
        "job_kind",
        "worker_lease_id",
        "worker_id",
        "_execute_workflow_invocation_id",
        "workspace_loop_invocation_id",
        "control_store_state_transitions",
        "input_artifacts",
        "output_search_exit_contract_ref",
        "output_replay_proof_ref",
        "output_cas_refs",
        "artifacts_index_refs",
        "surface_reads_checked",
        "legacy_path_disposition",
    )
    for field in required_fields:
        if not proof.get(field):
            issues.append(
                {
                    "code": "layer3_gy_proof_field_missing",
                    "index": str(index),
                    "field": field,
                }
            )
    if proof.get("schema_version") == "policyos.policy_design_case.layer3_gy_loop.v2":
        profiles = proof.get("output_cas_manifest_profiles")
        if not isinstance(profiles, list):
            issues.append(
                {"code": "layer3_gy_proof_selected_profile_projection_missing", "index": str(index)}
            )
        else:
            profile_refs: list[str] = []
            profile_identities: list[tuple[str, str]] = []
            for selected in profiles:
                if not isinstance(selected, dict):
                    issues.append(
                        {
                            "code": "layer3_gy_proof_selected_profile_projection_invalid",
                            "index": str(index),
                        }
                    )
                    continue
                payload_ref = str(selected.get("payload_artifact_id") or "")
                envelope_id = str(selected.get("envelope_artifact_id") or "")
                envelope_type = str(selected.get("envelope_artifact_type") or "")
                profile = str(selected.get("manifest_profile_sha256") or "")
                profile_refs.append(payload_ref)
                profile_identities.append((envelope_id, envelope_type))
                if (
                    not _looks_like_sha256_ref(payload_ref)
                    or not _looks_like_sha256_ref(profile)
                    or not envelope_id
                    or not envelope_type
                    or not selected.get("payload_schema_ref")
                    or payload_ref not in set(proof.get("output_cas_refs") or [])
                ):
                    issues.append(
                        {
                            "code": "layer3_gy_proof_selected_profile_projection_invalid",
                            "index": str(index),
                        }
                    )
            if len(profile_identities) != len(set(profile_identities)) or len(profile_refs) != len(
                set(profile_refs)
            ):
                issues.append(
                    {
                        "code": "layer3_gy_proof_selected_profile_projection_duplicate",
                        "index": str(index),
                    }
                )
    elif proof.get("output_cas_manifest_profiles"):
        issues.append(
            {"code": "layer3_gy_legacy_proof_selected_profile_claim", "index": str(index)}
        )
    if proof.get("endpoint") != "/api/v1/control/runs":
        issues.append({"code": "layer3_gy_proof_endpoint_not_runs", "index": str(index)})
    if proof.get("job_kind") != "workflow_run":
        issues.append({"code": "layer3_gy_proof_job_kind_not_workflow", "index": str(index)})
    if proof.get("legacy_path_disposition") != "routed_to_workspace_loop":
        issues.append(
            {"code": "layer3_gy_proof_not_workspace_loop_authority_path", "index": str(index)}
        )
    if proof.get("control_store_state_transitions") != ["pending", "running", "completed"]:
        issues.append({"code": "layer3_gy_proof_state_sequence_invalid", "index": str(index)})
    raw_read_checks = proof.get("surface_reads_checked")
    read_checks = (
        set(raw_read_checks)
        if isinstance(raw_read_checks, list)
        and all(isinstance(item, str) for item in raw_read_checks)
        else set()
    )
    if not _has_finalized_control_store_observation(proof):
        issues.append(
            {"code": "layer3_gy_proof_control_store_observation_invalid", "index": str(index)}
        )
    if "runs_readback" in read_checks:
        issues.append(
            {"code": "layer3_gy_proof_http_readback_claim_not_established", "index": str(index)}
        )
    readbacks = proof.get("surface_readbacks")
    if not isinstance(readbacks, list) or not readbacks:
        issues.append(
            {"code": "layer3_gy_proof_control_store_observation_missing", "index": str(index)}
        )
        readbacks = []
    observed_results = set()
    for readback_index, readback in enumerate(readbacks):
        if not isinstance(readback, dict):
            issues.append(
                {
                    "code": "layer3_gy_proof_readback_not_object",
                    "index": str(index),
                    "readback_index": str(readback_index),
                }
            )
            continue
        observed_results.add(str(readback.get("observed_authority_result") or ""))
        expected_readback_values = {
            "surface": "control_plane_store",
            "read_method": "ControlPlaneStore.current_execution_completed_job_record",
            "requested_endpoint": "/api/v1/control/runs",
            "job_id": proof.get("job_id"),
            "run_id": proof.get("run_id"),
            "observed_job_state": "completed",
            "observed_search_exit_contract_ref": proof.get("output_search_exit_contract_ref"),
            "matched_search_exit_contract_ref": True,
        }
        for field, expected in expected_readback_values.items():
            if readback.get(field) != expected:
                issues.append(
                    {
                        "code": f"layer3_gy_proof_readback_{field}_invalid",
                        "index": str(index),
                        "readback_index": str(readback_index),
                    }
                )
        if "verifier_stamped" in observed_results and (
            "authority_derivation_trace_refs" not in set(proof.get("artifacts_index_refs") or [])
        ):
            issues.append(
                {"code": "layer3_gy_proof_authority_trace_ref_missing", "index": str(index)}
            )
        if "acquisition_required" in observed_results and (
            "authority_derivation_trace_refs" in set(proof.get("artifacts_index_refs") or [])
        ):
            issues.append(
                {
                    "code": "layer3_gy_proof_acquisition_must_not_claim_authority_trace",
                    "index": str(index),
                }
            )
    if not str(proof.get("worker_lease_id") or "").startswith("control-worker"):
        issues.append({"code": "layer3_gy_proof_worker_lease_missing", "index": str(index)})
    if proof.get("worker_lease_id") != proof.get("worker_id"):
        issues.append({"code": "layer3_gy_proof_worker_lease_mismatch", "index": str(index)})
    refs = [
        str(proof.get("output_search_exit_contract_ref") or ""),
        str(proof.get("output_replay_proof_ref") or ""),
        *[str(ref) for ref in proof.get("output_cas_refs") or []],
    ]
    for ref in refs:
        if not _looks_like_sha256_ref(ref):
            issues.append(
                {
                    "code": "layer3_gy_proof_ref_not_content_addressed",
                    "index": str(index),
                    "ref": ref,
                }
            )
        elif len(set(ref.removeprefix("sha256:"))) == 1:
            issues.append(
                {
                    "code": "layer3_gy_proof_placeholder_ref",
                    "index": str(index),
                    "ref": ref,
                }
            )


def _looks_like_sha256_ref(value: str) -> bool:
    prefix = "sha256:"
    return (
        value.startswith(prefix)
        and len(value) == len(prefix) + 64
        and all(char in "0123456789abcdef" for char in value[len(prefix) :])
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--output-format", choices=("json", "text"), default="text")
    parser.add_argument("--check", action="store_true", help="Validate committed artifacts.")
    parser.add_argument(
        "--write", action="store_true", help="Regenerate committed proof artifacts."
    )
    parser.add_argument(
        "--corrupt-field-drift-check",
        action="store_true",
        help="Mutate a recomputed graded-outcome field and require validation to fail.",
    )
    parser.add_argument("--child", type=Path, help=argparse.SUPPRESS)
    args = parse_args_for_timing(
        parser,
        argv,
        mode_options=(
            "--check",
            "--corrupt-field-drift-check",
            "--write",
        ),
    )
    if args.child is not None:
        return _gx_child(args.child.resolve())
    if args.check and args.write:
        parser.error("--check and --write are mutually exclusive")

    with contextlib.redirect_stdout(sys.stderr):
        report = validate(
            Path(args.repo_root).resolve(),
            write=args.write,
            corrupt_field_drift_check=args.corrupt_field_drift_check,
        )
    if args.output_format == "json":
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"Layer 3 GY loop artifacts: {report['status']}")
        for issue in report["issues"]:
            print(f"- {issue['code']}: {issue}")
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    import sys

    raise SystemExit(
        run_timed_entrypoint(
            main,
            script_path=__file__,
            argv=sys.argv[1:],
            started_perf_counter=_TIMING_STARTED_AT,
        )
    )
