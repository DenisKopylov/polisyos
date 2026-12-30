"""Resolve immutable, pre-policy resources for protected Runtime HTTP routes.

The action-permission preflight runs before this module is called.  This
binder then resolves only facts supported by installed runtime services.  In
particular, an authenticated tenant never becomes ownership evidence for an
unscoped selector merely because it made the request.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.core import artifacts, canon
from polisyos.core.security import PolicyOSRole
from polisyos.runtime.http.authorization import (
    DEPLOYMENT_SERVICE_AUTHORIZATION_SOURCE,
    ActionPermissionVerification,
    RelatedRunBindingSource,
    ResourceBindingSource,
    ResourceBindingSpec,
    RouteAuthorizationRequirement,
    principal_from_access_scope,
)
from polisyos.runtime.http.container import (
    resolve_control_service,
    resolve_runtime_api_context,
    resolve_runtime_security,
)
from polisyos.runtime.http.dependencies import (
    RuntimeAccessScope as AccessScope,
)
from polisyos.runtime.http.dependencies import (
    _has_scoped_artifact_view,
)
from polisyos.runtime.http.errors import (
    bad_request,
    conflict,
    forbidden,
    not_found,
    service_unavailable,
    unauthorized,
)
from polisyos.runtime.http.execution_policy import verified_runtime_user_issuer_sha256
from polisyos.runtime.http.production_approval_binding import (
    production_approval_context_kind,
    resolve_production_approval_scorecard,
)
from polisyos.runtime.http.resource_limits import authorization_body_limit
from polisyos.runtime.http.security import is_fixture_identity_claims
from polisyos.runtime.http.services.scenarios import (
    resolve_scenario_target_id,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from fastapi import Request

    from polisyos.core.contracts.runtime import CompletedExAnteCandidateRanking
    from polisyos.runtime.http.dependencies import RuntimeApiContext
    from polisyos.runtime.http.services.run_index import IndexedRunRecord
    from polisyos.runtime.http.services.scenario_heads import ScenarioHeadRecord
else:
    try:  # pragma: no cover - optional runtime dependency
        from fastapi import Request
    except ModuleNotFoundError:  # pragma: no cover
        Request = cast("Any", object)


_MAX_BATCH_ITEMS = 100
_ABSENT_SELECTOR = '{"present":false}'
_RESOLVED_CONTEXT_CANON = canon.CanonSpec(forbid_floats=False)
_SCENARIO_TARGET_CONTEXT_KIND = "runtime.scenario.target.v1"
_LINEAGE_BATCH_CONTEXT_KIND = "runtime.lineage.batch.v1"
_HUMAN_DECISION_CREATE_CONTEXT_KIND = "runtime.human_decision.create.v1"
_HUMAN_DECISION_RECOVERY_CONTEXT_KIND = "runtime.human_decision.recovery.v1"
_HUMAN_DECISION_RECORD_CONTEXT_KIND = "runtime.human_decision.record.v1"
_HUMAN_DECISION_READ_CONTEXT_KIND = "runtime.human_decision.read.v1"
_CONTROL_JOB_CANCELLATION_CONTEXT_KIND = "runtime.control_job.cancellation.v1"
_METHOD_METRIC_RUN_CONTEXT_KIND = "runtime.run.method_metric_context.v1"
_CONTROL_JOB_STATUS_RESOURCE = "runtime.control_job.status"


def allows_legacy_control_job_status_fixture(request: Request) -> bool:
    """Allow existing envelope-less status fixtures only without an OPA evaluator."""
    security = resolve_runtime_security(request)
    return bool(
        security is not None
        and security.allow_fixture_identity
        and security.opa_client is None
        and is_fixture_identity_claims(getattr(request.state, "user_claims", None))
    )


class _ResolverKind(StrEnum):
    """Closed server-side resolvers registered for binding specs."""

    RUN = "run"
    JOB = "job"
    ARTIFACT = "artifact"
    PROMOTION = "promotion"
    LINEAGE = "lineage"


@dataclass(frozen=True, slots=True)
class _OwnedRunBinding:
    """Server-resolved relationship between a Control run alias and its Core owner."""

    control_run_id: str
    core_run_id: str
    control_job_id: str
    tenant_id: str
    cell_id: str
    core_manifest_ref: Mapping[str, Any]

    def as_context(self) -> dict[str, object]:
        """Return the canonical JSON-safe facts sealed into the authorization context."""
        return {
            "control_run_id": self.control_run_id,
            "core_run_id": self.core_run_id,
            "control_job_id": self.control_job_id,
            "tenant_id": self.tenant_id,
            "cell_id": self.cell_id,
            "core_manifest_ref": dict(self.core_manifest_ref),
        }


def _validate_owned_run_binding_context(
    value: object,
    *,
    expected_control_run_id: str,
) -> _OwnedRunBinding:
    """Validate the exact server-authored Control-to-Core owner snapshot."""
    fields = {
        "control_run_id",
        "core_run_id",
        "control_job_id",
        "tenant_id",
        "cell_id",
        "core_manifest_ref",
    }
    if not isinstance(value, Mapping) or set(value) != fields:
        raise forbidden(
            "The human-decision Control run owner is invalid",
            code="authorization_binding_context_invalid",
        )
    identifiers = {
        name: value.get(name)
        for name in ("control_run_id", "core_run_id", "control_job_id", "tenant_id", "cell_id")
    }
    if any(type(item) is not str or not item.strip() for item in identifiers.values()):
        raise forbidden(
            "The human-decision Control run owner is incomplete",
            code="authorization_binding_context_invalid",
        )
    if identifiers["control_run_id"] != expected_control_run_id:
        raise forbidden(
            "The human-decision Control run owner changed",
            code="authorization_binding_context_mismatch",
        )
    manifest_ref = value.get("core_manifest_ref")
    if not isinstance(manifest_ref, Mapping):
        raise forbidden(
            "The human-decision Core manifest owner is invalid",
            code="authorization_binding_context_invalid",
        )
    try:
        parsed_manifest_ref = artifacts.ArtifactRef.model_validate(dict(manifest_ref))
    except (TypeError, ValueError) as exc:
        raise forbidden(
            "The human-decision Core manifest owner is invalid",
            code="authorization_binding_context_invalid",
        ) from exc
    return _OwnedRunBinding(
        control_run_id=cast("str", identifiers["control_run_id"]),
        core_run_id=cast("str", identifiers["core_run_id"]),
        control_job_id=cast("str", identifiers["control_job_id"]),
        tenant_id=cast("str", identifiers["tenant_id"]),
        cell_id=cast("str", identifiers["cell_id"]),
        core_manifest_ref=parsed_manifest_ref.model_dump(mode="json"),
    )


_OWNED_PATH_RESOLVERS = {
    ("runtime.control_job.cancel", "job_id"): _ResolverKind.JOB,
    ("runtime.control_job.pause", "job_id"): _ResolverKind.JOB,
    ("runtime.control_job.resume", "job_id"): _ResolverKind.JOB,
    (_CONTROL_JOB_STATUS_RESOURCE, "job_id"): _ResolverKind.JOB,
    ("runtime.run.normative_evidence", "run_id"): _ResolverKind.RUN,
    ("runtime.run.epoch_staleness", "run_id"): _ResolverKind.RUN,
    ("runtime.run.design_workspace_executor", "run_id"): _ResolverKind.RUN,
    ("runtime.run.feedback_evaluation", "run_id"): _ResolverKind.RUN,
    ("runtime.run.predictive_calibration", "run_id"): _ResolverKind.RUN,
    ("runtime.run.method_execution_selection", "run_id"): _ResolverKind.RUN,
    ("runtime.run.method_metrics", "run_id"): _ResolverKind.RUN,
    ("runtime.run.model_input_use_result", "run_id"): _ResolverKind.RUN,
    ("runtime.run.reissue", "run_id"): _ResolverKind.RUN,
    ("runtime.run.production_approval", "run_id"): _ResolverKind.RUN,
    ("runtime.run.public_verification_record", "run_id"): _ResolverKind.RUN,
    ("runtime.run.human_decision", "run_id"): _ResolverKind.RUN,
    ("runtime.run.human_decision_recovery", "run_id"): _ResolverKind.RUN,
    ("runtime.run.human_decision_gate", "run_id"): _ResolverKind.RUN,
    ("runtime.run.human_decision_record", "run_id"): _ResolverKind.RUN,
    ("runtime.run.human_decision_evidence", "run_id"): _ResolverKind.RUN,
    ("runtime.run.human_decision_positions", "run_id"): _ResolverKind.RUN,
    (
        "runtime.run.human_decision_review_effectiveness",
        "run_id",
    ): _ResolverKind.RUN,
    ("runtime.artifact.bureaucratic_render", "packet_id"): _ResolverKind.ARTIFACT,
    ("runtime.artifact_bureaucratic_draft", "packet_id"): _ResolverKind.ARTIFACT,
    ("runtime.artifact.policy_view", "artifact_id"): _ResolverKind.ARTIFACT,
}
_OWNED_BATCH_RESOLVERS = {
    ("runtime.artifact.batch", "artifact_ids"): _ResolverKind.ARTIFACT,
    ("runtime.run.batch", "run_ids"): _ResolverKind.RUN,
}
_RESOLVED_SELECTOR_RESOLVERS = {
    ("runtime.evidence.promotion.approve", "promotion_id"): _ResolverKind.PROMOTION,
    ("runtime.evidence.promotion.reject", "promotion_id"): _ResolverKind.PROMOTION,
}
_RESOLVED_BATCH_RESOLVERS = {
    ("runtime.lineage.batch", "lineage_ids"): _ResolverKind.LINEAGE,
}


class BindingAuthority(StrEnum):
    """Closed authority labels carried into OPA and the audit trail."""

    OWNERSHIP_VERIFIED = "ownership_verified"
    CONTENT_RESOLVED_UNSCOPED = "content_resolved_unscoped"
    CANDIDATE = "candidate"
    REQUEST_BOUND = "request_bound"
    TENANT_COLLECTION = "tenant_collection"


@dataclass(frozen=True, slots=True)
class BoundAuthorizationResource:
    """Frozen result of resolving one route's exact binding requirement.

    ``tenant_id`` is present only when ownership was verified or the resource
    is an authenticated tenant collection/candidate below a verified parent.
    ``resource_kind`` includes the authority label so an older OPA input shape
    cannot silently discard the distinction.  Selector values are canonical
    JSON text, including the ``"auto"`` sentinel for an unnamed scenario.
    """

    requirement: RouteAuthorizationRequirement
    tenant_id: str | None
    resource_kind: str
    resource_id: str
    resource_digest: str
    authority: BindingAuthority
    body_sha256: str
    query_sha256: str
    canonical_selectors: tuple[tuple[str, str], ...]
    resolved_context_kind: str | None = None
    resolved_context: bytes | None = None
    policy_targets: tuple[BoundAuthorizationResource, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.policy_targets, tuple) or len(self.policy_targets) > 20:
            raise TypeError("policy targets must be a bounded immutable tuple")
        if any(
            type(target) is not BoundAuthorizationResource
            or target.policy_targets
            or target.requirement is not self.requirement
            for target in self.policy_targets
        ):
            raise TypeError("policy targets must retain the same exact action contract")
        if len({target.resource_digest for target in self.policy_targets}) != len(
            self.policy_targets
        ):
            raise ValueError("policy targets must be unique")
        if type(self.requirement) is not RouteAuthorizationRequirement:
            raise TypeError("requirement must be a RouteAuthorizationRequirement")
        if not isinstance(self.authority, BindingAuthority):
            raise TypeError("authority must be a BindingAuthority")
        expected_kind = _resource_kind(
            self.requirement.resource_binding,
            self.authority,
        )
        if self.resource_kind != expected_kind:
            raise ValueError("resource_kind must retain the exact binding authority")
        if self.tenant_id is not None:
            _validate_identifier(self.tenant_id, field_name="tenant_id")
        _validate_identifier(self.resource_id, field_name="resource_id")
        _validate_sha256(self.resource_digest, field_name="resource_digest")
        _validate_sha256(self.body_sha256, field_name="body_sha256")
        _validate_sha256(self.query_sha256, field_name="query_sha256")
        if self.resource_id != _binding_resource_urn(self.resource_digest):
            raise ValueError("resource_id must be the versioned binding-digest URN")
        tenant_required = {
            BindingAuthority.OWNERSHIP_VERIFIED,
            BindingAuthority.TENANT_COLLECTION,
        }
        tenant_forbidden = {
            BindingAuthority.CONTENT_RESOLVED_UNSCOPED,
            BindingAuthority.REQUEST_BOUND,
        }
        if self.authority in tenant_required and self.tenant_id is None:
            raise ValueError("binding authority requires a verified tenant")
        if self.authority in tenant_forbidden and self.tenant_id is not None:
            raise ValueError("unscoped binding authority cannot carry a tenant")
        if not isinstance(self.canonical_selectors, tuple):
            raise TypeError("canonical_selectors must be an immutable tuple")
        if tuple(sorted(self.canonical_selectors)) != self.canonical_selectors:
            raise ValueError("canonical_selectors must be in canonical order")
        selector_names = [name for name, _value in self.canonical_selectors]
        if len(selector_names) != len(set(selector_names)):
            raise ValueError("canonical_selectors must not contain duplicate names")
        for name, value in self.canonical_selectors:
            _validate_identifier(name, field_name="canonical selector name")
            _validate_identifier(value, field_name="canonical selector value")
        if (self.resolved_context_kind is None) != (self.resolved_context is None):
            raise ValueError("resolved_context_kind and resolved_context must be present together")
        if self.resolved_context_kind is not None:
            _validate_identifier(
                self.resolved_context_kind,
                field_name="resolved_context_kind",
            )
        if self.resolved_context is not None and not isinstance(
            self.resolved_context,
            bytes,
        ):
            raise TypeError("resolved_context must be immutable bytes")

    @property
    def canonical_resource_id(self) -> str:
        """Return the canonical identifier passed to policy evaluation."""
        return self.resource_id

    def to_opa_resource(self) -> dict[str, object]:
        """Project this frozen binding into the existing OPA resource shape.

        An explicit empty tenant is deliberate: the legacy OPA adapter falls
        back to the caller tenant only when the key is absent.  Unscoped
        bindings must therefore carry the key without inventing ownership.
        """
        digest_only = self.requirement.resource_binding.policy_digest_selector_fields
        return {
            "tenant_id": self.tenant_id or "",
            "kind": self.resource_kind,
            "artifact_id": self.resource_id,
            "binding_authority": self.authority.value,
            "resource_digest": self.resource_digest,
            "body_sha256": self.body_sha256,
            "query_sha256": self.query_sha256,
            "selectors": {
                name: (
                    _canonical_json({"sha256": hashlib.sha256(value.encode()).hexdigest()})
                    if name in digest_only
                    else value
                )
                for name, value in self.canonical_selectors
            },
        }


@dataclass(frozen=True, slots=True)
class _ResolvedLineageSelector:
    """Carry one pre-policy lineage resolution into the frozen batch context."""

    requested_id: str
    canonical_id: str
    tenant_id: str
    content_digest: str
    scenario_head: Mapping[str, object] | None = None
    scenario_manifest: Mapping[str, Any] | None = None


def get_bound_resource_context(
    request: Request,
    *,
    expected_kind: str,
) -> Mapping[str, Any]:
    """Return an immutable resource's decoded context or fail closed."""
    bound = getattr(getattr(request, "state", object()), "authz_bound_resource", None)
    if (
        type(bound) is not BoundAuthorizationResource
        or bound.resolved_context_kind != expected_kind
        or not isinstance(bound.resolved_context, bytes)
    ):
        raise forbidden(
            "The route did not consume its exact resolved authorization context",
            code="authorization_binding_context_missing",
        )
    try:
        payload = canon.from_canonical_bytes(bound.resolved_context)
    except (TypeError, ValueError) as exc:
        raise forbidden(
            "The resolved authorization context is invalid",
            code="authorization_binding_context_invalid",
        ) from exc
    if not isinstance(payload, Mapping):
        raise forbidden(
            "The resolved authorization context must be an object",
            code="authorization_binding_context_invalid",
        )
    return payload


def _human_decision_create_selectors(
    *,
    body: Mapping[str, Any],
    exposure_session_ref: str,
    selectors: tuple[tuple[str, str], ...],
) -> tuple[tuple[str, str], ...]:
    """Derive the human-mutation selector quantity at its sole binding owner."""
    binding_fields = (
        "source_kind",
        "source_ref",
        "decision_request_ref",
        "decision_request_digest",
        "basis_ref",
        "basis_digest",
        "principal_binding_ref",
        "reviewer_separation_ref",
        "presentation_contract_ref",
        "action_kind",
        "action",
        "decision_action",
        "decision_mode",
    )
    canonical_selectors = tuple(
        sorted(
            (
                *selectors,
                *(
                    (
                        field_name,
                        _canonical_json(body.get(field_name))
                        if field_name in body
                        else _ABSENT_SELECTOR,
                    )
                    for field_name in binding_fields
                ),
                (
                    "exposure_token_sha256",
                    _canonical_json(
                        "sha256:" + hashlib.sha256(exposure_session_ref.encode("utf-8")).hexdigest()
                    ),
                ),
            )
        )
    )
    return canonical_selectors


def _human_decision_submission_from_bound_resource(
    bound: BoundAuthorizationResource,
    *,
    run_id: str,
    context_kind: str,
) -> Mapping[str, Any]:
    """Recompute one sealed submission without changing its operation purpose."""
    if (
        type(bound) is not BoundAuthorizationResource
        or bound.resolved_context_kind != context_kind
        or not isinstance(bound.resolved_context, bytes)
    ):
        raise forbidden(
            "The human-decision authorization context is absent",
            code="authorization_binding_context_missing",
        )
    try:
        context = canon.from_canonical_bytes(bound.resolved_context)
    except (TypeError, ValueError) as exc:
        raise forbidden(
            "The human-decision authorization context is invalid",
            code="authorization_binding_context_invalid",
        ) from exc
    if (
        not isinstance(context, Mapping)
        or context.get("context_version") != context_kind
        or set(context)
        not in (
            {"context_version", "body", "exposure_session_ref"},
            {"context_version", "body", "exposure_session_ref", "owned_run_binding"},
        )
    ):
        raise forbidden(
            "The human-decision authorization context has an unsupported version",
            code="authorization_binding_context_invalid",
        )
    body = context.get("body")
    exposure_session_ref = context.get("exposure_session_ref")
    if not isinstance(body, Mapping) or not isinstance(exposure_session_ref, str):
        raise forbidden(
            "The human-decision authorization context is incomplete",
            code="authorization_binding_context_invalid",
        )
    expected = _human_decision_create_selectors(
        body=body,
        exposure_session_ref=exposure_session_ref,
        selectors=(("run_id", _canonical_json(run_id)),),
    )
    if bound.canonical_selectors != expected:
        raise forbidden(
            "The human-decision selectors differ from the sealed mutation context",
            code="authorization_binding_context_mismatch",
        )
    owned_run_binding = context.get("owned_run_binding")
    if owned_run_binding is not None:
        _validate_owned_run_binding_context(
            owned_run_binding,
            expected_control_run_id=run_id,
        )
    return context


def human_decision_create_from_bound_resource(
    bound: BoundAuthorizationResource, *, run_id: str
) -> Mapping[str, Any]:
    """Resolve the exact sealed create command and exposure header."""
    return _human_decision_submission_from_bound_resource(
        bound, run_id=run_id, context_kind=_HUMAN_DECISION_CREATE_CONTEXT_KIND
    )


def human_decision_recovery_from_bound_resource(
    bound: BoundAuthorizationResource, *, run_id: str
) -> Mapping[str, Any]:
    """Resolve a read-only recovery submission, distinct from create authority."""
    return _human_decision_submission_from_bound_resource(
        bound, run_id=run_id, context_kind=_HUMAN_DECISION_RECOVERY_CONTEXT_KIND
    )


def human_decision_recovery_owner_from_bound_request(
    request: Request, *, ctx: RuntimeApiContext, run_id: str
) -> tuple[Mapping[str, Any], Any]:
    """Reopen the same run owner selected before recovery authorization."""
    bound = getattr(getattr(request, "state", object()), "authz_bound_resource", None)
    context = human_decision_recovery_from_bound_resource(bound, run_id=run_id)
    return context, _human_decision_create_control_alias_run_from_context(
        context, request=request, ctx=ctx, scope=_require_access_scope(request), run_id=run_id
    )


def _human_decision_record_selector(
    record_ref: str, manifest_profile_sha256: str | None
) -> str | artifacts.ArtifactRef:
    """Preserve an explicitly selected record profile at the read boundary."""
    from polisyos.runtime.http.services.human_decision_contracts import (
        HUMAN_DECISION_RECORD_ARTIFACT_KIND,
    )

    artifact_id = artifacts.ArtifactID.model_validate(record_ref)
    if manifest_profile_sha256 is None:
        return str(artifact_id)
    return artifacts.ArtifactRef(
        artifact_id=artifact_id,
        kind=HUMAN_DECISION_RECORD_ARTIFACT_KIND,
        media_type="application/json",
        manifest_profile_sha256=manifest_profile_sha256,
    )


def human_decision_record_owner_from_bound_request(
    request: Request,
    *,
    ctx: RuntimeApiContext,
    run_id: str,
    record_ref: str,
    manifest_profile_sha256: str | None,
) -> tuple[IndexedRunRecord | None, str | artifacts.ArtifactRef]:
    """Reopen the authorized run owner and exact historical record selection."""
    bound = getattr(getattr(request, "state", object()), "authz_bound_resource", None)
    if (
        type(bound) is not BoundAuthorizationResource
        or bound.requirement.resource_binding.resource_kind != "runtime.run.human_decision_record"
    ):
        raise forbidden(
            "The human-decision record authorization context is absent",
            code="authorization_binding_context_missing",
        )
    selected = _human_decision_record_selector(record_ref, manifest_profile_sha256)
    expected_selectors = tuple(
        sorted(
            (
                ("run_id", _canonical_json(run_id)),
                ("record_ref", _canonical_json(record_ref)),
                *(
                    (("manifest_profile_sha256", _canonical_json(manifest_profile_sha256)),)
                    if manifest_profile_sha256 is not None
                    else ()
                ),
            )
        )
    )
    if bound.canonical_selectors != expected_selectors:
        raise forbidden(
            "The human-decision record selection changed after authorization",
            code="authorization_binding_context_mismatch",
        )
    if (
        manifest_profile_sha256 is None
        and bound.resolved_context_kind is None
        and bound.resolved_context is None
    ):
        return None, selected
    context = get_bound_resource_context(request, expected_kind=_HUMAN_DECISION_RECORD_CONTEXT_KIND)
    serialized = (
        selected.model_dump(mode="json")
        if isinstance(selected, artifacts.ArtifactRef)
        else selected
    )
    if (
        set(context)
        not in (
            {"context_version", "record_ref"},
            {"context_version", "record_ref", "owned_run_binding"},
        )
        or context.get("context_version") != _HUMAN_DECISION_RECORD_CONTEXT_KIND
        or context.get("record_ref") != serialized
    ):
        raise forbidden(
            "The human-decision record selection changed after authorization",
            code="authorization_binding_context_mismatch",
        )
    return (
        _human_decision_create_control_alias_run_from_context(
            context, request=request, ctx=ctx, scope=_require_access_scope(request), run_id=run_id
        ),
        selected,
    )


def human_decision_read_owner_from_bound_request(
    request: Request,
    *,
    ctx: RuntimeApiContext,
    run_id: str,
    resource_kind: str,
    selector_name: str,
    selector_value: str,
) -> IndexedRunRecord | None:
    """Reopen an authorized Core run selected by a Control alias for DS9 reads."""
    bound = getattr(getattr(request, "state", object()), "authz_bound_resource", None)
    if type(bound) is not BoundAuthorizationResource:
        raise forbidden(
            "The human-decision read authorization context is absent",
            code="authorization_binding_context_missing",
        )
    expected_selector_names = {
        "runtime.run.human_decision_gate": "source_kind",
        "runtime.run.human_decision_evidence": "artifact_id",
    }
    expected_selector_name = expected_selector_names.get(resource_kind)
    scope = _require_access_scope(request)
    if (
        expected_selector_name is None
        or selector_name != expected_selector_name
        or bound.requirement.resource_binding.resource_kind != resource_kind
        or bound.authority is not BindingAuthority.OWNERSHIP_VERIFIED
        or bound.tenant_id != scope.tenant_id
        or run_id != _path_identifier(request, "run_id")
    ):
        raise forbidden(
            "The human-decision read binding does not match the route",
            code="authorization_binding_context_mismatch",
        )
    request_selector = (
        _query_identifier(request, selector_name)
        if selector_name == "source_kind"
        else _path_identifier(request, selector_name)
    )
    if request_selector != selector_value:
        raise forbidden(
            "The human-decision read selector changed after authorization",
            code="authorization_binding_context_mismatch",
        )
    expected_selectors = tuple(
        sorted(
            (
                ("run_id", _canonical_json(run_id)),
                (selector_name, _canonical_json(selector_value)),
            )
        )
    )
    if bound.canonical_selectors != expected_selectors:
        raise forbidden(
            "The human-decision read selectors differ from the sealed context",
            code="authorization_binding_context_mismatch",
        )
    if bound.resolved_context_kind is None and bound.resolved_context is None:
        return None
    context = get_bound_resource_context(request, expected_kind=_HUMAN_DECISION_READ_CONTEXT_KIND)
    if (
        set(context) != {"context_version", "resource_kind", "owned_run_binding"}
        or context.get("context_version") != _HUMAN_DECISION_READ_CONTEXT_KIND
        or context.get("resource_kind") != resource_kind
    ):
        raise forbidden(
            "The human-decision read context has an unsupported version",
            code="authorization_binding_context_invalid",
        )
    return _human_decision_create_control_alias_run_from_context(
        context,
        request=request,
        ctx=ctx,
        scope=scope,
        run_id=run_id,
    )


def human_decision_create_from_bound_request(request: Request) -> Mapping[str, Any]:
    """Return the exact pre-OPA human-decision request/header snapshot."""
    bound = getattr(getattr(request, "state", object()), "authz_bound_resource", None)
    return human_decision_create_from_bound_resource(
        bound, run_id=_path_identifier(request, "run_id")
    )


def human_decision_create_owner_from_bound_request(
    request: Request,
    *,
    ctx: RuntimeApiContext,
    run_id: str,
) -> tuple[Mapping[str, Any], IndexedRunRecord | None]:
    """Return the sealed mutation context and reopen its Core owner if aliased."""
    context = human_decision_create_from_bound_request(request)
    scope = _require_access_scope(request)
    return context, _human_decision_create_control_alias_run_from_context(
        context,
        request=request,
        ctx=ctx,
        scope=scope,
        run_id=run_id,
    )


def _human_decision_create_control_alias_run_from_context(
    context: Mapping[str, Any],
    *,
    request: Request,
    ctx: RuntimeApiContext,
    scope: AccessScope,
    run_id: str,
) -> IndexedRunRecord | None:
    """Reopen a sealed Control alias's exact Core run after authorization."""
    raw_binding = context.get("owned_run_binding")
    if raw_binding is None:
        return None
    binding = _validate_owned_run_binding_context(
        raw_binding,
        expected_control_run_id=run_id,
    )
    if binding.tenant_id != scope.tenant_id or binding.cell_id != scope.cell_id:
        raise forbidden(
            "The human-decision Control run scope changed after authorization",
            code="authorization_binding_context_mismatch",
        )
    try:
        current_run_id, current_tenant_id, current_binding = _resolve_owned_run_for_binding(
            request,
            ctx,
            scope,
            run_id,
        )
    except Exception as exc:
        raise forbidden(
            "The human-decision Control run owner changed after authorization",
            code="authorization_binding_context_mismatch",
        ) from exc
    if (
        current_run_id != binding.control_run_id
        or current_tenant_id != binding.tenant_id
        or current_binding != binding
    ):
        raise forbidden(
            "The human-decision Control run owner changed after authorization",
            code="authorization_binding_context_mismatch",
        )
    try:
        ctx.run_index.refresh(force=True)
        indexed = ctx.run_index.get_run(binding.core_run_id)
    except (KeyError, TypeError, ValueError) as exc:
        raise forbidden(
            "The human-decision Core owner changed after authorization",
            code="authorization_binding_context_mismatch",
        ) from exc
    details = indexed.details
    manifest_ref = details.manifest_ref
    if (
        indexed.run_id != binding.core_run_id
        or details.tenant_id != binding.tenant_id
        or details.cell_id != binding.cell_id
        or details.control_job_id != binding.control_job_id
        or manifest_ref is None
        or manifest_ref.model_dump(mode="json") != dict(binding.core_manifest_ref)
    ):
        raise forbidden(
            "The human-decision Core owner changed after authorization",
            code="authorization_binding_context_mismatch",
        )
    return indexed


def lineage_batch_from_bound_request(
    request: Request,
    *,
    ctx: RuntimeApiContext,
    requested_lineage_ids: Sequence[str],
    requested_selected_artifact_refs: Sequence[artifacts.ArtifactRef | None] | None = None,
    requested_run_id: str | None = None,
) -> tuple[
    tuple[str, ...],
    Mapping[str, Mapping[str, Any]],
    tuple[artifacts.ArtifactRef | None, ...] | None,
    tuple[str | None, ...] | None,
    str | None,
    tuple[str | None, ...],
]:
    """Consume and revalidate the exact pre-policy lineage batch snapshot.

    Scenario manifests are returned from the immutable authorization context,
    never re-resolved after OPA. The current durable head must still equal the
    authorized head; a concurrent change therefore fails before route effects.
    """
    context = get_bound_resource_context(
        request,
        expected_kind=_LINEAGE_BATCH_CONTEXT_KIND,
    )
    if context.get("context_version") != _LINEAGE_BATCH_CONTEXT_KIND:
        raise forbidden(
            "The lineage authorization context has an unsupported version",
            code="authorization_binding_context_invalid",
        )
    raw_entries = context.get("entries")
    if not isinstance(raw_entries, list):
        raise forbidden(
            "The lineage authorization context has no resolved entries",
            code="authorization_binding_context_invalid",
        )

    entries: list[Mapping[str, Any]] = []
    for raw_entry in raw_entries:
        if not isinstance(raw_entry, Mapping):
            raise forbidden(
                "The lineage authorization context contains an invalid entry",
                code="authorization_binding_context_invalid",
            )
        requested_id = raw_entry.get("requested_lineage_id")
        canonical_id = raw_entry.get("lineage_id")
        content_digest = raw_entry.get("content_digest")
        values = (requested_id, canonical_id, content_digest)
        if any(
            not isinstance(value, str) or not value or value != value.strip() for value in values
        ):
            raise forbidden(
                "The lineage authorization context contains an invalid identifier",
                code="authorization_binding_context_invalid",
            )
        try:
            _validate_sha256(cast("str", content_digest), field_name="content_digest")
        except ValueError as exc:
            raise forbidden(
                "The lineage authorization context contains an invalid digest",
                code="authorization_binding_context_invalid",
            ) from exc
        entries.append(raw_entry)

    entries.sort(key=lambda entry: int(entry.get("request_index", -1)))
    if [entry.get("request_index") for entry in entries] != list(range(len(entries))):
        raise forbidden(
            "The lineage authorization context has invalid request positions",
            code="authorization_binding_context_invalid",
        )
    if [entry.get("requested_lineage_id") for entry in entries] != list(requested_lineage_ids):
        raise forbidden(
            "The request lineage batch differs from its authorized context",
            code="authorization_binding_context_mismatch",
        )

    selected_refs_present = context.get("selected_artifact_refs_present") is True
    context_run_id = context.get("run_id")
    if context_run_id != requested_run_id:
        raise forbidden(
            "The lineage run binding differs from its authorized context",
            code="authorization_binding_context_mismatch",
        )
    if selected_refs_present != (requested_selected_artifact_refs is not None):
        raise forbidden(
            "The selected artifact profile list differs from its authorized context",
            code="authorization_binding_context_mismatch",
        )
    if requested_selected_artifact_refs is not None:
        if len(requested_selected_artifact_refs) != len(entries):
            raise forbidden(
                "Selected artifact profiles do not align with lineage selectors",
                code="authorization_binding_context_mismatch",
            )
        for index, (requested_ref, entry) in enumerate(
            zip(requested_selected_artifact_refs, entries, strict=True)
        ):
            raw_ref = entry.get("selected_artifact_ref")
            canonical_ref = (
                requested_ref.model_dump(mode="json") if requested_ref is not None else None
            )
            if entry.get("request_index") != index or raw_ref != canonical_ref:
                raise forbidden(
                    "A selected artifact profile differs from its pre-policy binding",
                    code="authorization_binding_context_mismatch",
                )

    canonical_ids: list[str] = []
    scenario_manifests: dict[str, Mapping[str, Any]] = {}
    authorized_refs: list[artifacts.ArtifactRef | None] = []
    artifact_ref_provenances: list[str | None] = []
    source_run_ids: list[str | None] = []
    for entry in entries:
        requested_id = cast("str", entry["requested_lineage_id"])
        canonical_id = cast("str", entry["lineage_id"])
        content_digest = cast("str", entry["content_digest"])
        canonical_ids.append(canonical_id)
        raw_ref = entry.get("selected_artifact_ref")
        authorized_ref = (
            artifacts.ArtifactRef.model_validate(raw_ref) if isinstance(raw_ref, Mapping) else None
        )
        if authorized_ref is not None:
            try:
                ctx.lineage.verify_selected_artifact_ref(authorized_ref)
            except CanonicalProfileRefusalError as exc:
                raise conflict(
                    "Selected artifact profile changed after authorization",
                    code=exc.code,
                ) from exc
            except (TypeError, ValueError) as exc:
                raise conflict(
                    "Selected artifact profile changed after authorization",
                    code="authorization_binding_profile_mismatch",
                ) from exc
        expected_binding_status = (
            "verified"
            if authorized_ref is not None
            else ("not_established" if selected_refs_present else None)
        )
        if entry.get("profile_binding_status") != expected_binding_status:
            raise forbidden(
                "The selected profile status differs from its pre-policy binding",
                code="authorization_binding_context_invalid",
            )
        expected_source_run_id = context_run_id if authorized_ref is not None else None
        if entry.get("source_run_id") != expected_source_run_id:
            raise forbidden(
                "The selected profile run differs from its pre-policy binding",
                code="authorization_binding_context_invalid",
            )
        authorized_refs.append(authorized_ref)
        artifact_ref_provenances.append(cast("str | None", entry.get("artifact_ref_provenance")))
        source_run_ids.append(expected_source_run_id)

        scenario_head = entry.get("scenario_head")
        scenario_manifest = entry.get("scenario_manifest")
        if not canonical_id.startswith("scenario:"):
            if scenario_head is not None or scenario_manifest is not None:
                raise forbidden(
                    "A non-scenario lineage entry carries scenario authority",
                    code="authorization_binding_context_invalid",
                )
            continue
        if not isinstance(scenario_head, Mapping) or not isinstance(
            scenario_manifest,
            Mapping,
        ):
            raise forbidden(
                "A scenario lineage entry has no frozen head and manifest",
                code="authorization_binding_context_invalid",
            )
        remainder = canonical_id.removeprefix("scenario:")
        if ":" not in remainder:
            raise forbidden(
                "A scenario lineage entry has an invalid canonical identifier",
                code="authorization_binding_context_invalid",
            )
        scenario_id, _lineage_kind = remainder.rsplit(":", 1)
        if (
            scenario_manifest.get("id") != scenario_id
            or scenario_manifest.get("baseline_run_id") != scenario_head.get("baseline_run_id")
            or scenario_manifest.get("revision") != scenario_head.get("revision")
            or scenario_manifest.get("manifest_hash") != scenario_head.get("manifest_hash")
            or scenario_head.get("scenario_id") != scenario_id
            or _digest_payload(
                {
                    "lineage_id": canonical_id,
                    "manifest": dict(scenario_manifest),
                }
            )
            != content_digest
        ):
            raise forbidden(
                "A scenario lineage entry is not content-bound to its head",
                code="authorization_binding_context_invalid",
            )

        current_head = ctx.scenarios.get_persisted_head_or_none(scenario_id)
        if current_head is None or _scenario_head_context(current_head) != dict(scenario_head):
            raise conflict(
                "Scenario changed after authorization binding",
                code="scenario_authorization_binding_changed",
            )
        prior_manifest = scenario_manifests.get(canonical_id)
        if prior_manifest is not None and dict(prior_manifest) != dict(scenario_manifest):
            raise forbidden(
                "Duplicate scenario lineage entries disagree on authorized content",
                code="authorization_binding_context_invalid",
            )
        scenario_manifests[canonical_id] = MappingProxyType(dict(scenario_manifest))

    if context_run_id is not None and any(ref is not None for ref in authorized_refs):
        try:
            run = ctx.run_index.get_run(context_run_id)
            current_run_packet = ctx.lineage.selected_decision_packet_ref_for_run(run)
        except CanonicalProfileRefusalError as exc:
            raise conflict(
                "The run selected profile changed after authorization",
                code=exc.code,
            ) from exc
        except (KeyError, TypeError, ValueError) as exc:
            raise conflict(
                "The bound run changed after authorization",
                code="authorization_binding_run_unresolved",
            ) from exc
        for _entry, ref, provenance in zip(
            entries, authorized_refs, artifact_ref_provenances, strict=True
        ):
            if ref is None:
                continue
            if current_run_packet is None:
                raise conflict(
                    "The run selected profile changed after authorization",
                    code="authorization_binding_run_profile_unresolved",
                )
            expected_ref, expected_provenance = current_run_packet
            if (
                artifacts.artifact_ref_identity_key(ref)
                != artifacts.artifact_ref_identity_key(expected_ref)
                or provenance != expected_provenance
            ):
                raise conflict(
                    "The run selected profile changed after authorization",
                    code="authorization_binding_profile_context_changed",
                )
    return (
        tuple(canonical_ids),
        MappingProxyType(scenario_manifests),
        tuple(authorized_refs) if selected_refs_present else None,
        tuple(artifact_ref_provenances) if selected_refs_present else None,
        cast("str | None", context_run_id),
        tuple(source_run_ids),
    )


def scenario_target_from_bound_request(
    request: Request,
    *,
    run: IndexedRunRecord,
    requested_id: str | None,
) -> tuple[str, int]:
    """Consume the exact pre-policy scenario target and revision snapshot."""
    context = get_bound_resource_context(
        request,
        expected_kind=_SCENARIO_TARGET_CONTEXT_KIND,
    )
    bound_run_id = context.get("run_id")
    scenario_id = context.get("scenario_id")
    expected_revision = context.get("expected_revision")
    if bound_run_id != run.run_id or not isinstance(scenario_id, str):
        raise forbidden(
            "The scenario target is not bound to this baseline run",
            code="authorization_binding_scenario_parent_mismatch",
        )
    try:
        _validate_identifier(scenario_id, field_name="scenario_id")
    except ValueError as exc:
        raise forbidden(
            "The bound scenario target is invalid",
            code="authorization_binding_context_invalid",
        ) from exc
    if type(expected_revision) is not int or expected_revision < 0:
        raise forbidden(
            "The bound scenario revision is invalid",
            code="authorization_binding_context_invalid",
        )
    if requested_id is not None and resolve_scenario_target_id(run, requested_id) != scenario_id:
        raise forbidden(
            "The request scenario target changed after authorization binding",
            code="authorization_binding_scenario_target_changed",
        )
    return scenario_id, expected_revision


def production_approval_scorecard_from_bound_request(
    request: Request,
    *,
    run_id: str,
) -> dict[str, Any]:
    """Consume the exact scorecard snapshot already admitted before OPA."""
    context = get_bound_resource_context(
        request,
        expected_kind=production_approval_context_kind(),
    )
    context_run_id = context.get("run_id")
    scorecard = context.get("scorecard")
    if context_run_id != run_id or not isinstance(scorecard, Mapping):
        raise forbidden(
            "The production-approval scorecard is not bound to this run",
            code="authorization_binding_scorecard_run_mismatch",
        )
    return dict(scorecard)


def production_approval_inputs_from_bound_request(
    request: Request,
    *,
    run_id: str,
) -> tuple[dict[str, Any], str]:
    """Return the scorecard plus its exact immutable pre-OPA digest."""

    context = get_bound_resource_context(
        request,
        expected_kind=production_approval_context_kind(),
    )
    context_run_id = context.get("run_id")
    scorecard = context.get("scorecard")
    scorecard_digest = context.get("scorecard_sha256")
    if (
        context_run_id != run_id
        or not isinstance(scorecard, Mapping)
        or not isinstance(scorecard_digest, str)
        or not scorecard_digest.startswith("sha256:")
    ):
        raise forbidden(
            "The production-approval inputs are not bound to this run",
            code="authorization_binding_scorecard_run_mismatch",
        )
    return dict(scorecard), scorecard_digest


def bind_authorization_resource(
    request: Request,
    requirement: RouteAuthorizationRequirement,
    body_bytes: bytes,
    *,
    max_body_bytes: int | None = None,
) -> BoundAuthorizationResource:
    """Resolve the exact resource for a permission-preflighted unsafe request.

    Args:
        request: Matched HTTP request with path parameters and verified access
            scope installed by authentication middleware.
        requirement: The exact typed requirement declared on the matched route.
        body_bytes: Exact request bytes captured for later byte-identical replay.
        max_body_bytes: Optional test/deployment override for the body ceiling.

    Returns:
        An immutable binding suitable for OPA projection and later dependency
        identity checks.

    Raises:
        RuntimeHTTPError: If the body, identity, resource, ownership, or
            supporting service cannot be resolved without assumption.
    """
    if type(requirement) is not RouteAuthorizationRequirement:
        raise TypeError("requirement must be a RouteAuthorizationRequirement")
    if not isinstance(body_bytes, bytes):
        raise TypeError("body_bytes must be exact bytes")

    verification = getattr(
        getattr(request, "state", object()),
        "action_permission_verification",
        None,
    )
    if type(verification) is not ActionPermissionVerification:
        raise forbidden(
            "Exact action-permission preflight is required before resource binding",
            code="authorization_binding_preflight_required",
        )
    if verification.requirement is not requirement:
        raise forbidden(
            "Action-permission preflight does not match the route binding",
            code="authorization_binding_preflight_mismatch",
        )
    scope = _require_access_scope(request)
    scope_subject, scope_tenant_id, scope_identity_id, scope_roles = principal_from_access_scope(
        scope
    )
    if (
        verification.tenant_id != scope_tenant_id
        or verification.subject != scope_subject
        or verification.roles != scope_roles
        or verification.jwt_id != scope_identity_id
    ):
        raise forbidden(
            "Action-permission preflight and access scope do not identify the same principal",
            code="authorization_binding_identity_mismatch",
        )

    ceiling = _resolve_body_ceiling(max_body_bytes)
    if len(body_bytes) > ceiling:
        raise bad_request(
            "Authorization request body exceeds the configured limit",
            code="authorization_binding_body_too_large",
        )
    spec = requirement.resource_binding
    body = {} if not body_bytes and spec.allow_empty_body else _parse_json_object(body_bytes)
    _validate_required_binding_fields(body, spec)
    body_sha256 = _sha256(body_bytes)

    if spec.source is ResourceBindingSource.OWNED_EXISTING_PATH:
        return _bind_owned_existing_path(
            request,
            requirement=requirement,
            verification=verification,
            spec=spec,
            scope=scope,
            body=body,
            body_sha256=body_sha256,
        )
    if spec.source is ResourceBindingSource.OWNED_EXISTING_BATCH:
        return _bind_owned_existing_batch(
            request,
            requirement=requirement,
            spec=spec,
            scope=scope,
            body=body,
            body_sha256=body_sha256,
        )
    if spec.source is ResourceBindingSource.RESOLVED_SELECTOR:
        return _bind_resolved_selector(
            request,
            requirement=requirement,
            spec=spec,
            body_sha256=body_sha256,
        )
    if spec.source is ResourceBindingSource.RESOLVED_SELECTOR_BATCH:
        return _bind_resolved_selector_batch(
            request,
            requirement=requirement,
            spec=spec,
            scope=scope,
            body=body,
            body_sha256=body_sha256,
        )
    if spec.source is ResourceBindingSource.CANDIDATE_TARGET_SLOT:
        return _bind_candidate_target(
            request,
            requirement=requirement,
            spec=spec,
            scope=scope,
            body=body,
            body_sha256=body_sha256,
        )
    if spec.source is ResourceBindingSource.OWNED_PARENT_OR_REQUEST_COMPOSITE:
        return _bind_owned_parent_or_composite(
            request,
            requirement=requirement,
            spec=spec,
            scope=scope,
            body=body,
            body_sha256=body_sha256,
        )
    if spec.source is ResourceBindingSource.REQUEST_COMPOSITE:
        selectors = _selectors_from_body(
            body, spec.selector_fields, omit_absent=spec.omit_absent_selector_fields
        )
        return _build_bound_resource(
            request=request,
            requirement=requirement,
            tenant_id=None,
            authority=BindingAuthority.REQUEST_BOUND,
            body_sha256=body_sha256,
            selectors=selectors,
        )
    if spec.source is ResourceBindingSource.TENANT_COLLECTION:
        selectors = (("tenant_id", _canonical_json(scope.tenant_id)),)
        return _build_bound_resource(
            request=request,
            requirement=requirement,
            tenant_id=scope.tenant_id,
            authority=BindingAuthority.TENANT_COLLECTION,
            body_sha256=body_sha256,
            selectors=selectors,
        )
    raise forbidden(
        "The route declares an unsupported resource-binding source",
        code="authorization_binding_source_unsupported",
    )


def _bind_owned_existing_path(
    request: Request,
    *,
    requirement: RouteAuthorizationRequirement,
    verification: ActionPermissionVerification,
    spec: ResourceBindingSpec,
    scope: AccessScope,
    body: Mapping[str, Any],
    body_sha256: str,
) -> BoundAuthorizationResource:
    parameter = cast("str", spec.path_parameter)
    value = _path_identifier(request, parameter)
    ctx = _require_runtime_context(request)
    resolver_kind = _OWNED_PATH_RESOLVERS.get((spec.resource_kind, parameter))
    owned_run_binding: _OwnedRunBinding | None = None
    owned_path_selectors: tuple[tuple[str, str], ...] = ()
    if resolver_kind is _ResolverKind.ARTIFACT:
        if spec.resource_kind == "runtime.artifact_bureaucratic_draft":
            (
                resource_id,
                tenant_id,
                selector_name,
                owned_path_selectors,
            ) = _resolve_bureaucratic_draft_path_binding(
                request,
                ctx,
                scope,
                packet_id=value,
                body=body,
            )
        else:
            selected_profile = None
            if spec.resource_kind == "runtime.artifact.bureaucratic_render":
                body_profile = body.get("manifest_profile_sha256")
                if isinstance(body_profile, str) and _is_manifest_profile_sha256(body_profile):
                    selected_profile = body_profile
            elif spec.resource_kind == "runtime.artifact.policy_view":
                profile_values = request.query_params.getlist("manifest_profile_sha256")
                if profile_values:
                    candidate_profile = _query_identifier(request, "manifest_profile_sha256")
                    if _is_manifest_profile_sha256(candidate_profile):
                        selected_profile = candidate_profile
            resource_id, tenant_id = _resolve_owned_artifact(
                ctx,
                scope,
                value,
                manifest_profile_sha256=selected_profile,
            )
            selector_name = "artifact_id"
    elif resolver_kind is _ResolverKind.RUN:
        if spec.resource_kind == "runtime.run.normative_evidence":
            control_run_id = _required_string(value, field_name="run_id")
            control_job_id = _required_string(body.get("job_id"), field_name="job_id")
            resource_id, tenant_id, owned_run_binding = _resolve_owned_run_for_binding(
                request,
                ctx,
                scope,
                control_run_id,
                control_job_id=control_job_id,
            )
            if owned_run_binding is not None:
                if (
                    owned_run_binding.control_run_id != control_run_id
                    or owned_run_binding.control_job_id != control_job_id
                    or owned_run_binding.tenant_id != scope.tenant_id
                    or owned_run_binding.cell_id != scope.cell_id
                    or tenant_id != scope.tenant_id
                ):
                    raise forbidden(
                        "Normative evidence does not match its completed Control-run owner",
                        code="authorization_binding_run_unresolved",
                    )
                owned_path_selectors = (
                    ("control_job_id", _canonical_json(owned_run_binding.control_job_id)),
                    ("core_run_id", _canonical_json(owned_run_binding.core_run_id)),
                    ("cell_id", _canonical_json(owned_run_binding.cell_id)),
                    (
                        "core_manifest_ref",
                        _canonical_json(owned_run_binding.core_manifest_ref),
                    ),
                )
            selector_name = "run_id"
        elif spec.resource_kind == "runtime.run.model_input_use_result":
            selection_run_id = _required_string(value, field_name="run_id")
            if not scope.cell_id:
                raise forbidden(
                    "Model-input result run ownership is not established for this cell",
                    code="authorization_binding_run_unscoped",
                )
            resolved_run_id, tenant_id, run_binding = _resolve_completed_nl_control_alias(
                request,
                ctx,
                scope,
                control_run_id=selection_run_id,
            )
            if (
                resolved_run_id != selection_run_id
                or type(run_binding) is not _OwnedRunBinding
                or run_binding.control_run_id != selection_run_id
                or run_binding.tenant_id != scope.tenant_id
                or run_binding.cell_id != scope.cell_id
                or tenant_id != scope.tenant_id
            ):
                raise forbidden(
                    "Model-input result Control alias does not resolve to this request scope",
                    code="authorization_binding_run_unresolved",
                )
            resource_id = selection_run_id
            selector_name = "run_id"
            job_id = _path_identifier(request, "job_id")
            control = resolve_control_service(request)
            if control is None:
                raise service_unavailable(
                    "Model-input action resolver is unavailable",
                    code="authorization_binding_resolver_unavailable",
                )
            try:
                from polisyos.runtime.http.services.control_plane_store import ControlJobRecord

                record = control._control_store.get_job(job_id)
                if (
                    type(record) is not ControlJobRecord
                    or record.job_id != job_id
                    or record.kind != "acquisition"
                    or record.run_id != selection_run_id
                ):
                    raise ValueError("model_input_use_job_run_binding_invalid")
                creation_scope, _event = (
                    control._control_store._reconcile_control_job_creation_envelope(record)
                )
            except Exception as exc:
                raise forbidden(
                    "Model-input action job could not be resolved for this run",
                    code="authorization_binding_job_unresolved",
                ) from exc
            if (
                creation_scope.status != "established"
                or creation_scope.actor_authenticated is not True
                or creation_scope.tenant_id != tenant_id
                or creation_scope.tenant_id != scope.tenant_id
                or creation_scope.cell_id != scope.cell_id
                or creation_scope.cell_id != run_binding.cell_id
            ):
                raise forbidden(
                    "Model-input action job ownership does not match its run and request scope",
                    code="authorization_binding_job_scope_mismatch",
                )
            owned_path_selectors = (
                ("core_run_id", _canonical_json(run_binding.core_run_id)),
                ("cell_id", _canonical_json(scope.cell_id)),
            )
        elif spec.resource_kind in {
            "runtime.run.method_execution_selection",
            "runtime.run.method_metrics",
        }:
            indexed_run = _resolve_method_execution_indexed_run(ctx, request, scope, value)
            resource_id = indexed_run.run_id
            tenant_id = indexed_run.details.tenant_id
        elif spec.resource_kind in {
            "runtime.run.human_decision",
            "runtime.run.human_decision_recovery",
            "runtime.run.human_decision_record",
            "runtime.run.human_decision_gate",
            "runtime.run.human_decision_evidence",
            "runtime.run.human_decision_positions",
        }:
            resource_id, tenant_id, owned_run_binding = _resolve_owned_run_for_binding(
                request,
                ctx,
                scope,
                value,
            )
        else:
            resource_id, tenant_id = _resolve_owned_run(ctx, scope, value)
        selector_name = "run_id"
    elif resolver_kind is _ResolverKind.JOB:
        from polisyos.runtime.http.services.control_plane_store import (
            ControlJobExecutionAdmissionError,
        )

        is_job_status = spec.resource_kind == _CONTROL_JOB_STATUS_RESOURCE
        needs_creator_identity = is_job_status and not (
            verification.authorization_source == DEPLOYMENT_SERVICE_AUTHORIZATION_SOURCE
            or PolicyOSRole.ADMIN in verification.roles
        )
        creator_issuer_sha256 = None
        if needs_creator_identity:
            creator_issuer_sha256 = verified_runtime_user_issuer_sha256(
                scope, getattr(request.state, "user_claims", None)
            )
            if PolicyOSRole.ANALYST not in verification.roles or creator_issuer_sha256 is None:
                raise not_found("Control job not found")
        control = resolve_control_service(request)
        if control is None:
            raise service_unavailable(
                "Control job resolver is unavailable",
                code="authorization_binding_resolver_unavailable",
            )
        try:
            record = control._control_store.get_job(value)
            if record is None or record.job_id != value:
                raise KeyError(value)
            reconcile = control._control_store._reconcile_control_job_creation_envelope
            if creator_issuer_sha256 is None:
                creation_scope, _event = reconcile(record)
            else:
                creation_scope, _event = reconcile(
                    record, expected_actor_issuer_sha256=creator_issuer_sha256
                )
        except Exception as exc:
            if is_job_status:
                if isinstance(exc, (KeyError, ControlJobExecutionAdmissionError)):
                    raise not_found("Control job not found") from exc
                raise
            raise forbidden(
                "Control job resource could not be resolved",
                code="authorization_binding_job_unresolved",
            ) from exc
        if (
            is_job_status
            and creation_scope.status != "established"
            and allows_legacy_control_job_status_fixture(request)
        ):
            return _build_bound_resource(
                request=request,
                requirement=requirement,
                tenant_id=None,
                authority=BindingAuthority.CONTENT_RESOLVED_UNSCOPED,
                body_sha256=body_sha256,
                selectors=(("job_id", _canonical_json(record.job_id)),),
                include_body_in_digest=False,
            )
        if (
            creation_scope.status != "established"
            or creation_scope.tenant_id != scope.tenant_id
            or not scope.cell_id
            or creation_scope.cell_id != scope.cell_id
        ):
            if is_job_status:
                raise not_found("Control job not found")
            raise forbidden(
                "Control job ownership is not established for this tenant and cell",
                code="authorization_binding_job_scope_mismatch",
            )
        if needs_creator_identity and not (
            creation_scope.actor_authenticated
            and creation_scope.actor_subject == verification.subject
        ):
            raise not_found("Control job not found")
        resource_id, tenant_id, selector_name = record.job_id, creation_scope.tenant_id, "job_id"
    else:
        raise forbidden(
            "Owned path binding has no registered resolver",
            code="authorization_binding_path_unsupported",
        )
    selectors: tuple[tuple[str, str], ...] = tuple(
        sorted(
            (
                (selector_name, _canonical_json(resource_id)),
                *owned_path_selectors,
                *(
                    (
                        path_selector,
                        _canonical_json(_path_identifier(request, path_selector)),
                    )
                    for path_selector in spec.path_selector_parameters
                ),
                *(
                    (
                        query_selector,
                        _canonical_json(_query_identifier(request, query_selector)),
                    )
                    for query_selector in spec.query_selector_parameters
                ),
            )
        )
    )
    if resolver_kind is _ResolverKind.JOB:
        selectors = tuple(sorted((*selectors, ("cell_id", _canonical_json(scope.cell_id)))))
    resolved_context_kind: str | None = None
    resolved_context: bytes | None = None
    policy_targets: tuple[BoundAuthorizationResource, ...] = ()
    if resolver_kind is _ResolverKind.JOB and spec.resource_kind != _CONTROL_JOB_STATUS_RESOURCE:
        from polisyos.core.contracts.control import (
            ControlJobCancellationRequest,
            ControlJobPauseRequest,
            ControlJobResumeRequest,
        )

        request_model, action, resolved_context_kind = {
            "runtime.control_job.cancel": (
                ControlJobCancellationRequest,
                "cancellation",
                _CONTROL_JOB_CANCELLATION_CONTEXT_KIND,
            ),
            "runtime.control_job.pause": (
                ControlJobPauseRequest,
                "pause",
                "polisyos.runtime.control_job_pause_request.v1",
            ),
            "runtime.control_job.resume": (
                ControlJobResumeRequest,
                "resume",
                "polisyos.runtime.control_job_resume_request.v1",
            ),
        }[spec.resource_kind]
        try:
            job_action = request_model.model_validate(body)
        except (TypeError, ValueError) as exc:
            raise bad_request(
                f"Control job {action} request is invalid",
                code=f"authorization_binding_job_{action}_invalid",
            ) from exc
        resolved_context = canon.to_canonical_bytes(
            job_action.model_dump(mode="json"), _RESOLVED_CONTEXT_CANON
        )
    elif spec.resource_kind == "runtime.run.method_metrics":
        resolved_context_kind = _METHOD_METRIC_RUN_CONTEXT_KIND
        context, policy_targets = _method_metric_authorization_context(
            ctx, request, scope, value, requirement, indexed_run
        )
        resolved_context = canon.to_canonical_bytes(context, _RESOLVED_CONTEXT_CANON)
    elif spec.resource_kind == "runtime.run.production_approval":
        _validate_production_approval_override_authority(body, scope=scope)
        resolved = resolve_production_approval_scorecard(
            body=body,
            control_service=resolve_control_service(request),
            run_id=resource_id,
            store=ctx.store,
        )
        selectors = (
            *selectors,
            ("quality_scorecard_ref", _canonical_json(resolved.reference)),
            ("scorecard_sha256", _canonical_json(resolved.payload_sha256)),
            (
                "production_basis_ref",
                _canonical_json(body.get("production_basis_ref")),
            ),
            (
                "production_basis_sha256",
                _canonical_json(body.get("production_basis_digest")),
            ),
            (
                "human_decision_record_ref",
                _canonical_json(body.get("human_decision_record_ref")),
            ),
            (
                "human_decision_record_sha256",
                _canonical_json(body.get("human_decision_record_digest")),
            ),
        )
        resolved_context_kind = production_approval_context_kind()
        resolved_context = resolved.context_bytes
    elif spec.resource_kind == "runtime.run.human_decision_record":
        profile_values = request.query_params.getlist("manifest_profile_sha256")
        if len(profile_values) > 1:
            raise bad_request(
                "The selected human-decision profile must occur at most once",
                code="authorization_binding_query_selector_invalid",
            )
        profile = _query_identifier(request, "manifest_profile_sha256") if profile_values else None
        try:
            selected = _human_decision_record_selector(
                _query_identifier(request, "record_ref"), profile
            )
        except (TypeError, ValueError) as exc:
            raise bad_request(
                "The selected human-decision record is invalid",
                code="authorization_binding_query_selector_invalid",
            ) from exc
        if profile is not None:
            selectors = tuple(
                sorted((*selectors, ("manifest_profile_sha256", _canonical_json(profile))))
            )
        if owned_run_binding is not None or profile is not None:
            resolved_context_kind = _HUMAN_DECISION_RECORD_CONTEXT_KIND
            resolved_context = canon.to_canonical_bytes(
                {
                    "context_version": resolved_context_kind,
                    "record_ref": (
                        selected.model_dump(mode="json")
                        if isinstance(selected, artifacts.ArtifactRef)
                        else selected
                    ),
                    **(
                        {"owned_run_binding": owned_run_binding.as_context()}
                        if owned_run_binding is not None
                        else {}
                    ),
                },
                _RESOLVED_CONTEXT_CANON,
            )
    elif spec.resource_kind in {
        "runtime.run.human_decision_gate",
        "runtime.run.human_decision_evidence",
    }:
        if owned_run_binding is not None:
            resolved_context_kind = _HUMAN_DECISION_READ_CONTEXT_KIND
            resolved_context = canon.to_canonical_bytes(
                {
                    "context_version": resolved_context_kind,
                    "resource_kind": spec.resource_kind,
                    "owned_run_binding": owned_run_binding.as_context(),
                },
                _RESOLVED_CONTEXT_CANON,
            )
    elif spec.resource_kind in {
        "runtime.run.human_decision",
        "runtime.run.human_decision_recovery",
    }:
        exposure_session_ref = request.headers.get(
            "X-PolicyOS-Human-Decision-Exposure",
            "",
        ).strip()
        if not exposure_session_ref:
            raise bad_request(
                "Human-decision mutation requires an exposure-session header",
                code="human_decision_exposure_session_required",
            )
        forbidden_authority_fields = {
            "actor_ref",
            "actor_key_id",
            "canonical_actor",
            "custody_key_id",
            "custody_signer_identity",
            "decided_at",
            "recorded_at",
            "reservation_id",
            "reservation_version",
            "rights_checks",
            "signature",
            "signer_identity",
            "status",
            "verifier_epoch",
        }
        present_forbidden = sorted(forbidden_authority_fields & set(body))
        if present_forbidden:
            raise bad_request(
                "Caller-authored human-decision authority fields are forbidden",
                code="human_decision_authority_fields_forbidden",
            )
        selectors = _human_decision_create_selectors(
            body=body, exposure_session_ref=exposure_session_ref, selectors=selectors
        )
        resolved_context_kind = (
            _HUMAN_DECISION_CREATE_CONTEXT_KIND
            if spec.resource_kind == "runtime.run.human_decision"
            else _HUMAN_DECISION_RECOVERY_CONTEXT_KIND
        )
        resolved_context = canon.to_canonical_bytes(
            {
                "context_version": resolved_context_kind,
                "body": dict(body),
                "exposure_session_ref": exposure_session_ref,
                **(
                    {"owned_run_binding": owned_run_binding.as_context()}
                    if owned_run_binding is not None
                    else {}
                ),
            },
            _RESOLVED_CONTEXT_CANON,
        )
    return _build_bound_resource(
        request=request,
        requirement=requirement,
        tenant_id=tenant_id,
        authority=BindingAuthority.OWNERSHIP_VERIFIED,
        body_sha256=body_sha256,
        selectors=selectors,
        resolved_context_kind=resolved_context_kind,
        resolved_context=resolved_context,
        policy_targets=policy_targets,
    )


def _validate_production_approval_override_authority(
    body: Mapping[str, Any],
    *,
    scope: AccessScope,
) -> None:
    """Reject client-authored override identity or signature before OPA."""
    raw_override = body.get("override")
    if raw_override is None:
        return
    if not isinstance(raw_override, Mapping):
        raise bad_request(
            "Production approval override must be an object",
            code="production_approval_override_invalid",
        )
    reviewer_identity = raw_override.get("reviewer_identity")
    if reviewer_identity != scope.user_sub:
        raise forbidden(
            "Override reviewer identity must equal the verified effective subject",
            code="production_approval_override_identity_mismatch",
        )
    if raw_override.get("signature") is not None:
        raise forbidden(
            "Client-asserted approval signatures are not authority",
            code="production_approval_client_signature_forbidden",
        )


def _bind_owned_existing_batch(
    request: Request,
    *,
    requirement: RouteAuthorizationRequirement,
    spec: ResourceBindingSpec,
    scope: AccessScope,
    body: Mapping[str, Any],
    body_sha256: str,
) -> BoundAuthorizationResource:
    field_name = cast("str", spec.body_field)
    values = _string_batch(body, field_name=field_name)
    ctx = _require_runtime_context(request)
    resolved: list[str] = []
    tenants: set[str] = set()
    resolver_kind = _OWNED_BATCH_RESOLVERS.get((spec.resource_kind, field_name))
    if resolver_kind is _ResolverKind.ARTIFACT:
        for value in values:
            artifact_id, tenant_id = _resolve_owned_artifact(ctx, scope, value)
            resolved.append(artifact_id)
            tenants.add(tenant_id)
    elif resolver_kind is _ResolverKind.RUN:
        for value in values:
            run_id, tenant_id = _resolve_owned_run(ctx, scope, value)
            resolved.append(run_id)
            tenants.add(tenant_id)
    else:
        raise forbidden(
            "Owned batch binding does not support the declared identifier field",
            code="authorization_binding_batch_unsupported",
        )
    canonical_values = tuple(sorted(resolved))
    if len(tenants) != 1:
        raise forbidden(
            "Authorization batch does not resolve to one verified tenant",
            code="authorization_binding_batch_tenant_mismatch",
        )
    selectors = ((field_name, _canonical_json(canonical_values)),)
    return _build_bound_resource(
        request=request,
        requirement=requirement,
        tenant_id=next(iter(tenants)),
        authority=BindingAuthority.OWNERSHIP_VERIFIED,
        body_sha256=body_sha256,
        selectors=selectors,
        include_body_in_digest=False,
    )


def _bind_resolved_selector(
    request: Request,
    *,
    requirement: RouteAuthorizationRequirement,
    spec: ResourceBindingSpec,
    body_sha256: str,
) -> BoundAuthorizationResource:
    parameter = cast("str", spec.path_parameter)
    resolver_kind = _RESOLVED_SELECTOR_RESOLVERS.get((spec.resource_kind, parameter))
    if resolver_kind is not _ResolverKind.PROMOTION:
        raise forbidden(
            "Resolved selector binding has no registered resolver",
            code="authorization_binding_selector_unsupported",
        )
    selector = _path_identifier(request, parameter)
    control = resolve_control_service(request)
    if control is None:
        raise service_unavailable(
            "Promotion resource resolver is unavailable",
            code="authorization_binding_resolver_unavailable",
        )
    try:
        candidates = control.list_promotion_candidates().candidates
    except Exception as exc:
        raise service_unavailable(
            "Promotion resource resolution failed",
            code="authorization_binding_resolver_failed",
        ) from exc
    matches = [candidate for candidate in candidates if candidate.promotion_id == selector]
    if len(matches) != 1:
        raise forbidden(
            "Promotion selector did not resolve to exactly one candidate",
            code="authorization_binding_selector_unresolved",
        )
    candidate_payload = matches[0].model_dump(mode="json")
    content_digest = _digest_payload(candidate_payload)
    selectors = (
        (parameter, _canonical_json(selector)),
        ("resolved_content_digest", _canonical_json(content_digest)),
    )
    return _build_bound_resource(
        request=request,
        requirement=requirement,
        tenant_id=None,
        authority=BindingAuthority.CONTENT_RESOLVED_UNSCOPED,
        body_sha256=body_sha256,
        selectors=selectors,
    )


def _bind_resolved_selector_batch(
    request: Request,
    *,
    requirement: RouteAuthorizationRequirement,
    spec: ResourceBindingSpec,
    scope: AccessScope,
    body: Mapping[str, Any],
    body_sha256: str,
) -> BoundAuthorizationResource:
    field_name = cast("str", spec.body_field)
    values = _string_batch(body, field_name=field_name)
    resolver_kind = _RESOLVED_BATCH_RESOLVERS.get((spec.resource_kind, field_name))
    if resolver_kind is not _ResolverKind.LINEAGE:
        raise forbidden(
            "Resolved batch binding does not support the declared selector field",
            code="authorization_binding_batch_unsupported",
        )
    ctx = _require_runtime_context(request)
    selected_refs = _artifact_ref_batch(
        body, field_name="selected_artifact_refs", expected_count=len(values)
    )
    if selected_refs is not None and len(selected_refs) != len(values):
        raise bad_request(
            "selected_artifact_refs must align with lineage_ids",
            code="authorization_binding_profile_list_mismatch",
        )
    resolved = [
        _resolve_lineage_selector(
            ctx,
            scope,
            lineage_id,
            selected_artifact_ref=(selected_refs[index] if selected_refs is not None else None),
        )
        for index, lineage_id in enumerate(values)
    ]
    raw_run_id = body.get("run_id")
    if raw_run_id is not None and not isinstance(raw_run_id, str):
        raise bad_request(
            "Lineage batch run_id must be a string", code="authorization_binding_identifier_invalid"
        )
    canonical_run_id: str | None = None
    run_packet: tuple[artifacts.ArtifactRef, str] | None = None
    if raw_run_id is not None:
        canonical_run_id, run_tenant = _resolve_owned_run(ctx, scope, raw_run_id)
        tenants_for_run = {item.tenant_id for item in resolved}
        if tenants_for_run != {run_tenant}:
            raise forbidden(
                "Lineage batch selectors do not share the bound run tenant",
                code="authorization_binding_batch_tenant_mismatch",
            )
        if selected_refs is None:
            raise bad_request(
                "A run-bound lineage batch requires aligned selected_artifact_refs",
                code="authorization_binding_profile_list_required",
            )
        run = ctx.run_index.get_run_metadata(canonical_run_id)
        if selected_refs is not None and any(ref is not None for ref in selected_refs):
            try:
                run_packet = ctx.lineage.selected_decision_packet_ref_for_run(run)
            except CanonicalProfileRefusalError as exc:
                raise conflict(
                    "The run decision packet has no admissible selected profile",
                    code=exc.code,
                ) from exc
    tenants = {item.tenant_id for item in resolved}
    tenants.update(
        _resolve_owned_artifact(
            ctx,
            scope,
            str(ref.artifact_id),
            manifest_profile_sha256=ref.manifest_profile_sha256,
        )[1]
        for ref in (selected_refs or ())
        if ref is not None
    )
    if canonical_run_id is not None:
        tenants.add(_resolve_owned_run(ctx, scope, canonical_run_id)[1])
    if len(tenants) != 1:
        raise forbidden(
            "Lineage batch does not resolve to one verified tenant",
            code="authorization_binding_batch_tenant_mismatch",
        )

    context_entries: list[dict[str, Any]] = []
    canonical_entries_list: list[dict[str, Any]] = []
    artifact_ref_provenances: list[str | None] = []
    for index, (item, selected_ref) in enumerate(
        zip(resolved, selected_refs or [None] * len(resolved), strict=True)
    ):
        provenance: str | None = None
        if selected_ref is not None:
            if item.canonical_id != f"artifact:{selected_ref.artifact_id}":
                raise forbidden(
                    "Selected artifact profile does not identify the requested lineage",
                    code="authorization_binding_profile_lineage_mismatch",
                )
            try:
                ctx.lineage.verify_selected_artifact_ref(selected_ref)
            except CanonicalProfileRefusalError as exc:
                raise conflict(
                    "Selected artifact profile is not verified by the canonical reader",
                    code=exc.code,
                ) from exc
            except (TypeError, ValueError) as exc:
                raise conflict(
                    "Selected artifact profile does not match its stored manifest",
                    code="authorization_binding_profile_mismatch",
                ) from exc
            if canonical_run_id is not None:
                if run_packet is None:
                    raise forbidden(
                        "The bound run has no selected decision packet profile",
                        code="authorization_binding_run_profile_unresolved",
                    )
                expected_ref, expected_provenance = run_packet
                if artifacts.artifact_ref_identity_key(
                    selected_ref
                ) != artifacts.artifact_ref_identity_key(expected_ref):
                    raise forbidden(
                        "Selected artifact profile differs from the bound run output",
                        code="authorization_binding_profile_context_mismatch",
                    )
                provenance = expected_provenance
            else:
                provenance = "reader_materialized"
        artifact_ref_provenances.append(provenance)
        context_entry: dict[str, Any] = {
            "request_index": index,
            "requested_lineage_id": item.requested_id,
            "lineage_id": item.canonical_id,
            "content_digest": item.content_digest,
            "selected_artifact_ref": selected_ref.model_dump(mode="json")
            if selected_ref is not None
            else None,
            "artifact_ref_provenance": provenance,
            "profile_binding_status": "verified"
            if selected_ref is not None
            else ("not_established" if selected_refs is not None else None),
            "source_run_id": canonical_run_id if selected_ref is not None else None,
        }
        if item.scenario_head is not None and item.scenario_manifest is not None:
            context_entry["scenario_head"] = dict(item.scenario_head)
            context_entry["scenario_manifest"] = dict(item.scenario_manifest)
        context_entries.append(context_entry)
        canonical_entry = {
            "lineage_id": item.canonical_id,
            "content_digest": item.content_digest,
            "selected_artifact_ref": selected_ref.model_dump(mode="json")
            if selected_ref is not None
            else None,
        }
        canonical_entries_list.append(canonical_entry)
    canonical_entries = tuple(
        sorted(
            canonical_entries_list,
            key=lambda item: (
                item["lineage_id"],
                item["content_digest"],
                _canonical_json(item["selected_artifact_ref"]),
            ),
        )
    )
    context_entries.sort(key=lambda item: item["request_index"])
    context = canon.to_canonical_bytes(
        {
            "context_version": _LINEAGE_BATCH_CONTEXT_KIND,
            "entries": context_entries,
            "selected_artifact_refs_present": selected_refs is not None,
            "run_id": canonical_run_id,
        },
        spec=_RESOLVED_CONTEXT_CANON,
    )
    selectors_list = [(field_name, _canonical_json(canonical_entries))]
    if selected_refs is not None:
        selectors_list.append(
            (
                "selected_artifact_refs",
                _canonical_json(
                    [
                        ref.model_dump(mode="json") if ref is not None else None
                        for ref in selected_refs
                    ]
                ),
            )
        )
    if canonical_run_id is not None:
        selectors_list.append(("run_id", _canonical_json(canonical_run_id)))
    selectors = tuple(sorted(selectors_list))
    return _build_bound_resource(
        request=request,
        requirement=requirement,
        tenant_id=next(iter(tenants)),
        authority=BindingAuthority.OWNERSHIP_VERIFIED,
        body_sha256=body_sha256,
        selectors=selectors,
        include_body_in_digest=False,
        resolved_context_kind=_LINEAGE_BATCH_CONTEXT_KIND,
        resolved_context=context,
    )


def _bind_candidate_target(
    request: Request,
    *,
    requirement: RouteAuthorizationRequirement,
    spec: ResourceBindingSpec,
    scope: AccessScope,
    body: Mapping[str, Any],
    body_sha256: str,
) -> BoundAuthorizationResource:
    tenant_id: str | None = None
    selectors: list[tuple[str, str]] = []
    if spec.path_parameter is not None:
        if spec.path_parameter != "run_id":
            raise forbidden(
                "Candidate parent binding has no registered ownership resolver",
                code="authorization_binding_candidate_parent_unsupported",
            )
        parent_id = _path_identifier(request, spec.path_parameter)
        ctx = _require_runtime_context(request)
        canonical_parent, tenant_id = _resolve_owned_run(ctx, scope, parent_id)
        selectors.append((spec.path_parameter, _canonical_json(canonical_parent)))
        if spec.resource_kind == "runtime.run.scenario.candidate":
            try:
                run = ctx.run_index.get_run_metadata(canonical_parent)
            except (KeyError, TypeError, ValueError) as exc:
                raise forbidden(
                    "Scenario parent changed during authorization binding",
                    code="authorization_binding_run_unresolved",
                ) from exc
            requested_id = body.get("id")
            if requested_id is not None and not isinstance(requested_id, str):
                raise bad_request(
                    "Authorization scenario id must be a string",
                    code="authorization_binding_identifier_invalid",
                )
            scenario_id = resolve_scenario_target_id(run, requested_id)
            head = ctx.scenarios.get_persisted_head_or_none(scenario_id)
            if head is not None and head.baseline_run_id != canonical_parent:
                raise forbidden(
                    "Scenario target belongs to a different baseline run",
                    code="authorization_binding_scenario_parent_mismatch",
                )
            existing = (
                ctx.scenarios.get_persisted_manifest_for_head(head) if head is not None else None
            )
            expected_revision = existing.revision if existing is not None else 0
            selectors.extend(
                (
                    ("scenario_id", _canonical_json(scenario_id)),
                    ("expected_revision", _canonical_json(expected_revision)),
                )
            )
            if existing is not None:
                selectors.append(
                    (
                        "existing_manifest_digest",
                        _canonical_json(_digest_payload(existing.model_dump(mode="json"))),
                    )
                )
            if head is not None:
                selectors.extend(
                    (
                        ("head_artifact_ref", _canonical_json(head.artifact_ref)),
                        ("head_manifest_hash", _canonical_json(head.manifest_hash)),
                    )
                )
            context = canon.to_canonical_bytes(
                {
                    "context_version": _SCENARIO_TARGET_CONTEXT_KIND,
                    "run_id": canonical_parent,
                    "scenario_id": scenario_id,
                    "expected_revision": expected_revision,
                },
                spec=_RESOLVED_CONTEXT_CANON,
            )
            return _build_bound_resource(
                request=request,
                requirement=requirement,
                tenant_id=tenant_id,
                authority=(
                    BindingAuthority.OWNERSHIP_VERIFIED
                    if existing is not None
                    else BindingAuthority.CANDIDATE
                ),
                body_sha256=body_sha256,
                selectors=tuple(selectors),
                resolved_context_kind=_SCENARIO_TARGET_CONTEXT_KIND,
                resolved_context=context,
            )
    selectors.extend(_selectors_from_body(body, spec.selector_fields))
    if not selectors:
        raise bad_request(
            "Candidate binding has no resolvable target selectors",
            code="authorization_binding_candidate_empty",
        )
    return _build_bound_resource(
        request=request,
        requirement=requirement,
        tenant_id=tenant_id,
        authority=BindingAuthority.CANDIDATE,
        body_sha256=body_sha256,
        selectors=tuple(selectors),
    )


def _bind_owned_parent_or_composite(
    request: Request,
    *,
    requirement: RouteAuthorizationRequirement,
    spec: ResourceBindingSpec,
    scope: AccessScope,
    body: Mapping[str, Any],
    body_sha256: str,
) -> BoundAuthorizationResource:
    parent_field = cast("str", spec.parent_field)
    if parent_field != "run_id":
        raise forbidden(
            "Composite parent binding has no registered ownership resolver",
            code="authorization_binding_parent_unsupported",
        )
    parent = body.get(parent_field)
    selectors = list(_selectors_from_body(body, spec.selector_fields))
    tenant_id: str | None = None
    authority = BindingAuthority.REQUEST_BOUND
    if parent is not None:
        parent_id = _required_string(parent, field_name=parent_field)
        ctx = _require_runtime_context(request)
        canonical_parent, tenant_id = _resolve_owned_run(ctx, scope, parent_id)
        selectors.append((parent_field, _canonical_json(canonical_parent)))
        selectors.append(("parent_binding_authority", _canonical_json("ownership_verified")))
        authority = BindingAuthority.OWNERSHIP_VERIFIED
    selectors.sort()
    return _build_bound_resource(
        request=request,
        requirement=requirement,
        tenant_id=tenant_id,
        authority=authority,
        body_sha256=body_sha256,
        selectors=tuple(selectors),
    )


def _resolve_lineage_selector(
    ctx: RuntimeApiContext,
    scope: AccessScope,
    lineage_id: str,
    *,
    selected_artifact_ref: artifacts.ArtifactRef | None = None,
) -> _ResolvedLineageSelector:
    artifact_candidate = lineage_id.removeprefix("artifact:")
    try:
        artifact_id = artifacts.ArtifactID.model_validate(artifact_candidate)
    except TypeError, ValueError:
        artifact_id = None
    if selected_artifact_ref is not None:
        if artifact_id is None or artifact_id != selected_artifact_ref.artifact_id:
            raise forbidden(
                "Selected artifact profile does not identify the requested lineage",
                code="authorization_binding_profile_lineage_mismatch",
            )
        canonical_id, tenant_id = _resolve_owned_artifact(
            ctx,
            scope,
            str(selected_artifact_ref.artifact_id),
            manifest_profile_sha256=selected_artifact_ref.manifest_profile_sha256,
        )
        canonical_lineage_id = f"artifact:{canonical_id}"
        return _ResolvedLineageSelector(
            requested_id=lineage_id,
            canonical_id=canonical_lineage_id,
            tenant_id=tenant_id,
            content_digest=canonical_id,
        )
    if artifact_id is not None:
        canonical_id, tenant_id = _resolve_owned_artifact(ctx, scope, str(artifact_id))
        canonical_lineage_id = f"artifact:{canonical_id}"
        return _ResolvedLineageSelector(
            requested_id=lineage_id,
            canonical_id=canonical_lineage_id,
            tenant_id=tenant_id,
            content_digest=canonical_id,
        )

    if lineage_id.startswith("run:"):
        remainder = lineage_id.removeprefix("run:")
        if ":" not in remainder:
            raise forbidden(
                "Run lineage selector has an unsupported form",
                code="authorization_binding_lineage_unsupported",
            )
        run_id, lineage_kind = remainder.rsplit(":", 1)
        run_id = _required_string(run_id, field_name="run_id")
        lineage_kind = _required_string(lineage_kind, field_name="lineage kind")
        if lineage_kind != "telemetry":
            raise forbidden(
                "Run lineage selector has an unsupported kind",
                code="authorization_binding_lineage_unsupported",
            )
        canonical_run_id, tenant_id = _resolve_owned_run(ctx, scope, run_id)
        canonical_id = f"run:{canonical_run_id}:telemetry"
        return _ResolvedLineageSelector(
            requested_id=lineage_id,
            canonical_id=canonical_id,
            tenant_id=tenant_id,
            content_digest=_digest_payload(
                {
                    "lineage_id": canonical_id,
                    "run_id": canonical_run_id,
                }
            ),
        )

    if lineage_id.startswith("scenario:"):
        remainder = lineage_id.removeprefix("scenario:")
        if ":" not in remainder:
            raise forbidden(
                "Scenario lineage selector has an unsupported form",
                code="authorization_binding_lineage_unsupported",
            )
        scenario_id, lineage_kind = remainder.rsplit(":", 1)
        scenario_id = _required_string(scenario_id, field_name="scenario_id")
        lineage_kind = _required_string(lineage_kind, field_name="lineage kind")
        head = ctx.scenarios.get_persisted_head_or_none(scenario_id)
        if head is None:
            raise forbidden(
                "Scenario lineage selector could not be resolved",
                code="authorization_binding_lineage_unresolved",
            )
        manifest = ctx.scenarios.get_persisted_manifest_for_head(head)
        _canonical_run_id, tenant_id = _resolve_owned_run(
            ctx,
            scope,
            manifest.baseline_run_id,
        )
        canonical_id = f"scenario:{manifest.id}:{lineage_kind}"
        content_digest = _digest_payload(
            {
                "lineage_id": canonical_id,
                "manifest": manifest.model_dump(mode="json"),
            }
        )
        return _ResolvedLineageSelector(
            requested_id=lineage_id,
            canonical_id=canonical_id,
            tenant_id=tenant_id,
            content_digest=content_digest,
            scenario_head=_scenario_head_context(head),
            scenario_manifest=manifest.model_dump(mode="json"),
        )

    raise forbidden(
        "Lineage selector has an unsupported or unresolved form",
        code="authorization_binding_lineage_unsupported",
    )


def _scenario_head_context(head: ScenarioHeadRecord) -> dict[str, object]:
    return {
        "scenario_id": head.scenario_id,
        "baseline_run_id": head.baseline_run_id,
        "revision": head.revision,
        "artifact_ref": head.artifact_ref,
        "manifest_hash": head.manifest_hash,
        "updated_at": head.updated_at.isoformat(),
    }


def _resolve_method_execution_indexed_run(
    ctx: RuntimeApiContext,
    request: Request,
    scope: AccessScope,
    value: str,
    *,
    allow_completed_nl_alias: bool = False,
) -> IndexedRunRecord:
    """Resolve an owned selector to its actual Core trace under current ownership."""
    run_id = _required_string(value, field_name="run_id")
    used_control_alias = False
    completed_nl_binding: _OwnedRunBinding | None = None
    try:
        indexed_run = ctx.run_index.get_run_metadata(run_id)
    except KeyError, TypeError, ValueError:
        control = resolve_control_service(request)
        resolve_binding = getattr(control, "_resolve_observational_method_core_run_binding", None)
        if not callable(resolve_binding):
            raise forbidden(
                "Run resource could not be resolved",
                code="authorization_binding_run_unresolved",
            ) from None
        try:
            binding = resolve_binding(
                control_run_id=run_id,
                tenant_id=scope.tenant_id,
                cell_id=scope.cell_id,
            )
            if binding is None and allow_completed_nl_alias:
                selected_run_id, selected_tenant_id, completed_nl_binding = (
                    _resolve_completed_nl_control_alias(request, ctx, scope, control_run_id=run_id)
                )
                if selected_run_id != run_id or selected_tenant_id != scope.tenant_id:
                    raise forbidden(
                        "Run resource could not be resolved",
                        code="authorization_binding_run_unresolved",
                    )
                binding = (
                    completed_nl_binding.core_run_id,
                    completed_nl_binding.control_job_id,
                )
        except (KeyError, RuntimeError, TypeError, ValueError) as exc:
            raise forbidden(
                "Run resource could not be resolved",
                code="authorization_binding_run_unresolved",
            ) from exc
        if (
            type(binding) is not tuple
            or len(binding) != 2
            or type(binding[0]) is not str
            or not binding[0]
            or type(binding[1]) is not str
            or not binding[1]
        ):
            raise forbidden(
                "Run resource could not be resolved",
                code="authorization_binding_run_unresolved",
            ) from None
        core_run_id, control_job_id = binding
        try:
            ctx.run_index.refresh(force=True)
            indexed_run = ctx.run_index.get_run_metadata(core_run_id)
            if completed_nl_binding is None:
                confirmed_binding = resolve_binding(
                    control_run_id=run_id,
                    tenant_id=scope.tenant_id,
                    cell_id=scope.cell_id,
                )
            else:
                confirmed_run_id, confirmed_tenant_id, confirmed_nl_binding = (
                    _resolve_completed_nl_control_alias(request, ctx, scope, control_run_id=run_id)
                )
                if (
                    confirmed_run_id != run_id
                    or confirmed_tenant_id != scope.tenant_id
                    or confirmed_nl_binding != completed_nl_binding
                ):
                    raise forbidden(
                        "Run resource ownership changed during resolution",
                        code="authorization_binding_run_unresolved",
                    )
                confirmed_binding = (
                    confirmed_nl_binding.core_run_id,
                    confirmed_nl_binding.control_job_id,
                )
        except (KeyError, RuntimeError, TypeError, ValueError) as exc:
            raise forbidden(
                "Run resource could not be resolved",
                code="authorization_binding_run_unresolved",
            ) from exc
        if confirmed_binding != binding:
            raise forbidden(
                "Run resource ownership changed during resolution",
                code="authorization_binding_run_unresolved",
            ) from None
        if (
            indexed_run.source_kind != "core_run"
            or indexed_run.run_id != core_run_id
            or indexed_run.details.run_id != core_run_id
            or indexed_run.summary.run_id != core_run_id
            or indexed_run.details.source_kind != "core_run"
            or indexed_run.summary.source_kind != "core_run"
            or indexed_run.summary.tenant_id != scope.tenant_id
            or indexed_run.summary.cell_id != scope.cell_id
            or (
                completed_nl_binding is not None
                and (
                    indexed_run.details.manifest_ref is None
                    or indexed_run.details.manifest_ref.model_dump(mode="json")
                    != dict(completed_nl_binding.core_manifest_ref)
                )
            )
        ):
            raise forbidden(
                "Run resource is not the actual Core attempt selected by the owner",
                code="authorization_binding_run_unresolved",
            ) from None
        details = indexed_run.details
        summary = indexed_run.summary
        if details.control_job_id == control_job_id and summary.control_job_id == control_job_id:
            pass
        elif (
            details.control_job_id is None
            and summary.control_job_id is None
            and details.status == "unknown"
            and summary.status == "unknown"
            and details.manifest_ref is None
            and details.execution_profile == summary.execution_profile
            and details.started_at == summary.started_at
            and summary.finished_at is None
            and details.finished_at is None
            and details.has_trace
            and summary.has_trace
            and summary.run_terminality.value == "non_terminal"
            and details.tenant_id == scope.tenant_id
            and summary.tenant_id == scope.tenant_id
            and details.cell_id == scope.cell_id
            and summary.cell_id == scope.cell_id
        ):
            # An active Core trace has no terminal manifest yet, so Core cannot
            # claim the job ID. The current scoped control-owner binding above is
            # the provenance for this projection association; preserve the actual
            # Core run ID and source kind rather than relabelling the artifact.
            indexed_run = replace(
                indexed_run,
                details=details.model_copy(update={"control_job_id": control_job_id}),
                summary=summary.model_copy(update={"control_job_id": control_job_id}),
            )
        else:
            raise forbidden(
                "Run resource is not the selected control-job attempt",
                code="authorization_binding_run_unresolved",
            ) from None
        used_control_alias = True

    tenant_id = indexed_run.details.tenant_id
    if not isinstance(tenant_id, str) or not tenant_id:
        raise forbidden(
            "Run resource has no verified tenant ownership",
            code="authorization_binding_run_unscoped",
        )
    if tenant_id != scope.tenant_id:
        raise forbidden(
            "Run resource belongs to a different tenant",
            code="authorization_binding_run_tenant_mismatch",
        )
    if used_control_alias and (
        not scope.cell_id
        or not indexed_run.details.cell_id
        or indexed_run.details.cell_id != scope.cell_id
    ):
        raise forbidden(
            "Run resource belongs to a different or unestablished cell",
            code="authorization_binding_run_cell_mismatch",
        )
    if (
        indexed_run.source_kind != "core_run"
        or indexed_run.run_id != indexed_run.details.run_id
        or not indexed_run.details.has_trace
    ):
        raise forbidden(
            "Run resource has no verified Core trace identity",
            code="authorization_binding_run_unresolved",
        )
    return indexed_run


def _method_metric_run_context(
    run: IndexedRunRecord,
    scope: AccessScope,
    selection_run_id: str,
) -> dict[str, Any]:
    """Keep the requested selection key separate from its verified Core attempt."""
    if (
        not scope.cell_id
        or run.details.tenant_id != scope.tenant_id
        or run.details.cell_id != scope.cell_id
    ):
        raise forbidden(
            "Method metric projections require the verified run tenant and cell scope",
            code="method_metric_projection_scope_mismatch",
        )
    manifest = run.details.manifest_ref
    return {
        "context_version": _METHOD_METRIC_RUN_CONTEXT_KIND,
        "selection_run_id": _required_string(selection_run_id, field_name="run_id"),
        "core_run_id": run.run_id,
        "control_job_id": run.details.control_job_id,
        "core_manifest_ref": manifest.model_dump(mode="json") if manifest is not None else None,
        "tenant_id": run.details.tenant_id,
        "cell_id": run.details.cell_id,
    }


def _method_metric_authorization_context(
    ctx: RuntimeApiContext,
    request: Request,
    scope: AccessScope,
    selection_run_id: str,
    requirement: RouteAuthorizationRequirement,
    run: IndexedRunRecord,
) -> tuple[dict[str, Any], tuple[BoundAuthorizationResource, ...]]:
    """Derive the complete related set from the actual immutable lifecycle-owner basis."""
    context = _method_metric_run_context(run, scope, selection_run_id)
    related_source = requirement.resource_binding.related_run_source
    if related_source is None:
        return context, ()
    if related_source is not RelatedRunBindingSource.COMPLETED_EX_ANTE_COMPARISON:
        raise forbidden(
            "Related run basis is unavailable", code="comparison_target_basis_unresolved"
        )
    control = resolve_control_service(request)
    if control is None:
        raise forbidden(
            "Comparison owner is unavailable", code="comparison_target_basis_unresolved"
        )
    try:
        job_id, attempt, state_ref, comparison = (
            control._read_current_completed_ex_ante_comparison_basis(
                run_id=selection_run_id, tenant_id=scope.tenant_id, cell_id=scope.cell_id
            )
        )
        context["comparison_basis"] = {
            "job_id": job_id,
            "attempt": attempt,
            "state_ref": state_ref.model_dump(mode="json") if state_ref is not None else None,
            "request": comparison.model_dump(mode="json") if comparison is not None else None,
        }
        rows = []
        targets = []
        # Read the actual content-bound terminal state; HTTP/body declarations
        # are never a source of authority for this member set.
        for source in () if comparison is None else comparison.sources:
            selected = control.resolve_completed_method_metric_selection(
                source_run_id=source.source_run_id,
                candidate_ref=source.candidate_ref,
                tenant_id=scope.tenant_id,
                cell_id=scope.cell_id,
            )
            if selected is None or selected.selection.method_metric_projection is None:
                raise ValueError("comparison target selection unavailable")
            actual_run = _resolve_method_execution_indexed_run(
                ctx, request, scope, source.source_run_id
            )
            target_context = _method_metric_run_context(actual_run, scope, source.source_run_id)
            target = _build_bound_resource(
                request=request,
                requirement=requirement,
                tenant_id=actual_run.details.tenant_id,
                authority=BindingAuthority.OWNERSHIP_VERIFIED,
                body_sha256=_sha256(b""),
                selectors=(("run_id", _canonical_json(actual_run.run_id)),),
                resolved_context_kind=_METHOD_METRIC_RUN_CONTEXT_KIND,
                resolved_context=canon.to_canonical_bytes(target_context, _RESOLVED_CONTEXT_CANON),
            )
            rows.append(
                {
                    "source": source.model_dump(mode="json"),
                    "run_context": target_context,
                    "source_state_ref": selected.source_experiment_state_ref.model_dump(
                        mode="json"
                    ),
                    "vector_ref": selected.selection.method_metric_projection.vector_ref.model_dump(
                        mode="json"
                    ),
                    "selection_job_id": selected.selection.job_id,
                    "selection_attempt": selected.selection.attempt,
                    "policy_resource_id": target.resource_id,
                }
            )
            targets.append(target)
        if len({target.resource_id for target in targets}) != len(targets):
            raise ValueError("comparison targets are not a unique complete set")
        context["related_run_contexts"] = rows
        return context, tuple(targets)
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
        raise forbidden(
            "The complete comparison source set could not be established",
            code="comparison_target_basis_unresolved",
        ) from exc


def _reconcile_bound_policy_targets(request: Request, binding: BoundAuthorizationResource) -> None:
    """Reopen the entire related owner set before its canonical authorization audit."""
    if (
        binding.requirement.resource_binding.related_run_source
        is not RelatedRunBindingSource.COMPLETED_EX_ANTE_COMPARISON
    ):
        raise forbidden(
            "Related target basis is unsupported", code="comparison_target_basis_unresolved"
        )
    authorized = get_bound_resource_context(request, expected_kind=_METHOD_METRIC_RUN_CONTEXT_KIND)
    _resolve_bound_method_metric_indexed_run(
        _require_runtime_context(request),
        request,
        _require_access_scope(request),
        authorized["selection_run_id"],
    )


def _require_bound_comparison_members(
    request: Request, comparison: CompletedExAnteCandidateRanking | None
) -> None:
    """Reconcile every emitted comparison row with the frozen owner-selected member set."""
    authorized = get_bound_resource_context(request, expected_kind=_METHOD_METRIC_RUN_CONTEXT_KIND)
    if comparison is None:
        if authorized["comparison_basis"]["request"] is not None:
            raise conflict("Comparison members changed", code="comparison_target_set_changed")
        return
    if comparison.status != "complete":
        if comparison.observations:
            raise conflict(
                "Unverified comparison emitted rows", code="comparison_target_set_changed"
            )
        return
    expected = authorized["comparison_basis"]["request"]
    observed = [row.source.model_dump(mode="json") for row in comparison.observations]
    if expected is None or observed != expected["sources"]:
        raise conflict("Comparison members changed", code="comparison_target_set_changed")


def _require_method_metric_run_context_unchanged(
    authorized: Mapping[str, Any],
    current: Mapping[str, Any],
) -> None:
    """Refuse an alias, attempt, selected profile or ownership change after policy."""
    if authorized != current:
        raise conflict(
            "The method metric run context changed after authorization",
            code="method_metric_run_authorization_changed",
        )


def _resolve_bound_method_metric_indexed_run(
    ctx: RuntimeApiContext,
    request: Request,
    scope: AccessScope,
    selection_run_id: str,
) -> IndexedRunRecord:
    """Reconcile the real owner with the exact immutable pre-policy run context."""
    bound = getattr(request.state, "authz_bound_resource", None)
    if (
        type(bound) is not BoundAuthorizationResource
        or bound.authority is not BindingAuthority.OWNERSHIP_VERIFIED
        or bound.requirement.resource_binding.resource_kind != "runtime.run.method_metrics"
        or bound.requirement.resource_binding.source
        is not ResourceBindingSource.OWNED_EXISTING_PATH
    ):
        raise forbidden(
            "Method metric reads require their exact owned-run authorization binding",
            code="authorization_binding_context_missing",
        )
    authorized = get_bound_resource_context(request, expected_kind=_METHOD_METRIC_RUN_CONTEXT_KIND)
    run = _resolve_method_execution_indexed_run(ctx, request, scope, selection_run_id)
    current, targets = _method_metric_authorization_context(
        ctx, request, scope, selection_run_id, bound.requirement, run
    )
    if targets != bound.policy_targets:
        raise conflict("Comparison targets changed", code="comparison_target_set_changed")
    # The context and the selector hashed into the policy input must name the same Core run.
    if tuple(value for name, value in bound.canonical_selectors if name == "run_id") != (
        _canonical_json(run.run_id),
    ):
        raise conflict(
            "The authorized canonical Core run changed before the method metric read",
            code="method_metric_run_authorization_changed",
        )
    _require_method_metric_run_context_unchanged(authorized, current)
    return run


def _resolve_owned_run(
    ctx: RuntimeApiContext,
    scope: AccessScope,
    value: str,
) -> tuple[str, str]:
    run_id = _required_string(value, field_name="run_id")
    try:
        run = ctx.run_index.get_run_metadata(run_id)
    except (KeyError, TypeError, ValueError) as exc:
        raise forbidden(
            "Run resource could not be resolved",
            code="authorization_binding_run_unresolved",
        ) from exc
    tenant_id = run.details.tenant_id
    if not isinstance(tenant_id, str) or not tenant_id:
        raise forbidden(
            "Run resource has no verified tenant ownership",
            code="authorization_binding_run_unscoped",
        )
    if tenant_id != scope.tenant_id:
        raise forbidden(
            "Run resource belongs to a different tenant",
            code="authorization_binding_run_tenant_mismatch",
        )
    return run.run_id, tenant_id


def _resolve_owned_run_for_binding(
    request: Request,
    ctx: RuntimeApiContext,
    scope: AccessScope,
    value: str,
    *,
    control_job_id: str | None = None,
) -> tuple[str, str, _OwnedRunBinding | None]:
    """Resolve a Core run or one exact completed NL Control alias."""
    run_id = _required_string(value, field_name="run_id")
    try:
        run = ctx.run_index.get_run_metadata(run_id)
    except (KeyError, TypeError, ValueError):
        try:
            ctx.run_index.refresh(force=True)
            run = ctx.run_index.get_run_metadata(run_id)
        except (KeyError, TypeError, ValueError):
            return _resolve_completed_nl_control_alias(
                request,
                ctx,
                scope,
                control_run_id=run_id,
                control_job_id=control_job_id,
            )
    tenant_id = run.details.tenant_id
    if not isinstance(tenant_id, str) or not tenant_id:
        raise forbidden(
            "Run resource has no verified tenant ownership",
            code="authorization_binding_run_unscoped",
        )
    if tenant_id != scope.tenant_id:
        raise forbidden(
            "Run resource belongs to a different tenant",
            code="authorization_binding_run_tenant_mismatch",
        )
    return run.run_id, tenant_id, None


def _resolve_completed_nl_control_alias(
    request: Request,
    ctx: RuntimeApiContext,
    scope: AccessScope,
    *,
    control_run_id: str,
    control_job_id: str | None = None,
) -> tuple[str, str, _OwnedRunBinding]:
    """Bind a Control run alias to its authenticated completed NL owner."""
    if not scope.cell_id:
        raise forbidden(
            "Run resource ownership is not established for this cell",
            code="authorization_binding_run_unscoped",
        )
    control = resolve_control_service(request)
    if control is None:
        raise forbidden(
            "Run resource could not be resolved",
            code="authorization_binding_run_unresolved",
        )
    try:
        job = (
            control._control_store.get_unique_completed_job_by_run_and_kind(
                run_id=control_run_id,
                kind="natural_language_run",
            )
            if control_job_id is None
            else control._control_store.get_job(control_job_id)
        )
        if (
            job is None
            or job.kind != "natural_language_run"
            or job.state != "completed"
            or job.run_id != control_run_id
            or (control_job_id is not None and job.job_id != control_job_id)
        ):
            raise ValueError("completed_nl_control_run_not_established")
        owner_scope = control._control_store.historical_completed_job_execution_scope(
            job_id=job.job_id,
            expected_run_id=control_run_id,
        )
        if (
            owner_scope.status != "established"
            or owner_scope.actor_authenticated is not True
            or owner_scope.tenant_id != scope.tenant_id
            or owner_scope.cell_id != scope.cell_id
        ):
            raise ValueError("completed_nl_control_run_scope_not_established")
        from polisyos.core.security import tenant_scope

        with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
            terminal = control.resolve_completed_control_job_core_run_source(
                job,
                expected_control_run_id=control_run_id,
                tenant_id=scope.tenant_id,
                cell_id=scope.cell_id,
            )
            ctx.run_index.refresh(force=True)
            indexed = ctx.run_index.get_run_metadata(terminal.run_id)
        details = indexed.details
        indexed_manifest = details.manifest_ref
        if (
            terminal.run_id != indexed.run_id
            or terminal.tenant_id != scope.tenant_id
            or terminal.cell_id != scope.cell_id
            or terminal.manifest.run_id != terminal.run_id
            or terminal.manifest.control_job_id != job.job_id
            or details.tenant_id != scope.tenant_id
            or details.cell_id != scope.cell_id
            or details.control_job_id != job.job_id
            or indexed_manifest is None
            or indexed_manifest.model_dump(mode="json")
            != terminal.manifest_ref.model_dump(mode="json")
        ):
            raise ValueError("completed_nl_control_run_core_index_mismatch")
        binding = _OwnedRunBinding(
            control_run_id=control_run_id,
            core_run_id=terminal.run_id,
            control_job_id=job.job_id,
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
            core_manifest_ref=terminal.manifest_ref.model_dump(mode="json"),
        )
    except Exception as exc:
        raise forbidden(
            "Run resource could not be resolved",
            code="authorization_binding_run_unresolved",
        ) from exc
    return control_run_id, scope.tenant_id, binding


def _resolve_owned_artifact(
    ctx: RuntimeApiContext,
    scope: AccessScope,
    value: str,
    *,
    manifest_profile_sha256: str | None = None,
) -> tuple[str, str]:
    raw = _required_string(value, field_name="artifact_id")
    try:
        artifact_id = artifacts.ArtifactID.model_validate(raw)
    except (TypeError, ValueError) as exc:
        raise bad_request(
            "Artifact resource identifier is invalid",
            code="authorization_binding_artifact_invalid",
        ) from exc
    try:
        tenant_ids = ctx.run_index.get_artifact_tenants(str(artifact_id))
    except Exception as exc:
        raise service_unavailable(
            "Artifact ownership resolver failed",
            code="authorization_binding_resolver_failed",
        ) from exc
    try:
        exists = _has_scoped_artifact_view(
            ctx,
            artifact_id,
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
            manifest_profile_sha256=manifest_profile_sha256,
        )
    except Exception as exc:
        raise service_unavailable(
            "Artifact ownership resolver failed",
            code="authorization_binding_resolver_failed",
        ) from exc
    if exists:
        return str(artifact_id), scope.tenant_id
    if manifest_profile_sha256 is not None:
        if tenant_ids and scope.tenant_id not in tenant_ids:
            raise forbidden(
                "Artifact resource belongs to a different tenant",
                code="authorization_binding_artifact_tenant_mismatch",
            )
        raise not_found(
            "Selected artifact manifest profile is unavailable",
            code="artifact_manifest_profile_not_found",
        )
    if not tenant_ids:
        raise forbidden(
            "Artifact resource has no verified tenant ownership",
            code="authorization_binding_artifact_unscoped",
        )
    if scope.tenant_id not in tenant_ids:
        raise forbidden(
            "Artifact resource belongs to a different tenant",
            code="authorization_binding_artifact_tenant_mismatch",
        )
    raise forbidden(
        "Artifact resource could not be resolved",
        code="authorization_binding_artifact_unresolved",
    )


def _resolve_bureaucratic_draft_path_binding(
    request: Request,
    ctx: RuntimeApiContext,
    scope: AccessScope,
    *,
    packet_id: str,
    body: Mapping[str, Any],
) -> tuple[str, str, str, tuple[tuple[str, str], ...]]:
    """Bind draft writes or reads to owned source and exact immutable CAS profiles."""
    from polisyos.core.contracts.runtime import BureaucraticDraftSaveRequest
    from polisyos.core.security import tenant_scope

    raw_source_id = _required_string(packet_id, field_name="artifact_id")
    try:
        source_id = str(artifacts.ArtifactID.model_validate(raw_source_id))
    except (TypeError, ValueError) as exc:
        raise bad_request(
            "Artifact resource identifier is invalid",
            code="authorization_binding_artifact_invalid",
        ) from exc
    draft_id_value = getattr(request, "path_params", {}).get("draft_id")
    if draft_id_value is not None:
        draft_id = _required_string(draft_id_value, field_name="path parameter draft_id")
        draft_profile = _query_identifier(request, "manifest_profile_sha256")
        draft_ref, draft, draft_tenant_id = _read_owned_bureaucratic_draft_ref(
            ctx,
            scope,
            draft_id=draft_id,
            manifest_profile_sha256=draft_profile,
            expected_source_id=source_id,
        )
        if draft.source_ref.manifest_profile_sha256 is None:
            raise forbidden(
                "Draft source requires an exact manifest profile",
                code="authorization_binding_bureaucratic_source_profile_unresolved",
            )
        selectors = (
            ("source_packet_id", _canonical_json(source_id)),
            ("draft_manifest_profile_sha256", _canonical_json(draft_profile)),
            (
                "source_manifest_profile_sha256",
                _canonical_json(draft.source_ref.manifest_profile_sha256),
            ),
        )
        return str(draft_ref.artifact_id), draft_tenant_id, "draft_id", selectors

    try:
        save_request = BureaucraticDraftSaveRequest.model_validate(body)
    except (TypeError, ValueError) as exc:
        raise bad_request(
            "Bureaucratic draft request is invalid",
            code="authorization_binding_bureaucratic_draft_request_invalid",
        ) from exc
    source_id, source_tenant_id = _resolve_owned_artifact(
        ctx,
        scope,
        source_id,
        manifest_profile_sha256=save_request.manifest_profile_sha256,
    )
    try:
        with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
            source_manifest = ctx.store.get_manifest_by_profile(
                source_id,
                save_request.manifest_profile_sha256,
            )
    except (
        artifacts.ArtifactOwnershipError,
        FileNotFoundError,
        TypeError,
        ValueError,
    ) as exc:
        raise forbidden(
            "Selected source manifest profile is not owned or available",
            code="authorization_binding_bureaucratic_source_profile_unresolved",
        ) from exc
    source_ref = artifacts.artifact_ref_for_manifest(source_manifest)
    if str(source_ref.artifact_id) != source_id:
        raise forbidden(
            "Selected source artifact does not match the owned path",
            code="authorization_binding_bureaucratic_source_id_mismatch",
        )
    if source_ref.manifest_profile_sha256 != save_request.manifest_profile_sha256:
        raise forbidden(
            "Selected source profile does not match the exact request profile",
            code="authorization_binding_bureaucratic_source_profile_mismatch",
        )
    if source_ref.kind not in {"scientist.decision_packet", "decision_packet"}:
        raise forbidden(
            "Selected source is not a decision packet",
            code="authorization_binding_bureaucratic_source_kind_mismatch",
        )
    if source_ref.media_type != "application/json":
        raise forbidden(
            "Selected decision packet is not JSON",
            code="authorization_binding_bureaucratic_source_media_type_mismatch",
        )

    selectors: list[tuple[str, str]] = [
        ("source_manifest_profile_sha256", _canonical_json(source_ref.manifest_profile_sha256))
    ]
    parent_ref = save_request.parent_draft_ref
    if parent_ref is not None:
        if parent_ref.manifest_profile_sha256 is None:
            raise forbidden(
                "Parent draft requires an exact manifest profile",
                code="authorization_binding_bureaucratic_parent_profile_unresolved",
            )
        _resolved_parent_ref, parent, parent_tenant_id = _read_owned_bureaucratic_draft_ref(
            ctx,
            scope,
            draft_id=str(parent_ref.artifact_id),
            manifest_profile_sha256=parent_ref.manifest_profile_sha256,
            expected_source_id=source_id,
        )
        if parent.source_ref != source_ref or parent_tenant_id != source_tenant_id:
            raise forbidden(
                "Parent draft does not share this exact source profile and owner",
                code="authorization_binding_bureaucratic_parent_source_mismatch",
            )
        selectors.extend(
            (
                ("parent_draft_id", _canonical_json(str(parent_ref.artifact_id))),
                (
                    "parent_manifest_profile_sha256",
                    _canonical_json(parent_ref.manifest_profile_sha256),
                ),
            )
        )
    return source_id, source_tenant_id, "packet_id", tuple(selectors)


def _read_owned_bureaucratic_draft_ref(
    ctx: RuntimeApiContext,
    scope: AccessScope,
    *,
    draft_id: str,
    manifest_profile_sha256: str,
    expected_source_id: str,
) -> tuple[artifacts.ArtifactRef, Any, str]:
    """Resolve one exact draft CAS ref and verify its selected owned source profile."""
    from polisyos.core.contracts.runtime import BureaucraticDraftArtifact
    from polisyos.core.security import tenant_scope

    try:
        canonical_draft_id = artifacts.ArtifactID.model_validate(draft_id)
    except (TypeError, ValueError) as exc:
        raise bad_request(
            "Draft resource identifier is invalid",
            code="authorization_binding_bureaucratic_draft_invalid",
        ) from exc
    try:
        with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
            manifest = ctx.store.get_manifest_by_profile(
                canonical_draft_id,
                manifest_profile_sha256,
            )
    except (
        artifacts.ArtifactOwnershipError,
        FileNotFoundError,
        TypeError,
        ValueError,
    ) as exc:
        raise forbidden(
            "Selected draft manifest profile is not owned or available",
            code="authorization_binding_bureaucratic_draft_profile_unresolved",
        ) from exc
    draft_ref = artifacts.artifact_ref_for_manifest(manifest)
    if (
        draft_ref.kind != "runtime.bureaucratic_draft"
        or draft_ref.media_type != "application/json"
        or draft_ref.manifest_profile_sha256 != manifest_profile_sha256
    ):
        raise forbidden(
            "Selected artifact is not the exact bureaucratic draft profile",
            code="authorization_binding_bureaucratic_draft_profile_mismatch",
        )
    try:
        with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
            loaded = artifacts.read_core_json_artifact(ctx.store, draft_ref)
            draft = BureaucraticDraftArtifact.model_validate(loaded.value)
    except (
        artifacts.ArtifactOwnershipError,
        FileNotFoundError,
        TypeError,
        ValueError,
    ) as exc:
        raise forbidden(
            "Selected draft payload is not a valid immutable version",
            code="authorization_binding_bureaucratic_draft_payload_invalid",
        ) from exc
    if (
        str(draft.source_ref.artifact_id) != expected_source_id
        or draft.source_ref.kind not in {"scientist.decision_packet", "decision_packet"}
        or draft.source_ref.media_type != "application/json"
        or draft.source_ref.manifest_profile_sha256 is None
    ):
        raise forbidden(
            "Draft is not bound to the path's exact source packet",
            code="authorization_binding_bureaucratic_draft_source_mismatch",
        )
    _source_id, source_tenant_id = _resolve_owned_artifact(
        ctx,
        scope,
        str(draft.source_ref.artifact_id),
        manifest_profile_sha256=draft.source_ref.manifest_profile_sha256,
    )
    try:
        with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
            source_manifest = ctx.store.get_manifest_by_profile(
                str(draft.source_ref.artifact_id),
                draft.source_ref.manifest_profile_sha256,
            )
    except (
        artifacts.ArtifactOwnershipError,
        FileNotFoundError,
        TypeError,
        ValueError,
    ) as exc:
        raise forbidden(
            "Draft source manifest profile is not owned or available",
            code="authorization_binding_bureaucratic_source_profile_unresolved",
        ) from exc
    resolved_source_ref = artifacts.artifact_ref_for_manifest(source_manifest)
    if (
        resolved_source_ref != draft.source_ref
        or source_tenant_id != scope.tenant_id
        or draft.source_packet_sha256 != "sha256:" + source_manifest.integrity.sha256
    ):
        raise forbidden(
            "Draft source ownership or profile binding is invalid",
            code="authorization_binding_bureaucratic_source_profile_mismatch",
        )
    return draft_ref, draft, scope.tenant_id


def _require_runtime_context(request: Request) -> RuntimeApiContext:
    ctx = resolve_runtime_api_context(request)
    if ctx is None:
        raise service_unavailable(
            "Runtime resource resolver is unavailable",
            code="authorization_binding_resolver_unavailable",
        )
    return ctx


def _require_access_scope(request: Request) -> AccessScope:
    state = getattr(request, "state", object())
    scope = getattr(state, "authz_effective_scope", None)
    if not isinstance(scope, AccessScope):
        scope = getattr(state, "access_scope", None)
    if not isinstance(scope, AccessScope):
        raise unauthorized(
            "A verified access scope is required to bind this resource",
            code="authorization_binding_identity_required",
        )
    try:
        _validate_identifier(scope.tenant_id, field_name="access-scope tenant_id")
    except ValueError as exc:
        raise unauthorized(
            "The verified access scope has no valid tenant binding",
            code="authorization_binding_identity_invalid",
        ) from exc
    return scope


def _path_identifier(request: Request, name: str) -> str:
    path_params = getattr(request, "path_params", None)
    value = path_params.get(name) if isinstance(path_params, Mapping) else None
    return _required_string(value, field_name=f"path parameter {name}")


def _artifact_ref_batch(
    body: Mapping[str, Any],
    *,
    field_name: str,
    expected_count: int,
) -> tuple[artifacts.ArtifactRef | None, ...] | None:
    if field_name not in body:
        return None
    value = body[field_name]
    if not isinstance(value, list) or len(value) != expected_count:
        raise bad_request(
            "Selected artifact profiles must align with lineage_ids",
            code="authorization_binding_profile_list_mismatch",
        )
    refs: list[artifacts.ArtifactRef | None] = []
    for item in value:
        if item is None:
            refs.append(None)
            continue
        if not isinstance(item, Mapping):
            raise bad_request(
                "Selected artifact profile must be a typed reference or null",
                code="authorization_binding_profile_invalid",
            )
        try:
            ref = artifacts.ArtifactRef.model_validate(item)
        except (TypeError, ValueError) as exc:
            raise bad_request(
                "Selected artifact profile is malformed",
                code="authorization_binding_profile_invalid",
            ) from exc
        if ref.manifest_profile_sha256 is None:
            raise bad_request(
                "Selected artifact profile must name a manifest profile",
                code="authorization_binding_profile_unqualified",
            )
        refs.append(ref)
    return tuple(refs)


def _string_batch(body: Mapping[str, Any], *, field_name: str) -> tuple[str, ...]:
    value = body.get(field_name)
    if not isinstance(value, list) or not value:
        raise bad_request(
            "Authorization batch must contain a non-empty identifier list",
            code="authorization_binding_batch_empty",
        )
    if len(value) > _MAX_BATCH_ITEMS:
        raise bad_request(
            "Authorization batch exceeds the supported item limit",
            code="authorization_binding_batch_too_large",
        )
    values = tuple(_required_string(item, field_name=field_name) for item in value)
    return values


def _selectors_from_body(
    body: Mapping[str, Any],
    field_names: Sequence[str],
    *,
    omit_absent: Sequence[str] = (),
) -> tuple[tuple[str, str], ...]:
    selectors: list[tuple[str, str]] = []
    for field_name in field_names:
        if field_name not in body or body[field_name] is None:
            if field_name in omit_absent:
                continue
            value = _ABSENT_SELECTOR
        else:
            value = _canonical_json(body[field_name])
        selectors.append((field_name, value))
    return tuple(sorted(selectors))


def _validate_required_binding_fields(
    body: Mapping[str, Any],
    spec: ResourceBindingSpec,
) -> None:
    for field_name in spec.required_selector_fields:
        value = body.get(field_name)
        if value is None or _is_empty_selector(value):
            raise bad_request(
                "Authorization request is missing a required resource selector",
                code="authorization_binding_selector_required",
            )
    if spec.required_selector_alternatives and not any(
        all(
            (value := body.get(field_name)) is not None and not _is_empty_selector(value)
            for field_name in alternative
        )
        for alternative in spec.required_selector_alternatives
    ):
        raise bad_request(
            "Authorization request does not satisfy a required resource-selector alternative",
            code="authorization_binding_selector_alternative_required",
        )
    if spec.parent_required:
        parent_field = cast("str", spec.parent_field)
        parent = body.get(parent_field)
        if parent is None or _is_empty_selector(parent):
            raise bad_request(
                "Authorization request is missing its required owned parent",
                code="authorization_binding_parent_required",
            )


def _is_empty_selector(value: object) -> bool:
    return isinstance(value, (str, list, tuple, dict)) and len(value) == 0


def _build_bound_resource(
    *,
    request: Request,
    requirement: RouteAuthorizationRequirement,
    tenant_id: str | None,
    authority: BindingAuthority,
    body_sha256: str,
    selectors: tuple[tuple[str, str], ...],
    include_body_in_digest: bool = True,
    resolved_context_kind: str | None = None,
    resolved_context: bytes | None = None,
    policy_targets: tuple[BoundAuthorizationResource, ...] = (),
) -> BoundAuthorizationResource:
    canonical_selectors = tuple(sorted(selectors))
    query_sha256 = _query_sha256(request)
    digest_payload = authorization_resource_digest_inputs(
        permission=requirement.permission.value,
        resource_kind=requirement.resource_binding.resource_kind,
        authority=authority.value,
        tenant_id=tenant_id,
        body_sha256=body_sha256 if include_body_in_digest else None,
        query_sha256=query_sha256,
        selectors=canonical_selectors,
        resolved_context=resolved_context,
        policy_target_digests=tuple(target.resource_digest for target in policy_targets),
    )
    resource_digest = _digest_payload(digest_payload)
    return BoundAuthorizationResource(
        requirement=requirement,
        tenant_id=tenant_id,
        resource_kind=_resource_kind(requirement.resource_binding, authority),
        resource_id=_binding_resource_urn(resource_digest),
        resource_digest=resource_digest,
        authority=authority,
        body_sha256=body_sha256,
        query_sha256=query_sha256,
        canonical_selectors=canonical_selectors,
        resolved_context_kind=resolved_context_kind,
        resolved_context=resolved_context,
        policy_targets=policy_targets,
    )


def reissue_resource_identity(
    *, tenant_id: str, source_run_id: str, body_sha256: str, query_sha256: str
) -> tuple[str, str]:
    """Rebuild the exact parent run selected by a persisted reissue request."""
    from polisyos.runtime.http.permissions import RuntimePermission

    authority = BindingAuthority.OWNERSHIP_VERIFIED.value
    kind = "runtime.run.reissue"
    _validate_identifier(source_run_id, field_name="source_run_id")
    _validate_sha256(body_sha256, field_name="body_sha256")
    _validate_sha256(query_sha256, field_name="query_sha256")
    digest = _digest_payload(
        authorization_resource_digest_inputs(
            permission=RuntimePermission.RUNS_REISSUE.value,
            resource_kind=kind,
            authority=authority,
            tenant_id=tenant_id,
            body_sha256=body_sha256,
            query_sha256=query_sha256,
            selectors=(("run_id", _canonical_json(source_run_id)),),
            resolved_context=None,
        )
    )
    return f"{kind}.{authority}", _binding_resource_urn(digest)


def empty_tenant_collection_identity(
    *, tenant_id: str, permission: str, resource_kind: str
) -> tuple[str, str]:
    """Compute the exact route identity for a bodyless, queryless tenant collection."""
    authority = BindingAuthority.TENANT_COLLECTION.value
    digest = _digest_payload(
        authorization_resource_digest_inputs(
            permission=permission,
            resource_kind=resource_kind,
            authority=authority,
            tenant_id=tenant_id,
            body_sha256=_sha256(b""),
            query_sha256=_sha256(b""),
            selectors=(("tenant_id", _canonical_json(tenant_id)),),
            resolved_context=None,
        )
    )
    return f"{resource_kind}.{authority}", _binding_resource_urn(digest)


def authorization_resource_digest_inputs(
    *,
    permission: str,
    resource_kind: str,
    authority: str,
    tenant_id: str | None,
    body_sha256: str | None,
    query_sha256: str,
    selectors: tuple[tuple[str, str], ...],
    resolved_context: bytes | None,
    policy_target_digests: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Return the canonical binding owner's exact digest inputs for live and cold use."""
    return {
        "binding_version": "runtime.authorization.resource.v1",
        "permission": permission,
        "resource_kind": resource_kind,
        "authority": authority,
        "tenant_id": tenant_id,
        "body_sha256": body_sha256,
        "query_sha256": query_sha256,
        "selectors": tuple(sorted(selectors)),
        **({"policy_target_digests": list(policy_target_digests)} if policy_target_digests else {}),
        "resolved_context_sha256": _sha256(resolved_context)
        if resolved_context is not None
        else None,
    }


def _query_sha256(request: Request) -> str:
    scope = getattr(request, "scope", None)
    raw_query = scope.get("query_string", b"") if isinstance(scope, Mapping) else b""
    if not isinstance(raw_query, bytes):
        raise forbidden(
            "The request query could not be bound exactly",
            code="authorization_binding_query_invalid",
        )
    return _sha256(raw_query)


def _query_identifier(request: Request, name: str) -> str:
    values = request.query_params.getlist(name)
    if len(values) != 1:
        raise bad_request(
            "Authorization query selector must occur exactly once",
            code="authorization_binding_query_selector_invalid",
        )
    return _required_string(values[0], field_name=name)


def _is_manifest_profile_sha256(value: str) -> bool:
    """Return whether a request-body selector has the exact CAS profile shape."""
    return (
        len(value) == 71
        and value.startswith("sha256:")
        and all(character in "0123456789abcdef" for character in value[7:])
    )


def _resource_kind(spec: ResourceBindingSpec, authority: BindingAuthority) -> str:
    return f"{spec.resource_kind}.{authority.value}"


def _binding_resource_urn(resource_digest: str) -> str:
    return f"urn:polisyos:runtime-authorization-resource:v1:{resource_digest}"


def _parse_json_object(body_bytes: bytes) -> Mapping[str, Any]:
    if not body_bytes:
        raise bad_request(
            "Authorization request body must be a JSON object",
            code="authorization_binding_body_missing",
        )
    try:
        decoded = body_bytes.decode("utf-8")
        parsed = json.loads(
            decoded,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_finite_number,
        )
    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
        RecursionError,
        OverflowError,
    ) as exc:
        raise bad_request(
            "Authorization request body is not valid canonicalizable JSON",
            code="authorization_binding_body_invalid",
        ) from exc
    if not isinstance(parsed, dict):
        raise bad_request(
            "Authorization request body must be a JSON object",
            code="authorization_binding_body_invalid",
        )
    return parsed


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_non_finite_number(value: str) -> None:
    raise ValueError(f"non-finite JSON number is not supported: {value}")


def _canonical_json(value: object) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    except (TypeError, ValueError, RecursionError, OverflowError) as exc:
        raise bad_request(
            "Authorization selector is not canonicalizable JSON",
            code="authorization_binding_selector_invalid",
        ) from exc


def _digest_payload(value: object) -> str:
    try:
        canonical_bytes = _canonical_json(value).encode("utf-8")
    except UnicodeEncodeError as exc:  # defensive if canonical encoding changes
        raise bad_request(
            "Authorization selector is not UTF-8 canonicalizable",
            code="authorization_binding_selector_invalid",
        ) from exc
    return _sha256(canonical_bytes)


def _sha256(value: bytes) -> str:
    return f"sha256:{hashlib.sha256(value).hexdigest()}"


def _validate_sha256(value: str, *, field_name: str) -> None:
    try:
        _ = artifacts.ArtifactID.model_validate(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a canonical SHA-256 digest") from exc


def _required_string(value: object, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise bad_request(
            f"Authorization {field_name} must be a string",
            code="authorization_binding_identifier_invalid",
        )
    try:
        _validate_identifier(value, field_name=field_name)
    except ValueError as exc:
        raise bad_request(
            f"Authorization {field_name} must be a non-empty trimmed string",
            code="authorization_binding_identifier_invalid",
        ) from exc
    return value


def _validate_identifier(value: str, *, field_name: str) -> None:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{field_name} must be a non-empty trimmed string")


def _resolve_body_ceiling(configured: int | None) -> int:
    try:
        return authorization_body_limit(configured)
    except ValueError as exc:
        if configured is not None:
            raise
        raise service_unavailable(
            "Authorization body limit is misconfigured",
            code="authorization_binding_configuration_invalid",
        ) from exc


__all__ = [
    "BindingAuthority",
    "BoundAuthorizationResource",
    "authorization_resource_digest_inputs",
    "bind_authorization_resource",
    "empty_tenant_collection_identity",
    "get_bound_resource_context",
    "human_decision_create_from_bound_request",
    "human_decision_create_from_bound_resource",
    "human_decision_create_owner_from_bound_request",
    "human_decision_read_owner_from_bound_request",
    "human_decision_record_owner_from_bound_request",
    "human_decision_recovery_from_bound_resource",
    "human_decision_recovery_owner_from_bound_request",
    "lineage_batch_from_bound_request",
    "production_approval_inputs_from_bound_request",
    "production_approval_scorecard_from_bound_request",
    "reissue_resource_identity",
    "scenario_target_from_bound_request",
]
