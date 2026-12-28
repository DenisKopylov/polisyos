from __future__ import annotations

import subprocess
import sys
import textwrap


def test_reference_rest_facade_exports_stay_lazy_and_resolve_to_their_owner() -> None:
    script = textwrap.dedent(
        """\
        import importlib
        import sys

        facade = importlib.import_module("polisyos.fabric.connectors")
        owner_name = "polisyos.fabric.connectors.reference.rest_json"
        assert "GenericRESTConnector" not in vars(facade)

        connector = facade.GenericRESTConnector
        assert owner_name in sys.modules
        owner = importlib.import_module(owner_name)
        assert connector is owner.GenericRESTConnector
        for name in (
            "GenericRESTConnector",
            "require_canonical_rest_page_owner",
            "rest_connection_scope_fingerprint",
        ):
            assert name in facade.__all__
            expected = getattr(owner, name)
            assert getattr(facade, name) is expected
            assert vars(facade)[name] is expected

        try:
            facade.missing_reference_rest_export
        except AttributeError:
            pass
        else:
            raise AssertionError("unknown facade export was resolved")
        """
    )
    subprocess.run([sys.executable, "-B", "-c", script], check=True)
