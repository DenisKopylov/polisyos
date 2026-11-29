"""Discovery payloads executed in fresh processes by the extension example checker."""

_COMPONENT_DISCOVERY_SNIPPET = r"""
from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

from polisyos.core.components import discover_components
from polisyos.scientist.orchestration.engine.state import ExperimentState
from tools.quality.validation import extension_example_build_tools


def _assert_probe(spec: dict[str, str], created: object) -> None:
    probe = spec["probe"]
    if probe == "fabric_connector":
        assert created.fetch_preview()[0]["value"] == 42
        return
    if probe == "foundry_method":
        assert created.pure_step({"values": [1, 3, 5], "weights": [1, 2, 1]}, {}) == {"mean": 3.0}
        return
    if probe == "scientist_node":
        outcome = created.execute(ctx=None, state=ExperimentState(run_id="example-discovery"))
        assert outcome.state.params["example_node_seen"] is True
        return
    if probe == "data_forge_domain":
        assert created.materialize()[0]["program"] == "transit"
        return
    if probe == "lex_normpack":
        pack = created.get_static_norm_pack(cas=None, jurisdiction="EX", domain="labor", as_of="2026-01-01")
        assert pack.norms[0].norm_id == "norm.example.minimum_wage.floor"
        return
    if probe == "runtime_middleware":
        messages: list[dict[str, Any]] = []

        async def app(scope, receive, send) -> None:
            del scope, receive
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            messages.append(message)

        asyncio.run(created(app)({"type": "http", "path": "/"}, receive, send))
        assert messages[0]["headers"] == [(b"x-polisyos-example", b"runtime-middleware")]
        return
    raise AssertionError(f"unknown probe: {probe}")


payload = json.loads(sys.argv[1])
specs = payload["specs"]
wheel_identities = payload["wheel_identities"]
by_group: dict[str, list[dict[str, str]]] = {}
for spec in specs:
    by_group.setdefault(spec["group"], []).append(spec)

for group, group_specs in sorted(by_group.items()):
    report = discover_components(groups=[group], include_dev_scan=False)
    assert report.errors == [], [error.message for error in report.errors]
    discovered = {str(item.metadata.component_id): item for item in report.components}
    for spec in group_specs:
        item = discovered.get(spec["component_id"])
        assert item is not None, f"{spec['component_id']} not discovered in {group}"
        metadata = item.metadata
        assert metadata.kind.value == spec["kind"]
        assert spec["abi_key"] in metadata.abi_targets
        assert item.source.source_type == "entry_point"
        assert item.source.group == group
        assert item.source.entry_point == spec["entry_point"]
        wheel_identity = wheel_identities.get(group)
        if wheel_identity is not None:
            binding = item.source.provider_origin_binding
            assert binding is not None, f"{spec['component_id']} lacks provider-origin binding"
            extension_example_build_tools._verify_installed_wheel_identity(
                wheel_identity, binding.as_dict(), group=group,
                entry_point_name=spec["entry_point"],
            )
        _assert_probe(spec, item.component.create())

print(f"discovered {len(specs)} extension examples")
"""


_GOVERNANCE_PASS_DISCOVERY_SNIPPET = r"""  # noqa: S105 - embedded probe code uses pass_id.
from __future__ import annotations

import json
import sys

from polisyos.core.governance.passes.base import PassContext, ValidatorPass
from polisyos.core.governance.profiles import ValidationProfile
from polisyos.scientist.governance.pass_registry import load_governance_passes


specs = json.loads(sys.argv[1])
validators = load_governance_passes()
by_pass_id = {validator.pass_id: validator for validator in validators}

for spec in specs:
    pass_id = spec["pass_id"]
    validator = by_pass_id.get(pass_id)
    assert validator is not None, f"{pass_id} not discovered in {spec['group']}"
    assert isinstance(validator, ValidatorPass)
    ctx = PassContext(
        ir=None,
        state={"example_governance_approved": True},
        registry_bundle=None,
        profile=ValidationProfile.fast(),
        run_id="example-governance-discovery",
    )
    assert validator.validate(ctx) == []

print(f"discovered {len(specs)} governance pass extension example(s)")
"""
