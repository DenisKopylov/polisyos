"""Exercise bounded local JSON inputs across Scientist comparison routes."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

import pytest
from pydantic import ValidationError

from tools.ops_runners import _local_json_input as local_json
from tools.ops_runners import runtime_cli


@dataclass(frozen=True)
class _Route:
    command: str
    selector: str
    trust_kind: str | None = None
    extra: tuple[str, ...] = ()


_REQUEST_ROUTES = (
    _Route("generate-policy-candidates", "--request", "current"),
    _Route("replay-design-feedback", "--request", "feedback"),
    _Route("reach-policy-target", "--request"),
    _Route("compare-policy-stress", "--request"),
    _Route("search-scale", "--request"),
    _Route("n5-compare-models", "--request"),
    _Route("n5-compare-models", "--conditional-request"),
    _Route("compare-current-policy", "--request", "current"),
    _Route("compare-policy-history", "--request", "current"),
    _Route("search-measured-policy", "--request"),
    _Route(
        "compare-policy-values",
        "--request",
        extra=("--case-id", "case", "--scope-ref", "scope"),
    ),
)

_REF_ROUTES = (
    _Route("generate-policy-candidates", "--read", "current"),
    _Route("replay-design-feedback", "--read", "feedback"),
    _Route("reach-policy-target", "--read"),
    _Route("compare-policy-stress", "--read"),
    _Route("search-scale", "--read"),
    _Route("n5-compare-models", "--read"),
    _Route("n5-compare-models", "--read-conditional"),
    _Route("compare-current-policy", "--read", "current"),
    _Route("compare-policy-history", "--read", "current"),
    _Route("search-measured-policy", "--read"),
    _Route(
        "compare-policy-values",
        "--basis-ref",
        extra=("--case-id", "case", "--scope-ref", "scope"),
    ),
)

_CURRENT_TRUST = {"issuer": "local-test", "public_key_pem": "unused-test-key"}
_FEEDBACK_TRUST = {
    "search_trust": _CURRENT_TRUST,
    "reviewer_id": "local-reviewer",
    "reviewer_public_key_pem": "unused-reviewer-key",
    "case_id": "case",
    "valid_from": "2025-01-01T00:00:00Z",
    "valid_until": "2026-01-01T00:00:00Z",
    "followup_limit_usd": "0",
}


def _profile(path: Path, *, control_bytes: int, data_bytes: int) -> Path:
    path.write_text(
        json.dumps(
            {
                "schema_version": "polisyos.cli_local_json_input_limits.v1",
                "control": {
                    "max_bytes": control_bytes,
                    "max_depth": 64,
                    "max_elements": 20_000,
                    "max_manifest_bytes": control_bytes,
                },
                "data": {
                    "max_bytes": data_bytes,
                    "max_depth": 128,
                    "max_elements": 1_000_000,
                    "max_manifest_bytes": data_bytes,
                },
            }
        ),
        encoding="utf-8",
    )
    return path


def _trust_file(tmp_path: Path, kind: str) -> Path:
    path = tmp_path / f"{kind}-trust.json"
    value = _FEEDBACK_TRUST if kind == "feedback" else _CURRENT_TRUST
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def _arguments(
    route: _Route,
    *,
    tmp_path: Path,
    profile_path: Path,
    selected_path: Path,
    selector: str | None = None,
    trust_path: Path | None = None,
) -> list[str]:
    arguments = [
        "scientist",
        route.command,
        "--cas-root",
        str(tmp_path / "cas"),
        "--local-json-input-limits",
        str(profile_path),
        *route.extra,
    ]
    if route.trust_kind == "current":
        arguments.extend(("--trust", str(trust_path or _trust_file(tmp_path, "current"))))
    elif route.trust_kind == "feedback":
        arguments.extend(("--trust", str(trust_path or _trust_file(tmp_path, "feedback"))))
    arguments.extend((selector or route.selector, str(selected_path)))
    return arguments


def _assert_local_refusal(argv: list[str], *, capsys: pytest.CaptureFixture[str]) -> None:
    refusal: local_json.LocalJsonInputRefusalError | None = None
    try:
        result = runtime_cli.main(argv)
    except local_json.LocalJsonInputRefusalError as exc:
        refusal = exc
    else:
        assert result != 0
        captured = capsys.readouterr()
        assert "local_json_input_max_bytes_exceeded" in captured.err + captured.out
    if refusal is not None:
        assert "local_json_input_max_bytes_exceeded" in str(refusal)


@pytest.mark.parametrize(
    "route", _REQUEST_ROUTES, ids=lambda route: f"{route.command}-{route.selector}"
)
def test_scientist_request_limits_precede_json_parse_and_select_profile_once(
    route: _Route, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    profile_path = _profile(tmp_path / "limits.json", control_bytes=1024, data_bytes=128)
    request_path = tmp_path / "oversize-request.json"
    request_path.write_bytes(b"{" + b"x" * 400 + b"}")
    selected_profiles: list[Path] = []
    original_open = os.open

    def record_profile_open(path: str | bytes | os.PathLike[str], *args, **kwargs) -> int:
        if Path(path) == profile_path:
            selected_profiles.append(profile_path)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", record_profile_open)
    _assert_local_refusal(
        _arguments(
            route,
            tmp_path=tmp_path,
            profile_path=profile_path,
            selected_path=request_path,
        ),
        capsys=capsys,
    )
    assert selected_profiles == [profile_path]


@pytest.mark.parametrize(
    "route", _REF_ROUTES, ids=lambda route: f"{route.command}-{route.selector}"
)
def test_scientist_selected_refs_use_control_limits_before_ref_parse(
    route: _Route, tmp_path: Path, capsys
) -> None:
    profile_path = _profile(tmp_path / "limits.json", control_bytes=1024, data_bytes=2048)
    ref_path = tmp_path / "oversize-ref.json"
    ref_path.write_bytes(b"{" + b"x" * 1400 + b"}")
    _assert_local_refusal(
        _arguments(
            route,
            tmp_path=tmp_path,
            profile_path=profile_path,
            selected_path=ref_path,
        ),
        capsys=capsys,
    )


@pytest.mark.parametrize(
    ("route", "trust_payload"),
    [
        (_Route("generate-policy-candidates", "--request", "current"), _CURRENT_TRUST),
        (_Route("replay-design-feedback", "--request", "feedback"), _FEEDBACK_TRUST),
        (_Route("compare-current-policy", "--request", "current"), _CURRENT_TRUST),
        (_Route("compare-policy-history", "--request", "current"), _CURRENT_TRUST),
    ],
    ids=("candidate-trust", "feedback-trust", "current-policy-trust", "history-trust"),
)
def test_scientist_trust_inputs_use_control_limits_before_trust_parse(
    route: _Route,
    trust_payload: dict[str, object],
    tmp_path: Path,
    capsys,
) -> None:
    profile_path = _profile(tmp_path / "limits.json", control_bytes=1024, data_bytes=2048)
    trust_path = tmp_path / "oversize-trust.json"
    trust_path.write_bytes(json.dumps({**trust_payload, "padding": "x" * 1400}).encode("utf-8"))
    request_path = tmp_path / "not-read-before-trust.json"
    _assert_local_refusal(
        _arguments(
            route,
            tmp_path=tmp_path,
            profile_path=profile_path,
            selected_path=request_path,
            trust_path=trust_path,
        ),
        capsys=capsys,
    )


def test_data_and_control_profiles_remain_distinct(tmp_path: Path) -> None:
    profile_path = _profile(tmp_path / "limits.json", control_bytes=128, data_bytes=512)
    selected_path = tmp_path / "same-json.json"
    selected_path.write_text(json.dumps({"padding": "x" * 180}), encoding="utf-8")

    data_route = _Route("reach-policy-target", "--request")
    with pytest.raises(ValidationError):
        runtime_cli.main(
            _arguments(
                data_route,
                tmp_path=tmp_path,
                profile_path=profile_path,
                selected_path=selected_path,
            )
        )

    control_route = _Route("reach-policy-target", "--read")
    with pytest.raises(
        local_json.LocalJsonInputRefusalError,
        match="local_json_input_max_bytes_exceeded",
    ):
        runtime_cli.main(
            _arguments(
                control_route,
                tmp_path=tmp_path,
                profile_path=profile_path,
                selected_path=selected_path,
            )
        )


def test_policy_values_trust_config_and_current_policy_rule_ref_are_control_inputs(
    tmp_path: Path, capsys
) -> None:
    profile_path = _profile(tmp_path / "limits.json", control_bytes=1024, data_bytes=2048)
    oversized = tmp_path / "oversize-control.json"
    oversized.write_bytes(b"{" + b"x" * 1400 + b"}")

    values_route = _Route(
        "compare-policy-values",
        "--request",
        extra=("--case-id", "case", "--scope-ref", "scope", "--trust-config", str(oversized)),
    )
    _assert_local_refusal(
        _arguments(
            values_route,
            tmp_path=tmp_path,
            profile_path=profile_path,
            selected_path=tmp_path / "request-not-read.json",
        ),
        capsys=capsys,
    )

    selected_rule = _Route(
        "compare-current-policy",
        "--read",
        "current",
        extra=("--selected-rule-ref", str(oversized)),
    )
    _assert_local_refusal(
        _arguments(
            selected_rule,
            tmp_path=tmp_path,
            profile_path=profile_path,
            selected_path=tmp_path / "comparison-ref-not-read.json",
        ),
        capsys=capsys,
    )
