"""Exercise candidate, audit, selected source and world target together."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.fabric.entity_resolution import (
    AdministrativeChange,
    EntityMatchStore,
    EntityRecord,
    ProbabilisticEntityResolver,
    SimulationSource,
    models,
    persist_simulation_source,
    simulation_basis_ref,
)
from polisyos.foundry.agent_sim.world.targets import register_entity_distributional_targets

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core.artifacts.manifest import ArtifactRef

_CHANGE = date(2026, 7, 1)


def _records() -> list[EntityRecord]:
    return [
        EntityRecord(
            source=name,
            namespace="programmes",
            entity_id="17",
            canonical_name="Допомога",
            name_locale="uk",
            territory=region,
            provenance_ref=f"fixture:{name}:17",
            valid_from=date(2026, 1, 1),
            valid_until=date(2026, 12, 31),
        )
        for name, region in (("town", "north"), ("district", "north"), ("other", "south"))
    ]


def _notice(records: list[EntityRecord], index: int) -> SimulationSource:
    return SimulationSource(
        record=records[index],
        change=AdministrativeChange(
            role="predecessor" if index == 0 else "successor",
            counterpart_scope_id=records[1 - index].scope_id,
            effective_from=_CHANGE,
        )
        if index < 2
        else None,
    )


@pytest.mark.parametrize(
    ("variant", "expected"),
    [
        ("complete", True),
        ("declared_cross_region", True),
        ("one_sided_region", False),
        ("copied_provenance_space", False),
        ("translated", True),
        ("no_review", False),
        ("no_notice", False),
        ("canonical_write", False),
        ("wrong_date", False),
        ("unknown_territory", False),
        ("wrong_territory", False),
        ("no_namespace", False),
        ("unbound", False),
        ("rejected_later", False),
        ("copied_provenance", False),
        ("stale_score", False),
    ],
)
def test_synthetic_change_needs_scoped_evidence(
    tmp_path: Path, variant: str, expected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    store = EntityMatchStore(cas)
    records = _records()
    left, right, other = records
    resolver = ProbabilisticEntityResolver()
    original = resolver.resolve([left, right], min_confidence=0)[0]
    if variant == "translated":
        left.canonical_name = "Aid"
        left.name_locale = "en"
    if variant == "no_namespace":
        left.namespace = None
    if variant == "unknown_territory":
        left.territory = None
    if variant in {"wrong_territory", "declared_cross_region", "one_sided_region"}:
        left.territory = other.territory
    if variant == "copied_provenance":
        left.provenance_ref = right.provenance_ref
    if variant == "copied_provenance_space":
        left.provenance_ref = f" {right.provenance_ref} "
    sources = [_notice(records, i) for i in range(3)]
    if variant in {"declared_cross_region", "one_sided_region"}:
        for index in range(2 if variant == "declared_cross_region" else 1):
            notice = sources[index].change
            assert notice is not None
            sources[index] = SimulationSource(
                record=records[index],
                change=notice.model_copy(
                    update={"counterpart_territory": records[1 - index].territory}
                ),
            )
    if variant == "no_notice":
        sources[1] = SimulationSource(record=right)
    if variant == "wrong_date":
        change = sources[1].change
        assert change is not None
        sources[1] = SimulationSource(
            record=right, change=change.model_copy(update={"effective_from": date(2026, 7, 2)})
        )
    refs = [persist_simulation_source(cas, source) for source in sources]
    candidate = resolver.resolve([left, right], min_confidence=0)[0]
    if variant == "translated":
        assert candidate.match_id == original.match_id
    if variant == "stale_score":
        candidate.confidence = 0.001
    batch = store.persist_candidates([candidate], method=resolver.method)
    basis = simulation_basis_ref(batch, refs[0], refs[1])
    approval = store.persist_override(
        candidate,
        status="accepted",
        actor="scenario-reviewer",
        reason="Review scenario consolidation",
        provenance_ref=str(batch.artifact_id),
        merge_governance_ref="unused" if variant == "unbound" else basis,
        canonical_write=variant == "canonical_write",
    )
    if variant == "rejected_later":
        # A clock rollback must not let an earlier approval overrule an appended rejection.
        class EarlierClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2001, 1, 1, tzinfo=tz or UTC)

        with monkeypatch.context() as context:
            context.setattr(models, "datetime", EarlierClock)
            rejection = store.persist_override(
                candidate, status="rejected", actor="second-reviewer", reason="Evidence disputed"
            )
        assert store.list_override_audit()[-1][0] == str(approval.artifact_id)
        assert store.latest_override(candidate.match_id) == (
            str(rejection.artifact_id),
            store.load_override(rejection).audit,
        )

    def calculate(day: date, selected: list[ArtifactRef]) -> dict[str, float]:
        samples = {left.scope_id: [10.0], right.scope_id: [30.0], other.scope_id: [90.0]}
        targets = register_entity_distributional_targets(
            store=cas,
            source_refs=selected,
            batch_ref=batch,
            match_id=candidate.match_id,
            override_ref=None if variant == "no_review" else approval,
            as_of=day,
            sample_as_of=day,
            samples=samples,
        )
        means = targets["distributional.subgroup_means"]
        receipt = means["cohort_resolution"]
        assert receipt["authoritative_for"] == []
        assert {"beneficiary_selection", "publication", "canonical_merge"} <= set(
            receipt["may_not_use_for"]
        )
        assert receipt["match_id"] == candidate.match_id
        return dict(zip(means["coords"]["group"], means["values"], strict=True))

    separate = {left.scope_id: 10.0, right.scope_id: 30.0, other.scope_id: 90.0}
    before = calculate(date(2026, 6, 30), refs)
    during = calculate(_CHANGE, list(reversed(refs)))
    after = calculate(date(2027, 1, 1), refs)
    assert before == after == separate
    assert during == ({right.scope_id: 20.0, other.scope_id: 90.0} if expected else separate)
    if variant == "complete":
        with pytest.raises(ValueError):
            calculate(_CHANGE, refs[:-1])
        with pytest.raises(ValueError, match="Ambiguous"):
            calculate(_CHANGE, [*refs, refs[0]])
        wrong = cas.put_json(
            sources[0].model_dump(mode="json"),
            opts=PutOptions(kind="fixture.other", media_type="application/json"),
            return_selected_profile=True,
        )
        assert wrong.artifact_id == refs[0].artifact_id
        with pytest.raises(ValueError, match="incompatible"):
            calculate(_CHANGE, [wrong, *refs[1:]])
        for field, value in (
            ("valid_until", date(2026, 11, 30)),
            ("territory", "south"),
            ("namespace", "other"),
        ):
            altered = left.model_copy(update={field: value})
            modified = persist_simulation_source(
                cas, SimulationSource(record=altered, change=sources[0].change)
            )
            means = register_entity_distributional_targets(
                store=cas,
                source_refs=[modified, *refs[1:]],
                batch_ref=batch,
                match_id=candidate.match_id,
                override_ref=approval,
                as_of=_CHANGE,
                sample_as_of=_CHANGE,
                samples={altered.scope_id: [10.0], right.scope_id: [30.0], other.scope_id: [90.0]},
            )["distributional.subgroup_means"]
            assert means["cohort_resolution"]["reason"] == "source_scope_changed"
            assert dict(zip(means["coords"]["group"], means["values"], strict=True)) == {
                altered.scope_id: 10.0,
                right.scope_id: 30.0,
                other.scope_id: 90.0,
            }
