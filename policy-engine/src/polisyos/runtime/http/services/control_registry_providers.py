"""Injectable registry bundle for runtime control-plane services."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

from polisyos.core.security import TenantContext

if TYPE_CHECKING:
    from collections.abc import Iterable

    from polisyos.core.contracts import CapabilityResolverPort, CatalogRunProfile
    from polisyos.fabric.ingestion.source_progress import FiniteSourceProgressReader
    from polisyos.ir.kernel import MetricRegistry
    from polisyos.runtime.http.services.control.decision_monitoring_source import (
        DecisionMonitoringSourceDispatcher,
    )
    from polisyos.runtime.http.services.control.framing_live import FramingLiveProfile
    from polisyos.runtime.quality.acquisition_unpriced_candidate_policy import (
        CandidateUnpricedExperimentPolicyTemplate,
        CandidateUnpricedPolicyBinding,
    )
    from polisyos.runtime.quality.capability_discovery import (
        CapabilityDiscoveryProvider,
    )
    from polisyos.runtime.quality.capability_resolver import (
        CapabilityConformanceVerifier,
        CapabilityLiveOperationRegistry,
    )
    from polisyos.runtime.quality.substrate_registry import (
        CatalogServingSourceSelection,
    )
    from polisyos.scientist import BalancedMemoryDecayPolicy, LessonRegistry


class ConnectorRegistryLike(Protocol):
    """Connector registry surface required by runtime control APIs."""

    def query_entries(self, *args: Any, **kwargs: Any) -> Iterable[Any]: ...


class SourceProfileRegistryLike(Protocol):
    """Source-profile registry surface required by runtime control APIs."""

    def get(self, profile_id: str) -> Any | None: ...
    def list_all(self) -> list[Any]: ...
    def list_by_family(self, connector_family: str) -> list[Any]: ...


class BindingProfileRegistryLike(Protocol):
    """Binding-profile registry surface required by runtime control APIs."""

    def get(self, profile_id: str) -> Any | None: ...
    def list_all(self) -> list[Any]: ...


class ModelProfileRegistryLike(Protocol):
    """Model-profile registry surface required by runtime control APIs."""

    def list_all(self) -> list[Any]: ...


@dataclass(frozen=True, slots=True, init=False)
class AdvisoryMemoryRetentionProfile:
    """Server-owned lesson retention profile for one exact tenant/cell scope."""

    scope: TenantContext
    purpose: Literal["advisory_run_memory.v1"]
    retention_rule_id: str
    retention_rule_version: str
    lesson_registry_root: Path
    _decay_policy_json: str = field(repr=False)
    _lesson_registry: LessonRegistry = field(repr=False, compare=False)

    def __init__(
        self,
        *,
        scope: TenantContext,
        purpose: Literal["advisory_run_memory.v1"],
        retention_rule_id: str,
        retention_rule_version: str,
        lesson_registry_root: Path,
        decay_policy: BalancedMemoryDecayPolicy,
        lesson_registry: LessonRegistry,
    ) -> None:
        """Bind one explicit root and immutable decay-policy snapshot to a scope."""
        if (
            type(scope) is not TenantContext
            or not isinstance(scope.tenant_id, str)
            or not scope.tenant_id.strip()
            or not isinstance(scope.cell_id, str)
            or not scope.cell_id.strip()
        ):
            raise ValueError("advisory_memory_profile_scope_invalid")
        if type(purpose) is not str or purpose != "advisory_run_memory.v1":
            raise ValueError("advisory_memory_profile_purpose_invalid")
        if (
            not isinstance(retention_rule_id, str)
            or not retention_rule_id.strip()
            or not isinstance(retention_rule_version, str)
            or not retention_rule_version.strip()
        ):
            raise ValueError("advisory_memory_profile_retention_rule_invalid")
        if not isinstance(lesson_registry_root, Path) or not lesson_registry_root.is_absolute():
            raise ValueError("advisory_memory_profile_registry_root_invalid")
        try:
            declared_root = lesson_registry_root.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError("advisory_memory_profile_registry_root_invalid") from exc
        if not declared_root.is_dir():
            raise ValueError("advisory_memory_profile_registry_root_invalid")

        from polisyos.scientist import BalancedMemoryDecayPolicy, LessonRegistry

        if type(lesson_registry) is not LessonRegistry:
            raise ValueError("advisory_memory_profile_lesson_registry_invalid")
        if type(decay_policy) is not BalancedMemoryDecayPolicy:
            raise ValueError("advisory_memory_profile_decay_policy_invalid")
        required_policy_fields = {
            "default_ttl_days",
            "half_life_days",
            "minimum_influence_weight",
            "governed_config_ref",
        }
        if not required_policy_fields.issubset(decay_policy.model_fields_set):
            raise ValueError("advisory_memory_profile_decay_policy_not_explicit")
        _require_matching_lesson_registry_root(lesson_registry, declared_root)
        policy_snapshot = json.dumps(
            decay_policy.model_dump(mode="json"),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )

        object.__setattr__(self, "scope", scope)
        object.__setattr__(self, "purpose", purpose)
        object.__setattr__(self, "retention_rule_id", retention_rule_id)
        object.__setattr__(self, "retention_rule_version", retention_rule_version)
        object.__setattr__(self, "lesson_registry_root", declared_root)
        object.__setattr__(self, "_decay_policy_json", policy_snapshot)
        object.__setattr__(self, "_lesson_registry", lesson_registry)

    @property
    def decay_policy(self) -> BalancedMemoryDecayPolicy:
        """Return a fresh validated copy of the immutable selected policy."""
        from polisyos.scientist import BalancedMemoryDecayPolicy

        return BalancedMemoryDecayPolicy.model_validate(json.loads(self._decay_policy_json))

    @property
    def lesson_registry(self) -> LessonRegistry:
        """Return the configured registry only while its owner root remains exact."""
        _require_matching_lesson_registry_root(self._lesson_registry, self.lesson_registry_root)
        return self._lesson_registry


@dataclass(frozen=True, slots=True)
class ControlRegistryProviders:
    """Bundle registry dependencies so runtime control paths avoid singleton lookups."""

    connectors: ConnectorRegistryLike
    source_profiles: SourceProfileRegistryLike
    binding_profiles: BindingProfileRegistryLike
    model_profiles: ModelProfileRegistryLike
    gy_catalog_graph: Any | None = None
    capability_discovery_providers: tuple[CapabilityDiscoveryProvider, ...] = ()
    capability_live_operation_registry: CapabilityLiveOperationRegistry | None = None
    capability_conformance_verifier: CapabilityConformanceVerifier | None = None
    catalog_run_profile: CatalogRunProfile | None = None
    catalog_source_selection: CatalogServingSourceSelection | None = None
    source_progress_readers: tuple[FiniteSourceProgressReader, ...] = ()
    decision_monitoring_source_dispatcher: DecisionMonitoringSourceDispatcher | None = None
    framing_live_profiles: tuple[FramingLiveProfile, ...] = ()
    capability_resolver: CapabilityResolverPort | None = None
    candidate_unpriced_policy_bindings: tuple[CandidateUnpricedPolicyBinding, ...] = ()
    candidate_unpriced_policy_templates: tuple[CandidateUnpricedExperimentPolicyTemplate, ...] = ()
    advisory_memory_profiles: tuple[AdvisoryMemoryRetentionProfile, ...] = ()
    metric_registry: MetricRegistry | None = None

    def __post_init__(self) -> None:
        """Validate explicitly configured owners and catalog scope without defaults."""
        _validate_capability_resolver(self.capability_resolver)
        _validate_catalog_run_profile(self.catalog_run_profile)
        _validate_catalog_source_selection(self.catalog_source_selection)
        _validate_candidate_unpriced_policy_bindings(self.candidate_unpriced_policy_bindings)
        _validate_candidate_unpriced_policy_templates(self.candidate_unpriced_policy_templates)
        _validate_advisory_memory_profiles(self.advisory_memory_profiles)
        _validate_metric_registry(self.metric_registry)
        if self.decision_monitoring_source_dispatcher is not None and not callable(
            getattr(self.decision_monitoring_source_dispatcher, "dispatch", None)
        ):
            raise ValueError("decision_monitoring_source_dispatcher_invalid")
        if self.catalog_source_selection is not None:
            profile = self.catalog_source_selection.catalog_run_profile
            if self.catalog_run_profile not in (None, profile):
                raise ValueError("catalog_source_selection_profile_mismatch")
            if self.catalog_run_profile is None:
                object.__setattr__(self, "catalog_run_profile", profile)

    def advisory_memory_profile_for(
        self,
        scope: TenantContext,
    ) -> AdvisoryMemoryRetentionProfile | None:
        """Return only the profile owned by the exact tenant/cell pair."""
        if type(scope) is not TenantContext or not scope.cell_id:
            return None
        selected = next(
            (profile for profile in self.advisory_memory_profiles if profile.scope == scope),
            None,
        )
        if selected is None:
            return None
        try:
            selected_root = selected.lesson_registry_root.resolve(strict=True)
            selected_registry = selected.lesson_registry
            if selected_registry.root.resolve(strict=True) != selected_root:
                return None
            for profile in self.advisory_memory_profiles:
                if profile is selected:
                    continue
                profile_root = profile.lesson_registry_root.resolve(strict=True)
                if profile_root == selected_root:
                    return None
                configured_registry = profile.lesson_registry
                if configured_registry.root.resolve(strict=True) != profile_root:
                    return None
        except (OSError, RuntimeError, ValueError):
            return None
        return selected


ConnectorRegistryFactory = Callable[[], ConnectorRegistryLike]
SourceProfileRegistryFactory = Callable[[], SourceProfileRegistryLike]
BindingProfileRegistryFactory = Callable[[], BindingProfileRegistryLike]
ModelProfileRegistryFactory = Callable[[], ModelProfileRegistryLike]
GyCatalogGraphFactory = Callable[[], Any]


def resolve_control_registry_providers(
    *,
    connectors: ConnectorRegistryLike | None = None,
    source_profiles: SourceProfileRegistryLike | None = None,
    binding_profiles: BindingProfileRegistryLike | None = None,
    model_profiles: ModelProfileRegistryLike | None = None,
    gy_catalog_graph: Any | None = None,
    capability_discovery_providers: tuple[CapabilityDiscoveryProvider, ...] = (),
    capability_live_operation_registry: CapabilityLiveOperationRegistry | None = None,
    capability_conformance_verifier: CapabilityConformanceVerifier | None = None,
    catalog_run_profile: CatalogRunProfile | None = None,
    catalog_source_selection: CatalogServingSourceSelection | None = None,
    source_progress_readers: tuple[FiniteSourceProgressReader, ...] = (),
    decision_monitoring_source_dispatcher: DecisionMonitoringSourceDispatcher | None = None,
    framing_live_profiles: tuple[FramingLiveProfile, ...] = (),
    capability_resolver: CapabilityResolverPort | None = None,
    candidate_unpriced_policy_bindings: tuple[CandidateUnpricedPolicyBinding, ...] = (),
    candidate_unpriced_policy_templates: tuple[CandidateUnpricedExperimentPolicyTemplate, ...] = (),
    advisory_memory_profiles: tuple[AdvisoryMemoryRetentionProfile, ...] = (),
    metric_registry: MetricRegistry | None = None,
    connectors_factory: ConnectorRegistryFactory | None = None,
    source_profiles_factory: SourceProfileRegistryFactory | None = None,
    binding_profiles_factory: BindingProfileRegistryFactory | None = None,
    model_profiles_factory: ModelProfileRegistryFactory | None = None,
    gy_catalog_graph_factory: GyCatalogGraphFactory | None = None,
) -> ControlRegistryProviders:
    """Resolve runtime control registries once at the bootstrap boundary."""
    _validate_catalog_run_profile(catalog_run_profile)
    _validate_catalog_source_selection(catalog_source_selection)
    if catalog_source_selection is not None:
        selected_profile = catalog_source_selection.catalog_run_profile
        if catalog_run_profile not in (None, selected_profile):
            raise ValueError("catalog_source_selection_profile_mismatch")
        if catalog_run_profile is None:
            catalog_run_profile = selected_profile

    registry_factory_overridden = any(
        factory is not None
        for factory in (
            connectors_factory,
            source_profiles_factory,
            binding_profiles_factory,
            model_profiles_factory,
        )
    )
    if connectors is None:
        connectors = (
            connectors_factory() if connectors_factory is not None else _default_connectors()
        )
    if source_profiles is None:
        source_profiles = (
            source_profiles_factory()
            if source_profiles_factory is not None
            else _default_source_profiles()
        )
    if binding_profiles is None:
        binding_profiles = (
            binding_profiles_factory()
            if binding_profiles_factory is not None
            else _default_binding_profiles()
        )
    if model_profiles is None:
        model_profiles = (
            model_profiles_factory()
            if model_profiles_factory is not None
            else _default_model_profiles()
        )
    if gy_catalog_graph is None:
        if gy_catalog_graph_factory is not None:
            gy_catalog_graph = gy_catalog_graph_factory()
        elif not registry_factory_overridden:
            gy_catalog_graph = _default_gy_catalog_graph()
    resolved_discovery_providers = capability_discovery_providers
    if not registry_factory_overridden:
        if not any(provider.resource_kind == "case" for provider in resolved_discovery_providers):
            from polisyos.runtime.quality.capability_discovery import (
                GlobalCaseIndexCapabilityDiscoveryProvider,
            )

            resolved_discovery_providers = (
                *resolved_discovery_providers,
                GlobalCaseIndexCapabilityDiscoveryProvider(),
            )
        if not any(
            provider.resource_kind == "legal_norm" for provider in resolved_discovery_providers
        ):
            from polisyos.runtime.quality.capability_discovery import (
                LexCandidateCapabilityDiscoveryProvider,
                load_default_capability_index_release,
            )

            resolved_discovery_providers = (
                *resolved_discovery_providers,
                LexCandidateCapabilityDiscoveryProvider(
                    capability_index_loader=load_default_capability_index_release,
                ),
            )
        if not any(provider.resource_kind == "method" for provider in resolved_discovery_providers):
            resolved_discovery_providers = (
                *resolved_discovery_providers,
                _default_causal_method_capability_discovery_provider(),
            )
        if not any(provider.resource_kind == "agent" for provider in resolved_discovery_providers):
            resolved_discovery_providers = (
                *resolved_discovery_providers,
                _default_scientist_capability_discovery_provider(),
            )
        if not any(provider.resource_kind == "source" for provider in resolved_discovery_providers):
            resolved_discovery_providers = (
                *resolved_discovery_providers,
                _default_source_capability_discovery_provider(
                    connectors=connectors,
                    source_profiles=source_profiles,
                ),
            )
    return ControlRegistryProviders(
        connectors=connectors,
        source_profiles=source_profiles,
        binding_profiles=binding_profiles,
        model_profiles=model_profiles,
        gy_catalog_graph=gy_catalog_graph,
        capability_discovery_providers=resolved_discovery_providers,
        capability_live_operation_registry=capability_live_operation_registry,
        capability_conformance_verifier=capability_conformance_verifier,
        catalog_run_profile=catalog_run_profile,
        catalog_source_selection=catalog_source_selection,
        source_progress_readers=source_progress_readers,
        decision_monitoring_source_dispatcher=decision_monitoring_source_dispatcher,
        framing_live_profiles=framing_live_profiles,
        capability_resolver=capability_resolver,
        candidate_unpriced_policy_bindings=candidate_unpriced_policy_bindings,
        candidate_unpriced_policy_templates=candidate_unpriced_policy_templates,
        advisory_memory_profiles=advisory_memory_profiles,
        metric_registry=metric_registry,
    )


def _validate_metric_registry(registry: object) -> None:
    """Accept only the canonical typed metric vocabulary from the host."""
    if registry is None:
        return
    from polisyos.ir.kernel import MetricRegistry

    if type(registry) is not MetricRegistry:
        raise ValueError("control_metric_registry_untyped")


def _validate_candidate_unpriced_policy_bindings(bindings: object) -> None:
    """Keep candidate research policy explicit, scoped and empty by default."""
    if type(bindings) is not tuple:
        raise ValueError("candidate_unpriced_policy_bindings_untyped")
    if not bindings:
        return
    from polisyos.runtime.quality.acquisition_unpriced_candidate_policy import (
        CandidateUnpricedPolicyBinding,
    )

    if any(type(binding) is not CandidateUnpricedPolicyBinding for binding in bindings):
        raise ValueError("candidate_unpriced_policy_bindings_untyped")
    scopes = tuple(binding.scope.model_dump_json() for binding in bindings)
    if len(scopes) != len(set(scopes)):
        raise ValueError("candidate_unpriced_policy_scope_ambiguous")


def _validate_candidate_unpriced_policy_templates(templates: object) -> None:
    """Accept only explicit, non-overlapping server experiment templates."""
    if type(templates) is not tuple:
        raise ValueError("candidate_unpriced_policy_templates_untyped")
    if not templates:
        return
    from polisyos.runtime.quality.acquisition_unpriced_candidate_policy import (
        CandidateUnpricedExperimentPolicyTemplate,
    )

    if any(type(item) is not CandidateUnpricedExperimentPolicyTemplate for item in templates):
        raise ValueError("candidate_unpriced_policy_templates_untyped")
    keys = tuple(
        (item.tenant_id, item.cell_id, item.authority_entry_id, item.attempt_id)
        for item in templates
    )
    if len(set(keys)) != len(keys):
        raise ValueError("candidate_unpriced_policy_template_scope_ambiguous")


def _validate_advisory_memory_profiles(profiles: object) -> None:
    """Require exact, isolated server profiles with no implicit tenant fallback."""
    if type(profiles) is not tuple:
        raise ValueError("advisory_memory_profiles_untyped")
    if any(type(profile) is not AdvisoryMemoryRetentionProfile for profile in profiles):
        raise ValueError("advisory_memory_profiles_untyped")
    scopes = tuple((profile.scope.tenant_id, profile.scope.cell_id) for profile in profiles)
    if len(scopes) != len(set(scopes)):
        raise ValueError("advisory_memory_profile_scope_ambiguous")
    roots = tuple(profile.lesson_registry_root for profile in profiles)
    if len(roots) != len(set(roots)):
        raise ValueError("advisory_memory_profile_registry_root_scope_ambiguous")


def _require_matching_lesson_registry_root(registry: object, expected_root: Path) -> None:
    """Reject a missing or differently rooted LessonRegistry owner."""
    from polisyos.scientist import LessonRegistry

    if type(registry) is not LessonRegistry:
        raise ValueError("advisory_memory_profile_lesson_registry_invalid")
    actual_root = getattr(registry, "root", None)
    if not isinstance(actual_root, Path):
        raise ValueError("advisory_memory_profile_registry_root_unavailable")
    try:
        canonical_root = actual_root.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("advisory_memory_profile_registry_root_unavailable") from exc
    if not canonical_root.is_dir():
        raise ValueError("advisory_memory_profile_registry_root_unavailable")
    if canonical_root != expected_root:
        raise ValueError("advisory_memory_profile_registry_root_mismatch")


def _validate_capability_resolver(resolver: object | None) -> None:
    """Accept only an explicit resolver port, without selecting a source root."""
    if resolver is None:
        return
    from polisyos.core.artifacts import matches_runtime_protocol
    from polisyos.core.contracts import CapabilityResolverPort

    if not matches_runtime_protocol(resolver, CapabilityResolverPort):
        raise ValueError("capability_resolver_port_invalid")


def _validate_catalog_source_selection(selection: object | None) -> None:
    """Reject selectors that are not the immutable runtime type."""
    if selection is None:
        return
    from polisyos.runtime.quality.substrate_registry import (
        CatalogServingSourceSelection,
    )

    if type(selection) is not CatalogServingSourceSelection:
        raise ValueError("catalog_source_selection_invalid")


def _validate_catalog_run_profile(profile: object | None) -> None:
    """Reject malformed configured profiles without selecting a fallback."""
    if profile is None:
        return
    if not isinstance(profile, str):
        raise ValueError("catalog_run_profile_invalid")
    from polisyos.data_forge.read_api.catalog import validate_catalog_run_profile

    validate_catalog_run_profile(profile)


def _default_connectors() -> ConnectorRegistryLike:
    from polisyos.fabric.connectors.registry import ConnectorRegistry

    return cast("ConnectorRegistryLike", ConnectorRegistry.get_instance())


def _default_source_profiles() -> SourceProfileRegistryLike:
    from polisyos.fabric.connectors.profiles import SourceProfileRegistry

    return cast("SourceProfileRegistryLike", SourceProfileRegistry.get_instance())


def _default_binding_profiles() -> BindingProfileRegistryLike:
    from polisyos.fabric.connectors.bindings import BindingProfileRegistry

    return cast("BindingProfileRegistryLike", BindingProfileRegistry.get_instance())


def _default_model_profiles() -> ModelProfileRegistryLike:
    from polisyos.scientist.orchestration.llm.profiles import ModelProfileRegistry

    return cast("ModelProfileRegistryLike", ModelProfileRegistry.get_instance())


def _default_gy_catalog_graph() -> Any:
    from polisyos.data_forge.read_api.catalog import build_slice0_fixture_catalog_graph

    return build_slice0_fixture_catalog_graph()


def _default_scientist_capability_discovery_provider() -> CapabilityDiscoveryProvider:
    """Install the lazy Scientist owner without executing either registry factory."""
    from polisyos.runtime.quality.capability_discovery import (
        ScientistRegistryCapabilityDiscoveryProvider,
    )

    return ScientistRegistryCapabilityDiscoveryProvider(
        node_registry_factory=_default_scientist_node_registry,
        tool_registry_factory=_default_scientist_tool_registry,
        recall_measured=False,
    )


def _default_causal_method_capability_discovery_provider() -> CapabilityDiscoveryProvider:
    """Install the persisted release-index bridge without compiling on a request."""
    from polisyos.runtime.quality.capability_discovery import (
        CapabilityIndexCapabilityDiscoveryProvider,
        load_default_capability_index_release,
    )

    return CapabilityIndexCapabilityDiscoveryProvider(
        resource_kind="method",
        capability_index_loader=load_default_capability_index_release,
    )


def _default_source_capability_discovery_provider(
    *,
    connectors: ConnectorRegistryLike,
    source_profiles: SourceProfileRegistryLike,
) -> CapabilityDiscoveryProvider:
    """Install the lazy, paired connector/source-profile snapshot producer."""
    from polisyos.runtime.quality.capability_discovery import (
        ConnectorSourceProfileSnapshotProducer,
    )

    return ConnectorSourceProfileSnapshotProducer(
        connectors=connectors,
        source_profiles=source_profiles,
    )


def _default_scientist_node_registry() -> object:
    """Discover the public NodeRegistry only on the first agent query."""
    from polisyos.scientist import discover_scientist_nodes

    registry, report = discover_scientist_nodes(include_dev_scan=False)
    reasons = tuple(
        f"scientist_node_registry_discovery_error:{message}"
        for message in (*report.discovery_errors, *report.errors)
    )
    return registry, reasons


def _default_scientist_tool_registry() -> object:
    """Build the public ToolRegistry only on the first agent query."""
    from polisyos.scientist import (
        KnowledgeToolkit,
        build_knowledge_tool_registry,
    )

    return build_knowledge_tool_registry(KnowledgeToolkit())


__all__ = [
    "AdvisoryMemoryRetentionProfile",
    "BindingProfileRegistryLike",
    "ConnectorRegistryLike",
    "ControlRegistryProviders",
    "GyCatalogGraphFactory",
    "ModelProfileRegistryLike",
    "SourceProfileRegistryLike",
    "resolve_control_registry_providers",
]
