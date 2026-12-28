"""Expose the stable Foundry compile/execute entrypoints behind lazy imports.

`polisyos.foundry` is the user-facing facade for turning Trinity bundles into
`ExecPlan` artifacts and replaying those plans against bound `GlobalState`
snapshots. Exports stay lazy so CLI/docs imports do not eagerly load JAX,
solver, or optional catalog backends unless `compile()` or `execute()` is
actually called.

The stable public surface of this package is intentionally narrow.  Alongside
compile/execute and W7 method selection, it exposes three generic text-embedding
surfaces plus the Foundry-owned N8 dependency-authority request, its
negative-only result union, and the two catalog boundaries that resolve that
authority before reading candidate runtime posture.
Candidate method route constraints and their input-contract relation predicate
also cross this stable facade; their implementation stays with method selection.
Registered scalar and per-agent Boolean model-state bindings cross this facade
as host-side operations; selected layout and presence checks remain owned by
the model-state slot implementation.
Legal subject recognition exposes independently addressed source comparisons;
these candidate results do not confer legal authority.
"""

from __future__ import annotations

import importlib
import sys
import threading
import types
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from polisyos.foundry.contracts.specs import validate_mechanism_params
    from polisyos.foundry.methods.backends.protocol import (
        EmbedderProtocol,
        SentenceTransformerEmbedder,
        TFIDFEmbedder,
    )
    from polisyos.foundry.methods.selection import (
        InputContractMethodSelection,
        MethodRouteConstraint,
        method_accepts_input_contract,
        select_method_for_input_contract,
    )
    from polisyos.foundry.model_state_slots import (
        BoundModelState,
        ModelScalarStateAccessError,
        ModelStateCapacityAdmission,
        bind_model_agent_boolean_state,
        bind_model_state,
        load_model_agent_boolean_state_seed,
        read_model_agent_boolean_state_slot,
        read_model_scalar_state_slot,
        resolve_model_state_capacity,
        seed_model_agent_boolean_state,
        write_model_scalar_state_slot,
    )
    from polisyos.foundry.validation.legal_correspondence import (
        LegalCorrespondenceRequest,
        LegalCorrespondenceResult,
        LegalSubjectAnnotationSource,
        LegalSubjectIdentity,
        LegalSubjectMembership,
        LegalSubjectMembershipSource,
        bind_legal_subject_annotations,
        persist_legal_correspondence_result,
        persist_legal_subject_annotations,
        persist_legal_subject_membership_source,
        produce_legal_subject_spine,
        read_legal_correspondence_result,
        recognize_legal_correspondence,
    )
    from polisyos.foundry.welfare.social_weight_provenance import (
        SOCIAL_WEIGHT_PROVENANCE_SCHEMA_VERSION,
        SocialWeightProvenance,
        assert_social_weight_provenance_usable_for_value_choice,
    )

__all__ = [
    "DependencyProfileResolutionFailure",
    "EmbedderProtocol",
    "BoundModelState",
    "ModelStateCapacityAdmission",
    "LegalCorrespondenceRequest",
    "LegalCorrespondenceResult",
    "LegalSubjectAnnotationSource",
    "LegalSubjectIdentity",
    "LegalSubjectMembership",
    "LegalSubjectMembershipSource",
    "MethodCatalogDependencyAuthorityRequest",
    "MethodRouteConstraint",
    "ModelScalarStateAccessError",
    "InputContractMethodSelection",
    "SOCIAL_WEIGHT_PROVENANCE_SCHEMA_VERSION",
    "select_method_for_input_contract",
    "SentenceTransformerEmbedder",
    "SocialWeightProvenance",
    "TFIDFEmbedder",
    "bind_legal_subject_annotations",
    "bind_model_agent_boolean_state",
    "assert_social_weight_provenance_usable_for_value_choice",
    "build_method_catalog_provenance_manifest",
    "build_method_catalog_runtime_identity",
    "bind_model_state",
    "causal_worker_execution_context",
    "compile",
    "compile_program",
    "execute",
    "load_model_agent_boolean_state_seed",
    "method_accepts_input_contract",
    "persist_legal_correspondence_result",
    "persist_legal_subject_annotations",
    "persist_legal_subject_membership_source",
    "produce_legal_subject_spine",
    "read_legal_correspondence_result",
    "read_model_agent_boolean_state_slot",
    "read_model_scalar_state_slot",
    "resolve_model_state_capacity",
    "recognize_legal_correspondence",
    "seed_model_agent_boolean_state",
    "select_method_candidates_for_requirements",
    "validate_mechanism_params",
    "validate_source_bound_causal_estimator_interval",
    "validate_source_bound_causal_worker_response",
    "validate_source_bound_gcm_spec",
    "write_model_scalar_state_slot",
]

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "BoundModelState": ("polisyos.foundry.model_state_slots", "BoundModelState"),
    "ModelStateCapacityAdmission": (
        "polisyos.foundry.model_state_slots",
        "ModelStateCapacityAdmission",
    ),
    "ModelScalarStateAccessError": (
        "polisyos.foundry.model_state_slots",
        "ModelScalarStateAccessError",
    ),
    "bind_model_agent_boolean_state": (
        "polisyos.foundry.model_state_slots",
        "bind_model_agent_boolean_state",
    ),
    "bind_model_state": ("polisyos.foundry.model_state_slots", "bind_model_state"),
    "load_model_agent_boolean_state_seed": (
        "polisyos.foundry.model_state_slots",
        "load_model_agent_boolean_state_seed",
    ),
    "read_model_agent_boolean_state_slot": (
        "polisyos.foundry.model_state_slots",
        "read_model_agent_boolean_state_slot",
    ),
    "read_model_scalar_state_slot": (
        "polisyos.foundry.model_state_slots",
        "read_model_scalar_state_slot",
    ),
    "resolve_model_state_capacity": (
        "polisyos.foundry.model_state_slots",
        "resolve_model_state_capacity",
    ),
    "seed_model_agent_boolean_state": (
        "polisyos.foundry.model_state_slots",
        "seed_model_agent_boolean_state",
    ),
    "write_model_scalar_state_slot": (
        "polisyos.foundry.model_state_slots",
        "write_model_scalar_state_slot",
    ),
    "SOCIAL_WEIGHT_PROVENANCE_SCHEMA_VERSION": (
        "polisyos.foundry.welfare.social_weight_provenance",
        "SOCIAL_WEIGHT_PROVENANCE_SCHEMA_VERSION",
    ),
    "SocialWeightProvenance": (
        "polisyos.foundry.welfare.social_weight_provenance",
        "SocialWeightProvenance",
    ),
    "assert_social_weight_provenance_usable_for_value_choice": (
        "polisyos.foundry.welfare.social_weight_provenance",
        "assert_social_weight_provenance_usable_for_value_choice",
    ),
    "causal_worker_execution_context": (
        "polisyos.foundry.methods.catalog.causal._dowhy_worker",
        "worker_execution_context",
    ),
    "validate_source_bound_causal_estimator_interval": (
        "polisyos.foundry.methods.catalog.causal.gcm_query",
        "validate_persisted_estimator_interval",
    ),
    "validate_source_bound_causal_worker_response": (
        "polisyos.foundry.methods.catalog.causal._dowhy_worker",
        "validate_persisted_worker_response",
    ),
    "validate_source_bound_gcm_spec": (
        "polisyos.foundry.methods.catalog.causal.gcm_fit",
        "validate_persisted_gcm_spec",
    ),
    "InputContractMethodSelection": (
        "polisyos.foundry.methods.selection",
        "InputContractMethodSelection",
    ),
    "select_method_for_input_contract": (
        "polisyos.foundry.methods.selection",
        "select_method_for_input_contract",
    ),
    "DependencyProfileResolutionFailure": (
        "polisyos.foundry.methods.catalog.dependency_authority",
        "DependencyProfileResolutionFailure",
    ),
    "EmbedderProtocol": (
        "polisyos.foundry.methods.backends.protocol",
        "EmbedderProtocol",
    ),
    "LegalCorrespondenceRequest": (
        "polisyos.foundry.validation.legal_correspondence",
        "LegalCorrespondenceRequest",
    ),
    "LegalCorrespondenceResult": (
        "polisyos.foundry.validation.legal_correspondence",
        "LegalCorrespondenceResult",
    ),
    "LegalSubjectAnnotationSource": (
        "polisyos.foundry.validation.legal_correspondence",
        "LegalSubjectAnnotationSource",
    ),
    "LegalSubjectIdentity": (
        "polisyos.foundry.validation.legal_correspondence",
        "LegalSubjectIdentity",
    ),
    "LegalSubjectMembership": (
        "polisyos.foundry.validation.legal_correspondence",
        "LegalSubjectMembership",
    ),
    "LegalSubjectMembershipSource": (
        "polisyos.foundry.validation.legal_correspondence",
        "LegalSubjectMembershipSource",
    ),
    "MethodCatalogDependencyAuthorityRequest": (
        "polisyos.foundry.methods.catalog.dependency_authority",
        "MethodCatalogDependencyAuthorityRequest",
    ),
    "MethodRouteConstraint": (
        "polisyos.foundry.methods.selection",
        "MethodRouteConstraint",
    ),
    "SentenceTransformerEmbedder": (
        "polisyos.foundry.methods.backends.protocol",
        "SentenceTransformerEmbedder",
    ),
    "TFIDFEmbedder": (
        "polisyos.foundry.methods.backends.protocol",
        "TFIDFEmbedder",
    ),
    "bind_legal_subject_annotations": (
        "polisyos.foundry.validation.legal_correspondence",
        "bind_legal_subject_annotations",
    ),
    "build_method_catalog_provenance_manifest": (
        "polisyos.foundry.methods.catalog.snapshot",
        "build_method_catalog_provenance_manifest",
    ),
    "build_method_catalog_runtime_identity": (
        "polisyos.foundry.methods.catalog.snapshot",
        "build_method_catalog_runtime_identity",
    ),
    "compile": ("polisyos.foundry.api", "compile"),
    "compile_program": ("polisyos.foundry.api", "compile_program"),
    "execute": ("polisyos.foundry.api", "execute"),
    "method_accepts_input_contract": (
        "polisyos.foundry.methods.selection",
        "method_accepts_input_contract",
    ),
    "persist_legal_correspondence_result": (
        "polisyos.foundry.validation.legal_correspondence",
        "persist_legal_correspondence_result",
    ),
    "persist_legal_subject_annotations": (
        "polisyos.foundry.validation.legal_correspondence",
        "persist_legal_subject_annotations",
    ),
    "persist_legal_subject_membership_source": (
        "polisyos.foundry.validation.legal_correspondence",
        "persist_legal_subject_membership_source",
    ),
    "produce_legal_subject_spine": (
        "polisyos.foundry.validation.legal_correspondence",
        "produce_legal_subject_spine",
    ),
    "read_legal_correspondence_result": (
        "polisyos.foundry.validation.legal_correspondence",
        "read_legal_correspondence_result",
    ),
    "recognize_legal_correspondence": (
        "polisyos.foundry.validation.legal_correspondence",
        "recognize_legal_correspondence",
    ),
    "select_method_candidates_for_requirements": (
        "polisyos.foundry.methods.selection",
        "select_method_candidates_for_requirements",
    ),
    "validate_mechanism_params": (
        "polisyos.foundry.contracts.specs",
        "validate_mechanism_params",
    ),
}
_RESOLVED_EXPORTS: dict[str, object] = {}
# An exported module can import another export from this same facade.
_RESOLVE_LOCK = threading.RLock()


def _resolve_lazy_export(name: str) -> object:
    """Resolve and memoize one stable facade export."""
    with _RESOLVE_LOCK:
        cached = _RESOLVED_EXPORTS.get(name)
        if cached is not None:
            return cached
        module_name, attr_name = _LAZY_IMPORTS[name]
        module = importlib.import_module(module_name)
        value = getattr(module, attr_name)
        _RESOLVED_EXPORTS[name] = value
        return value


def __getattr__(name: str) -> object:
    """Resolve a lazy public export on first access.

    Args:
        name: Export name requested from the package facade.

    Returns:
        The resolved function object, memoized in module globals.

    Raises:
        AttributeError: If `name` is neither part of the stable Foundry facade
            nor a real Foundry submodule.
    """
    if name in _LAZY_IMPORTS:
        return _resolve_lazy_export(name)

    module_name = f"{__name__}.{name}"
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name == module_name:
            raise AttributeError(f"module 'polisyos.foundry' has no attribute '{name}'") from None
        raise
    globals()[name] = module
    return module


def __dir__() -> list[str]:
    """Return eager globals plus lazy facade exports for interactive discovery."""
    return sorted(list(globals().keys()) + list(_LAZY_IMPORTS.keys()))


class _FoundryFacadeModule(types.ModuleType):
    """
    Keep package-level exports stable even when submodule imports shadow names.

    The facade no longer mutates root module globals on first access; instead
    it resolves through a locked side cache and only intercepts attribute reads
    when a lazy export name has been shadowed by a submodule object.
    """

    def __getattribute__(self, name: str) -> object:
        lazy_imports = types.ModuleType.__getattribute__(self, "_LAZY_IMPORTS")
        if name in lazy_imports:
            module_dict = types.ModuleType.__getattribute__(self, "__dict__")
            current = module_dict.get(name)
            if current is None:
                return _resolve_lazy_export(name)
        return types.ModuleType.__getattribute__(self, name)


sys.modules[__name__].__class__ = _FoundryFacadeModule
