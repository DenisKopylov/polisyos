# Plugins (`polisyos.foundry.plugins`)

`polisyos.foundry.plugins` is the compatibility layer for existing
domain-simulation plugins built on `polisyos.foundry.agent_sim`. It packages
mechanisms, rewards, objectives, observations, and composite orchestration into
reusable simulation domains.

- Last updated: 2026-12-16
- Sunset status: compatibility surface. New Foundry method extensions must use
  `polisyos.foundry.extensions` and the `polisyos.foundry_methods` entry-point
  group; `polisyos.plugins` remains only for existing domain-simulation plugins.

## Purpose

Use plugins when you want to assemble higher-level domain simulations rather
than operate directly on the low-level agent-sim runtime. This package owns the
legacy domain-plugin contract, discovery/registration path, composite execution, and the
`PolisySimulator` orchestration facade.

`discover_plugins()` checks sources in this order: built-ins, declared
`polisyos.plugins` entry points, caller-supplied development roots, then the
distribution-name prefix fallback. Within a source, existing Core, path, and
distribution sorting rules remain in effect. Registration keeps the first
valid plugin for a duplicate name; this is conflict resolution, not a trust or
authority judgment about the source.

Discovery validates materialized factory metadata before admitting a candidate.
Registration then owns a detached metadata snapshot for names, dependencies and
capability/tag filters. It does not re-enter the plugin's metadata callback to
report a failure or list registered entries. Returned metadata copies cannot
rename the registered entry; changing a declaration requires explicit
unregistration and registration. Successful lazy loading still runs once;
failed load hooks remain retryable, and live dependents prevent removal.

Known in-repository consumers are `PolisySimulator` and the plugin CLI; the
seven maintained extension examples use other extension groups. This bounded
source inventory says nothing about external installed consumers. The prefix
fallback has no approved retirement date and remains supported. Registration
is one pass in source order: a child encountered before its missing dependency
warns and is not silently retried as a topological loader. Builtin import
failures remain module-qualified diagnostics while other sources continue.

The selected Economics training bridge admits finite, nonnegative active
wealth and income because each `EconomicState` projection materializes both
classical Gini values. It checks native-to-composite inputs and each
mechanism-produced state before Gini aggregation, so a later producer cannot
erase an invalid intermediate state. A failed predicate stops the training
attempt before PPO, evaluation output, or CAS persistence; the descriptor
stored with a selected Economics policy artifact records this profile and is
not an authority or trajectory proof.

`TrainingResult(loss_history, reward_history, final_state)` remains a valid
legacy constructor, but defaults to `unqualified` / `legacy_or_evaluation`.
Only the native producer explicitly emits `trained` / `native_training_v1`
with a non-null learned policy and no bridge refusal. CLI success reporting
and loss plotting require that qualification. A genuine in-memory trained
result need not have CAS references; references are persistence, not a proxy
for an observed update. Unsupported composite/fidelity profiles remain typed
`bridge_pending` outcomes and cannot be presented as optimizer success.

Policy training supports `SURROGATE_FLUID` (`"fluid"`) and
`RELAXED_DISCRETE` (`"relaxed"`). HARD training and unknown profiles are
rejected before rollout, actor/store setup or artifact production; ordinary
HARD evaluation remains supported. The native policy trainer additionally
requires exactly one applied temporal policy consumer. These restrictions
replace success-shaped evaluation/fallback output; they do not establish
universal learning or monotonic welfare improvement.

Do not use this package to publish Foundry methods. Method authors should
follow `src/polisyos/foundry/methods/AUTHORING.md` and the installable example
under `examples/extensions/foundry_method/`.

## Where to Start

- [core.py](core.py) for `DomainPlugin`, `PluginRegistry`, metadata, and domain
  config contracts.

- [discovery.py](discovery.py) for built-in and entry-point plugin discovery.
- [api.py](api.py) for `PolisySimulator`, simulation config, and high-level run
  / train / visualize flows.
- [training_adapter.py](training_adapter.py) for the bounded Economics bridge to
  the native agent-sim trainer.

- [composite.py](composite.py) for cross-domain state and executor wiring.
- [economics/plugin.py](economics/plugin.py) for the built-in reference plugin.
- [cli.py](cli.py) for local list/run/train/analyze command entrypoints.

## Public Entrypoints

| Entrypoint                | Description                                          |
| ------------------------- | ---------------------------------------------------- |
| `DomainPlugin`            | Base contract for a pluggable domain.                |
| `PluginRegistry`          | Registry for loaded plugins and metadata.            |
| `discover_plugins()`      | Finds built-ins, explicit declarations, dev roots, and prefix fallback in precedence order. |
| `auto_register_plugins()` | Registers discovered plugins into a registry. |
| `create_simple_plugin()`  | Helper for lightweight plugin scaffolding.           |
| `CompositeState`          | Combined state across multiple domains.              |
| `CompositeExecutor`       | Cross-domain executor for composite runs.            |
| `PolisySimulator`         | High-level run/train/orchestration facade.           |
| `SimulationConfig`        | Top-level configuration for multi-domain simulation. |

See [discovery.py](discovery.py) for the plugin discovery and registration logic.

### Reading a training result

Python callers of `TrainingResult.is_qualified_training` must switch to
`is_native_training_result_projection`. The property checks the status, role,
policy presence and absence of a failure reason. It does not verify that an
optimizer ran or that the policy had the predicted effect. The producer must
supply that evidence separately.

## Depends On / Depended On By

- Depends on: `polisyos.foundry.agent_sim`, `polisyos.foundry.contracts`, JAX,
  and built-in domain plugins such as `economics`.

- Depended on by: local plugin CLI workflows, plugin-system tests, and
  domain-specific simulation scenarios built on top of `PolisySimulator`.

## Common Commands

Smoke-tested on 2026-04-17:

```bash
uv run python -m polisyos.foundry.plugins.cli list --verbose

uv run python - <<'PY'
from polisyos.foundry.plugins import DomainConfig, PolisySimulator

sim = PolisySimulator(auto_discover=True)
sim.add_domain("economics", DomainConfig(n_agents=16))
result = sim.run(n_steps=2, seed=0)
print(result.n_steps)
print(int(result.final_state.time_step))
PY
```

## Test / Verification Commands

```bash
uv run pytest tests/unit/foundry/plugins/test_plugin_system.py -q
```

## Reference Docs

- [../agent_sim/README.md](../agent_sim/README.md)
- [docs/reference/foundry/agent-sim.md](../../../../docs/reference/foundry/agent-sim.md)
- [docs/reference/foundry/index.md](../../../../docs/reference/foundry/index.md)
- [../README.md](../README.md)
