from __future__ import annotations

import re

from polisyos.pdc import gy_content_hash
from polisyos.runtime.quality.design_axes.coupling_composition import (
    _independence_consistency_binds,
    build_coupling_graph,
)
from tools.quality.validation import check_layer3_gy_composition_artifacts as checker


def test_negative_consistency_control_uses_a_valid_recomputed_foreign_graph_hash() -> None:
    graph = build_coupling_graph(
        design_ref="pdc://probe/design",
        module_refs=("ws-probe-a", "ws-probe-b"),
        module_discovery_ref="pdc://probe/discovery",
        interaction_edges=(),
        rule_version_ref="policyos.probe.composition.v1",
        evidence_state="observed",
    )
    foreign_graph = graph.model_copy(update={"graph_id": f"{graph.graph_id}.foreign"})

    observed = checker._recomputed_foreign_graph_hash(graph)

    assert re.fullmatch(r"sha256:[0-9a-f]{64}", observed)
    assert observed == gy_content_hash(foreign_graph.model_dump(mode="json"))
    assert observed != gy_content_hash(graph.model_dump(mode="json"))

    binding = {
        "binding": {
            "graph_hash": observed,
            "boundary_ref": "boundary://probe",
            "source_module_ref": "ws-probe-a",
            "target_module_ref": "ws-probe-b",
            "relation": "observed_independent_measurement",
        }
    }
    context = {
        "graph_hash": gy_content_hash(graph.model_dump(mode="json")),
        "boundary_ref": "boundary://probe",
        "source_module_ref": "ws-probe-a",
        "target_module_ref": "ws-probe-b",
        "relation": "observed_independent_measurement",
    }

    assert _independence_consistency_binds(binding, context=context) is False
