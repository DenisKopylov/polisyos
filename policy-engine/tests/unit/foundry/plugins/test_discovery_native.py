"""Native installed-metadata witnesses for legacy DomainPlugin discovery.

The temporary distribution below is an explicitly declared test fixture on
``sys.path``. It is not evidence about unrelated installed distributions.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import sys
from dataclasses import replace
from importlib import metadata
from pathlib import Path
from textwrap import dedent
from types import ModuleType, SimpleNamespace

import jax
import jax.numpy as jnp
import numpy as np
import pytest

from polisyos.foundry.plugins import discovery as plugin_discovery
from polisyos.foundry.plugins.api import PolisySimulator
from polisyos.foundry.plugins.core import DomainConfig, PluginRegistry
from polisyos.foundry.plugins.discovery import discover_plugins
from polisyos.foundry.plugins.economics import EconomicsPlugin

_DISTRIBUTION = "plg01-native-installed-fixture"
_MODULE = "plg01_native_installed_fixture"
_PLUGIN = "plg01-native-economics"
_ENTRY_POINT = "plg01_native_economics"
_GROUP = "polisyos.plugins"


def _write_installed_fixture(root: Path, *, group: str = _GROUP) -> tuple[Path, str]:
    """Write a tiny importable provider and real dist-info entrypoint metadata."""
    module_source = dedent(
        f"""\
        from dataclasses import replace

        from polisyos.foundry.plugins.economics import EconomicsPlugin


        class NativeEconomicsPlugin(EconomicsPlugin):
            @property
            def metadata(self):
                return replace(super().metadata, name={_PLUGIN!r})
        """
    )
    module_path = root / f"{_MODULE}.py"
    module_path.write_text(module_source, encoding="utf-8")

    dist_info = root / f"{_DISTRIBUTION.replace('-', '_')}-1.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {_DISTRIBUTION}\nVersion: 1.0\n\n",
        encoding="utf-8",
    )
    (dist_info / "entry_points.txt").write_text(
        f"[{group}]\n{_ENTRY_POINT} = {_MODULE}:NativeEconomicsPlugin\n",
        encoding="utf-8",
    )
    return module_path, hashlib.sha256(module_source.encode("utf-8")).hexdigest()


def test_declared_entry_point_reaches_native_economics_simulator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A declared installed test distribution reaches the real simulator state/run."""
    module_path, expected_module_sha256 = _write_installed_fixture(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))

    matching = [
        entry_point
        for entry_point in metadata.entry_points(group=_GROUP)
        if entry_point.name == _ENTRY_POINT
    ]
    assert len(matching) == 1
    entry_point = matching[0]
    assert entry_point.group == _GROUP
    assert entry_point.value == f"{_MODULE}:NativeEconomicsPlugin"
    assert entry_point.dist is not None
    assert entry_point.dist.metadata["Name"] == _DISTRIBUTION
    assert entry_point.dist.version == "1.0"

    provider_class = entry_point.load()
    provider_module = importlib.import_module(_MODULE)
    assert provider_class.__module__ == _MODULE
    assert Path(provider_module.__file__).resolve() == module_path.resolve()
    assert hashlib.sha256(module_path.read_bytes()).hexdigest() == expected_module_sha256

    registry = PluginRegistry()
    registry.clear()
    try:
        simulator = PolisySimulator(registry=registry, auto_discover=True)
        resolved = registry.get(_PLUGIN)
        assert isinstance(resolved, provider_class)
        assert resolved.metadata.name == _PLUGIN

        n_agents = 12
        max_agents = 24
        seed = 731
        simulator.add_domain(
            _PLUGIN,
            DomainConfig(n_agents=n_agents, max_agents=max_agents),
        )
        simulator.set_objective("native_gdp", _PLUGIN, "gdp")
        simulator.initialize(seed=seed)

        initial_state = simulator._state.get_domain(_PLUGIN)
        expected_plugin = provider_class()
        _, domain_key = jax.random.split(jax.random.PRNGKey(seed))
        expected_state = expected_plugin.create_initial_state(
            DomainConfig(n_agents=n_agents, max_agents=max_agents),
            domain_key,
        )
        assert initial_state.n_agents == n_agents
        assert initial_state.max_agents == max_agents
        np.testing.assert_array_equal(initial_state.agents.wealth, expected_state.agents.wealth)

        result = simulator.run(n_steps=2, seed=seed)
        final_state = result.final_state.get_domain(_PLUGIN)
        # The declared Economics profile advances only the composite clock.
        assert int(result.final_state.time_step) == 2
        assert int(final_state.time_step) == int(initial_state.time_step) == 0
        assert final_state.n_agents == n_agents
        assert final_state.max_agents == max_agents
        assert result.n_steps == 2
        assert result.trajectory is not None and len(result.trajectory) == 3
        assert "native_gdp" in result.objectives
        assert bool(jnp.isfinite(result.objectives["native_gdp"]))
    finally:
        registry.clear()
        sys.modules.pop(_MODULE, None)


def test_wrong_group_entry_point_is_not_admitted_as_domain_plugin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real dist-info declaration under another group does not satisfy the ABI."""
    _write_installed_fixture(tmp_path, group="polisyos.foundry_methods")
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop(_MODULE, None)

    assert not any(
        entry_point.name == _ENTRY_POINT for entry_point in metadata.entry_points(group=_GROUP)
    )
    assert not any(
        plugin.metadata.name == _PLUGIN
        for plugin in discover_plugins(package_prefix="plg01_no_matching_native_fixture_")
    )
    assert _MODULE not in sys.modules


def test_tree_candidates_reconcile_to_native_domain_owners_and_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Distinguish native use, duplicate ownership and an unselected source file."""
    provider = tmp_path / "v32_household_wealth.py"
    duplicate = tmp_path / "v32_renamed_economics.py"
    unselected = tmp_path / "v32_unselected_measure.py"
    provider.write_text(
        dedent(
            """\
            from dataclasses import replace

            import jax.numpy as jnp

            from polisyos.foundry.plugins.economics import EconomicsPlugin


            class AverageActiveWealth:
                maximize = True

                def evaluate(self, state):
                    agents = state.agents
                    return jnp.sum(jnp.where(agents.active, agents.wealth, 0)) / jnp.sum(
                        agents.active
                    )


            class Provider(EconomicsPlugin):
                @property
                def metadata(self):
                    return replace(
                        super().metadata,
                        name="household-wealth",
                        description="Average current wealth across the active households",
                    )

                def get_objectives(self):
                    return {**super().get_objectives(), "average_active_wealth": AverageActiveWealth()}
            """
        ),
        encoding="utf-8",
    )
    duplicate.write_text(
        "from polisyos.foundry.plugins.economics import EconomicsPlugin\n\n"
        "\nclass Provider(EconomicsPlugin):\n    pass\n",
        encoding="utf-8",
    )
    unselected.write_text("def dormant_measure():\n    return 730\n", encoding="utf-8")

    dist_info = tmp_path / "v32_local_fixture-1.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: v32-local-fixture\nVersion: 1.0\n\n",
        encoding="utf-8",
    )
    entry_points_path = dist_info / "entry_points.txt"
    entry_points_path.write_text(
        f"[{_GROUP}]\n"
        f"v32_registered_household_wealth = {provider.stem}:Provider\n"
        f"v32_renamed_economics = {duplicate.stem}:Provider\n",
        encoding="utf-8",
    )
    extension_points = entry_points_path.read_bytes()
    monkeypatch.syspath_prepend(str(tmp_path))
    modules = {path.stem for path in tmp_path.glob("*.py")}
    declarations = {
        point.module
        for point in metadata.entry_points(group=_GROUP)
        if point.name.startswith("v32_")
    }
    assert declarations == {provider.stem, duplicate.stem}
    assert modules - declarations == {unselected.stem}
    source_hashes = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (provider, duplicate, unselected)
    }

    registry = PluginRegistry()
    registry.clear()
    config = DomainConfig(n_agents=12, max_agents=24)
    try:
        with pytest.warns(RuntimeWarning, match="economics from v32_renamed_economics"):
            simulator = PolisySimulator(registry=registry, auto_discover=True)
        assert type(registry.get("economics")) is EconomicsPlugin
        assert type(registry.get("household-wealth")).__module__ == provider.stem
        assert unselected.stem not in sys.modules
        assert duplicate.stem in sys.modules
        admitted = {entry.name for entry in registry.list_plugins()}
        assert {"economics", "household-wealth"}.issubset(admitted)

        simulator.add_domain("household-wealth", config)
        simulator.set_objective("household_wealth", "household-wealth", "average_active_wealth")
        simulator.initialize(seed=731)
        output = simulator.run(n_steps=2, seed=731)
        state = output.final_state.get_domain("household-wealth")
        independent_average = np.asarray(state.agents.wealth)[
            np.asarray(state.agents.active)
        ].mean()
        observed_average = float(output.objectives["household_wealth"])
        assert observed_average == pytest.approx(float(independent_average))
        assert observed_average != pytest.approx(float(state.aggregates.gdp))

        def incumbent_outcome(reader: PolisySimulator) -> float:
            reader.add_domain("economics", config)
            reader.set_objective("aggregate_gdp", "economics", "gdp")
            reader.initialize(seed=731)
            return float(reader.run(n_steps=2, seed=731).objectives["aggregate_gdp"])

        incumbent_before = incumbent_outcome(PolisySimulator(registry, auto_discover=False))
        registry.clear()
        provider.rename(provider.with_suffix(".disabled"))
        sys.modules.pop(provider.stem)
        importlib.invalidate_caches()

        with pytest.warns(RuntimeWarning, match="economics from v32_renamed_economics"):
            fresh = PolisySimulator(registry=registry, auto_discover=True)
        assert "Failed to load plugin entry point 'v32_registered_household_wealth'" in caplog.text
        assert entry_points_path.read_bytes() == extension_points
        after = {entry.name for entry in registry.list_plugins()}
        assert admitted - after == {"household-wealth"}
        assert not after - admitted
        with pytest.raises(ValueError, match="Unknown domain 'household-wealth'"):
            fresh.add_domain("household-wealth", config)
        incumbent_after = incumbent_outcome(fresh)
        assert incumbent_before == incumbent_after
        assert unselected.stem not in sys.modules

        observation = {
            "source_sha256": source_hashes,
            "declared_entry_points_sha256": hashlib.sha256(extension_points).hexdigest(),
            "selected_tree_modules": sorted(modules),
            "declared_provider_modules": sorted(declarations),
            "unselected_by_native_registry": sorted(modules - declarations),
            "admitted_domain_difference_after_provider_removal": sorted(admitted - after),
            "household_wealth": observed_average,
            "independent_household_wealth": float(independent_average),
            "incumbent_gdp_before": incumbent_before,
            "incumbent_gdp_after": incumbent_after,
        }
        (tmp_path / "native-observation.json").write_text(
            json.dumps(observation, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    finally:
        registry.clear()
        for name in modules:
            sys.modules.pop(name, None)


class _NamedEconomicsPlugin(EconomicsPlugin):
    """Real DomainPlugin implementation with a test-specific registry identity."""

    def __init__(self, name: str = "plg01-declared-later-good") -> None:
        super().__init__()
        self._test_name = name

    @property
    def metadata(self):
        return replace(super().metadata, name=self._test_name)


def test_builtin_import_error_is_reported_and_later_declared_and_dev_sources_survive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed builtin source is visible while later independent sources load."""
    dev_dir = tmp_path / "dev" / "selected"
    dev_dir.mkdir(parents=True)
    (dev_dir / "plugin.py").write_text(
        dedent(
            """\
            from polisyos.foundry.plugins.economics import EconomicsPlugin
            from dataclasses import replace

            class DevPlugin(EconomicsPlugin):
                @property
                def metadata(self):
                    return replace(super().metadata, name="plg01-dev-later-good")

            def create_plugin():
                return DevPlugin()
            """
        ),
        encoding="utf-8",
    )

    original_import = plugin_discovery.importlib.import_module

    def import_module(name, package=None):
        if name == "polisyos.foundry.plugins.economics":
            raise ImportError("bounded PLG-01 builtin import failure")
        return original_import(name, package)

    class EntryPoint:
        name = "plg01-declared-later-good"
        value = "fixture:Plugin"

        def load(self):
            return _NamedEconomicsPlugin

    monkeypatch.setattr(plugin_discovery.importlib, "import_module", import_module)
    monkeypatch.setattr(
        "polisyos.core.discovery.base.metadata.entry_points",
        lambda *args, **kwargs: [EntryPoint()],
    )
    with caplog.at_level("WARNING", logger=plugin_discovery.logger.name):
        plugins = discover_plugins(
            search_paths=[tmp_path / "dev"],
            package_prefix="plg01_no_matching_native_fixture_",
        )

    names = {plugin.metadata.name for plugin in plugins}
    assert "plg01-dev-later-good" in names
    assert "plg01-declared-later-good" in names
    assert "bounded PLG-01 builtin import failure" in caplog.text
    assert "polisyos.foundry.plugins.economics" in caplog.text


@pytest.mark.parametrize("bad_result", [None, object()], ids=["none", "object"])
def test_prefix_factory_failure_does_not_hide_later_prefix_plugin(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    bad_result: object,
) -> None:
    """Each prefix factory is isolated and the next valid distribution is retained."""
    good_name = "plg01-prefix-later-good"
    distributions = [
        SimpleNamespace(name="plg01-prefix-a-bad"),
        SimpleNamespace(name="plg01-prefix-z-good"),
    ]
    modules: dict[str, ModuleType] = {}
    for distribution, candidate in zip(
        distributions,
        (bad_result, _NamedEconomicsPlugin(good_name)),
    ):
        module_name = distribution.name.replace("-", "_")
        module = ModuleType(module_name)
        module.create_plugin = lambda candidate=candidate: candidate
        modules[module_name] = module

    monkeypatch.setattr(plugin_discovery.metadata, "distributions", lambda: distributions)
    real_import_module = plugin_discovery.importlib.import_module

    def import_module(name: str, package: str | None = None):
        if name in modules:
            return modules[name]
        return real_import_module(name, package)

    monkeypatch.setattr(plugin_discovery.importlib, "import_module", import_module)
    with caplog.at_level("WARNING", logger=plugin_discovery.logger.name):
        plugins = plugin_discovery._discover_distribution_plugins("plg01-prefix-")

    assert [plugin.metadata.name for plugin in plugins] == [good_name]
    assert "plg01-prefix-a-bad" in caplog.text


def test_discovery_does_not_swallow_base_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The source isolation boundary catches ordinary errors, not BaseException."""

    def interrupted_builtin():
        raise KeyboardInterrupt("PLG-01 sentinel interruption")

    monkeypatch.setattr(plugin_discovery, "_discover_builtin_plugins", interrupted_builtin)
    with pytest.raises(KeyboardInterrupt, match="PLG-01 sentinel interruption"):
        discover_plugins(package_prefix="plg01_no_matching_native_fixture_")
