"""Static catalog of installable extension examples."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ExampleSpec:
    """One installable extension example that must discover through entry points."""

    slug: str
    path: str
    group: str
    entry_point: str
    probe: str
    component_id: str | None = None
    kind: str | None = None
    abi_key: str | None = None
    pass_id: str | None = None


EXAMPLES: tuple[ExampleSpec, ...] = (
    ExampleSpec(
        slug="fabric_connector",
        path="examples/extensions/fabric_connector",
        group="polisyos.fabric_connectors",
        entry_point="example.local_rows",
        probe="fabric_connector",
        component_id="example.fabric_connector.local_rows@1.0.0",
        kind="fabric_connector",
        abi_key="fabric_connectors_api",
    ),
    ExampleSpec(
        slug="foundry_method",
        path="examples/extensions/foundry_method",
        group="polisyos.foundry_methods",
        entry_point="example.weighted_average",
        probe="foundry_method",
        component_id="example.summary.weighted_average@1.0.0",
        kind="foundry_method",
        abi_key="foundry_methods_api",
    ),
    ExampleSpec(
        slug="scientist_governance_pass",
        path="examples/extensions/scientist_governance_pass",
        group="polisyos.scientist_governance_passes",
        entry_point="example.audit_marker",
        probe="scientist_governance_pass",
        pass_id="example_audit_marker",  # noqa: S106 - governance pass identifier, not a secret.
    ),
    ExampleSpec(
        slug="scientist_node",
        path="examples/extensions/scientist_node",
        group="polisyos.scientist_nodes",
        entry_point="example.annotate_state",
        probe="scientist_node",
        component_id="example.scientist_node.annotate_state@1.0.0",
        kind="scientist_node",
        abi_key="scientist_nodes_api",
    ),
    ExampleSpec(
        slug="data_forge_domain",
        path="examples/extensions/data_forge_domain",
        group="polisyos.data_forge_domains",
        entry_point="example.city_budget",
        probe="data_forge_domain",
        component_id="example.data_forge_domain.city_budget@1.0.0",
        kind="data_forge_domain",
        abi_key="data_forge_domain_api",
    ),
    ExampleSpec(
        slug="lex_normpack",
        path="examples/extensions/lex_normpack",
        group="polisyos.lex_normpacks",
        entry_point="example.minimum_wage",
        probe="lex_normpack",
        component_id="example.lex_normpack.minimum_wage@1.0.0",
        kind="norm_pack_provider",
        abi_key="ir_abi",
    ),
    ExampleSpec(
        slug="runtime_middleware",
        path="examples/extensions/runtime_middleware",
        group="polisyos.runtime_middlewares",
        entry_point="example.response_header",
        probe="runtime_middleware",
        component_id="example.runtime_middleware.response_header@1.0.0",
        kind="runtime_middleware",
        abi_key="runtime_middleware_api",
    ),
)
