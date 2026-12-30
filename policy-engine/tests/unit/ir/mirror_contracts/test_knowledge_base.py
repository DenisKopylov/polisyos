import pytest

from polisyos.ir.analytics.estimand import DistributionDomain, DistributionRef
from polisyos.ir.analytics.knowledge_base import (
    DataKnowledgeBase,
    DatasetEntry,
    DistributionAvailability,
)
from tests._helpers.mirror_contracts import assert_source_stem_has_static_contract


def test_knowledge_base_source_modules_have_static_contracts() -> None:
    assert_source_stem_has_static_contract("ir", "knowledge_base")


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        pytest.param({}, DistributionAvailability.AVAILABLE, id="exact"),
        pytest.param(
            {"available_interventions": (("X", "M"),)},
            DistributionAvailability.UNAVAILABLE,
            id="joint-intervention",
        ),
        pytest.param(
            {"available_interventions": (("M",),)},
            DistributionAvailability.UNAVAILABLE,
            id="other-intervention",
        ),
        pytest.param(
            {"dataset_ref": "different-run"},
            DistributionAvailability.UNAVAILABLE,
            id="swapped-ref",
        ),
        pytest.param(
            {"domain": DistributionDomain.TARGET},
            DistributionAvailability.UNAVAILABLE,
            id="wrong-domain",
        ),
        pytest.param(
            {"variables": ("Y",)},
            DistributionAvailability.PARTIAL,
            id="missing-conditioned-variable",
        ),
        pytest.param(
            {"availability": DistributionAvailability.PARTIAL},
            DistributionAvailability.PARTIAL,
            id="declared-partial",
        ),
        pytest.param(
            {"availability": DistributionAvailability.PROXY_ONLY},
            DistributionAvailability.PROXY_ONLY,
            id="declared-proxy",
        ),
        pytest.param(
            {"availability": DistributionAvailability.UNAVAILABLE},
            DistributionAvailability.UNAVAILABLE,
            id="declared-unavailable",
        ),
    ],
)
def test_appointed_experiment_requires_its_own_law(
    changes: dict[str, object], expected: DistributionAvailability
) -> None:
    factor = DistributionRef(
        variables=("Y",),
        conditioning=("C",),
        intervention_set=("X",),
        dataset_ref="selected",
        domain=DistributionDomain.EXPERIMENTAL,
    )
    sibling = DatasetEntry(
        dataset_ref="other",
        variables=("X", "C", "Y"),
        domain=factor.domain,
        available_interventions=(("X",),),
    )
    selected = sibling.model_copy(
        update={"dataset_ref": "selected", "quality_score": 0.2, **changes}
    )
    kb = DataKnowledgeBase(datasets=(sibling, selected))

    ref = None if expected is DistributionAvailability.UNAVAILABLE else factor.dataset_ref
    assert kb.can_identify_distribution(factor) == (expected, ref)


def test_observational_discovery_requires_a_unique_binding() -> None:
    factor = DistributionRef(variables=("Y",), domain=DistributionDomain.SOURCE)
    selected = DatasetEntry(
        dataset_ref="observed", variables=("Y",), domain=factor.domain, quality_score=0.5
    )
    proxy = selected.model_copy(
        update={
            "dataset_ref": "proxy",
            "quality_score": 1.0,
            "availability": DistributionAvailability.PROXY_ONLY,
        }
    )
    experiment_only = selected.model_copy(
        update={"dataset_ref": "experiment", "available_interventions": (("X",),)}
    )
    kb = DataKnowledgeBase(datasets=(proxy, experiment_only, selected))
    assert kb.can_identify_distribution(factor) == (DistributionAvailability.AVAILABLE, "observed")

    tied = selected.model_copy(update={"dataset_ref": "same-quality"})
    duplicate_ref = selected.model_copy(update={"domain": DistributionDomain.TARGET})
    for rows, local_factor in (
        ((selected, tied), factor),
        ((tied, selected), factor),
        ((selected, duplicate_ref), factor.model_copy(update={"dataset_ref": "observed"})),
    ):
        kb = DataKnowledgeBase(datasets=rows)
        assert kb.can_identify_distribution(local_factor) == (
            DistributionAvailability.UNAVAILABLE,
            None,
        )
