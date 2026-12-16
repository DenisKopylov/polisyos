from __future__ import annotations

import polisyos.scientist.methods.search as search_mod
from polisyos.scientist.nodes.builtins import decide as decide_mod


def test_scientist_public_surface_does_not_export_legacy_shortcuts() -> None:
    assert not hasattr(search_mod, "LegacySearchServiceAdapter")
    assert not hasattr(search_mod, "SearchController")
    assert not hasattr(search_mod, "SearchConfig")
    assert "RunPolicyFunnelLevel5Node" not in getattr(decide_mod, "__all__", [])
    assert "RunPolicyPromotionNode" not in getattr(decide_mod, "__all__", [])


def test_debug_report_readback_uses_the_governance_owners_profile_and_loader() -> None:
    from polisyos import scientist
    from polisyos.runtime.http.services import debug
    from polisyos.scientist.governance import report

    assert scientist.GOVERNANCE_REPORT_OWNER_PROFILE is report.GOVERNANCE_REPORT_OWNER_PROFILE
    assert scientist.load_governance_report_artifact is report.load_governance_report_artifact
    assert debug.GOVERNANCE_REPORT_OWNER_PROFILE is report.GOVERNANCE_REPORT_OWNER_PROFILE
    assert debug.load_governance_report_artifact is report.load_governance_report_artifact
