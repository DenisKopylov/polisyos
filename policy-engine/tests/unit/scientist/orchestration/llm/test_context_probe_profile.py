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


@pytest.mark.parametrize("padding_bytes", [0, 1, 2, 3, 4, 503])
def test_context_probe_distinguishes_token_density_at_same_wire_size(padding_bytes: int) -> None:
    """A word probe cannot reuse an approval for a different byte stream."""
    config = GatewayLLMConfig(base_url="https://example.invalid/v1", api_key="")
    digits = ContextProbeProfile(
        max_completion_tokens=853, padding_bytes=padding_bytes, concise=False
    )
    assert "padding_pattern" not in digits.model_dump()
    words = digits.model_copy(update={"padding_pattern": "words"})
    assert ContextProbeProfile.model_validate_json(words.model_dump_json()) == words

    def sample(profile: ContextProbeProfile) -> dict:
        return config.synthetic_context_probe(
            ("span-1", "span-2"), profile="parametric", spec=profile, max_request_bytes=4096
        )

    first, second = sample(digits), sample(words)
    assert len(first["user"]) == len(second["user"])
    assert first["response_format"] == second["response_format"]
    assert json.loads(second["user"])["padding"] == ("pad " * padding_bytes)[:padding_bytes]
    assert (
        config.completion_input_sha256(model_name="model", request=first)
        == config.completion_input_sha256(model_name="model", request=second)
    ) is (padding_bytes == 0)
    with pytest.raises(ValueError):
        sample(words.model_copy(update={"padding_pattern": "custom"}))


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


@pytest.mark.parametrize("tokens,padding", [(1537, 0), (3073, 37)])
def test_connection_replays_only_selected_dimensions(tokens: int, padding: int) -> None:
    """Actual dispatch and the grant reader must reconstruct one identical request."""
    from polisyos.core.llm.context_schema import ConnectionProbeProfile
    from polisyos.scientist.orchestration.llm.probe_admission import _connection_ceiling

    config = GatewayLLMConfig(base_url="https://example.invalid/v1", api_key="")
    selected = ConnectionProbeProfile(max_completion_tokens=tokens, padding_bytes=padding)
    request = config.synthetic_chat_probe(
        profile="parametric", spec=selected, max_request_bytes=4096
    )
    payload = {"connection_probe": selected.model_dump(), "note": "drop-operator-text"}

    wire = None

    class Source(BytesIO):
        @property
        def member_size_bytes(self) -> int:
            return len(self.getvalue())

    @contextmanager
    def open_member(_ref: object, _name: object):
        yield Source(wire if wire is not None else json.dumps(payload).encode())

    binding = SimpleNamespace(
        operation_ref=SimpleNamespace(kind="scientist.gateway.chat_probe"),
        input_sha256=config.completion_input_sha256(model_name="m", request=request),
    )
    budget = SimpleNamespace(
        cas=SimpleNamespace(open_member=open_member),
        operation_binding=binding,
        tariff=SimpleNamespace(
            model="m",
            provider_route=config.base_url,
            max_completion_tokens=tokens,
            max_request_bytes=4096,
        ),
    )
    rebuilt = _synthetic_request(config, budget)
    assert rebuilt == request and "drop-operator-text" not in json.dumps(rebuilt)
    assert _connection_ceiling(budget, binding) == tokens
    assert _probe_answer_failure(rebuilt, "11") is None
    assert _probe_answer_failure(rebuilt, "11 cats") == "answer"
    budget.tariff.max_request_bytes = len(config._completion_bytes("m", request)) - 1
    with pytest.raises(LLMSettlementOwnershipError, match="synthetic_payload_required"):
        _synthetic_request(config, budget)
    budget.tariff.max_request_bytes = 4096
    wire = ('{"connection_probe":null,' + json.dumps(payload)[1:]).encode()
    with pytest.raises(ValueError, match="duplicate JSON object key"):
        _connection_ceiling(budget, binding)
    wire = None
    for mismatch in (
        {"padding_bytes": 1},
        {"max_completion_tokens": tokens + 1},
        {"schema_version": "v2"},
        {"prompt": "user"},
    ):
        payload["connection_probe"] = {**selected.model_dump(), **mismatch}
        with pytest.raises(ValueError):
            _connection_ceiling(budget, binding)
