"""Assembles the FastAPI runtime surface, middleware chain, and OpenAPI contract."""

from __future__ import annotations

import os
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from polisyos.core.security import AccessScope
from polisyos.fabric import FastLaneResolutionPolicy
from polisyos.runtime.http.access_audit import (
    RuntimeAuthorizationOutcome,
    emit_runtime_authorization_audit_async,
)
from polisyos.runtime.http.artifact_handoff import (
    DecisionGradeSegmentBinding,
    index_decision_segment_bindings,
)
from polisyos.runtime.http.authorization import (
    assert_mutating_route_authorization_contract,
    install_route_authorization_openapi_contract,
)
from polisyos.runtime.http.authz_middleware import AuthzMiddleware
from polisyos.runtime.http.cell_router_middleware import CellRouterMiddleware
from polisyos.runtime.http.container import (
    RuntimeContainerConfig,
    RuntimeContainerOverrides,
    RuntimeServiceContainer,
    resolve_control_service,
    resolve_runtime_metrics,
    resolve_runtime_tracer,
)
from polisyos.runtime.http.csrf import CSRFMiddleware
from polisyos.runtime.http.deployment_security import (
    DeploymentSecurityAttestationError,
    RuntimeDeploymentSecurity,
    is_deployment_step_up_verifier,
    require_factory_produced_deployment_security,
    require_installed_deployment_security,
)
from polisyos.runtime.http.deployment_security_attestation import (
    register_deployment_security_installation,
)
from polisyos.runtime.http.dev_identity_middleware import DevelopmentFixtureIdentityMiddleware
from polisyos.runtime.http.errors import install_exception_handlers, problem_response
from polisyos.runtime.http.execution_policy import (
    RuntimeBootstrapError,
    RuntimeExecutionPolicyResolver,
    RuntimePrincipal,
)
from polisyos.runtime.http.fail_closed_middleware import FailClosedAccessScopeMiddleware
from polisyos.runtime.http.jwt_auth_middleware import JWTAuthMiddleware
from polisyos.runtime.http.mutation_policy import MutationProtectionMiddleware
from polisyos.runtime.http.openapi_contract import install_runtime_openapi_contract
from polisyos.runtime.http.resource_limits import (
    constraint_store_capacity_profile,
    runtime_constraints,
)
from polisyos.runtime.http.response_policies import set_versioning_headers
from polisyos.runtime.http.routes.acquisitions import router as acquisitions_router
from polisyos.runtime.http.routes.analysis import router as analysis_router
from polisyos.runtime.http.routes.artifacts import router as artifacts_router
from polisyos.runtime.http.routes.auth import router as auth_router
from polisyos.runtime.http.routes.context_candidates import ContextCandidateProfile
from polisyos.runtime.http.routes.context_candidates import router as context_candidates_router
from polisyos.runtime.http.routes.control import router as control_router
from polisyos.runtime.http.routes.debug import router as debug_router
from polisyos.runtime.http.routes.decision_validity_institutional_intake import (
    router as decision_validity_institutional_intake_router,
)
from polisyos.runtime.http.routes.fabric import router as fabric_router
from polisyos.runtime.http.routes.governed_projections import (
    router as governed_projections_router,
)
from polisyos.runtime.http.routes.health import router as health_router
from polisyos.runtime.http.routes.holder_compute import holder_compute_router
from polisyos.runtime.http.routes.human_decisions import router as human_decisions_router
from polisyos.runtime.http.routes.lineage import router as lineage_router
from polisyos.runtime.http.routes.mobility import router as mobility_router
from polisyos.runtime.http.routes.observation_lifecycle import (
    router as observation_lifecycle_router,
)
from polisyos.runtime.http.routes.organization_onboarding import organization_onboarding_router
from polisyos.runtime.http.routes.policy_bundle_views import router as policy_bundle_views_router
from polisyos.runtime.http.routes.policy_revision import router as policy_revision_router
from polisyos.runtime.http.routes.private_sources import router as private_sources_router
from polisyos.runtime.http.routes.public_decisions import (
    local_counterexamples_router,
)
from polisyos.runtime.http.routes.public_decisions import router as public_decisions_router
from polisyos.runtime.http.routes.registered_sql import router as registered_sql_router
from polisyos.runtime.http.routes.review import router as review_router
from polisyos.runtime.http.routes.runs import router as runs_router
from polisyos.runtime.http.routes.scenarios import router as scenarios_router
from polisyos.runtime.http.routes.source_claims import SourceClaimReadProfile
from polisyos.runtime.http.routes.source_claims import router as source_claims_router
from polisyos.runtime.http.routes.source_search import SourceSearchProfile
from polisyos.runtime.http.routes.source_search import router as source_search_router
from polisyos.runtime.http.routes.temporal import router as temporal_router
from polisyos.runtime.http.security import RuntimeSecurityConfig, is_fixture_identity_enabled
from polisyos.runtime.http.services.run_design_workspace import RUN_DESIGN_WORKSPACE_PROFILE_ENV
from polisyos.runtime.http.services.source_retirement import SourceRetirementService
from polisyos.runtime.http.services.temporary_artifact_grants import LocalArtifactGrantStore
from polisyos.runtime.http.step_up import (
    assert_high_stakes_step_up_contract,
    install_step_up_openapi_contract,
)
from polisyos.runtime.http.temporary_artifact_egress import TemporaryArtifactEgressMiddleware
from polisyos.runtime.quality.design_axes.value_choice_provenance import NormativeAuthorityTrust

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from polisyos.core.artifacts import InventoryResourceProfile
    from polisyos.core.contracts import CatalogRunProfile
    from polisyos.fabric import HolderComputeReceiver, PrivateSourceService
    from polisyos.runtime.http.services.organization_authority import (
        OrganizationAuthorityLedger,
    )
    from polisyos.runtime.http.services.organization_installation import (
        OrganizationInstallation,
    )
    from polisyos.runtime.http.services.organization_onboarding import (
        OrganizationOnboardingProfile,
    )
    from polisyos.runtime.http.step_up import StepUpAssertionVerifier, StepUpReplayStore
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleSimulationProfileV1,
    )
    from polisyos.runtime.quality.installed_depth_owner import InstalledDepthOwnerInput
    from polisyos.runtime.quality.substrate_registry import CatalogServingSourceSelection

FastAPI: Any | None
Request: Any
GZipMiddleware: Any | None
try:  # pragma: no cover - optional runtime dependency
    from fastapi import FastAPI as _FastAPI
    from fastapi import Request as _Request
    from starlette.middleware.gzip import GZipMiddleware as _GZipMiddleware
except ModuleNotFoundError:  # pragma: no cover
    FastAPI = None
    Request = Any
    GZipMiddleware = None
else:  # pragma: no cover - import aliasing for type-checkers
    FastAPI = _FastAPI
    Request = _Request
    GZipMiddleware = _GZipMiddleware


def create_runtime_api_app(
    *,
    cas_root: Path | str = Path(".polisyos/cas"),
    core_runs_root: Path | str | None = None,
    max_preview_bytes: int = 64 * 1024,
    lineage_max_depth: int = 64,
    lineage_max_nodes: int = 2000,
    allow_unscoped_artifacts: bool = False,
    allow_candidate_run_predictive_calibration_surface: bool = True,
    artifact_redaction_hooks: dict[str, Any] | None = None,
    enable_response_compression: bool = True,
    enable_security_middlewares: bool = False,
    identity_provider: Any | None = None,
    cell_registry: Any | None = None,
    opa_client: Any | None = None,
    deployment_security: RuntimeDeploymentSecurity | None = None,
    authz_enforce: bool = True,
    authz_shadow_mode: bool = False,
    delegation_manager: Any | None = None,
    trusted_delegators: frozenset[str] = frozenset(),
    service_spiffe_id: str | None = None,
    allow_fixture_identity: bool | None = None,
    metrics_factory: Callable[[], Any] | None = None,
    tracer_factory: Callable[[], Any] | None = None,
    container_overrides: RuntimeContainerOverrides | None = None,
    normative_authority_trust: NormativeAuthorityTrust | None = None,
    candidate_simulation_profiles: tuple[Any, ...] = (),
    candidate_simulation_model_declarations: tuple[Any, ...] = (),
    generic_cycle_simulation_profiles: tuple[GenericCycleSimulationProfileV1, ...] = (),
    generic_cycle_simulation_root_profile_id: str | None = None,
    enable_contract_testing_credal_source_attempts: bool = False,
    process_worker_capacity: int | None = None,
    process_worker_profile_revision: str | None = None,
    catalog_run_profile: CatalogRunProfile | None = None,
    catalog_source_selection: CatalogServingSourceSelection | None = None,
    # Inventory scans remain on the legacy owner-lock path when these are absent.
    # Deployments opt into bounded scans by supplying the exact typed resource
    # profile and a pre-provisioned scratch directory together.
    inventory_resource_profile: InventoryResourceProfile | None = None,
    inventory_scratch_directory: Path | None = None,
    inventory_scratch_max_bytes: int | None = None,
    installed_depth_owner: InstalledDepthOwnerInput | None = None,
    fastlane_resolution_policy: FastLaneResolutionPolicy | None = None,
    repo_root: Path | None = None,
    enable_csrf_protection: bool | None = None,
    step_up_verifier: StepUpAssertionVerifier | None = None,
    step_up_replay_store: StepUpReplayStore | None = None,
    organization_authority: OrganizationAuthorityLedger | None = None,
    local_organization_onboarding: OrganizationOnboardingProfile | None = None,
    organization_installation: OrganizationInstallation | None = None,
    private_source_service: PrivateSourceService | None = None,
    holder_compute_receiver: HolderComputeReceiver | None = None,
    source_retirement: SourceRetirementService | None = None,
    source_search: SourceSearchProfile | None = None,
    context_candidates: ContextCandidateProfile | None = None,
    source_claims: SourceClaimReadProfile | None = None,
    decision_segment_bindings: tuple[DecisionGradeSegmentBinding, ...] = (),
) -> Any:
    """Create the runtime API app with optional candidate runtime profiles.

    An explicit ``process_worker_capacity`` requires a matching
    ``process_worker_profile_revision``. Omitting both preserves the legacy
    host-derived candidate profile; neither path establishes deployed authority.
    The generic simulation tuple and root ID enable only a server-selected
    candidate N5 lane. Its result remains simulation evidence and cannot be
    promoted to N9, S8, or publication authority. Contract-testing K_ref
    source-attempt capture is separately disabled by default and restricted to
    the development profile. Run-bound predictive calibration is a candidate-only
    surface controlled by ``allow_candidate_run_predictive_calibration_surface``;
    it defaults to enabled and can be disabled at the normal application root. This
    setting does not grant authorization.

    catalog_source_selection optionally binds candidate L1 reads to one
    fixed-layout snapshot root. Omitting it preserves the repository default.
    Its CatalogRunProfile supplies catalog_run_profile when that option is
    omitted, and conflicting profiles refuse composition. Selection is a
    candidate input only; it does not establish source provenance, freshness,
    currentness, or publication authority. ``repo_root`` selects the source-data
    root for owner-bound reads; it does not change CAS/output roots or
    package-resource resolution. ``fastlane_resolution_policy`` is a trusted
    composition setting for candidate-list bounds; requests cannot override it.
    ``installed_depth_owner`` pins the wheel and data manifests for a deployed
    Depth-N reader. It does not change request authorization.
    ``inventory_resource_profile`` and ``inventory_scratch_directory`` select
    bounded runtime inventory scans only as a complete pair; omitting both keeps
    the existing owner-lock scan. The optional byte ceiling can only narrow the
    selected profile. Each entry in ``decision_segment_bindings`` associates
    a segmented decision with its exact packet, owner, audience and limits.
    Reading it still requires current authorization and owner verification.

    Organization authority, onboarding, private sources, source search, model context and
    source claim review are explicit local development inputs. They require enforced
    authenticated security and scoped artifacts.
    """
    if FastAPI is None:
        raise RuntimeError("Runtime HTTP API requires fastapi/starlette dependencies")

    try:
        runtime_constraints()
        constraint_capacity_profile = constraint_store_capacity_profile()
    except ValueError as exc:
        raise RuntimeBootstrapError("Invalid runtime capacity profile") from exc
    try:
        decision_segments = index_decision_segment_bindings(decision_segment_bindings)
    except ValueError as exc:
        raise RuntimeBootstrapError("Invalid segmented decision selection") from exc
    # Bind relative roots now while preserving caller path components for owner checks.
    normalized_cas_root = Path(cas_root).absolute()
    normalized_core_runs_root = (
        Path(core_runs_root).absolute()
        if core_runs_root is not None
        else _default_core_runs_root(normalized_cas_root)
    )
    policy_resolver = RuntimeExecutionPolicyResolver.from_env()
    if type(enable_contract_testing_credal_source_attempts) is not bool:
        raise RuntimeBootstrapError(
            "Contract-testing Credal source attempts require a boolean server setting."
        )
    if enable_contract_testing_credal_source_attempts and policy_resolver.default_profile != "dev":
        raise RuntimeBootstrapError(
            "Contract-testing Credal source attempts are restricted to the dev profile."
        )
    direct_security_collaborators = {
        "identity_provider": identity_provider,
        "cell_registry": cell_registry,
        "opa_client": opa_client,
        "step_up_verifier": step_up_verifier,
        "step_up_replay_store": step_up_replay_store,
        "delegation_manager": delegation_manager,
    }
    direct_non_development_authority = [
        name
        for name, collaborator in direct_security_collaborators.items()
        if collaborator is not None
    ]
    if trusted_delegators:
        direct_non_development_authority.append("trusted_delegators")
    if service_spiffe_id is not None:
        direct_non_development_authority.append("service_spiffe_id")
    if container_overrides is not None:
        direct_non_development_authority.append("container_overrides")
    if not authz_enforce:
        direct_non_development_authority.append("authz_enforce")
    if authz_shadow_mode:
        direct_non_development_authority.append("authz_shadow_mode")
    if policy_resolver.default_profile != "dev" and direct_non_development_authority:
        raise RuntimeBootstrapError(
            "Non-development authority composition requires an exact "
            "RuntimeDeploymentSecurity bundle without direct injections: "
            + ", ".join(sorted(direct_non_development_authority))
        )
    if deployment_security is not None:
        try:
            deployment_security = require_factory_produced_deployment_security(deployment_security)
        except TypeError as exc:
            raise RuntimeBootstrapError(
                "Deployment security must be an intact factory-attested bundle."
            ) from exc
        if any(
            direct_security_collaborators[name] is not None
            for name in (
                "identity_provider",
                "cell_registry",
                "opa_client",
                "step_up_verifier",
            )
        ):
            raise RuntimeBootstrapError(
                "Deployment security cannot be mixed with direct security collaborators."
            )
        if deployment_security.acquisition_authority.config.history_decision_verifier is not None:
            if policy_resolver.worker_backend != "external":
                raise RuntimeBootstrapError(
                    "Acquisition history readers require POLISYOS_CONTROL_WORKER_BACKEND=external."
                )
            if container_overrides is not None and any(
                owner is not None
                for owner in (
                    container_overrides.control_service,
                    container_overrides.acquisition_authority_provider,
                    container_overrides.acquisition_execution_port,
                )
            ):
                raise RuntimeBootstrapError(
                    "Acquisition history readers require the canonical control and "
                    "acquisition owners."
                )
        identity_provider = deployment_security.identity_provider
        cell_registry = deployment_security.cell_registry
        opa_client = deployment_security.opa_client
        step_up_verifier = deployment_security.step_up_verifier
    fixture_identity_enabled = is_fixture_identity_enabled(explicit=allow_fixture_identity)
    if fixture_identity_enabled and policy_resolver.default_profile != "dev":
        raise RuntimeBootstrapError(
            "Development fixture identity is forbidden outside the dev deployment profile."
        )
    if policy_resolver.default_profile == "production" and step_up_verifier is None:
        raise RuntimeBootstrapError(
            "Production deployment requires a configured step-up assertion verifier."
        )
    if (
        policy_resolver.default_profile != "dev"
        and step_up_verifier is not None
        and not is_deployment_step_up_verifier(step_up_verifier)
    ):
        raise RuntimeBootstrapError(
            "Non-development deployments require a deployment-provenance step-up verifier."
        )
    security_chain_available = (
        identity_provider is not None and cell_registry is not None and opa_client is not None
    )
    deployment_policy = policy_resolver.validate_bootstrap(
        authz_shadow_mode=authz_shadow_mode,
        security_chain_available=security_chain_available,
    )
    security_middlewares_enabled = (
        enable_security_middlewares or deployment_policy.security_required
    )
    if decision_segments and (
        not security_middlewares_enabled
        or not security_chain_available
        or not authz_enforce
        or authz_shadow_mode
        or fixture_identity_enabled
        or allow_unscoped_artifacts
    ):
        raise RuntimeBootstrapError(
            "Segmented decision delivery requires enforced security and scoped artifacts."
        )
    if any(
        owner is not None
        for owner in (
            organization_authority,
            local_organization_onboarding,
            organization_installation,
            private_source_service,
            holder_compute_receiver,
            source_retirement,
            source_search,
            context_candidates,
            source_claims,
        )
    ) and (
        policy_resolver.default_profile != "dev"
        or not security_middlewares_enabled
        or not security_chain_available
        or not authz_enforce
        or authz_shadow_mode
        or fixture_identity_enabled
        or allow_unscoped_artifacts
    ):
        raise RuntimeBootstrapError(
            "Local organization services require enforced security and scoped artifacts in dev."
        )
    if local_organization_onboarding is not None and (
        organization_authority is None
        or (container_overrides is not None and container_overrides.control_service is not None)
    ):
        raise RuntimeBootstrapError(
            "Local organization onboarding requires the managed directory "
            "and runtime-owned Control service."
        )
    if source_retirement is not None and (
        type(source_retirement) is not SourceRetirementService
        or source_retirement.cas.root != normalized_cas_root.resolve()
    ):
        raise RuntimeBootstrapError("Source currentness requires the runtime's exact local CAS.")
    reviewed_claims = (
        source_claims if source_claims is not None and source_claims.run_selections else None
    )
    if reviewed_claims is not None and (
        source_retirement is None
        or reviewed_claims.rights is not source_retirement.rights
        or any(
            (selection.claim.tenant_id, selection.claim.cell_id)
            not in source_retirement.served_scopes
            for selection in reviewed_claims.run_selections
        )
        or (container_overrides is not None and container_overrides.control_service is not None)
    ):
        raise RuntimeBootstrapError(
            "Reviewed factual inputs require the same source rights and runtime-owned Control."
        )
    public_root = normalized_cas_root.resolve()
    restricted_stores = (
        context_candidates.cas if context_candidates is not None else None,
        source_claims.store if source_claims is not None else None,
    )
    for store in restricted_stores:
        if store is not None and (
            public_root.is_relative_to(store.root) or store.root.is_relative_to(public_root)
        ):
            raise RuntimeBootstrapError(
                "Source and model evidence require a separate restricted library."
            )
    if private_source_service is not None:
        from polisyos.fabric import PrivateSourceService

        if (
            type(private_source_service) is not PrivateSourceService
            or source_retirement is None
            or private_source_service.rights is not source_retirement.rights
        ):
            raise RuntimeBootstrapError(
                "Private sources and artifact currentness require the same source rights owner."
            )
    if (
        source_retirement is not None
        and source_retirement.holder_receiver is not None
        and source_retirement.holder_receiver is not holder_compute_receiver
    ):
        raise RuntimeBootstrapError(
            "Holder release checks require the configured receipt receiver."
        )
    if holder_compute_receiver is not None:
        from polisyos.fabric import HolderComputeReceiver

        if (
            type(holder_compute_receiver) is not HolderComputeReceiver
            or source_retirement is None
            or holder_compute_receiver.rights is not source_retirement.rights
        ):
            raise RuntimeBootstrapError(
                "Holder receipts and artifact currentness require the same source rights owner."
            )
        source_retirement = replace(source_retirement, holder_receiver=holder_compute_receiver)
    local_grants_path = os.getenv("POLISYOS_LOCAL_ARTIFACT_GRANTS_DB")
    local_grants = None
    if local_grants_path is not None:
        if (
            policy_resolver.default_profile != "dev"
            or not security_middlewares_enabled
            or not authz_enforce
            or authz_shadow_mode
            or fixture_identity_enabled
        ):
            raise RuntimeBootstrapError(
                "Local temporary artifact grants require the protected development profile."
            )
        try:
            local_grants = LocalArtifactGrantStore(Path(local_grants_path))
        except ValueError as exc:
            raise RuntimeBootstrapError(str(exc)) from exc
    if fastlane_resolution_policy is None:
        fastlane_resolution_policy = FastLaneResolutionPolicy()
    overrides = container_overrides or RuntimeContainerOverrides()
    design_workspace_path = os.environ.get(RUN_DESIGN_WORKSPACE_PROFILE_ENV)
    load_policy_revision_enrollment = any(
        name in os.environ
        for name in (
            "POLISYOS_POLICY_REVISION_PROFILE_FILE",
            "POLISYOS_POLICY_REVISION_SQLITE_PATH",
        )
    )
    if (design_workspace_path is not None or load_policy_revision_enrollment) and (
        policy_resolver.default_profile != "dev"
        or not security_middlewares_enabled
        or not security_chain_available
        or not authz_enforce
        or authz_shadow_mode
        or fixture_identity_enabled
        or allow_unscoped_artifacts
    ):
        raise RuntimeBootstrapError(
            "Selected policy design profiles require enforced local security and scoped artifacts."
        )
    if load_policy_revision_enrollment and overrides.policy_revision_service is not None:
        raise RuntimeBootstrapError("Select one source for the policy revision enrollment.")
    if design_workspace_path is not None:
        from polisyos.runtime.http.services.run_design_workspace import (
            load_run_design_workspace_profile,
        )

        if overrides.run_design_workspace_profiles or not design_workspace_path:
            raise RuntimeBootstrapError("Select one path for the design workspace profile.")
        try:
            design_workspace_profile = load_run_design_workspace_profile(
                Path(design_workspace_path)
            )
        except (OSError, ValueError) as exc:
            raise RuntimeBootstrapError(
                "The design workspace profile could not be loaded."
            ) from exc
        overrides = replace(overrides, run_design_workspace_profiles=(design_workspace_profile,))
    installed_profiles = None
    if organization_installation is not None:
        from types import MappingProxyType

        from polisyos.runtime.http.services.organization_installation import (
            OrganizationInstallation,
        )

        if (
            type(organization_installation) is not OrganizationInstallation
            or organization_authority is not None
            or local_organization_onboarding is not None
            or overrides.control_service is not None
            or cell_registry is None
            or identity_provider is None
        ):
            raise RuntimeBootstrapError("Select only one local organization configuration.")
        try:
            organization_authority, profiles = organization_installation.install(
                cell_registry,
                identity_provider,
                source_journals=tuple(
                    service.rights
                    for service in (source_retirement, context_candidates, source_claims)
                    if service is not None
                ),
            )
        except ValueError as exc:
            raise RuntimeBootstrapError("Local organization installation refused.") from exc
        installed_profiles = MappingProxyType(profiles)
    runtime_container = RuntimeServiceContainer.build(
        config=RuntimeContainerConfig(
            cas_root=normalized_cas_root,
            core_runs_root=normalized_core_runs_root,
            constraint_store_capacity_profile=constraint_capacity_profile,
            max_preview_bytes=max_preview_bytes,
            lineage_max_depth=lineage_max_depth,
            lineage_max_nodes=lineage_max_nodes,
            allow_unscoped_artifacts=allow_unscoped_artifacts,
            allow_candidate_run_predictive_calibration_surface=(
                allow_candidate_run_predictive_calibration_surface
            ),
            organization_authority=organization_authority,
            private_source_service=private_source_service,
            source_retirement=source_retirement,
            reviewed_source_claims=reviewed_claims,
            artifact_redaction_hooks=artifact_redaction_hooks,
            metrics_factory=metrics_factory,
            tracer_factory=tracer_factory,
            overrides=overrides,
            load_policy_revision_enrollment=load_policy_revision_enrollment,
            normative_authority_trust=(normative_authority_trust or NormativeAuthorityTrust()),
            candidate_simulation_profiles=candidate_simulation_profiles,
            candidate_simulation_model_declarations=(candidate_simulation_model_declarations),
            generic_cycle_simulation_profiles=generic_cycle_simulation_profiles,
            generic_cycle_simulation_root_profile_id=(generic_cycle_simulation_root_profile_id),
            inventory_resource_profile=inventory_resource_profile,
            inventory_scratch_directory=inventory_scratch_directory,
            inventory_scratch_max_bytes=inventory_scratch_max_bytes,
            enable_contract_testing_credal_source_attempts=(
                enable_contract_testing_credal_source_attempts
            ),
            process_worker_capacity=process_worker_capacity,
            process_worker_profile_revision=process_worker_profile_revision,
            catalog_run_profile=catalog_run_profile,
            catalog_source_selection=catalog_source_selection,
            installed_depth_owner=installed_depth_owner,
            fastlane_resolution_policy=fastlane_resolution_policy,
            repo_root=repo_root,
        ),
        deployment_policy=deployment_policy,
        runtime_security=RuntimeSecurityConfig(
            identity_provider=identity_provider,
            cell_registry=cell_registry,
            opa_client=opa_client,
            authz_enforce=authz_enforce,
            authz_shadow_mode=authz_shadow_mode,
            allow_fixture_identity=fixture_identity_enabled,
            step_up_verifier=step_up_verifier,
            step_up_replay_store=step_up_replay_store,
        ),
    )
    runtime_metrics = runtime_container.runtime_metrics
    _ensure_runtime_observability_initialized(runtime_metrics)

    @asynccontextmanager
    async def _runtime_lifespan(app: Any) -> AsyncIterator[None]:
        assert_mutating_route_authorization_contract(app)
        assert_high_stakes_step_up_contract(app)
        _assert_runtime_security_middleware_order(
            app,
            security_middlewares_enabled=security_middlewares_enabled,
        )
        await runtime_container.startup(app)
        try:
            if deployment_security is not None:
                from polisyos.runtime.http.services.registered_sql_live_grant import (
                    install_registered_sql_live_grant_verifier,
                )

                install_registered_sql_live_grant_verifier(app)
            yield
        finally:
            await runtime_container.shutdown(app, await_worker_drain=True)

    app = FastAPI(
        title="PolicyOS Runtime API",
        version="1.3.0",
        description=(
            "Runtime API v1: run explorer, debug, and artifact inspector surfaces for PolicyOS."
        ),
        lifespan=_runtime_lifespan,
    )
    app.state.runtime_deployment_security = deployment_security
    app.state.runtime_deployment_principal_grants = (
        deployment_security.principal_grants if deployment_security is not None else None
    )
    app.state.local_artifact_grants = local_grants
    app.state.runtime_organization_authority = organization_authority
    app.state.local_organization_onboarding = local_organization_onboarding
    app.state.installed_organization_profiles = installed_profiles
    app.state.runtime_private_source_service = private_source_service
    app.state.runtime_holder_compute_receiver = holder_compute_receiver
    app.state.source_retirement = source_retirement
    app.state.runtime_source_search = source_search
    app.state.runtime_context_candidates = context_candidates
    app.state.runtime_source_claim_read_profile = source_claims
    app.state.runtime_decision_segment_bindings = decision_segments
    runtime_container.install(app)
    if deployment_security is not None:
        register_deployment_security_installation(
            app,
            runtime=deployment_security,
            container=runtime_container,
        )
    install_exception_handlers(app)

    _install_request_telemetry_middleware(
        app,
        default_metrics=runtime_container.runtime_metrics,
        default_tracer=runtime_container.runtime_tracer,
    )
    if enable_response_compression and GZipMiddleware is not None:
        app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.add_middleware(
        MutationProtectionMiddleware,
        rate_limiter=runtime_container.runtime_rate_limiter,
        idempotency_store=runtime_container.runtime_idempotency_store,
        audit_trail=runtime_container.runtime_mutation_audit,
    )
    if _is_csrf_protection_enabled(enable_csrf_protection):
        app.add_middleware(
            CSRFMiddleware,
            session_cookie_name=os.getenv("POLISYOS_SESSION_COOKIE_NAME", "polisyos_session"),
            csrf_cookie_name=os.getenv("POLISYOS_CSRF_COOKIE_NAME", "polisyos_csrf"),
            csrf_header_name=os.getenv("POLISYOS_CSRF_HEADER_NAME", "X-CSRF-Token"),
        )

    if not security_middlewares_enabled:
        app.add_middleware(
            AuthzMiddleware,
            runtime_app=app,
            opa_client=None,
            enforce=True,
            shadow_mode=False,
        )
        app.add_middleware(FailClosedAccessScopeMiddleware)
        if fixture_identity_enabled:
            app.add_middleware(DevelopmentFixtureIdentityMiddleware)

    if security_middlewares_enabled:
        if identity_provider is None or cell_registry is None or opa_client is None:
            raise ValueError(
                "identity_provider, cell_registry, and opa_client are required "
                "when runtime security middlewares are enabled"
            )
        # Starlette executes middleware in reverse order of registration.
        # Register authz first so JWT/cell routing run before authorization checks.
        app.add_middleware(
            AuthzMiddleware,
            runtime_app=app,
            opa_client=opa_client,
            enforce=authz_enforce,
            shadow_mode=authz_shadow_mode,
            delegation_manager=delegation_manager,
            trusted_delegators=trusted_delegators,
            service_spiffe_id=service_spiffe_id,
            peer_identity_provider=identity_provider,
        )
        app.add_middleware(
            CellRouterMiddleware,
            registry=cell_registry,
            metrics=runtime_container.runtime_metrics,
        )
        app.add_middleware(
            JWTAuthMiddleware,
            identity_provider=identity_provider,
            metrics=runtime_container.runtime_metrics,
            organization_authority=organization_authority,
        )

    if deployment_security is not None and policy_resolver.default_profile != "dev":

        @app.middleware("http")
        async def _deployment_security_attestation_guard(
            request: Any,
            call_next: Any,
        ) -> Any:
            try:
                installed = require_installed_deployment_security(request)
                if (
                    installed is not deployment_security
                    or getattr(app.state, "runtime_container", None) is not runtime_container
                ):
                    raise DeploymentSecurityAttestationError(
                        "deployment security installation identity changed"
                    )
                return await call_next(request)
            except DeploymentSecurityAttestationError:
                if request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
                    await emit_runtime_authorization_audit_async(
                        request,
                        outcome=RuntimeAuthorizationOutcome.DENY,
                        denial_reason="deployment_security_attestation_invalid",
                        raise_on_failure=False,
                    )
                return problem_response(
                    status_code=503,
                    code="deployment_security_attestation_invalid",
                    detail="Deployment security attestation is invalid",
                    request_id=getattr(request.state, "request_id", None),
                    instance=str(getattr(request.url, "path", "")),
                    error="deployment_security_attestation_invalid",
                )

    if health_router is not None:
        app.include_router(health_router)
    if auth_router is not None:
        app.include_router(auth_router)
    if runs_router is not None:
        app.include_router(runs_router)
        app.include_router(public_decisions_router)
        if runtime_container.public_counterexample_owner is not None:
            app.include_router(local_counterexamples_router)
        app.include_router(acquisitions_router)
    if human_decisions_router is not None:
        app.include_router(human_decisions_router)
    if scenarios_router is not None:
        app.include_router(scenarios_router)
    if temporal_router is not None:
        app.include_router(temporal_router)
    if fabric_router is not None:
        app.include_router(fabric_router)
    app.include_router(private_sources_router)
    app.include_router(holder_compute_router)
    app.include_router(organization_onboarding_router)
    app.include_router(source_search_router)
    app.include_router(context_candidates_router)
    app.include_router(source_claims_router)
    if debug_router is not None:
        app.include_router(debug_router)
    if artifacts_router is not None:
        app.include_router(artifacts_router)
        app.include_router(policy_bundle_views_router)
    if analysis_router is not None:
        app.include_router(analysis_router)
    if lineage_router is not None:
        app.include_router(lineage_router)
    if mobility_router is not None:
        app.include_router(mobility_router)
    if control_router is not None:
        app.include_router(control_router)
        app.include_router(observation_lifecycle_router)
        app.include_router(policy_revision_router)
        app.include_router(decision_validity_institutional_intake_router)
    if registered_sql_router is not None:
        app.include_router(registered_sql_router)
    if review_router is not None:
        app.include_router(review_router)
    if governed_projections_router is not None:
        app.include_router(governed_projections_router)

    # Route owners may enroll live checks even when no optional source service
    # is installed. Unmarked responses pass through without body buffering.
    app.add_middleware(TemporaryArtifactEgressMiddleware)
    assert_mutating_route_authorization_contract(app)
    assert_high_stakes_step_up_contract(app)
    install_runtime_openapi_contract(app)
    install_route_authorization_openapi_contract(app)
    install_step_up_openapi_contract(app)
    return app


def _default_core_runs_root(cas_root: Path) -> Path:
    return cas_root / "runs"


def _assert_runtime_security_middleware_order(
    app: Any,
    *,
    security_middlewares_enabled: bool,
) -> None:
    if not security_middlewares_enabled:
        return

    names = [middleware.cls.__name__ for middleware in getattr(app, "user_middleware", ())]
    expected = ["JWTAuthMiddleware", "CellRouterMiddleware", "AuthzMiddleware"]
    try:
        start = names.index(expected[0])
    except ValueError as exc:  # pragma: no cover - defensive boot guard
        raise RuntimeError(
            "JWTAuthMiddleware is required when runtime security is enabled"
        ) from exc

    actual = names[start : start + len(expected)]
    if actual != expected:
        raise RuntimeError(
            "Runtime security middleware order must remain "
            "JWTAuthMiddleware -> CellRouterMiddleware -> AuthzMiddleware"
        )


def _is_csrf_protection_enabled(explicit: bool | None) -> bool:
    if explicit is not None:
        return explicit
    raw = os.getenv("POLISYOS_CSRF_ENABLED")
    if raw is not None:
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    cookie_auth = os.getenv("POLISYOS_COOKIE_AUTH_ENABLED")
    return str(cookie_auth or "").strip().lower() in {"1", "true", "yes", "on"}


async def _nl_attempt_definitely_not_created(request: Any) -> bool:
    """Mark only an unclaimed key in the verified scope as safe to release."""
    from starlette.concurrency import run_in_threadpool

    keys = request.headers.getlist("idempotency-key")
    if not keys:
        return True
    scope = getattr(request.state, "authz_effective_scope", None)
    if len(keys) != 1 or not isinstance(scope, AccessScope):
        return False
    control = resolve_control_service(request)
    if control is None:
        return False
    try:
        return await run_in_threadpool(
            control.pre_admission_key_is_unclaimed,
            keys[0],
            principal=RuntimePrincipal.from_access_scope(scope),
        )
    except Exception:  # The absence of a readable store is not evidence of an unclaimed key.
        return False


def _install_request_telemetry_middleware(
    app: Any,
    *,
    default_metrics: Any | None,
    default_tracer: Any | None,
) -> None:
    async def _runtime_api_request_telemetry(request: Any, call_next: Any) -> Any:
        request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        request.state.request_id = request_id
        metrics = resolve_runtime_metrics(request) or default_metrics
        tracer = resolve_runtime_tracer(request) or default_tracer
        if metrics is None or tracer is None:  # pragma: no cover - defensive bootstrap guard
            raise RuntimeError("Runtime observability providers were not initialized")
        started = time.perf_counter()
        status_code = 500
        with tracer.start_as_current_span(
            "runtime.http.request",
            attributes={
                "http.method": request.method,
                "http.route": request.url.path,
                "runtime.request_id": request_id,
            },
        ):
            try:
                response = await call_next(request)
                status_code = int(getattr(response, "status_code", 500))
            except (
                AttributeError,
                KeyError,
                OSError,
                RuntimeError,
                TimeoutError,
                TypeError,
                ValueError,
            ):
                status_code = 500
                _record_runtime_api_metric(
                    metrics=metrics,
                    route=_resolve_runtime_route_label(request),
                    method=request.method,
                    status_code=status_code,
                    duration_seconds=time.perf_counter() - started,
                )
                raise

        duration_seconds = time.perf_counter() - started
        _record_runtime_api_metric(
            metrics=metrics,
            route=_resolve_runtime_route_label(request),
            method=request.method,
            status_code=status_code,
            duration_seconds=duration_seconds,
        )
        request_path = str(getattr(request.url, "path", ""))
        request_method = str(getattr(request, "method", "")).upper()
        if request_path.startswith("/api/v1/"):
            set_versioning_headers(response)
        matched_route = request.scope.get("route")
        if request_method == "GET" and (
            request_path.startswith("/api/v1/control/admission-attempts/")
            # Cursors, rankings and comparison failures depend on the reader's
            # current grants even when two requests use exactly the same URL.
            or getattr(matched_route, "operation_id", None)
            in {
                "list_runs",
                "get_run_details",
                "get_run_model_input_use_n5_result",
                "get_run_compare_candidates",
                "compare_runs",
            }
            or getattr(matched_route, "path", None)
            == "/api/v1/debug/runs/{run_id}/nodes/{alias}/simulation-result"
        ):
            response.headers["Cache-Control"] = "no-store"
        attempt_id = getattr(request.state, "control_pre_admission_attempt_id", None)
        if (
            request_method == "POST"
            and request_path == "/api/v1/control/runs/nl"
            and 400 <= status_code < 500
            and attempt_id is None
            and await _nl_attempt_definitely_not_created(request)
        ):
            response.headers["X-Control-Pre-Admission-Outcome"] = "not_created"
        if attempt_id is not None:
            response.headers["X-Control-Admission-Attempt-ID"] = str(attempt_id)
        response.headers["X-Request-ID"] = request_id
        return response

    app.middleware("http")(_runtime_api_request_telemetry)


def _ensure_runtime_observability_initialized(metrics: Any) -> None:
    ensure_initialized = getattr(metrics, "ensure_initialized", None)
    if callable(ensure_initialized):
        ensure_initialized()


def _resolve_runtime_route_label(request: Any) -> str:
    route = request.scope.get("route")
    route_path = getattr(route, "path", None)
    if isinstance(route_path, str) and route_path:
        return route_path
    return "unmatched"


def _record_runtime_api_metric(
    *,
    metrics: Any,
    route: str,
    method: str,
    status_code: int,
    duration_seconds: float,
) -> None:
    recorder = getattr(metrics, "record_runtime_api_request", None)
    if callable(recorder):
        recorder(
            route=route,
            method=method,
            status=str(status_code),
            duration_seconds=duration_seconds,
        )


def export_runtime_openapi_schema(*, app: Any | None = None) -> dict[str, Any]:
    """Return the runtime API OpenAPI document from an app or isolated build."""
    if app is not None:
        return cast("dict[str, Any]", app.openapi())

    # Building the runtime container provisions durable accounting state. A
    # schema-only export must keep that state inside a disposable owner.
    with tempfile.TemporaryDirectory(prefix="policyos-openapi-") as temp_root:
        root = Path(temp_root)
        runtime_app = create_runtime_api_app(
            cas_root=root / "cas",
            core_runs_root=root / "runs",
        )
        return cast("dict[str, Any]", runtime_app.openapi())


__all__ = ["create_runtime_api_app", "export_runtime_openapi_schema"]
