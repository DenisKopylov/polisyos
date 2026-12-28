"""The provider probe uses one selected profile for both wire and reader."""

import json
from contextlib import contextmanager
from io import BytesIO
from types import SimpleNamespace

import pytest

from polisyos.core.llm import LLMSettlementOwnershipError
from polisyos.core.llm.context_schema import ContextProbeProfile
from polisyos.scientist.orchestration.llm.factory import (
    GatewayLLMConfig,
    _probe_answer_failure,
    _synthetic_request,
)


@pytest.mark.parametrize("tokens", [1_217, 8_192, 65_537])
def test_parametric_probe_uses_selected_dimensions_and_format(tokens: int) -> None:
    """Different permitted ceilings reuse the same versioned construction path."""
    config = GatewayLLMConfig(base_url="https://example.invalid/v1", api_key="")
    labels = ("span-1", "span-2")
    spec = ContextProbeProfile(max_completion_tokens=tokens, padding_bytes=501, concise=True)
    request = config.synthetic_context_probe(
        labels, profile="parametric", spec=spec, max_request_bytes=4096
    )
    assert request["max_tokens"] == tokens
    assert len(json.loads(request["user"])["padding"].encode()) == 501
    assert (
        request["response_format"]["json_schema"]["schema"]["properties"]["explanation"][
            "maxLength"
        ]
        == 500
    )
    length = len(json.dumps(request, separators=(",", ":"), ensure_ascii=False).encode())
    assert (
        config.synthetic_context_probe(
            labels, profile="parametric", spec=spec, max_request_bytes=length
        )
        == request
    )
    with pytest.raises(ValueError, match="request_bytes_exceeded"):
        config.synthetic_context_probe(
            labels, profile="parametric", spec=spec, max_request_bytes=length - 1
        )
    correct = json.dumps({"explanation": "x" * 500, "citation_ids": labels, "difference": "11"})
    assert _probe_answer_failure(request, correct) is None
    too_long = json.dumps({"explanation": "x" * 501, "citation_ids": labels, "difference": "11"})
    assert _probe_answer_failure(request, too_long) == "json_schema"


def test_parametric_probe_rejects_unvalidated_or_mixed_profiles() -> None:
    """Copied profiles cannot smuggle invalid limits or arbitrary requests."""
    config = GatewayLLMConfig(base_url="https://example.invalid/v1", api_key="")
    labels = ("span-1",)
    valid = ContextProbeProfile(max_completion_tokens=817, padding_bytes=512, concise=True)
    with pytest.raises(ValueError):
        config.synthetic_context_probe(
            labels,
            profile="parametric",
            spec=valid.model_copy(update={"padding_bytes": -1}),
            max_request_bytes=4096,
        )
    with pytest.raises(ValueError):
        config.synthetic_context_probe(
            labels,
            profile="parametric",
            spec=valid.model_copy(update={"schema_version": "unknown"}),
            max_request_bytes=4096,
        )
    with pytest.raises(ValueError):
        config.synthetic_context_probe(labels, profile="concise", spec=valid)
    with pytest.raises(ValueError):
        config.synthetic_context_probe(labels, profile="parametric", spec=valid)
    with pytest.raises(ValueError):
        ContextProbeProfile.model_validate({**valid.model_dump(), "prompt": "user data"})


def test_reconstructed_probe_rejects_tariff_schema_and_version_substitution() -> None:
    """The route reconstructs dimensions and never relays operation text."""
    config = GatewayLLMConfig(base_url="https://example.invalid/v1", api_key="")
    profile = ContextProbeProfile(max_completion_tokens=8192, padding_bytes=5001, concise=True)
    request = config.synthetic_context_probe(
        ("span-1",), profile="parametric", spec=profile, max_request_bytes=16384
    )
    schema = request["response_format"]
    operation = {"context_probe": profile.model_dump(), "untrusted_text": "DO NOT SEND ME"}

    class Content(BytesIO):
        @property
        def member_size_bytes(self) -> int:
            return len(self.getvalue())

    class Store:
        def get_bytes(self, _ref: object) -> bytes:
            return json.dumps(schema).encode()

        @contextmanager
        def open_member(self, _ref: object, _member: object):
            yield Content(json.dumps(operation).encode())

    budget = SimpleNamespace(
        cas=Store(),
        tariff=SimpleNamespace(max_completion_tokens=8192, max_request_bytes=16384, model="m"),
        operation_binding=SimpleNamespace(
            operation_ref=SimpleNamespace(kind="scientist.gateway.schema_probe"),
            result_schema_ref=object(),
            input_sha256=config.completion_input_sha256(model_name="m", request=request),
        ),
    )
    rebuilt = _synthetic_request(config, budget)
    assert rebuilt == request and "DO NOT SEND ME" not in json.dumps(rebuilt)
    budget.tariff.max_completion_tokens = 8191
    with pytest.raises(LLMSettlementOwnershipError, match="gateway_probe_schema_invalid"):
        _synthetic_request(config, budget)
    budget.tariff.max_completion_tokens = 8192
    operation["context_probe"]["concise"] = False
    with pytest.raises(LLMSettlementOwnershipError, match="gateway_probe_schema_invalid"):
        _synthetic_request(config, budget)
    operation["context_probe"]["concise"] = True
    operation["context_probe"]["schema_version"] = "unknown"
    with pytest.raises(LLMSettlementOwnershipError, match="gateway_probe_schema_invalid"):
        _synthetic_request(config, budget)
