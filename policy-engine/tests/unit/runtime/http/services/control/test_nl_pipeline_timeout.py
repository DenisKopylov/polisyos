"""Check the shared wall-clock budget of the two NL execution routes."""

import threading

import pytest

from polisyos.runtime.http.services.control.nl_pipeline import _nl_pipeline_timeout_seconds


def test_nl_timeout_resolves_the_explicit_duration_before_the_global_default(monkeypatch):
    monkeypatch.delenv("POLISYOS_NL_PIPELINE_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("POLISYOS_RUN_CORO_SYNC_TIMEOUT_SECONDS", raising=False)
    assert _nl_pipeline_timeout_seconds() == 1800
    monkeypatch.setenv("POLISYOS_RUN_CORO_SYNC_TIMEOUT_SECONDS", "0.25")
    assert _nl_pipeline_timeout_seconds() == 0.25
    monkeypatch.setenv("POLISYOS_NL_PIPELINE_TIMEOUT_SECONDS", "240.5")
    assert _nl_pipeline_timeout_seconds() == 240.5


@pytest.mark.parametrize(
    "invalid", ["", "bad", "NaN", "-1", "0", "inf", str(threading.TIMEOUT_MAX)]
)
def test_invalid_nl_timeout_cannot_widen_the_selected_bound(invalid, monkeypatch):
    monkeypatch.setenv("POLISYOS_NL_PIPELINE_TIMEOUT_SECONDS", invalid)
    with pytest.raises(ValueError, match="nl_pipeline_timeout_invalid"):
        _nl_pipeline_timeout_seconds()
