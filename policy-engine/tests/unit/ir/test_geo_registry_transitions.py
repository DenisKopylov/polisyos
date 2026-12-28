from __future__ import annotations

from datetime import date

import pytest

from polisyos.ir.registry.registry_fragments import (
    ExactRational,
    GeoAreaSpec,
    GeoEditionCrosswalkCell,
    GeoEditionTransition,
    GeoFragment,
    GeoRegistry,
    RegistryComposeRequest,
    RegistryFragmentMeta,
    compose_registry_fragments,
)


def _rational(numerator: int, denominator: int = 1) -> ExactRational:
    return ExactRational(numerator=numerator, denominator=denominator)


def _registry(*, classification: str = "recomputed", uncertain: bool = False) -> GeoRegistry:
    amount_uncertainty = _rational(1, 20) if uncertain else _rational(0)
    denominator_uncertainty = _rational(1, 20) if uncertain else _rational(0)
    transition = GeoEditionTransition(
        transition_id="transition.region.v1_to_v2",
        source_edition_id="edition.2020",
        target_edition_id="edition.2025",
        source_geo_id="region.v1",
        effective_from=date(2025, 1, 1),
        effective_through=date(2030, 12, 31),
        verification_classification=classification,
        basis_evidence_ref="basis:synthetic-crosswalk",
        basis_evidence_sha256="a" * 64,
        verifier_id=("verifier.synthetic.partition" if classification == "recomputed" else None),
        verifier_code_sha256=("b" * 64 if classification == "recomputed" else None),
        verification_ref=(
            "verification:synthetic-crosswalk" if classification == "recomputed" else None
        ),
        verification_sha256=("c" * 64 if classification == "recomputed" else None),
        cells=(
            GeoEditionCrosswalkCell(
                target_geo_id="region.north.v2",
                amount_weight=_rational(2, 5),
                denominator_weight=_rational(2, 5),
                amount_weight_uncertainty=amount_uncertainty,
                denominator_weight_uncertainty=denominator_uncertainty,
            ),
            GeoEditionCrosswalkCell(
                target_geo_id="region.south.v2",
                amount_weight=_rational(3, 5),
                denominator_weight=_rational(3, 5),
                amount_weight_uncertainty=amount_uncertainty,
                denominator_weight_uncertainty=denominator_uncertainty,
            ),
        ),
    )
    return GeoRegistry(
        schema_version="1.1",
        areas={
            "region.v1": GeoAreaSpec(geo_id="region.v1", edition_id="edition.2020"),
            "region.north.v2": GeoAreaSpec(
                geo_id="region.north.v2",
                edition_id="edition.2025",
            ),
            "region.south.v2": GeoAreaSpec(
                geo_id="region.south.v2",
                edition_id="edition.2025",
            ),
        },
        transitions={"transition.region.v1_to_v2": transition},
    )


def _reconcile(registry: GeoRegistry):
    return registry.reconcile_transition(
        "transition.region.v1_to_v2",
        source_amount=_rational(1000),
        source_share=_rational(1, 5),
        source_denominator=_rational(100),
        target_shares={
            "region.north.v2": _rational(1, 10),
            "region.south.v2": _rational(4, 15),
        },
        as_of=date(2026, 6, 1),
    )


def test_selected_geo_edition_transition_preserves_amount_and_weighted_share() -> None:
    result = _reconcile(_registry())

    assert result.status == "recomputed"
    assert result.authority_status == "candidate"
    assert result.source_geo_id == "region.v1"
    assert result.source_edition_id == "edition.2020"
    assert result.target_edition_id == "edition.2025"
    assert result.verification_classification == "recomputed"
    assert result.as_of == date(2026, 6, 1)
    assert result.transition_digest is not None
    assert result.source_amount == _rational(1000)
    assert result.weighted_share == _rational(1, 5)
    assert result.weighted_share_lower == _rational(1, 5)
    assert result.weighted_share_upper == _rational(1, 5)
    allocations = {item.target_geo_id: item for item in result.allocations}
    assert allocations["region.north.v2"].amount == _rational(400)
    assert allocations["region.south.v2"].amount == _rational(600)
    assert sum(item.amount.as_fraction() for item in allocations.values()) == 1000
    assert allocations["region.north.v2"].denominator == _rational(40)
    assert allocations["region.south.v2"].denominator == _rational(60)
    unweighted_share_sum = _rational(1, 10).as_fraction() + _rational(4, 15).as_fraction()
    assert unweighted_share_sum == _rational(11, 30).as_fraction()
    assert result.weighted_share.as_fraction() != unweighted_share_sum


def test_geo_transition_survives_registry_fragment_composition() -> None:
    result = compose_registry_fragments(
        RegistryComposeRequest(
            fragments=[
                GeoFragment(
                    meta=RegistryFragmentMeta(
                        fragment_id="fragment.geo_transition",
                        namespace="local.synthetic",
                    ),
                    payload=_registry(),
                )
            ]
        )
    )

    assert result.composed is not None
    assert result.composed.geo is not None
    assert result.composed.geo.schema_version == "1.1"
    assert result.composed.geo.transitions["transition.region.v1_to_v2"].source_geo_id == (
        "region.v1"
    )


def test_non_reserved_geo_fragment_cannot_extend_a_reserved_area() -> None:
    transition = GeoEditionTransition(
        transition_id="transition.core_to_road",
        source_edition_id="edition.2020",
        target_edition_id="edition.2025",
        source_geo_id="core.region.v1",
        effective_from=date(2025, 1, 1),
        effective_through=date(2030, 12, 31),
        verification_classification="not_established",
        basis_evidence_ref="basis:synthetic",
        basis_evidence_sha256="a" * 64,
        cells=(
            GeoEditionCrosswalkCell(
                target_geo_id="roads.north.v2",
                amount_weight=_rational(1),
                denominator_weight=_rational(1),
                amount_weight_uncertainty=_rational(0),
                denominator_weight_uncertainty=_rational(0),
            ),
        ),
    )
    result = compose_registry_fragments(
        RegistryComposeRequest(
            fragments=[
                GeoFragment(
                    meta=RegistryFragmentMeta(
                        fragment_id="fragment.geo_transition",
                        namespace="roads",
                    ),
                    payload=GeoRegistry(
                        schema_version="1.1",
                        areas={
                            "core.region.v1": GeoAreaSpec(
                                geo_id="core.region.v1",
                                edition_id="edition.2020",
                            ),
                            "roads.north.v2": GeoAreaSpec(
                                geo_id="roads.north.v2",
                                edition_id="edition.2025",
                            ),
                        },
                        transitions={"transition.core_to_road": transition},
                    ),
                )
            ]
        )
    )

    assert result.composed is None
    assert any(
        conflict.conflict_kind == "reserved_prefix"
        and conflict.item_key == "geo-transition:transition.core_to_road"
        for conflict in result.conflicts
    )


def test_crosswalk_uncertainty_is_retained_as_weighted_share_bounds() -> None:
    result = _reconcile(_registry(uncertain=True))

    assert result.status == "limited"
    assert result.weighted_share == _rational(1, 5)
    assert result.weighted_share_lower == _rational(23, 120)
    assert result.weighted_share_upper == _rational(5, 24)
    assert all(item.amount_lower != item.amount_upper for item in result.allocations)
    assert sum(item.amount.as_fraction() for item in result.allocations) == 1000


def test_unestablished_basis_wrong_version_time_and_denominator_refuse() -> None:
    unestablished = _reconcile(_registry(classification="not_established"))
    assert unestablished.status == "unavailable"
    assert unestablished.limitation == "geo_transition_basis_not_established"

    expired = _registry().reconcile_transition(
        "transition.region.v1_to_v2",
        source_amount=_rational(1000),
        source_share=_rational(1, 5),
        source_denominator=_rational(100),
        target_shares={
            "region.north.v2": _rational(1, 10),
            "region.south.v2": _rational(4, 15),
        },
        as_of=date(2031, 1, 1),
    )
    assert expired.status == "unavailable"
    assert expired.limitation == "geo_transition_not_applicable_at_time"

    denominator_missing = _registry().reconcile_transition(
        "transition.region.v1_to_v2",
        source_amount=_rational(1000),
        source_share=_rational(1, 5),
        source_denominator=_rational(0),
        target_shares={
            "region.north.v2": _rational(1, 10),
            "region.south.v2": _rational(4, 15),
        },
        as_of=date(2026, 6, 1),
    )
    assert denominator_missing.status == "unavailable"
    assert denominator_missing.limitation == "geo_transition_source_denominator_not_established"


def test_declared_or_institutionally_supplied_basis_cannot_become_numeric_evidence() -> None:
    for classification in ("consumer_asserted", "institutionally_supplied", "not_established"):
        registry = _registry(classification=classification)
        transition = registry.transitions["transition.region.v1_to_v2"]
        registry = GeoRegistry(
            schema_version="1.1",
            areas=registry.areas,
            transitions={
                transition.transition_id: transition.model_copy(
                    update={
                        "verifier_id": "declaring-consumer",
                        "verifier_code_sha256": "d" * 64,
                        "verification_ref": "verification:declared-only",
                        "verification_sha256": "e" * 64,
                    }
                )
            },
        )

        result = _reconcile(registry)

        assert result.status == "unavailable"
        assert result.limitation == "geo_transition_basis_not_established"


def test_geo_transition_requires_matching_named_edition_areas_and_identities() -> None:
    registry = _registry()

    with pytest.raises(ValueError, match="geo_transition_target_area_edition_mismatch"):
        GeoRegistry(
            schema_version="1.1",
            areas={
                **registry.areas,
                "region.south.v2": GeoAreaSpec(
                    geo_id="region.south.v2",
                    edition_id="edition.2030",
                ),
            },
            transitions=registry.transitions,
        )

    with pytest.raises(ValueError, match="geo_transition_target_area_identity_mismatch"):
        GeoRegistry(
            schema_version="1.1",
            areas={
                **registry.areas,
                "region.south.v2": GeoAreaSpec(
                    geo_id="region.south.mismatched",
                    edition_id="edition.2025",
                ),
            },
            transitions=registry.transitions,
        )
