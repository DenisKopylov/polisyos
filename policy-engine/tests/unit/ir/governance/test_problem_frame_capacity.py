"""Exercise governed capacity on the real problem-frame reading path."""

from __future__ import annotations

import asyncio
import json

import pytest
from pydantic import ValidationError

from polisyos.ir.governance.problem_frame import (
    ProblemFrame,
    ProblemFrameCapacity,
    problem_frame_capacity_scope,
)
from polisyos.ir.trinity.loaders import load_problem_frame, load_trinity_bundle


def _base() -> dict[str, object]:
    return {"schema_version": "1.0", "problem_id": "case", "domain": "custom"}


@pytest.mark.parametrize(
    ("collection", "count", "entry", "profile_field"),
    [
        ("objectives", 21, {"metric_id": "m", "direction": "maximize"}, "max_objectives"),
        ("kpis", 31, {"metric_id": "m", "direction": "maximize"}, "max_kpis"),
        (
            "success_criteria",
            21,
            {"kpi_id": "k0", "operator": ">=", "threshold": "1"},
            "max_success_criteria",
        ),
        ("hard_constraints", 51, {"value": 1}, "max_hard_constraints"),
        ("soft_constraints", 51, {"constraint_type": "soft", "value": 1}, "max_soft_constraints"),
        ("stakeholders", 101, {"entity_type": "agent"}, "max_stakeholders"),
    ],
)
def test_selected_capacity_applies_to_complete_collection_and_readback(
    collection: str, count: int, entry: dict[str, object], profile_field: str
) -> None:
    id_key = {
        "objectives": "objective_id",
        "kpis": "kpi_id",
        "success_criteria": "criterion_id",
        "hard_constraints": "constraint_id",
        "soft_constraints": "constraint_id",
        "stakeholders": "stakeholder_id",
    }[collection]
    data = _base()
    data[collection] = [{**entry, id_key: f"x{index}"} for index in range(count)]
    if collection == "success_criteria":
        data["kpis"] = [{"kpi_id": "k0", "metric_id": "m", "direction": "maximize"}]
    with pytest.raises(ValidationError):
        ProblemFrame.model_validate(data)

    profile = ProblemFrameCapacity(profile_id="local", version="1", **{profile_field: count})
    data.update(schema_version="1.1", capacity_profile=profile.model_dump())
    context = {"problem_frame_capacity": profile}
    frame = ProblemFrame.model_validate(data, context=context)
    assert len(getattr(frame, collection)) == count
    reopened = load_problem_frame(
        json.dumps(frame.model_dump(mode="json")),
        target_schema_version="1.1",
        validation_context=context,
    )
    assert getattr(reopened, collection) == getattr(frame, collection)
    with pytest.raises(ValidationError, match="not authorized"):
        load_problem_frame(frame, target_schema_version="1.1")

    smaller = profile.model_copy(update={profile_field: count - 1})
    with pytest.raises(ValidationError):
        ProblemFrame.model_validate(data, context={"problem_frame_capacity": smaller})


def test_frame_rejects_missing_or_duplicate_kpi_reference() -> None:
    data = _base()
    data["schema_version"] = "1.1"
    profile = ProblemFrameCapacity(profile_id="profile", version="1")
    data["capacity_profile"] = profile.model_dump()
    context = {"problem_frame_capacity": profile}
    data["kpis"] = [{"kpi_id": "k0", "metric_id": "m", "direction": "maximize"}]
    data["objectives"] = [
        {"objective_id": "o", "metric_id": "m", "direction": "maximize", "kpi_refs": ["k0"]}
    ]
    assert ProblemFrame.model_validate(data, context=context).objectives[0].kpi_refs == ["k0"]
    data["objectives"][0]["kpi_refs"] = ["k0", "k0"]
    with pytest.raises(ValidationError, match="duplicate KPI"):
        ProblemFrame.model_validate(data, context=context)
    data["objectives"][0]["kpi_refs"] = ["k_missing"]
    with pytest.raises(ValidationError, match="unknown KPI"):
        ProblemFrame.model_validate(data, context=context)


def test_legacy_missing_objective_reference_keeps_historical_replay() -> None:
    data = _base()
    data["objectives"] = [
        {"objective_id": "o", "metric_id": "m", "direction": "maximize", "kpi_refs": ["k_missing"]}
    ]
    assert ProblemFrame.model_validate(data).objectives[0].kpi_refs == ["k_missing"]
    data["schema_version"] = "1.1"
    assert ProblemFrame.model_validate(data).objectives[0].kpi_refs == ["k_missing"]


def test_historical_frame_does_not_gain_serialized_fields() -> None:
    saved = ProblemFrame.model_validate(_base()).model_dump(mode="json")
    assert "domain_identity" not in saved
    assert "capacity_profile" not in saved


def test_profiled_metadata_growth_survives_real_frame_reload_and_legacy_stays_bounded() -> None:
    profile = ProblemFrameCapacity(
        profile_id="expanded_metadata",
        version="1",
        max_narrative_chars=6000,
        max_labels=21,
        max_notes=51,
    )
    data = {
        **_base(),
        "schema_version": "1.1",
        "capacity_profile": profile.model_dump(mode="json"),
        "narrative": "n" * 5500,
        "labels": [f"label-{index}" for index in range(21)],
        "notes": [f"note-{index}" for index in range(51)],
    }
    context = {"problem_frame_capacity": profile}
    frame = ProblemFrame.model_validate(data, context=context)
    reopened = load_problem_frame(
        json.dumps(frame.model_dump(mode="json")),
        target_schema_version="1.1",
        validation_context=context,
    )
    assert reopened.narrative == data["narrative"]
    assert reopened.labels == data["labels"]
    assert reopened.notes == data["notes"]

    default_profile_dump = ProblemFrameCapacity(profile_id="legacy", version="1.0").model_dump(
        mode="json"
    )
    assert not {"max_narrative_chars", "max_labels", "max_notes"} & default_profile_dump.keys()
    with pytest.raises(ValidationError, match="labels exceeds selected capacity"):
        ProblemFrame.model_validate(
            {
                **data,
                "capacity_profile": profile.model_copy(update={"max_labels": 20}).model_dump(
                    mode="json"
                ),
            },
            context={"problem_frame_capacity": profile.model_copy(update={"max_labels": 20})},
        )
    legacy = {**_base(), "narrative": "n" * 5001}
    with pytest.raises(ValidationError, match="narrative_chars exceeds selected capacity"):
        ProblemFrame.model_validate(legacy)


def test_even_legacy_sized_explicit_profile_requires_caller_binding() -> None:
    profile = ProblemFrameCapacity(profile_id="legacy", version="1.0")
    data = {**_base(), "schema_version": "1.1", "capacity_profile": profile.model_dump()}
    with pytest.raises(ValidationError, match="not authorized"):
        ProblemFrame.model_validate(data)
    assert (
        ProblemFrame.model_validate(
            data, context={"problem_frame_capacity": profile}
        ).capacity_profile
        == profile
    )
    malformed = profile.model_copy(update={"max_objectives": True})
    with pytest.raises(ValidationError), problem_frame_capacity_scope(malformed):
        pass


def test_legacy_and_expanded_frames_can_share_context_without_expanding_legacy() -> None:
    broad = ProblemFrameCapacity(profile_id="broad", version="1", max_objectives=21)
    data = _base()
    data["objectives"] = [
        {"objective_id": f"x{i}", "metric_id": "m", "direction": "maximize"} for i in range(20)
    ]
    assert (
        len(ProblemFrame.model_validate(data, context={"problem_frame_capacity": broad}).objectives)
        == 20
    )
    data["objectives"].append({"objective_id": "x20", "metric_id": "m", "direction": "maximize"})
    with pytest.raises(ValidationError, match="exceeds selected capacity"):
        ProblemFrame.model_validate(data, context={"problem_frame_capacity": broad})
    narrow = ProblemFrameCapacity(profile_id="narrow", version="1", max_objectives=1)
    data["objectives"] = data["objectives"][:2]
    with pytest.raises(ValidationError, match="exceeds selected capacity"):
        ProblemFrame.model_validate(data, context={"problem_frame_capacity": narrow})


def test_normative_bindings_have_a_capacity_independent_of_stakeholder_count() -> None:
    small = ProblemFrameCapacity(
        profile_id="small", version="1", max_stakeholders=1, max_stakeholder_bindings=1
    )
    expanded = ProblemFrameCapacity(
        profile_id="expanded", version="1", max_stakeholders=1, max_stakeholder_bindings=2
    )
    data = {
        **_base(),
        "schema_version": "1.1",
        "capacity_profile": small.model_dump(),
        "stakeholders": [{"stakeholder_id": "s", "entity_type": "agent"}],
        "normative_frame": {
            "stakeholder_bindings": [
                {
                    "binding_id": f"b{i}",
                    "stakeholder_id": "s",
                    "channel": "simulation_metric",
                    "outcome_key": "m",
                }
                for i in range(2)
            ]
        },
    }
    with pytest.raises(ValidationError, match="stakeholder_bindings exceeds"):
        ProblemFrame.model_validate(data, context={"problem_frame_capacity": small})
    data["capacity_profile"] = expanded.model_dump()
    frame = ProblemFrame.model_validate(data, context={"problem_frame_capacity": expanded})
    assert len(frame.stakeholders) == 1
    assert (
        frame.normative_frame is not None and len(frame.normative_frame.stakeholder_bindings) == 2
    )


def test_scoped_capacity_is_inherited_but_cannot_be_expanded() -> None:
    outer = ProblemFrameCapacity(profile_id="outer", version="1", max_objectives=21)
    inner = ProblemFrameCapacity(profile_id="inner", version="1", max_objectives=20)
    expansion = ProblemFrameCapacity(profile_id="too_large", version="1", max_objectives=22)
    payload = {**_base(), "schema_version": "1.1", "capacity_profile": outer.model_dump()}
    with problem_frame_capacity_scope(outer):
        assert ProblemFrame.model_validate(payload).capacity_profile == outer
        with (
            pytest.raises(ValueError, match="cannot expand"),
            problem_frame_capacity_scope(expansion),
        ):
            pass
        with (
            problem_frame_capacity_scope(inner),
            pytest.raises(ValidationError, match="cannot expand"),
        ):
            ProblemFrame.model_validate(payload, context={"problem_frame_capacity": outer})
        assert ProblemFrame.model_validate(payload).capacity_profile == outer
    with pytest.raises(ValidationError, match="not authorized"):
        ProblemFrame.model_validate(payload)


def test_async_sibling_does_not_keep_expired_parent_capacity() -> None:
    profile = ProblemFrameCapacity(profile_id="outer", version="1", max_objectives=21)
    payload = {**_base(), "schema_version": "1.1", "capacity_profile": profile.model_dump()}

    async def run() -> None:
        release = asyncio.Event()

        async def later() -> None:
            await release.wait()
            with pytest.raises(ValidationError, match="scope expired"):
                ProblemFrame.model_validate(payload)
            with pytest.raises(ValidationError, match="scope expired"):
                ProblemFrame.model_validate(_base())
            with (
                pytest.raises(ValueError, match="scope expired"),
                problem_frame_capacity_scope(profile),
            ):
                pass

        with problem_frame_capacity_scope(profile):
            task = asyncio.create_task(later())
            assert ProblemFrame.model_validate(payload).capacity_profile == profile
        release.set()
        await task

    asyncio.run(run())


def test_async_child_narrowing_does_not_change_parent_scope() -> None:
    outer = ProblemFrameCapacity(profile_id="outer", version="1", max_objectives=21)
    inner = ProblemFrameCapacity(profile_id="inner", version="1", max_objectives=20)
    payload = {**_base(), "schema_version": "1.1", "capacity_profile": outer.model_dump()}

    async def run() -> None:
        ready = asyncio.Event()
        release = asyncio.Event()

        async def narrowed_child() -> None:
            with problem_frame_capacity_scope(inner):
                ready.set()
                await release.wait()
                with pytest.raises(ValidationError, match="not authorized"):
                    ProblemFrame.model_validate(payload)

        with problem_frame_capacity_scope(outer):
            child = asyncio.create_task(narrowed_child())
            await ready.wait()
            assert ProblemFrame.model_validate(payload).capacity_profile == outer
            release.set()
            await child

    asyncio.run(run())


def test_already_parsed_legacy_inputs_are_rechecked_in_narrow_scope() -> None:
    data = _base()
    data["objectives"] = [
        {"objective_id": f"x{i}", "metric_id": "m", "direction": "maximize"} for i in range(2)
    ]
    frame = ProblemFrame.model_validate(data)
    bundle = load_trinity_bundle(
        {
            "schema_version": "1.0",
            "problem_frame": data,
            "policy_spec": {"policy_id": "policy"},
            "model_spec": {"model_id": "world", "data_snapshot_ref": "sha256:" + "0" * 64},
        }
    )
    assert load_problem_frame(frame) is frame
    assert load_trinity_bundle(bundle) is bundle
    narrow = ProblemFrameCapacity(profile_id="narrow", version="1", max_objectives=1)
    with problem_frame_capacity_scope(narrow):
        with pytest.raises(ValidationError, match="exceeds selected capacity"):
            load_problem_frame(frame)
        with pytest.raises(ValidationError, match="exceeds selected capacity"):
            load_trinity_bundle(bundle)
    invalid = frame.model_copy(update={"objectives": frame.objectives * 11})
    with pytest.raises(ValidationError, match="exceeds selected capacity"):
        load_problem_frame(invalid)
    invalid_bundle = bundle.model_copy(update={"problem_frame": invalid})
    with pytest.raises(ValidationError, match="exceeds selected capacity"):
        load_trinity_bundle(invalid_bundle)
