"""Narrow owner adapters for the GY-N11 confidence ledger contract.

The adapter is intentionally not an authority owner.  It reopens N10 through
``check_layer3_gy_depth_n_universality_contract`` and N13a's public route
projection, then reopens N13b through
``layer3_gy_n13b_acquisition_contract`` and the canonical runtime admission
passport owner.  It projects only the evidence needed by N11 and caches the
resulting immutable bundle behind a content-derived invalidation fence.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from polisyos.runtime.quality.authority import (
    AuthorityEnvelopeError,
    ConsumedInputMember,
    DeclaredBasisCacheSeal,
    SameInputClosure,
    assert_consumed_input_reuse,
    seal_consumed_input_set,
)
from tools.quality.validation.layer3_gy_confidence_ledger_inputs import (
    _N13B_ACCEPTANCE_CAS,
    DEFAULT_N10_CAPSTONE,
    DEFAULT_N13B_CAS,
    DEFAULT_N13B_CONTRACT,
    DEFAULT_N13B_REENTRY_TRACE,
    N13bPassportOwnerProjection,
    OwnerProjectionError,
    _content_sha256,
    _load_revalidated_passports,
    _n10_candidate_snapshot,
    _owner_cache_fence_records,
    _read_json_mapping,
    _require_n13b_lineage,
)
from tools.quality.validation.layer3_gy_confidence_ledger_inputs import (
    _N13B_LINEAGE as _N13B_LINEAGE,
)
from tools.quality.validation.layer3_gy_confidence_ledger_inputs import (
    DEFAULT_GENERATED_ARTIFACTS as DEFAULT_GENERATED_ARTIFACTS,
)
from tools.quality.validation.layer3_gy_confidence_ledger_inputs import (
    DEFAULT_N13B_JOURNAL as DEFAULT_N13B_JOURNAL,
)
from tools.quality.validation.layer3_gy_confidence_ledger_inputs import (
    DEFAULT_N13B_REGISTRY as DEFAULT_N13B_REGISTRY,
)
from tools.quality.validation.layer3_gy_confidence_ledger_inputs import (
    _directory_fence as _directory_fence,
)
from tools.quality.validation.layer3_gy_confidence_ledger_inputs import (
    _file_sha256 as _file_sha256,
)
from tools.quality.validation.layer3_gy_confidence_ledger_inputs import (
    _n10_declared_source_fence as _n10_declared_source_fence,
)
from tools.quality.validation.layer3_gy_confidence_ledger_inputs import (
    _owner_cache_fence as _owner_cache_fence,
)
from tools.quality.validation.layer3_gy_confidence_ledger_inputs import (
    _strict_db_int as _strict_db_int,
)

if TYPE_CHECKING:
    from tools.quality.validation.substrate_source_context import CandidateSubstrateSourceContext

_OWNER_INPUT_SCHEMA_VERSION = "policyos.layer3.gy.n11.consumed_inputs.v1"
_OWNER_SOURCE_ENTRY_MODULES = (
    "tools.quality.validation.check_layer3_gy_confidence_ledger",
    "tools.quality.validation.layer3_gy_confidence_ledger_contract",
)
_N11_SKLEARN_IMPORT_SOURCE_ROOTS = ("polisyos.foundry.methods.catalog.causal.nuisance_backends",)

_OWNER_PROGRESS_CALLBACK: ContextVar[Callable[[str], None] | None] = ContextVar(
    "n11_owner_progress_callback",
    default=None,
)


@dataclass(frozen=True)
class N10RouteOwnerProjection:
    """One N10 route projected through N13a's public owner algebra."""

    route_id: str
    domain_role: str
    demanded_metrics: tuple[str, ...]
    witness_kind: str
    candidate_ref: str
    requirement_gap_id: str
    gap_source: str
    row_addressable_variable: str | None
    planner_gap_kind: str
    planner_strategy_kind: str
    blocker_codes: tuple[str, ...]
    missing_requirement_fields: tuple[str, ...]
    missing_link: str
    projection_sha256: str


@dataclass(frozen=True)
class N10OwnerProjection:
    """Complete narrow denominator of real N10 refusal/acquisition routes."""

    source_ref: str
    source_projection_scope: str
    source_projection_sha256: str
    routes: tuple[N10RouteOwnerProjection, ...]
    route_count: int
    witness_kind_counts: tuple[tuple[str, int], ...]
    owner_acquisition_route_count: int
    estimand_binding_refusal_count: int
    owner_data_gap_count: int
    projection_sha256: str


@dataclass(frozen=True)
class N13bAttemptOwnerProjection:
    """One exact terminal attempt from the recomputed N13b journal projection."""

    attempt_id: str
    call_class: str
    request_variables: tuple[str, ...]
    failure_code: str
    outcome_code: str
    raw_evidence_event_sha256: str | None
    raw_body_sha256: str | None
    raw_cas_persisted: bool
    quarantine: bool
    response_admitted: bool
    projection_sha256: str


@dataclass(frozen=True)
class N13bOwnerProjection:
    """Narrow exact N13b state used to account admission and refusal evidence."""

    source_ref: str
    source_accounting_projection_scope: str
    source_accounting_projection_sha256: str
    authority_projection_sha256: str
    baseline_sha256: str
    l5_measurement_registry_sha256: str
    authority_registry_content_sha256: str
    authority_registry_entry_count: int
    provision_id: str
    live_harness_receipt_count: int
    local_rights_trust_anchor_sha256: str | None
    journal_projection_sha256: str
    journal_event_count: int
    journal_request_count: int
    live_attempt_count: int
    raw_response_count: int
    persisted_raw_response_count: int
    response_admitted_count: int
    quarantine_count: int
    attempts: tuple[N13bAttemptOwnerProjection, ...]
    quarantine_projection_sha256: str
    quarantine_disposition: str
    terminal_without_response_count: int
    quarantine_failure_code_counts: tuple[tuple[str, int], ...]
    overlay_exists: bool
    overlay_content_sha256: str | None
    overlay_epoch_count: int
    overlay_registration_count: int
    overlay_admitted_observation_count: int
    passport_count: int
    passports: tuple[N13bPassportOwnerProjection, ...]
    reentry_projection_sha256: str
    world_growth_projection_sha256: str
    world_growth_target_variable: str
    availability_count_before: int
    availability_count_after: int
    world_growth_status: str
    world_growth_event_count: int
    availability_count_delta: int
    terminal_disposition: str
    capstone_route_projection_sha256: str
    projection_sha256: str


@dataclass(frozen=True)
class OwnerEvidenceBundle:
    """Content-keyed, immutable owner evidence consumed by N11."""

    n10: N10OwnerProjection
    n13b: N13bOwnerProjection
    consumed_inputs: DeclaredBasisCacheSeal
    projection_sha256: str


type _BundleKey = tuple[str, str, str, str, str | None]

# The owner environment is process-wide. Keep a candidate private until its
# second source/input observation agrees, including on the first cold run.
_OWNER_BUNDLE_LOCK = threading.RLock()
_OWNER_BUNDLE_LIMIT = 4
_OWNER_BUNDLES: OrderedDict[_BundleKey, OwnerEvidenceBundle] = OrderedDict()
_OWNER_CACHE_HITS = 0
_OWNER_CACHE_MISSES = 0


def _resolve_retained_scratch_root(path: Path | None) -> Path | None:
    """Resolve an existing absolute root used only by explicit retained runs."""

    if path is None:
        return None
    requested = Path(path).expanduser()
    if not requested.is_absolute():
        raise ValueError("retained_scratch_root_must_be_absolute")
    try:
        resolved = requested.resolve(strict=True)
    except OSError as exc:
        raise ValueError("retained_scratch_root_missing") from exc
    if not resolved.is_dir():
        raise ValueError("retained_scratch_root_not_directory")
    return resolved


def load_owner_bundle(
    repo_root: Path,
    *,
    catalog_path: Path,
    l5_path: Path,
    objective_progress: Callable[[str], None] | None = None,
    retained_scratch_root: Path | None = None,
    n10_candidate_path: Path | None = None,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> OwnerEvidenceBundle:
    """Recompute and cache the real N10/N13b narrow owner projections.

    The cache key includes current catalog, L5, registry, frozen projection,
    source-owner, evidence-owner, journal, CAS, and overlay content identities.
    The archived lane uses contract digests for private cache invalidation.
    A current candidate bypasses this cache and carries its selected source digest.

    Args:
        repo_root: Policy Engine checkout root.
        catalog_path: Immutable N13b epoch-zero catalog.
        l5_path: N13b measurement trust registry.
        objective_progress: Optional observer for monotone derivation milestones.
        retained_scratch_root: Existing absolute directory for explicitly retained scratch.
        n10_candidate_path: Optional complete current N10 verification candidate. When supplied,
            it must be paired with its selected source context and is recomputed without the
            shared owner-bundle cache or the frozen N10 artifact comparison.
        source_context: Selected data-owner and disjoint workspace binding for the N10 candidate.

    Returns:
        A narrow, immutable owner evidence bundle.

    Raises:
        OwnerProjectionError: If any owner is missing, stale, forged, or cannot
            be structurally recomputed.
    """

    root = Path(repo_root).resolve()
    catalog = Path(catalog_path).resolve()
    l5 = Path(l5_path).resolve()
    retained_root = _resolve_retained_scratch_root(retained_scratch_root)
    selection: dict[str, Any] = {}
    if n10_candidate_path is not None or source_context is not None:
        from tools.quality.validation.substrate_source_context import (
            CandidateSubstrateSourceContext as CandidateSourceContext,
        )

        if n10_candidate_path is None or source_context is None:
            raise OwnerProjectionError("n10_candidate_path_and_source_context_required_together")
        if type(source_context) is not CandidateSourceContext:
            raise OwnerProjectionError("n10_candidate_source_context_invalid")
        selection = {
            "n10_candidate_path": Path(n10_candidate_path),
            "source_context": source_context,
        }
    controlled_environment = _declared_owner_environment()
    token = _OWNER_PROGRESS_CALLBACK.set(objective_progress)
    try:
        with _OWNER_BUNDLE_LOCK, _temporary_owner_environment(controlled_environment):
            _report_owner_progress("owner_pre_derivation_fence_started")
            consumed_inputs = _owner_consumed_input_set(
                root,
                catalog_path=catalog,
                l5_path=l5,
                **selection,
            )
            _report_owner_progress("owner_pre_derivation_fence_complete")
            key: _BundleKey = (
                root.as_posix(),
                catalog.as_posix(),
                l5.as_posix(),
                _consumed_input_cache_key(consumed_inputs),
                retained_root.as_posix() if retained_root is not None else None,
            )
            if selection:
                bundle = _load_owner_bundle_for_candidate(
                    root,
                    catalog_path=catalog,
                    l5_path=l5,
                    consumed_inputs=consumed_inputs,
                    retained_scratch_root=retained_root,
                    **selection,
                )
            else:
                bundle = _load_owner_bundle_cached(*key)
            _report_owner_progress("owner_post_derivation_fence_started")
            post_derivation_inputs = _owner_consumed_input_set(
                root,
                catalog_path=catalog,
                l5_path=l5,
                **selection,
            )
            _report_owner_progress("owner_post_derivation_fence_complete")
            try:
                assert_consumed_input_reuse(
                    consumed_inputs,
                    closure=post_derivation_inputs.same_input_closure,
                    fresh_members=post_derivation_inputs.members,
                    purpose="declared_basis_cache_equality",
                )
            except AuthorityEnvelopeError as exc:
                raise OwnerProjectionError(exc.code, str(exc)) from exc
            if bundle.consumed_inputs != consumed_inputs:
                raise OwnerProjectionError("owner_cached_consumed_input_binding_mismatch")
            _report_owner_progress("owner_bundle_fence_validated")
            if selection:
                return bundle
            _OWNER_BUNDLES[key] = bundle
            _OWNER_BUNDLES.move_to_end(key)
            while len(_OWNER_BUNDLES) > _OWNER_BUNDLE_LIMIT:
                _OWNER_BUNDLES.popitem(last=False)
            return bundle
    finally:
        _OWNER_PROGRESS_CALLBACK.reset(token)


def clear_owner_bundle_cache() -> None:
    """Clear the warm owner bundle cache used by focused tests and writers."""

    global _OWNER_CACHE_HITS, _OWNER_CACHE_MISSES

    with _OWNER_BUNDLE_LOCK:
        _OWNER_BUNDLES.clear()
        _OWNER_CACHE_HITS = _OWNER_CACHE_MISSES = 0


def owner_bundle_cache_stats() -> dict[str, int]:
    """Return deterministic counters for the process-local owner cache."""

    with _OWNER_BUNDLE_LOCK:
        return {
            "hits": _OWNER_CACHE_HITS,
            "misses": _OWNER_CACHE_MISSES,
            "maxsize": _OWNER_BUNDLE_LIMIT,
            "currsize": len(_OWNER_BUNDLES),
        }


def _load_owner_bundle_for_candidate(
    repo_root: Path,
    *,
    catalog_path: Path,
    l5_path: Path,
    consumed_inputs: DeclaredBasisCacheSeal,
    n10_candidate_path: Path,
    source_context: CandidateSubstrateSourceContext,
    retained_scratch_root: Path | None,
) -> OwnerEvidenceBundle:
    """Build a verification-only owner bundle from one complete current N10 candidate."""

    candidate_path, candidate_sha256 = _n10_candidate_snapshot(
        repo_root,
        candidate_path=n10_candidate_path,
        source_context=source_context,
    )
    _report_owner_progress("n10_owner_recomputation_started")
    capstone = _recompute_n10_capstone(
        repo_root,
        candidate_path=candidate_path,
        source_context=source_context,
        **(
            {}
            if retained_scratch_root is None
            else {"retained_scratch_root": retained_scratch_root}
        ),
    )
    _report_owner_progress("n10_owner_recomputation_complete")
    return _assemble_owner_bundle(
        repo_root,
        catalog_path=catalog_path,
        l5_path=l5_path,
        capstone=capstone,
        source_ref=f"n10-candidate://sha256/{candidate_sha256.removeprefix('sha256:')}",
        consumed_inputs=consumed_inputs,
    )


def _assemble_owner_bundle(
    repo_root: Path,
    *,
    catalog_path: Path,
    l5_path: Path,
    capstone: Mapping[str, Any],
    source_ref: str | None,
    consumed_inputs: DeclaredBasisCacheSeal,
) -> OwnerEvidenceBundle:
    """Apply the same N13B revalidation and accounting projections on both paths."""
    _report_owner_progress("n13b_owner_recomputation_started")
    contract = _recompute_n13b_contract(
        repo_root,
        catalog_path=catalog_path,
        l5_path=l5_path,
    )
    _report_owner_progress("n13b_owner_recomputation_complete")
    n10 = _project_n10(
        capstone,
        source_ref=source_ref,
    )
    _report_owner_progress("n10_owner_projection_complete")
    n13b = _project_n13b(
        repo_root=repo_root,
        catalog_path=catalog_path,
        l5_path=l5_path,
        contract=contract,
        n10=n10,
    )
    _report_owner_progress("n13b_owner_projection_complete")
    values = {
        "n10": asdict(n10),
        "n13b": asdict(n13b),
        "consumed_inputs": consumed_inputs.model_dump(mode="json"),
    }
    return OwnerEvidenceBundle(
        n10=n10,
        n13b=n13b,
        consumed_inputs=consumed_inputs,
        projection_sha256=_content_sha256(values),
    )


def _load_owner_bundle_cached(
    repo_root: str,
    catalog_path: str,
    l5_path: str,
    consumed_input_cache_key: str,
    retained_scratch_root: str | None = None,
) -> OwnerEvidenceBundle:
    global _OWNER_CACHE_HITS, _OWNER_CACHE_MISSES

    key = (repo_root, catalog_path, l5_path, consumed_input_cache_key, retained_scratch_root)
    cached = _OWNER_BUNDLES.get(key)
    if cached is not None:
        _OWNER_CACHE_HITS += 1
        return cached
    _OWNER_CACHE_MISSES += 1
    root = Path(repo_root)
    catalog = Path(catalog_path)
    l5 = Path(l5_path)
    _report_owner_progress("n10_owner_recomputation_started")
    if retained_scratch_root is None:
        capstone = _recompute_n10_capstone(root)
    else:
        capstone = _recompute_n10_capstone(
            root,
            retained_scratch_root=Path(retained_scratch_root),
        )
    _report_owner_progress("n10_owner_recomputation_complete")
    try:
        consumed_inputs = DeclaredBasisCacheSeal.model_validate_json(consumed_input_cache_key)
    except ValueError as exc:
        raise OwnerProjectionError("owner_consumed_input_cache_key_invalid", str(exc)) from exc
    return _assemble_owner_bundle(
        root,
        catalog_path=catalog,
        l5_path=l5,
        capstone=capstone,
        source_ref=None,
        consumed_inputs=consumed_inputs,
    )


def _report_owner_progress(milestone: str) -> None:
    callback = _OWNER_PROGRESS_CALLBACK.get()
    if callback is not None:
        callback(milestone)


def _recompute_n10_capstone(
    repo_root: Path,
    *,
    retained_scratch_root: Path | None = None,
    candidate_path: Path | None = None,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> dict[str, Any]:
    from tools.quality.validation.check_layer3_gy_depth_n_universality_contract import (
        UniversalityContractError,
    )

    if (candidate_path is None) != (source_context is None):
        raise OwnerProjectionError("n10_candidate_path_and_source_context_required_together")
    if candidate_path is not None:
        assert source_context is not None
        path, before_identity = _n10_candidate_snapshot(
            Path(repo_root),
            candidate_path=candidate_path,
            source_context=source_context,
        )
        stored = _read_json_mapping(path, owner="n10_candidate")
        from tools.quality.validation.check_layer3_gy_depth_n_universality_contract import (
            current_depth_candidate_admission_issues,
        )

        candidate_admission_issues = current_depth_candidate_admission_issues(stored)
        if candidate_admission_issues:
            issue_codes = tuple(
                sorted(
                    {
                        str(issue.get("code") or "unknown")
                        for issue in candidate_admission_issues
                        if isinstance(issue, Mapping)
                    }
                )
            )
            raise OwnerProjectionError(
                "n10_candidate_static_admission_failed",
                ",".join(issue_codes),
            )
        _validate_n10_payload(stored, source_context=source_context)
        try:
            recomputed = _build_n10_cached_payload(
                Path(repo_root),
                retained_scratch_root=retained_scratch_root,
                candidate_path=path,
                source_context=source_context,
            )
        except OwnerProjectionError:
            raise
        except Exception as exc:  # noqa: BLE001 - fail-closed owner boundary
            raise OwnerProjectionError(
                "n10_candidate_recompute_failed", type(exc).__name__
            ) from exc
        _validate_n10_payload(recomputed, source_context=source_context)
        after_path, after_identity = _n10_candidate_snapshot(
            Path(repo_root),
            candidate_path=path,
            source_context=source_context,
        )
        if after_path != path or after_identity != before_identity:
            raise OwnerProjectionError("n10_candidate_source_changed_during_recomputation")
        return recomputed

    path = Path(repo_root) / DEFAULT_N10_CAPSTONE
    stored = _read_json_mapping(path, owner="n10_capstone")
    _validate_n10_payload(stored)
    stored_routes = _extract_n10_route_projection(stored)
    try:
        if retained_scratch_root is None:
            recomputed = _build_n10_cached_payload(Path(repo_root))
        else:
            recomputed = _build_n10_cached_payload(
                Path(repo_root),
                retained_scratch_root=retained_scratch_root,
            )
    except OwnerProjectionError:
        raise
    except UniversalityContractError as exc:
        safe_detail = exc.safe_replay_drift_detail
        if safe_detail is not None:
            raise OwnerProjectionError(
                "n10_capstone_recompute_failed",
                safe_detail,
            ) from exc
        raise OwnerProjectionError("n10_capstone_recompute_failed", type(exc).__name__) from exc
    except Exception as exc:  # noqa: BLE001 - fail-closed owner boundary
        raise OwnerProjectionError("n10_capstone_recompute_failed", type(exc).__name__) from exc
    _validate_n10_payload(recomputed)
    recomputed_routes = _extract_n10_route_projection(recomputed)
    if stored_routes != recomputed_routes:
        raise OwnerProjectionError("n10_capstone_route_projection_drift")
    return recomputed


def _validate_n10_payload(
    payload: Mapping[str, Any],
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> None:
    from tools.quality.validation.check_layer3_gy_depth_n_universality_contract import (
        validate_payload,
    )

    try:
        report = validate_payload(payload, source_context=source_context)
    except Exception as exc:  # noqa: BLE001 - fail-closed owner boundary
        raise OwnerProjectionError("n10_capstone_validation_failed", str(exc)) from exc
    if report.get("status") != "pass":
        issues = report.get("issues")
        raise OwnerProjectionError("n10_capstone_invalid", repr(issues))


def _build_n10_cached_payload(
    repo_root: Path,
    *,
    retained_scratch_root: Path | None = None,
    candidate_path: Path | None = None,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> dict[str, Any]:
    from tools.quality.validation.check_layer3_gy_depth_n_universality_contract import (
        build_live_payload,
        check_provenance_stability,
    )

    # The cached capstone owner replays async generation-cycle recordings.  Prime
    # its synchronous provenance owner first so the composition validator runs
    # outside that event loop; this is the same ordering used by the N10 checker.
    stability = (
        check_provenance_stability(repo_root)
        if source_context is None
        else check_provenance_stability(repo_root, source_context=source_context)
    )
    if stability.get("status") != "stable":
        raise OwnerProjectionError(
            "n10_capstone_provenance_unstable",
            repr(stability.get("issues")),
        )
    kwargs: dict[str, Any] = {}
    if retained_scratch_root is not None:
        kwargs["retained_scratch_root"] = retained_scratch_root
    if candidate_path is not None:
        if source_context is None:
            raise OwnerProjectionError("n10_candidate_path_and_source_context_required_together")
        from tools.quality.validation.current_depth_candidate import replay_current_depth_candidate

        live, _ = replay_current_depth_candidate(
            repo_root,
            candidate_path=candidate_path,
            source_context=source_context,
            retained_scratch_root=retained_scratch_root,
        )
        return live
    elif source_context is not None:
        raise OwnerProjectionError("n10_candidate_path_and_source_context_required_together")
    return build_live_payload(repo_root, lane="cached", **kwargs)


def _extract_n10_route_projection(payload: Mapping[str, Any]) -> object:
    """Resolve N11's narrow N10 route projection through the N13a owner."""

    from tools.quality.validation.layer3_gy_n13a_acquisition_census import (
        extract_route_projection,
    )

    try:
        return extract_route_projection(
            capstone=payload,
            capstone_source=DEFAULT_N10_CAPSTONE.as_posix(),
        )
    except Exception as exc:  # noqa: BLE001 - fail-closed owner boundary
        raise OwnerProjectionError("n10_route_projection_invalid", str(exc)) from exc


def _recompute_n13b_contract(
    repo_root: Path,
    *,
    catalog_path: Path,
    l5_path: Path,
) -> Any:
    from pydantic import ValidationError

    from tools.quality.validation.layer3_gy_n13b_acquisition_contract import (
        N13bAcquisitionExecutorContract,
        derive_n13b_acquisition_executor_contract,
    )

    _require_n13b_lineage(repo_root)
    path = Path(repo_root) / DEFAULT_N13B_CONTRACT
    try:
        stored = N13bAcquisitionExecutorContract.model_validate_json(path.read_bytes())
        recomputed = derive_n13b_acquisition_executor_contract(
            repo_root=repo_root,
            baseline_sha256=_file_sha256(catalog_path),
            l5_sha256=_file_sha256(l5_path),
            baseline_path=catalog_path,
            metadata_lineage_ordinal=_N13B_LINEAGE,
        )
    except OwnerProjectionError:
        raise
    except (OSError, ValidationError, ValueError, RuntimeError) as exc:
        raise OwnerProjectionError("n13b_owner_recompute_failed", str(exc)) from exc
    stored_projection = _extract_n13b_accounting_projection(stored)
    recomputed_projection = _extract_n13b_accounting_projection(recomputed)
    if stored_projection != recomputed_projection:
        raise OwnerProjectionError("n13b_accounting_projection_drift")
    return recomputed


def _n13b_accounting_projection_sha256(
    contract: Any,
    *,
    passports: tuple[N13bPassportOwnerProjection, ...] = (),
) -> str:
    """Return the content identity of N11's declared N13b projection."""

    return _content_sha256(
        {
            "projection_scope": "n13b_confidence_accounting",
            "source_ref": DEFAULT_N13B_CONTRACT.as_posix(),
            "contract_projection": _extract_n13b_accounting_projection(contract),
            "revalidated_passports": tuple(asdict(row) for row in passports),
        }
    )


def _extract_n13b_accounting_projection(contract: Any) -> dict[str, object]:
    """Return only the N13b evidence projection declared for N11.

    Actual passport identities are deliberately absent from the frozen N13b
    contract.  ``_load_revalidated_passports`` enumerates them from the bound
    overlay and resolves, binds, and revalidates every passport before N11 can
    account it.  This frozen-owner comparison therefore binds the admission
    denominator that controls that enumeration, not unrelated N13b lifecycle,
    derivation, carrier, or resumption-budget fields.
    """

    return {
        "authority_owner": contract.authority_owner.model_dump(mode="json"),
        "quarantine": contract.quarantine.model_dump(mode="json"),
        "world_growth": contract.world_growth.model_dump(mode="json"),
        "admission_passport_denominator": {
            "response_admitted_count": contract.journal.response_admitted_count,
            "quarantine_response_admitted_count": (contract.quarantine.response_admitted_count),
            "overlay_admitted_observation_count": (
                contract.quarantine.overlay_admitted_observation_count
            ),
            "world_growth_admitted_observation_count": (
                contract.world_growth.admitted_observation_count
            ),
        },
    }


def _project_n10(
    capstone: Mapping[str, Any],
    *,
    source_ref: str | None = None,
) -> N10OwnerProjection:
    from tools.quality.validation.layer3_gy_n13a_acquisition_census import (
        extract_route_projection,
    )

    try:
        projection_source_ref = source_ref or DEFAULT_N10_CAPSTONE.as_posix()
        projection = extract_route_projection(
            capstone=capstone,
            capstone_source=projection_source_ref,
        )
    except Exception as exc:  # noqa: BLE001 - fail-closed owner boundary
        raise OwnerProjectionError("n10_route_projection_invalid", str(exc)) from exc
    rows: list[N10RouteOwnerProjection] = []
    for route in projection.routes:
        values = route.model_dump(mode="json")
        rows.append(
            N10RouteOwnerProjection(
                route_id=route.route_id,
                domain_role=route.domain_role,
                demanded_metrics=route.demanded_metrics,
                witness_kind=route.witness_kind,
                candidate_ref=route.candidate_ref,
                requirement_gap_id=route.requirement_gap_id,
                gap_source=route.gap_source,
                row_addressable_variable=route.row_addressable_variable,
                planner_gap_kind=route.planner_gap_kind,
                planner_strategy_kind=route.planner_strategy_kind,
                blocker_codes=route.blocker_codes,
                missing_requirement_fields=route.missing_requirement_fields,
                missing_link=route.missing_link,
                projection_sha256=_content_sha256(values),
            )
        )
    ordered = tuple(sorted(rows, key=lambda row: row.route_id))
    witness_counts: dict[str, int] = {}
    for row in ordered:
        witness_counts[row.witness_kind] = witness_counts.get(row.witness_kind, 0) + 1
    values = {
        "source_ref": source_ref or DEFAULT_N10_CAPSTONE.as_posix(),
        "source_projection_scope": projection.projection_binding.projection_id,
        "source_projection_sha256": (projection.projection_binding.projection_content_sha256),
        "routes": ordered,
        "route_count": len(ordered),
        "witness_kind_counts": tuple(sorted(witness_counts.items())),
        "owner_acquisition_route_count": sum(
            row.witness_kind == "owner_acquisition_route" for row in ordered
        ),
        "estimand_binding_refusal_count": sum(
            row.witness_kind == "estimand_binding_refusal" for row in ordered
        ),
        "owner_data_gap_count": sum(row.witness_kind == "owner_data_gap" for row in ordered),
    }
    hash_values = {
        key: tuple(asdict(row) for row in value) if key == "routes" else value
        for key, value in values.items()
    }
    return N10OwnerProjection(
        **values,
        projection_sha256=_content_sha256(hash_values),
    )


def _project_n13b(
    *,
    repo_root: Path,
    catalog_path: Path,
    l5_path: Path,
    contract: Any,
    n10: N10OwnerProjection,
) -> N13bOwnerProjection:
    trace = _read_reentry_trace(repo_root)
    _require_n13b_projection_coherence(contract=contract, trace=trace, n10=n10)
    passports = _load_revalidated_passports(
        repo_root=repo_root,
        catalog_path=catalog_path,
        l5_path=l5_path,
        overlay_state=trace.overlay_state,
        expected_response_admitted_count=contract.journal.response_admitted_count,
    )
    attempts = tuple(
        N13bAttemptOwnerProjection(
            attempt_id=row.attempt_id,
            call_class=row.call_class,
            request_variables=row.request_variables,
            failure_code=row.failure_code,
            outcome_code=row.outcome_code,
            raw_evidence_event_sha256=row.raw_evidence_event_sha256,
            raw_body_sha256=row.raw_body_sha256,
            raw_cas_persisted=row.raw_cas_persisted,
            quarantine=row.quarantine,
            response_admitted=row.response_admitted,
            projection_sha256=row.projection_sha256,
        )
        for row in contract.journal.attempts
    )
    state = trace.overlay_state
    values = {
        "source_ref": DEFAULT_N13B_CONTRACT.as_posix(),
        "source_accounting_projection_scope": "n13b_confidence_accounting",
        "source_accounting_projection_sha256": _n13b_accounting_projection_sha256(
            contract,
            passports=passports,
        ),
        "authority_projection_sha256": contract.authority_owner.projection_sha256,
        "baseline_sha256": contract.authority_owner.baseline_sha256,
        "l5_measurement_registry_sha256": (contract.authority_owner.l5_measurement_registry_sha256),
        "authority_registry_content_sha256": (contract.authority_owner.registry_content_sha256),
        "authority_registry_entry_count": contract.authority_owner.registry_entry_count,
        "provision_id": contract.authority_owner.provision_id,
        "live_harness_receipt_count": contract.authority_owner.live_harness_receipt_count,
        "local_rights_trust_anchor_sha256": (
            contract.authority_owner.local_rights_trust_anchor_sha256
        ),
        "journal_projection_sha256": contract.journal.projection_sha256,
        "journal_event_count": contract.journal.event_count,
        "journal_request_count": contract.journal.request_count,
        "live_attempt_count": contract.journal.terminal_count,
        "raw_response_count": contract.journal.raw_response_count,
        "persisted_raw_response_count": contract.journal.persisted_raw_response_count,
        "response_admitted_count": contract.journal.response_admitted_count,
        "quarantine_count": contract.journal.quarantine_count,
        "attempts": attempts,
        "quarantine_projection_sha256": contract.quarantine.projection_sha256,
        "quarantine_disposition": contract.quarantine.disposition,
        "terminal_without_response_count": (contract.quarantine.terminal_without_response_count),
        "quarantine_failure_code_counts": tuple(
            sorted(contract.quarantine.failure_code_counts.items())
        ),
        "overlay_exists": state.exists,
        "overlay_content_sha256": state.content_sha256,
        "overlay_epoch_count": state.epoch_count,
        "overlay_registration_count": state.registration_count,
        "overlay_admitted_observation_count": state.admitted_observation_count,
        "passport_count": len(passports),
        "passports": passports,
        "reentry_projection_sha256": contract.reentry.projection_sha256,
        "world_growth_projection_sha256": contract.world_growth.projection_sha256,
        "world_growth_target_variable": contract.world_growth.target_variable,
        "availability_count_before": contract.world_growth.availability_count_before,
        "availability_count_after": contract.world_growth.availability_count_after,
        "world_growth_status": contract.world_growth.status,
        "world_growth_event_count": contract.world_growth.event_count,
        "availability_count_delta": contract.world_growth.availability_count_delta,
        "terminal_disposition": contract.world_growth.terminal_disposition,
        "capstone_route_projection_sha256": contract.capstone_routes.projection_sha256,
    }
    hash_values = {
        key: tuple(asdict(row) for row in value) if key in {"attempts", "passports"} else value
        for key, value in values.items()
    }
    return N13bOwnerProjection(
        **values,
        projection_sha256=_content_sha256(hash_values),
    )


def _read_reentry_trace(repo_root: Path) -> Any:
    from pydantic import ValidationError

    from tools.quality.validation.layer3_gy_n13b_reentry import N13bReentryTrace

    path = Path(repo_root) / DEFAULT_N13B_REENTRY_TRACE
    try:
        return N13bReentryTrace.model_validate_json(path.read_bytes())
    except (OSError, ValidationError, ValueError) as exc:
        raise OwnerProjectionError("n13b_reentry_owner_invalid", str(exc)) from exc


def _require_n13b_projection_coherence(
    *,
    contract: Any,
    trace: Any,
    n10: N10OwnerProjection,
) -> None:
    if (
        trace.trace_sha256 != contract.reentry.trace_sha256
        or trace.overlay_state.epoch_count != contract.world_growth.overlay_epoch_count
        or trace.overlay_state.admitted_observation_count
        != contract.world_growth.admitted_observation_count
    ):
        raise OwnerProjectionError("n13b_reentry_projection_drift")
    n13b_routes = {row.route_id: row for row in contract.capstone_routes.routes}
    if set(n13b_routes) != {row.route_id for row in n10.routes}:
        raise OwnerProjectionError("n10_n13b_route_denominator_drift")
    for row in n10.routes:
        preserved = n13b_routes[row.route_id]
        if preserved.witness_kind != row.witness_kind or preserved.missing_link != row.missing_link:
            raise OwnerProjectionError("n10_n13b_route_projection_drift", row.route_id)


def _declared_owner_environment() -> dict[str, str]:
    """Return the one controlled process environment used by cold owner work."""

    from tools.quality.validation import (
        check_layer3_gy_depth_n_universality_contract as depth_n,
    )
    from tools.quality.validation import check_layer3_gy_second_domain_pack as n10a

    depth_environment = dict(depth_n._N4_CAPTURE_ENV)
    n10a_environment = dict(n10a._N4_LIVE_CAPTURE_ENV)
    if depth_environment != n10a_environment:
        raise OwnerProjectionError("owner_n4_environment_declaration_drift")
    controlled = {"JAX_PLATFORMS": "cpu", **depth_environment}
    for name, value in n10a._CONTROLLED_N7_ENV.items():
        if name in controlled and controlled[name] != value:
            raise OwnerProjectionError(
                "owner_environment_declaration_conflict",
                name,
            )
        controlled[name] = value
    if any(type(name) is not str or type(value) is not str for name, value in controlled.items()):
        raise OwnerProjectionError("owner_environment_declaration_invalid")
    return dict(sorted(controlled.items()))


@contextmanager
def _temporary_owner_environment(values: Mapping[str, str]) -> Iterator[None]:
    """Apply and restore the declared environment for the whole owner derivation."""

    missing = object()
    previous: dict[str, str | object] = {name: os.environ.get(name, missing) for name in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for name, value in previous.items():
            if value is missing:
                os.environ.pop(name, None)
            else:
                os.environ[name] = str(value)


def _owner_same_input_closure() -> SameInputClosure:
    """Return the declared closure for non-authorizing mechanical cache equality."""

    closure_identity = _content_sha256(
        {
            "schema_version": _OWNER_INPUT_SCHEMA_VERSION,
            "entry_modules": _OWNER_SOURCE_ENTRY_MODULES,
            "authority_history_policy": "isolated_non_authorizing_verification",
            "ambient_discovery_policy": "controlled_builtins_only",
        }
    )
    return SameInputClosure(
        closure_id="gy-n11-owner-inputs",
        status="closed",
        policy_intent_ref="gy-defc-1:cold-owner-derivation",
        run_id="gy-n11",
        job_id="owner-bundle",
        tenant_id="policy-engine",
        method_plan_ref=_OWNER_INPUT_SCHEMA_VERSION,
        provider_mode_ref="controlled-owner-inputs",
        effective_mode_ref="isolated-verification",
        evidence_input_refs=_OWNER_SOURCE_ENTRY_MODULES,
        closure_sha256=closure_identity,
    )


def _consumed_input_cache_key(inputs: DeclaredBasisCacheSeal) -> str:
    """Return the canonical full-set cache key consumed by the fast path."""

    return json.dumps(
        inputs.model_dump(mode="json"),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _owner_consumed_input_set(
    repo_root: Path,
    *,
    catalog_path: Path,
    l5_path: Path,
    n10_candidate_path: Path | None = None,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> DeclaredBasisCacheSeal:
    """Resolve declared cache-fence members without claiming complete purpose authority."""

    import polisyos.runtime.quality.confidence_ledger as confidence_ledger

    closure = _owner_same_input_closure()
    members: list[ConsumedInputMember] = []
    for member_id, identity in _deduplicated_owner_fence_records(
        _owner_cache_fence_records(
            repo_root,
            catalog_path=catalog_path,
            l5_path=l5_path,
            n10_candidate_path=n10_candidate_path,
            source_context=source_context,
        )
    ):
        members.append(
            _resolved_consumed_member(
                member_id=f"owner-record:{member_id}",
                member_kind=_owner_record_member_kind(member_id),
                identity=_content_sha256({"member_id": member_id, "resolved_identity": identity}),
            )
        )
    runtime_projection_sha256, source_closure, source_hashes = _owner_source_runtime_projection(
        repo_root
    )
    for module_name, relative_path in source_closure:
        try:
            source_hash = source_hashes[module_name]
        except KeyError as exc:
            raise OwnerProjectionError(
                "owner_source_runtime_member_missing",
                module_name,
            ) from exc
        members.append(
            _resolved_consumed_member(
                member_id=f"module:{module_name}",
                member_kind="source",
                identity=source_hash,
            )
        )
    for name, declared_value in _declared_owner_environment().items():
        actual_value = os.environ.get(name)
        members.append(
            ConsumedInputMember(
                member_id=name,
                member_kind="environment",
                declared_identity=_content_sha256({"name": name, "value": declared_value}),
                resolved_identity=(
                    _content_sha256({"name": name, "value": actual_value})
                    if actual_value is not None
                    else None
                ),
                predicate_class="recomputed",
            )
        )
    runtime_manifest = confidence_ledger._python_runtime_manifest()
    members.extend(
        (
            _resolved_consumed_member(
                member_id="python-runtime-manifest",
                member_kind="runtime_abi",
                identity=_content_sha256(runtime_manifest),
            ),
            _resolved_consumed_member(
                member_id="confidence-ledger-loaded-runtime",
                member_kind="loader_binding",
                identity=_content_sha256(
                    {
                        "confidence_ledger_deployment_identity": (
                            confidence_ledger._policy_engine_deployment_identity(repo_root)
                        ),
                        "owner_source_runtime_projection_sha256": runtime_projection_sha256,
                    }
                ),
            ),
            _resolved_consumed_member(
                member_id="governed-promotion-history",
                member_kind="authority_history",
                identity=_content_sha256(
                    {
                        "source": "isolated_verification",
                        "authorizing": False,
                        "durable_repo_history_consumed": False,
                    }
                ),
                predicate_class="independently_reconciled",
            ),
            _resolved_consumed_member(
                member_id="foundry-discovery-basis",
                member_kind="session",
                identity=_content_sha256(
                    {
                        "basis": "builtins_only",
                        "ambient_entry_points": "quarantined",
                        "ambient_dev_scan": "quarantined",
                    }
                ),
                predicate_class="independently_reconciled",
            ),
            _resolved_consumed_member(
                member_id="repository-module-resolution",
                member_kind="session",
                identity=_content_sha256(
                    {
                        "resolution": "repo_relative_source_origin",
                        "membership": "complete_sorted_declared_closure",
                    }
                ),
                predicate_class="independently_reconciled",
            ),
            _resolved_consumed_member(
                member_id="dynamic-producer-denominator",
                member_kind="session",
                identity=_content_sha256(_declared_dynamic_producer_refs()),
            ),
            _resolved_consumed_member(
                member_id="filesystem-iteration",
                member_kind="session",
                identity=_content_sha256(
                    {
                        "ordering": "sorted",
                        "files": "content_bound",
                    }
                ),
                predicate_class="independently_reconciled",
            ),
        )
    )
    try:
        return seal_consumed_input_set(
            closure=closure, members=members, purpose="declared_basis_cache_equality"
        )
    except AuthorityEnvelopeError as exc:
        raise OwnerProjectionError(exc.code, str(exc)) from exc


def _resolved_consumed_member(
    *,
    member_id: str,
    member_kind: str,
    identity: str,
    predicate_class: str = "recomputed",
) -> ConsumedInputMember:
    """Build one exact resolved member for the generic sealing owner."""

    return ConsumedInputMember.model_validate(
        {
            "member_id": member_id,
            "member_kind": member_kind,
            "declared_identity": identity,
            "resolved_identity": identity,
            "predicate_class": predicate_class,
        }
    )


def _owner_source_runtime_projection(
    repo_root: Path,
) -> tuple[str, tuple[tuple[str, str], ...], dict[str, str]]:
    """Bind the complete source census to captured live code or the strict cold path."""

    import polisyos.runtime.quality.confidence_ledger as confidence_ledger

    analysis = confidence_ledger._IntegrityAnalysisContext()
    token = confidence_ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        deferred_host_capture = confidence_ledger._IMPORT_TIME_HOST_CAPTURE_DEFERRED
        if deferred_host_capture:
            confidence_ledger._require_import_time_identity_snapshot()
            confidence_ledger._handoff_completed_owner()
        closure = _owner_source_closure(repo_root)
        n5_optional_imports = confidence_ledger._n5_locked_optional_imports(
            repo_root,
            analysis,
        )
        if deferred_host_capture and n5_optional_imports is None:
            raise OwnerProjectionError("owner_source_execution_capture_unavailable")
        closure, optional_import_rows = _reconcile_n11_optional_import_closure(
            repo_root,
            analysis,
            closure,
            n5_optional_imports=n5_optional_imports,
        )
        closure_by_name = dict(closure)
        source_hashes: dict[str, str] = {}
        for module_name, relative_path in closure:
            source_bytes = analysis.source_bytes(repo_root / relative_path)
            source_hashes[module_name] = f"sha256:{hashlib.sha256(source_bytes).hexdigest()}"

        facade_projection_payload: object | None = None
        observed_execution_projection: dict[str, object] | None = None
        loaded_rows: dict[str, object] | None = None
        observed_code_rows: dict[str, object] | None = None
        if n5_optional_imports is None:
            # Preserve the existing fail-closed cold path: import the full source
            # census, then reconcile loaded facades and every loaded code member.
            confidence_ledger._import_authority_closure_modules(closure)
            facade_projection, supplemental = confidence_ledger._source_facade_runtime_projection(
                repo_root,
                closure,
                n5_recorded_optional_imports=n5_optional_imports,
            )
            for module_name, relative_path in supplemental:
                if closure_by_name.get(module_name) != relative_path:
                    raise OwnerProjectionError(
                        "owner_source_runtime_provider_outside_closure",
                        module_name,
                    )
            runtime_closure = confidence_ledger._combined_runtime_code_closure(
                closure,
                supplemental,
            )
            facade_projection_payload = json.loads(facade_projection)
            loaded_code_manifest, consistent = confidence_ledger._loaded_code_manifest(
                repo_root,
                runtime_closure,
            )
            if not consistent:
                raise OwnerProjectionError("owner_source_runtime_code_mismatch")
            try:
                loaded_rows = json.loads(loaded_code_manifest)
            except (TypeError, json.JSONDecodeError) as exc:
                raise OwnerProjectionError("owner_source_runtime_manifest_invalid") from exc
            if type(loaded_rows) is not dict:
                raise OwnerProjectionError("owner_source_runtime_manifest_invalid")
        else:
            observed_projection, selected_live_closure = (
                confidence_ledger._observed_source_execution_projection(
                    repo_root,
                    closure,
                    n5_recorded_optional_imports=n5_optional_imports,
                )
            )
            if type(observed_projection) is not str:
                raise OwnerProjectionError("owner_source_execution_projection_invalid")
            try:
                observed_execution_projection = json.loads(observed_projection)
            except json.JSONDecodeError as exc:
                raise OwnerProjectionError("owner_source_execution_projection_invalid") from exc
            if type(observed_execution_projection) is not dict:
                raise OwnerProjectionError("owner_source_execution_projection_invalid")
            if (
                type(selected_live_closure) is not tuple
                or not selected_live_closure
                or any(
                    type(member) is not tuple
                    or len(member) != 2
                    or type(member[0]) is not str
                    or type(member[1]) is not str
                    for member in selected_live_closure
                )
            ):
                raise OwnerProjectionError("owner_source_execution_closure_invalid")
            if selected_live_closure != tuple(sorted(set(selected_live_closure))):
                raise OwnerProjectionError("owner_source_execution_closure_invalid")
            for module_name, relative_path in selected_live_closure:
                if closure_by_name.get(module_name) != relative_path:
                    raise OwnerProjectionError(
                        "owner_source_execution_member_outside_census",
                        module_name,
                    )
            inactive = sorted(set(closure_by_name).difference(dict(selected_live_closure)))
            if observed_execution_projection.get("unexecuted_sources") != inactive:
                raise OwnerProjectionError("owner_source_inactive_complement_invalid")
            runtime_closure = selected_live_closure
            try:
                observed_code_manifest, observed_code_consistent = (
                    confidence_ledger._observed_code_manifest(
                        repo_root,
                        runtime_closure,
                        analysis,
                    )
                )
            except confidence_ledger.ConfidenceLedgerError as exc:
                raise OwnerProjectionError(
                    "owner_source_runtime_code_mismatch",
                    f"{exc.code}: {exc.detail}",
                ) from exc
            if not observed_code_consistent:
                raise OwnerProjectionError("owner_source_runtime_code_mismatch")
            try:
                observed_code_rows = json.loads(observed_code_manifest)
            except (TypeError, json.JSONDecodeError) as exc:
                raise OwnerProjectionError("owner_source_runtime_manifest_invalid") from exc
            if type(observed_code_rows) is not dict:
                raise OwnerProjectionError("owner_source_runtime_manifest_invalid")

        analysis.assert_sources_unchanged()
        runtime_manifest_rows = loaded_rows if loaded_rows is not None else observed_code_rows
        if runtime_manifest_rows is None:
            raise OwnerProjectionError("owner_source_runtime_manifest_missing")
        expected_loaded_names = {module_name for module_name, _path in runtime_closure}
        if set(runtime_manifest_rows) != expected_loaded_names:
            raise OwnerProjectionError("owner_source_runtime_manifest_incomplete")
        for module_name, relative_path in runtime_closure:
            row = runtime_manifest_rows.get(module_name)
            if (
                type(row) is not dict
                or row.get("relative_path") != relative_path
                or row.get("source_hash") != source_hashes.get(module_name)
            ):
                raise OwnerProjectionError(
                    "owner_source_runtime_manifest_mismatch",
                    module_name,
                )
        runtime_projection_sha256 = _content_sha256(
            {
                "source_closure": closure,
                "source_hashes": tuple(sorted(source_hashes.items())),
                "locked_optional_import_rows": optional_import_rows,
                "first_party_direct_import_rows": (
                    n5_optional_imports.canonical_first_party_direct_rows()
                    if n5_optional_imports is not None
                    else ()
                ),
                "facade_runtime_projection": facade_projection_payload,
                "observed_source_execution_projection": observed_execution_projection,
                "selected_live_runtime_closure": runtime_closure,
                "loaded_code_manifest": loaded_rows,
                "observed_code_manifest": observed_code_rows,
                "python_runtime_manifest": confidence_ledger._python_runtime_manifest(),
            }
        )
        return runtime_projection_sha256, closure, source_hashes
    except OwnerProjectionError:
        raise
    except confidence_ledger.ConfidenceLedgerError as exc:
        raise OwnerProjectionError(
            "owner_source_runtime_binding_mismatch",
            f"{exc.code}: {exc.detail}",
        ) from exc
    except (OSError, TypeError, ValueError, AttributeError, SyntaxError) as exc:
        raise OwnerProjectionError(
            "owner_source_runtime_binding_mismatch",
            type(exc).__name__,
        ) from exc
    finally:
        confidence_ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


def _owner_source_closure(
    repo_root: Path,
    *,
    entry_modules: tuple[str, ...] | None = None,
    n5_optional_imports: Any | None = None,
) -> tuple[tuple[str, str], ...]:
    """Resolve every static and declared dynamic producer in the owner graph."""

    from polisyos.runtime.quality.confidence_ledger import (
        _resolve_authority_import_closure,
    )

    resolved: dict[str, str] = {}
    source_entries = (
        (
            *_OWNER_SOURCE_ENTRY_MODULES,
            *_declared_dynamic_producer_modules(repo_root),
        )
        if entry_modules is None
        else entry_modules
    )
    for module_name, relative_path in _resolve_authority_import_closure(
        repo_root,
        source_entries,
        include_tools=True,
        _n5_optional_imports=n5_optional_imports,
        _allow_unrecorded_optional_import_candidates=True,
    ):
        previous = resolved.setdefault(module_name, relative_path)
        if previous != relative_path:
            raise OwnerProjectionError(
                "owner_source_closure_member_substituted",
                module_name,
            )
    return tuple(sorted(resolved.items()))


def _reconcile_n11_optional_import_closure(
    repo_root: Path,
    analysis: Any,
    candidate_closure: tuple[tuple[str, str], ...],
    *,
    entry_modules: tuple[str, ...] | None = None,
    n5_optional_imports: Any | None = None,
) -> tuple[tuple[tuple[str, str], ...], tuple[dict[str, object], ...]]:
    """Reopen the source candidate against the same child's retained N5 imports."""

    import polisyos.runtime.quality.confidence_ledger as confidence_ledger

    host = sys.__dict__.get("_polisyos_loaded_host_v1")
    authority_worker = type(host) is dict and host.get("n11_worker") is True
    if n5_optional_imports is None:
        n5_optional_imports = confidence_ledger._n5_locked_optional_imports(
            repo_root,
            analysis,
        )
    if n5_optional_imports is None:
        if authority_worker:
            raise OwnerProjectionError("owner_n5_optional_import_capture_missing")
        return candidate_closure, ()
    if authority_worker and n5_optional_imports.capture is not host.get("capture"):
        raise OwnerProjectionError("owner_n5_optional_import_capture_mismatch")

    try:
        selected_closure = _owner_source_closure(
            repo_root,
            entry_modules=entry_modules,
            n5_optional_imports=n5_optional_imports,
        )
    except confidence_ledger.ConfidenceLedgerError as exc:
        raise OwnerProjectionError(
            "owner_n5_optional_import_not_established",
            f"{exc.code}: {exc.detail}",
        ) from exc
    if selected_closure != candidate_closure:
        raise OwnerProjectionError("owner_n5_optional_closure_role_mismatch")

    rows = _canonical_n11_optional_import_rows(n5_optional_imports)
    if authority_worker or entry_modules == _N11_SKLEARN_IMPORT_SOURCE_ROOTS:
        _require_n11_locked_sklearn_rows(rows)
    return selected_closure, rows


def _canonical_n11_optional_import_rows(
    n5_optional_imports: Any,
) -> tuple[dict[str, object], ...]:
    """Freeze only JSON-safe N5 rows so their exact identities enter the N11 digest."""

    rows: list[dict[str, object]] = []
    for edge, proof in sorted(n5_optional_imports.rows.items()):
        if type(edge) is not tuple or len(edge) != 6 or type(proof) is not dict:
            raise OwnerProjectionError("owner_n5_optional_import_row_invalid")
        try:
            normalized = json.loads(json.dumps(proof, ensure_ascii=False, sort_keys=True))
        except (TypeError, ValueError) as exc:
            raise OwnerProjectionError("owner_n5_optional_import_row_invalid") from exc
        if type(normalized) is not dict:
            raise OwnerProjectionError("owner_n5_optional_import_row_invalid")
        rows.append({"edge": list(edge), "proof": normalized})
    return tuple(rows)


def _require_n11_locked_sklearn_rows(
    rows: tuple[dict[str, object], ...],
) -> None:
    """Require retained wrapper, availability, and exact selected class rows."""

    importer = _N11_SKLEARN_IMPORT_SOURCE_ROOTS[0]
    wrapper = "polisyos.foundry.methods.catalog.causal._sklearn_compat"
    observed: dict[str, dict[str, object]] = {}
    for row in rows:
        edge = row.get("edge")
        proof = row.get("proof")
        if (
            type(edge) is list
            and len(edge) == 6
            and edge[0] == importer
            and edge[3] == wrapper
            and type(edge[4]) is str
            and type(proof) is dict
        ):
            observed[edge[4]] = proof
    required = {"SKLEARN_AVAILABLE", "LinearRegression", "LogisticRegression"}
    if not required.issubset(observed):
        raise OwnerProjectionError("owner_n5_locked_sklearn_rows_incomplete")
    availability_classes = observed["SKLEARN_AVAILABLE"].get("locked_class_imports")
    if type(availability_classes) is not list or {
        item[0]
        for item in availability_classes
        if type(item) is list and item and type(item[0]) is str
    } != {"LinearRegression", "LogisticRegression", "SVC"}:
        raise OwnerProjectionError("owner_n5_locked_sklearn_class_rows_incomplete")
    for name in ("LinearRegression", "LogisticRegression"):
        selected = observed[name].get("locked_class_imports")
        if (
            type(selected) is not list
            or len(selected) != 1
            or type(selected[0]) is not list
            or not selected[0]
            or selected[0][0] != name
        ):
            raise OwnerProjectionError("owner_n5_locked_sklearn_class_rows_incomplete", name)


def _declared_dynamic_producer_refs() -> tuple[str, ...]:
    """Read the runtime-owned dynamic producer denominator generically."""

    from polisyos.runtime.quality.design_generation import (
        _SEARCH_SURROGATE_OWNERS,
    )

    refs = tuple(sorted(_SEARCH_SURROGATE_OWNERS))
    if not refs or any(type(ref) is not str or "." not in ref for ref in refs):
        raise OwnerProjectionError("owner_dynamic_producer_denominator_invalid")
    return refs


def _declared_dynamic_producer_modules(repo_root: Path) -> tuple[str, ...]:
    """Resolve every runtime-declared producer ref to its source module."""

    from polisyos.runtime.quality.confidence_ledger import (
        _repository_module_source,
    )

    modules: set[str] = set()
    for owner_ref in _declared_dynamic_producer_refs():
        parts = owner_ref.split(".")
        for length in range(len(parts), 0, -1):
            module_name = ".".join(parts[:length])
            if _repository_module_source(repo_root, module_name) is not None:
                modules.add(module_name)
                break
        else:
            raise OwnerProjectionError(
                "owner_dynamic_producer_unresolved",
                owner_ref,
            )
    return tuple(sorted(modules))


def _deduplicated_owner_fence_records(
    records: tuple[tuple[str, str], ...],
) -> tuple[tuple[str, str], ...]:
    """Reject conflicting duplicate record identities and return a sorted set."""

    resolved: dict[str, str] = {}
    for member_id, identity in records:
        previous = resolved.setdefault(member_id, identity)
        if previous != identity:
            raise OwnerProjectionError(
                "consumed_input_member_substituted",
                f"member=artifact:{member_id}",
            )
    return tuple(sorted(resolved.items()))


def _owner_record_member_kind(member_id: str) -> str:
    """Classify one legacy content-fence row for typed consumed membership."""

    if member_id.endswith(".py") or member_id.startswith("n10_source_ref:"):
        return "source"
    if any(
        member_id.startswith(f"{root.as_posix()}/")
        for root in (DEFAULT_N13B_CAS, _N13B_ACCEPTANCE_CAS)
    ):
        return "filesystem"
    return "artifact"


load_owner_bundle.cache_clear = clear_owner_bundle_cache  # type: ignore[attr-defined]


__all__ = [
    "DEFAULT_N10_CAPSTONE",
    "N10OwnerProjection",
    "N10RouteOwnerProjection",
    "N13bAttemptOwnerProjection",
    "N13bOwnerProjection",
    "N13bPassportOwnerProjection",
    "OwnerEvidenceBundle",
    "OwnerProjectionError",
    "clear_owner_bundle_cache",
    "load_owner_bundle",
    "owner_bundle_cache_stats",
]
