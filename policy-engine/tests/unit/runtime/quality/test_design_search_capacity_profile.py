"""Exercise versioned N6 admission with an owner-selected program budget."""

from __future__ import annotations

import json

import pytest

from polisyos.core.artifacts import ArtifactRef, CoreJsonReadLimits
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.contracts import VariableRepresentationRef
from polisyos.runtime.quality.candidate_mechanism_growth import (
    CandidateMechanismExpansionProfile,
    candidate_mechanism_expansion_scope,
)
from polisyos.runtime.quality.design_search_portfolio import (
    DesignSearchMetric,
    DesignSearchProgram,
    DesignSearchRequest,
    ExpandedDesignSearchRequest,
    _ExactPortfolioRecord,
    _ExpandedPortfolioRecord,
    _PortfolioRecord,
)
from polisyos.scientist.methods.search.measured_decision import MeasuredDecisionResultRef
from polisyos.scientist.policy_design import (
    FiniteProgramAxis,
    FiniteProgramBudget,
    FiniteProgramRun,
)


def _ref(label: str, kind: str) -> ArtifactRef:
    return ArtifactRef(
        artifact_id="sha256:" + label * 64,
        kind=kind,
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "f" * 64,
    )


def _profile(maximum: int = 513, *, version: str = "1") -> CandidateMechanismExpansionProfile:
    return CandidateMechanismExpansionProfile(
        profile_id="test_owner",
        version=version,
        max_grammar_refs=513,
        max_program_selection_refs=0,
        max_composition_depth=1,
        max_base_inputs=513,
        max_base_candidates=513,
        max_registry_candidates=513,
        max_registry_exclusions=513,
        max_n6_programs=maximum,
        max_parameter_combinations=1,
        max_grammar_bytes=1_000_000,
        max_grammar_depth=100,
        max_grammar_elements=100_000,
        max_grammar_manifest_bytes=1_000_000,
        max_page_sequences=1,
        max_replay_sequences=1,
        max_replay_pages=1,
        max_denominator_bits=64,
        max_page_bytes=1_000_000,
    )


_LIMITS = CoreJsonReadLimits(
    max_bytes=1_000_000, max_depth=100, max_elements=100_000, max_manifest_bytes=1_000_000
)


def _payload(count: int) -> dict[str, object]:
    world = _ref("3", "runtime.world")
    return {
        "registry_ref": _ref("1", "runtime.candidate_registry"),
        "world_ref": world,
        "decision_ref": MeasuredDecisionResultRef.model_validate(
            _ref("2", "scientist.measured_decision_result").model_dump()
        ),
        "model_worlds": {"selected": world},
        "axes": (FiniteProgramAxis(metric_id="m", unit="ratio", direction="maximize"),),
        "metrics": (
            DesignSearchMetric(
                metric_id="m",
                definition_ref=VariableRepresentationRef.model_validate(
                    _ref("4", "catalog.variable_representation").model_dump()
                ),
                slot_id="s",
                slot_unit="ratio",
                population_ref="p",
            ),
        ),
        "programs": tuple(
            DesignSearchProgram(candidate_id=f"candidate_{index}", compile_reports={})
            for index in range(count)
        ),
        "budget": FiniteProgramBudget(joint_trials=1, work_units=1),
    }


def test_expanded_request_and_record_require_exact_live_profile() -> None:
    payload = _payload(513)
    with pytest.raises(ValueError):
        DesignSearchRequest.model_validate(payload)
    with pytest.raises(ValueError, match="owner_scope_required"):
        ExpandedDesignSearchRequest.model_validate(payload)
    with (
        candidate_mechanism_expansion_scope(_profile(512), _LIMITS),
        pytest.raises(ValueError, match="selected_program_capacity_exceeded"),
    ):
        ExpandedDesignSearchRequest.model_validate(payload)
    profile = _profile()
    with candidate_mechanism_expansion_scope(profile, _LIMITS):
        selected = ExpandedDesignSearchRequest.model_validate(payload)
        run = FiniteProgramRun(
            strategy="coverage_reserved",
            budget=selected.budget,
            cheap_order=(),
            scheduled=(),
            trials=(),
            stopping_reason="test",
            elapsed_ns=0,
            native_stage_a=0,
            native_stage_b=0,
        )
        record = _PortfolioRecord(
            rule_version="policyos.runtime.design_search_portfolio.v3",
            request=selected,
            run=run,
            work_profile=profile,
            work_profile_provenance="consumer_asserted",
        )
        canon = CanonSpec(forbid_floats=False, exclude_none=False)
        raw = to_canonical_bytes(record.model_dump(mode="json"), canon)
        wire = json.loads(raw)
        assert isinstance(wire["request"]["axes"], list)
        assert isinstance(wire["request"]["metrics"], list)
        assert isinstance(wire["request"]["programs"], list)
        reopened = _PortfolioRecord.model_validate_json(raw)
        assert isinstance(reopened.request, ExpandedDesignSearchRequest)
        assert len(reopened.request.programs) == 513 and reopened.work_profile == profile
        malformed = dict(wire)
        malformed_request = dict(wire["request"])
        malformed_request["axes"] = {"not": "an axis array"}
        malformed["request"] = malformed_request
        with pytest.raises(ValueError):
            _PortfolioRecord.model_validate_json(to_canonical_bytes(malformed, canon))

        exact_request = DesignSearchRequest.model_validate(_payload(1))
        exact_record = _ExactPortfolioRecord(request=exact_request, run=run)
        exact_raw = to_canonical_bytes(exact_record.model_dump(mode="json"), canon)
        exact_reopened = _ExactPortfolioRecord.model_validate_json(exact_raw)
        assert isinstance(exact_reopened.request, DesignSearchRequest)
        malformed_exact = json.loads(exact_raw)
        malformed_exact["request"]["axes"] = {"not": "an axis array"}
        with pytest.raises(ValueError):
            _ExactPortfolioRecord.model_validate_json(to_canonical_bytes(malformed_exact, canon))

        expanded_reopened = _ExpandedPortfolioRecord.model_validate_json(raw)
        assert isinstance(expanded_reopened.request, ExpandedDesignSearchRequest)
        malformed_expanded = json.loads(raw)
        malformed_expanded["request"]["axes"] = {"not": "an axis array"}
        with pytest.raises(ValueError):
            _ExpandedPortfolioRecord.model_validate_json(
                to_canonical_bytes(malformed_expanded, canon)
            )
    with pytest.raises(ValueError, match="owner_scope_required"):
        _PortfolioRecord.model_validate_json(raw)
    with (
        candidate_mechanism_expansion_scope(_profile(version="2"), _LIMITS),
        pytest.raises(ValueError, match="expanded_profile_mismatch"),
    ):
        _PortfolioRecord.model_validate_json(raw)
