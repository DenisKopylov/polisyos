"""Shared controlled candidate-scenario inputs for served N4→N5 tests.

The fixture remains candidate-only: the replay changes one integer parameter and
records its exact target/outcome path; the configured model is a declared synthetic
SCM and does not establish empirical grounding, source time, S8, or N9 authority.
"""

from __future__ import annotations

import copy
import gzip
import hashlib
import json
import math
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from polisyos.common.serialization import extract_llm_json_object
from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.canon import content_hash
from polisyos.core.llm.response import _recorded_usage_payload, _usage_quantity
from polisyos.ir.artifacts import ArtifactStore
from polisyos.pdc import gy_content_hash
from polisyos.runtime.quality.design_problem import (
    DESIGN_PROBLEM_CURRENT_SCHEMA_VERSION,
    AuthorityProfile,
    CandidateLever,
    CandidateLeverSpace,
    DesignConstraint,
    DesignObjective,
    DesignProblem,
    DesignStakeholder,
    EvidenceAcquisitionNeeds,
    EvidenceNeed,
    JurisdictionTimeSemantics,
    NLProvenance,
    OutcomeOfInterest,
)
from polisyos.runtime.quality.generation_cycle import CandidateGroundingObservation
from polisyos.runtime.quality.intervention_atom_binding import InterventionAtomBinding
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState

if TYPE_CHECKING:
    import pytest

    from polisyos.core.artifacts import ArtifactRef
    from polisyos.ir.kernel import SlotSpec


from tools.quality.validation import (
    check_layer3_gy_design_generation_contract as n4_contract,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

ProviderUsageBasis = Literal[
    "explicit_new_synthetic_values_from_source_counters_not_measured_usage",
    "explicit_new_fixed_fixture_values_not_provider_measured",
]
SOURCE_COUNTER_USAGE_BASIS: ProviderUsageBasis = (
    "explicit_new_synthetic_values_from_source_counters_not_measured_usage"
)
FIXED_FIXTURE_USAGE_BASIS: ProviderUsageBasis = (
    "explicit_new_fixed_fixture_values_not_provider_measured"
)
_SYNTHETIC_SCOPE_REVIEW_ID = "synthetic_population_scope_review"


def _synthetic_scope_review(report: dict[str, Any], request: dict[str, Any]) -> str:
    """Issue a new synthetic scope objection to the exact requested frame and bundle."""
    messages = request["messages"]
    (message,) = tuple(item["content"] for item in messages if item["role"] == "user")
    frame_text, separator, bundle_text = message.partition(
        "\nTRINITY BUNDLE TO REVIEW (copy ir_ref exactly: "
    )
    declared_ref, bundle_start, bundle_text = bundle_text.partition("):\n")
    bundle_text, bundle_end, _details = bundle_text.partition("\n\nREVIEW DEPTH: ")
    if not (
        separator
        and bundle_start
        and bundle_end
        and frame_text.startswith("\nPROBLEM FRAME:\n")
        and declared_ref == content_hash(bundle_text)
    ):
        raise ValueError("synthetic_scope_review_request_unbound")
    frame_id = json.loads(frame_text.removeprefix("\nPROBLEM FRAME:\n"))["frame_id"]
    if not isinstance(frame_id, str) or not frame_id:
        raise ValueError("synthetic_scope_review_frame_unbound")
    return json.dumps({**report, "ir_ref": declared_ref, "problem_frame_ref": frame_id})


@dataclass(frozen=True)
class SyntheticCandidateProviderProfile:
    """Explicit candidate-only provider inputs, never a historical billing replay.

    Each row is an immutable JSON string carrying its exact parent response key,
    controlled output identity, source model and synthetic usage declaration.
    Existing agent validators and cost settlement remain the actual consumers.
    """

    model_id: str
    profile_selection_ref: str
    source_recording_id: str
    source_recording_content_hash: str
    controlled_recording_content_hash: str
    response_rows: tuple[tuple[str, str], ...]
    evidence_root: Path
    usage_basis: ProviderUsageBasis = SOURCE_COUNTER_USAGE_BASIS
    bound_subject_ref: str | None = None
    expected_compiled_profile_selection_ref: str | None = None
    # Compiler scope preapproval replaces this frozen profile. Keep the
    # child route as declared state so replacement retains the selected owner.
    child_completion: Callable[..., dict[str, Any]] | None = None

    def __post_init__(self) -> None:
        if self.usage_basis not in (SOURCE_COUNTER_USAGE_BASIS, FIXED_FIXTURE_USAGE_BASIS):
            raise ValueError("synthetic_provider_usage_basis_unknown")
        if self.bound_subject_ref is not None and (
            not isinstance(self.bound_subject_ref, str)
            or len(self.bound_subject_ref) != 71
            or not self.bound_subject_ref.startswith("sha256:")
            or any(char not in "0123456789abcdef" for char in self.bound_subject_ref[7:])
        ):
            raise ValueError("synthetic_provider_bound_subject_invalid")
        if self.expected_compiled_profile_selection_ref is not None and (
            not isinstance(self.expected_compiled_profile_selection_ref, str)
            or len(self.expected_compiled_profile_selection_ref) != 71
            or not self.expected_compiled_profile_selection_ref.startswith("sha256:")
            or any(
                char not in "0123456789abcdef"
                for char in self.expected_compiled_profile_selection_ref[7:]
            )
        ):
            raise ValueError("synthetic_provider_expected_compiled_selection_invalid")
        from polisyos.scientist.orchestration.llm._n4_request import _STAGES

        if {stage for stage, _ in self.response_rows} != _STAGES or len(self.response_rows) != len(
            _STAGES
        ):
            raise ValueError("synthetic_provider_stage_set_incomplete")
        for _stage, encoded in self.response_rows:
            row = json.loads(encoded)
            if row.get("status") != "success" or row.get("source_model_id") != self.model_id:
                raise ValueError("synthetic_provider_response_source_incompatible")
            if gy_content_hash(row.get("raw_response")) != row.get("raw_response_hash"):
                raise ValueError("synthetic_provider_response_content_mismatch")
            usage = row.get("usage")
            if (
                not isinstance(usage, dict)
                or usage.get("usage_status") != "known"
                or _usage_quantity(usage).status != "known"
                or row.get("usage_declaration")
                != "new_synthetic_test_input_not_provider_measurement"
                or row.get("legacy_counter_availability") != "not_established"
            ):
                raise ValueError("synthetic_provider_usage_not_established")
            if not row.get("parent_response_hash") or not row.get("parent_role"):
                raise ValueError("synthetic_provider_response_lineage_missing")

    def descriptor(self) -> dict[str, Any]:
        """Return the declared input identity without copying source payloads."""
        rows = [
            {"stage": stage, "response_sha256": hashlib.sha256(encoded.encode()).hexdigest()}
            for stage, encoded in self.response_rows
        ]
        descriptor = {
            "schema_version": "test.synthetic_candidate_provider.v1",
            "source_recording_id": self.source_recording_id,
            "source_recording_content_hash": self.source_recording_content_hash,
            "controlled_recording_content_hash": self.controlled_recording_content_hash,
            "configured_model": self.model_id,
            "profile_selection_ref": self.profile_selection_ref,
            "usage_basis": self.usage_basis,
            "cost_scope": "current_configured_model_estimate_not_historical_billing",
            "authority": "candidate_only_not_external_evidence",
            "stages": rows,
        }
        if self.bound_subject_ref is not None:
            descriptor["bound_subject_ref"] = self.bound_subject_ref
        if self.expected_compiled_profile_selection_ref is not None:
            descriptor["expected_compiled_profile_selection_ref"] = (
                self.expected_compiled_profile_selection_ref
            )
        return descriptor

    def completion(
        self,
        request: dict[str, Any],
        *,
        raw_request: bytes,
        compiled_problem_ref: str | None,
    ) -> dict[str, Any]:
        """Validate a source-issued complete request and select its declared response."""
        from polisyos.scientist.orchestration.llm._n4_request import _read_payload

        context = _read_payload(request)
        if compiled_problem_ref is None or context["subject_ref"] != compiled_problem_ref:
            raise ValueError("synthetic_provider_compiled_problem_not_bound")
        if self.bound_subject_ref is not None and context["subject_ref"] != self.bound_subject_ref:
            raise ValueError("synthetic_provider_bound_subject_mismatch")
        if request.get("model") != self.model_id:
            raise ValueError("synthetic_provider_model_mismatch")
        encoded = dict(self.response_rows).get(context["stage"])
        if encoded is None:
            raise ValueError("synthetic_provider_stage_unavailable")
        row = json.loads(encoded)
        content = row["raw_response"]
        if context["stage"] == "critic" and row["raw_response_hash"] != row["parent_response_hash"]:
            report = extract_llm_json_object(content)
            if (
                report.get("report_id") == _SYNTHETIC_SCOPE_REVIEW_ID
                and "ir_ref" not in report
                and "problem_frame_ref" not in report
            ):
                content = _synthetic_scope_review(report, request)
        completion = {
            "id": "synthetic-n4-" + context["context_id"],
            "object": "chat.completion",
            "model": self.model_id,
            "provider": "controlled_synthetic_stage_provider",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": dict(row["usage"]),
        }
        exchange = self.evidence_root / uuid4().hex
        exchange.mkdir(parents=True, exist_ok=False)
        response_bytes = json.dumps(completion, sort_keys=True).encode()
        for name, data in (("request.json.gz", raw_request), ("response.json.gz", response_bytes)):
            with (
                (exchange / name).open("xb") as stream,
                gzip.GzipFile(fileobj=stream, mode="wb", mtime=0) as compressed,
            ):
                compressed.write(data)
        receipt = {
            "profile": self.descriptor(),
            "source_response": {
                "parent_role": row["parent_role"],
                "parent_response_hash": row["parent_response_hash"],
                "controlled_response_hash": row["raw_response_hash"],
                "source_model_id": row["source_model_id"],
            },
            "producer_context": context,
            "request_bytes_sha256": hashlib.sha256(raw_request).hexdigest(),
            "serialized_response_bytes_sha256": hashlib.sha256(response_bytes).hexdigest(),
            "delivery": "serialized before send; actual receipt/settlement is a separate consumer",
        }
        with (exchange / "receipt.json").open("x", encoding="utf-8") as stream:
            stream.write(json.dumps(receipt, indent=2) + "\n")
        return completion


class ControlledCandidateGateway:
    """Small OpenAI-compatible local gateway for the real traced-client factory."""

    def __init__(self) -> None:
        from polisyos.runtime.quality.design_generation import derive_n4_candidate_child_problems

        self._lock = threading.Lock()
        self._recording: dict[str, object] | None = None
        self._problem: dict[str, object] | None = None
        self._compiler_reply_factory: (
            Callable[[Mapping[str, object]], Mapping[str, object]] | None
        ) = None
        self._compiler_request_bodies: list[bytes] = []
        self._gateway_request_count = 0
        self._n4_cursor = 0
        self._provider_profile: SyntheticCandidateProviderProfile | None = None
        self._compiled_problem_ref: str | None = None
        self._configured_child_selections: frozenset[str] = frozenset()
        self._share_recording_with_children = False
        self._derived_subjects: dict[str, tuple[str, str, str]] = {}
        self._active_root_result_ref: str | None = None
        self._direct_fixture_subjects: frozenset[str] = frozenset()
        self._canonical_child_derivation = derive_n4_candidate_child_problems

        class Handler(BaseHTTPRequestHandler):
            owner: ControlledCandidateGateway

            def do_GET(self) -> None:  # noqa: N802
                if self.path != "/v1/models":
                    self._send_json(404, {"error": "not_found"})
                    return
                with self.owner._lock:
                    self.owner._gateway_request_count += 1
                    recording = self.owner._recording
                    self.owner._n4_cursor = 0
                if recording is None:
                    self._send_json(503, {"error": "fixture_not_selected"})
                    return
                self._send_json(
                    200,
                    {"data": [{"id": recording["model_id"], "object": "model"}]},
                )

            def do_POST(self) -> None:  # noqa: N802
                if self.path != "/v1/chat/completions":
                    self._send_json(404, {"error": "not_found"})
                    return
                with self.owner._lock:
                    self.owner._gateway_request_count += 1
                try:
                    raw_request = self.rfile.read(int(self.headers["Content-Length"]))
                    request = json.loads(raw_request)
                except KeyError, TypeError, ValueError, json.JSONDecodeError:
                    self._send_json(400, {"error": "malformed_request"})
                    return
                if not isinstance(request, dict):
                    self._send_json(400, {"error": "malformed_request"})
                    return
                compiler_name = self._compiler_tool_name(request)
                if compiler_name is not None:
                    with self.owner._lock:
                        self.owner._compiler_request_bodies.append(bytes(raw_request))
                        problem = self.owner._problem
                        compiler_reply_factory = self.owner._compiler_reply_factory
                        self.owner._n4_cursor = 0
                    if problem is None:
                        self._send_json(503, {"error": "fixture_not_selected"})
                        return
                    compiler_arguments: Mapping[str, object] = problem
                    if compiler_reply_factory is not None:
                        compiler_arguments = compiler_reply_factory(copy.deepcopy(request))
                    if not isinstance(compiler_arguments, Mapping):
                        self._send_json(502, {"error": "compiler_fixture_reply_invalid"})
                        return
                    completion = {
                        "id": "synthetic-design-problem-completion",
                        "object": "chat.completion",
                        "model": request.get("model"),
                        "provider": "controlled_local_gateway",
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "id": "synthetic-design-problem-tool-call",
                                            "type": "function",
                                            "function": {
                                                "name": compiler_name,
                                                "arguments": json.dumps(
                                                    dict(compiler_arguments),
                                                    sort_keys=True,
                                                    separators=(",", ":"),
                                                ),
                                            },
                                        }
                                    ],
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                    }
                    self._send_json(200, completion)
                    return

                with self.owner._lock:
                    profile = self.owner._provider_profile
                    compiled_problem_ref = self.owner._compiled_problem_ref
                if profile is not None:
                    try:
                        metadata = request.get("metadata")
                        direct_metadata_requested = isinstance(metadata, dict) and (
                            "fixture_subject_ref" in metadata or "fixture_stage" in metadata
                        )
                        if direct_metadata_requested:
                            if set(metadata) != {"fixture_subject_ref", "fixture_stage"}:
                                raise ValueError(
                                    "synthetic_direct_provider_fixture_metadata_invalid"
                                )
                            direct_subject = metadata.get("fixture_subject_ref")
                            if (
                                not isinstance(direct_subject, str)
                                or len(direct_subject) != 71
                                or not direct_subject.startswith("sha256:")
                                or any(
                                    char not in "0123456789abcdef" for char in direct_subject[7:]
                                )
                                or metadata.get("fixture_stage") != "draft"
                            ):
                                raise ValueError(
                                    "synthetic_direct_provider_fixture_metadata_invalid"
                                )
                            with self.owner._lock:
                                admitted = direct_subject in self.owner._direct_fixture_subjects
                                admitted_compiled_subject = self.owner._compiled_problem_ref
                            if not admitted or direct_subject != admitted_compiled_subject:
                                raise ValueError("synthetic_direct_provider_subject_not_admitted")
                            completion = profile.completion(
                                request,
                                raw_request=raw_request,
                                compiled_problem_ref=direct_subject,
                            )
                        else:
                            from polisyos.scientist.orchestration.llm._n4_request import (
                                _read_payload,
                            )

                            subject = _read_payload(request)["subject_ref"]
                            respond = profile.completion
                            with self.owner._lock:
                                child = self.owner._derived_subjects.get(subject)
                                if (
                                    child is not None
                                    and child[0] == compiled_problem_ref
                                    and child[1] == self.owner._active_root_result_ref
                                    and child[2] in self.owner._configured_child_selections
                                ):
                                    compiled_problem_ref = subject
                                    if profile.child_completion is not None:
                                        respond = profile.child_completion
                                    elif not self.owner._share_recording_with_children:
                                        raise ValueError(
                                            "synthetic_provider_child_completion_missing"
                                        )
                            completion = respond(
                                request,
                                raw_request=raw_request,
                                compiled_problem_ref=compiled_problem_ref,
                            )
                    except (TypeError, ValueError) as exc:
                        self._send_json(
                            409, {"error": {"type": type(exc).__name__, "message": str(exc)}}
                        )
                        return
                    self._send_json(200, completion)
                    return

                with self.owner._lock:
                    recording = self.owner._recording
                    if recording is None:
                        response = None
                    else:
                        responses = recording.get("responses")
                        if not isinstance(responses, list) or self.owner._n4_cursor >= len(
                            responses
                        ):
                            response = None
                        else:
                            response = responses[self.owner._n4_cursor]
                            self.owner._n4_cursor += 1
                if not isinstance(response, dict):
                    self._send_json(502, {"error": "synthetic_response_exhausted"})
                    return
                if response.get("status") == "error":
                    error = response.get("error")
                    error_payload = error if isinstance(error, dict) else {}
                    self._send_json(
                        502,
                        {
                            "error": {
                                "type": error_payload.get("type") or "synthetic_gateway_error",
                                "code": error_payload.get("code"),
                                "message": error_payload.get("message")
                                or "controlled fixture provider error",
                            }
                        },
                    )
                    return
                content = response.get("raw_response")
                if not isinstance(content, str):
                    self._send_json(502, {"error": "synthetic_response_malformed"})
                    return
                completion = {
                    "id": "synthetic-candidate-completion",
                    "object": "chat.completion",
                    "model": request.get("model"),
                    "provider": "controlled_recorded_response",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": content},
                            "finish_reason": "stop",
                        }
                    ],
                }
                if "usage" in response:
                    completion["usage"] = _recorded_usage_payload(response["usage"])
                self._send_json(200, completion)

            @staticmethod
            def _compiler_tool_name(request: dict[str, object]) -> str | None:
                tools = request.get("tools")
                if not isinstance(tools, list):
                    return None
                for tool in tools:
                    if not isinstance(tool, dict):
                        continue
                    function = tool.get("function")
                    if not isinstance(function, dict):
                        continue
                    name = function.get("name")
                    if name == "emit_design_problem":
                        return name
                return None

            def _send_json(self, status: int, payload: object) -> None:
                body = json.dumps(payload, sort_keys=True).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format: str, *args: object) -> None:
                del args

        Handler.owner = self
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        """Return this test server's ephemeral OpenAI-compatible API root."""
        host, port = self._server.server_address
        return f"http://{host}:{port}/v1"

    def environment(self) -> dict[str, str]:
        """Return explicit local-only fixture configuration, never real credentials."""
        return {
            "POLISYOS_LLM_SIMULATION_MODE": "0",
            "POLISYOS_LLM_GATEWAY_BASE_URL": self.base_url,
            "POLISYOS_LLM_GATEWAY_API_KEY": "sk-synthetic-local-fixture-key",
            "POLISYOS_LLM_GATEWAY_MAX_RETRIES": "0",
            "POLISYOS_LLM_FALLBACK_URLS": "",
        }

    def __enter__(self) -> ControlledCandidateGateway:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def set_fixture(
        self,
        recording: dict[str, object],
        *,
        problem: object,
        provider_profile: SyntheticCandidateProviderProfile | None = None,
        compiler_reply_factory: (
            Callable[[Mapping[str, object]], Mapping[str, object]] | None
        ) = None,
    ) -> None:
        """Select a historical replay or explicit synthetic provider profile."""
        self._validate_recording(recording)
        if (
            provider_profile is not None
            and type(provider_profile) is not SyntheticCandidateProviderProfile
        ):
            raise TypeError("synthetic_provider_profile_untyped")
        if compiler_reply_factory is not None and not callable(compiler_reply_factory):
            raise TypeError("controlled_compiler_reply_factory_untyped")
        model_dump = getattr(problem, "model_dump", None)
        if not callable(model_dump):
            raise TypeError("controlled_gateway_problem_untyped")
        problem_payload = model_dump(mode="json")
        if not isinstance(problem_payload, dict):
            raise TypeError("controlled_gateway_problem_untyped")
        with self._lock:
            self._recording = copy.deepcopy(recording)
            self._problem = copy.deepcopy(problem_payload)
            self._compiler_reply_factory = compiler_reply_factory
            self._compiler_request_bodies.clear()
            self._n4_cursor = 0
            self._provider_profile = provider_profile
            self._compiled_problem_ref = None
            self._configured_child_selections = frozenset()
            self._share_recording_with_children = False
            self._derived_subjects = {}
            self._active_root_result_ref = None
            self._direct_fixture_subjects = frozenset()

    def preapprove_compiler_scope(
        self,
        *,
        problem: object,
        compiler_context: Mapping[str, object] | None = None,
        trusted_source_context: Mapping[str, object | None] | None = None,
    ) -> str:
        """Bind the configured compiler fixture before its first gateway request."""
        if type(problem) is not DesignProblem:
            raise TypeError("synthetic_provider_compiler_problem_untyped")
        if compiler_context is not None and not isinstance(compiler_context, Mapping):
            raise TypeError("synthetic_provider_compiler_context_untyped")
        if trusted_source_context is not None and not isinstance(trusted_source_context, Mapping):
            raise TypeError("synthetic_provider_trusted_source_context_untyped")
        with self._lock:
            if self._gateway_request_count:
                raise ValueError("synthetic_provider_scope_preapproval_after_request")
            if self._problem is None or self._provider_profile is None:
                raise ValueError("synthetic_provider_scope_fixture_missing")
            if self._compiler_reply_factory is not None:
                raise ValueError("synthetic_provider_compiler_reply_scope_not_static")
            if self._problem != problem.model_dump(mode="json"):
                raise ValueError("synthetic_provider_scope_fixture_payload_mismatch")
            profile = self._provider_profile
            if profile.expected_compiled_profile_selection_ref is not None:
                raise ValueError("synthetic_provider_scope_already_preapproved")
            expected_selection_ref = _expected_compiled_profile_selection_ref(
                problem,
                compiler_context={} if compiler_context is None else compiler_context,
                trusted_source_context=(
                    {} if trusted_source_context is None else trusted_source_context
                ),
            )
            self._provider_profile = replace(
                profile,
                expected_compiled_profile_selection_ref=expected_selection_ref,
            )
            return expected_selection_ref

    def configure_compiler_reply(
        self,
        factory: Callable[[Mapping[str, object]], Mapping[str, object]] | None,
    ) -> None:
        """Select a controlled external compiler reply without changing N4 inputs."""
        if factory is not None and not callable(factory):
            raise TypeError("controlled_compiler_reply_factory_untyped")
        with self._lock:
            self._compiler_reply_factory = factory

    def compiler_request_bodies(self) -> tuple[bytes, ...]:
        """Return captured compiler HTTP bodies, excluding headers and credentials."""
        with self._lock:
            return tuple(bytes(body) for body in self._compiler_request_bodies)

    def admit_compiled_problem(self, problem: object) -> None:
        """Bind the actual validated compiler product before profiled N4 calls."""
        from polisyos.runtime.quality.cycle_substrate import cycle_job_profile_selection_ref

        with self._lock:
            profile = self._provider_profile
            if profile is None:
                return
            if type(problem) is not DesignProblem:
                raise TypeError("synthetic_provider_compiler_product_untyped")
            expected_selection_ref = (
                profile.expected_compiled_profile_selection_ref or profile.profile_selection_ref
            )
            if cycle_job_profile_selection_ref(problem) != expected_selection_ref:
                raise ValueError("synthetic_provider_compiler_semantic_scope_mismatch")
            if self._problem is None or (
                problem.nl_provenance.raw_request != self._problem["nl_provenance"]["raw_request"]
            ):
                raise ValueError("synthetic_provider_compiler_request_mismatch")
            selected_ref = gy_content_hash(problem.model_dump(mode="json"))
            self._derived_subjects = {}
            self._active_root_result_ref = None
            self._compiled_problem_ref = selected_ref

    def admit_direct_fixture_subject(self, subject_ref: str) -> None:
        """Admit one exact direct-fixture subject already bound as the compiled problem."""
        if (
            not isinstance(subject_ref, str)
            or len(subject_ref) != 71
            or not subject_ref.startswith("sha256:")
            or any(char not in "0123456789abcdef" for char in subject_ref[7:])
        ):
            raise ValueError("synthetic_direct_provider_subject_not_admitted")
        with self._lock:
            if self._compiled_problem_ref != subject_ref:
                raise ValueError("synthetic_direct_provider_subject_not_admitted")
            self._direct_fixture_subjects = self._direct_fixture_subjects | {subject_ref}

    def configure_child_profile_selections(
        self, selection_refs: Sequence[str], *, share_recording_with_children: bool = False
    ) -> None:
        """Opt into the exact prepared child profile family, retaining root-only defaults."""
        refs = tuple(selection_refs)
        if (
            not refs
            or len(refs) != len(set(refs))
            or any(
                not isinstance(ref, str)
                or len(ref) != 71
                or not ref.startswith("sha256:")
                or any(char not in "0123456789abcdef" for char in ref[7:])
                for ref in refs
            )
        ):
            raise ValueError("synthetic_provider_child_profile_family_invalid")
        with self._lock:
            self._configured_child_selections = frozenset(refs)
            self._share_recording_with_children = share_recording_with_children is True
            self._derived_subjects = {}
            self._active_root_result_ref = None

    def has_compiled_root(self, problem: object) -> bool:
        """Recognize the actual admitted root without trusting raw lineage labels."""
        if type(problem) is not DesignProblem:
            return False
        with self._lock:
            return self._compiled_problem_ref == gy_content_hash(problem.model_dump(mode="json"))

    def admit_actual_child_family(
        self, *, parent_problem: object, root_result: object, children: object
    ) -> bool:
        """Validate every read, returning true only for a newly installed family.

        Reopening the profile set does not supersede an owner-reissued child.
        A fresh compiler admission or a different result replaces the subjects.
        """
        from polisyos.runtime.quality.cycle_substrate import generic_n4_child_profile_selection_ref
        from polisyos.runtime.quality.design_generation import (
            GenerationUnderAResult,
            N4CandidateChildProblem,
        )

        if (
            type(parent_problem) is not DesignProblem
            or type(root_result) is not GenerationUnderAResult
            or type(children) is not tuple
            or any(type(child) is not N4CandidateChildProblem for child in children)
        ):
            raise TypeError("synthetic_provider_child_source_untyped")
        with self._lock:
            profile = self._provider_profile
            root_ref = self._compiled_problem_ref
            configured = self._configured_child_selections
        if (
            profile is None
            or root_ref != gy_content_hash(parent_problem.model_dump(mode="json"))
            or root_result.design_problem_ref != root_ref
            or root_result.model_id != profile.model_id
            or root_result.status != "generated"
        ):
            raise ValueError("synthetic_provider_child_root_not_admitted")
        expected = self._canonical_child_derivation(
            parent_problem, root_result, model_id=profile.model_id
        )
        if expected != children:
            raise ValueError("synthetic_provider_child_derivation_mismatch")
        result_ref = gy_content_hash(root_result.model_dump(mode="json"))
        entries: dict[str, tuple[str, str, str]] = {}
        for child in children:
            selection = generic_n4_child_profile_selection_ref(
                child.problem,
                parent_problem_ref=root_ref,
                source_result_ref=child.source_result_ref,
                source_atom_refs=child.source_atom_refs,
                semantic_ref=child.semantic_ref,
            )
            entries[gy_content_hash(child.problem.model_dump(mode="json"))] = (
                root_ref,
                result_ref,
                selection,
            )
        if len(entries) != len(configured) or {row[2] for row in entries.values()} != configured:
            raise ValueError("synthetic_provider_child_profile_family_mismatch")
        with self._lock:
            if (
                root_ref != self._compiled_problem_ref
                or configured != self._configured_child_selections
            ):
                raise ValueError("synthetic_provider_child_root_changed")
            if self._active_root_result_ref == result_ref:
                # Subject keys may have advanced. Parent, result and the exact
                # selected profile set must still be the same.
                if len(self._derived_subjects) != len(entries) or set(
                    self._derived_subjects.values()
                ) != set(entries.values()):
                    raise ValueError("synthetic_provider_reissued_family_incomplete")
                return False
            self._active_root_result_ref = result_ref
            self._derived_subjects = entries
            return True

    def admit_reissued_child_selection(
        self,
        *,
        previous_selection: object,
        selection: object,
        provider_profile: SyntheticCandidateProviderProfile,
        previous_child: object,
        reissued_child: object,
        child_sources_by_problem_ref: dict[str, object],
        child_profiles_by_problem_ref: dict[str, tuple[str, SyntheticCandidateProviderProfile]],
        allowed_selection_refs: set[str],
    ) -> None:
        """Replace one admitted child only after the canonical owner reissues it."""
        from polisyos.runtime.quality.cycle_substrate import (
            cycle_job_design_problem_ref,
            generic_n4_child_profile_selection_ref,
        )
        from polisyos.runtime.quality.design_generation import N4CandidateChildProblem
        from polisyos.runtime.quality.generic_simulation_admission import (
            GenericCycleSimulationChildSelectionV1,
        )

        if (
            type(previous_selection) is not GenericCycleSimulationChildSelectionV1
            or type(selection) is not GenericCycleSimulationChildSelectionV1
            or type(previous_child) is not N4CandidateChildProblem
            or type(reissued_child) is not N4CandidateChildProblem
            or type(provider_profile) is not SyntheticCandidateProviderProfile
            or not isinstance(child_sources_by_problem_ref, dict)
            or not isinstance(child_profiles_by_problem_ref, dict)
            or not isinstance(allowed_selection_refs, set)
        ):
            raise TypeError("synthetic_provider_reissued_child_binding_untyped")
        previous_subject_ref = cycle_job_design_problem_ref(previous_selection.problem)
        subject_ref = cycle_job_design_problem_ref(selection.problem)
        previous_selection_ref = generic_n4_child_profile_selection_ref(
            previous_selection.problem,
            parent_problem_ref=previous_selection.parent_problem_ref,
            source_result_ref=previous_selection.source_result_ref,
            source_atom_refs=previous_selection.source_atom_refs,
            semantic_ref=previous_selection.semantic_ref,
        )
        selection_ref = generic_n4_child_profile_selection_ref(
            selection.problem,
            parent_problem_ref=selection.parent_problem_ref,
            source_result_ref=selection.source_result_ref,
            source_atom_refs=selection.source_atom_refs,
            semantic_ref=selection.semantic_ref,
        )
        if (
            subject_ref == previous_subject_ref
            or previous_selection.problem == selection.problem
            or selection.full_child_problem_ref != subject_ref
            or selection.profile_selection_ref != selection_ref
            or previous_selection.full_child_problem_ref != previous_subject_ref
            or previous_selection.profile_selection_ref != previous_selection_ref
            or previous_selection.parent_problem_ref != selection.parent_problem_ref
            or previous_selection.parent_problem != selection.parent_problem
            or previous_selection.parent_handoff != selection.parent_handoff
            or previous_selection.parent_ref != selection.parent_ref
            or previous_selection.node_ref != selection.node_ref
            or previous_selection.source_result_ref != selection.source_result_ref
            or previous_selection.source_atom_refs != selection.source_atom_refs
            or previous_selection.semantic_ref != selection.semantic_ref
            or previous_selection.n4_source_ref != selection.n4_source_ref
            or previous_selection.n4_child_profile_family_ref
            != selection.n4_child_profile_family_ref
            or previous_child.problem != previous_selection.problem
            or previous_child.source_result_ref != previous_selection.source_result_ref
            or previous_child.source_atom_refs != previous_selection.source_atom_refs
            or previous_child.semantic_ref != previous_selection.semantic_ref
            or reissued_child.problem != selection.problem
            or reissued_child.source_result_ref != selection.source_result_ref
            or reissued_child.source_atom_refs != selection.source_atom_refs
            or reissued_child.semantic_ref != selection.semantic_ref
            or provider_profile.profile_selection_ref != selection_ref
            or provider_profile.bound_subject_ref != subject_ref
        ):
            raise ValueError("synthetic_provider_reissued_child_lineage_mismatch")

        def source_receipts(
            profile: SyntheticCandidateProviderProfile,
        ) -> tuple[tuple[str, str | None, str | None, str | None], ...]:
            rows = []
            for stage, encoded in profile.response_rows:
                row = json.loads(encoded)
                rows.append(
                    (
                        stage,
                        row.get("parent_role"),
                        row.get("parent_response_hash"),
                        row.get("source_model_id"),
                    )
                )
            return tuple(rows)

        with self._lock:
            registered = self._derived_subjects.get(previous_subject_ref)
            old_binding = child_profiles_by_problem_ref.get(previous_subject_ref)
            registered_child = child_sources_by_problem_ref.get(previous_subject_ref)
            if (
                registered is None
                or old_binding is None
                or registered_child is not previous_child
                or subject_ref in child_sources_by_problem_ref
            ):
                raise ValueError("synthetic_provider_reissued_child_previous_binding_missing")
            parent_ref, result_ref, registered_selection_ref = registered
            old_selection_ref, old_profile = old_binding
            if (
                parent_ref != self._compiled_problem_ref
                or result_ref != self._active_root_result_ref
                or parent_ref != previous_selection.parent_problem_ref
                or result_ref != previous_selection.source_result_ref
                or registered_selection_ref != previous_selection_ref
                or old_selection_ref != previous_selection_ref
                or old_profile.profile_selection_ref != previous_selection_ref
                or old_profile.bound_subject_ref != previous_subject_ref
                or selection_ref not in self._configured_child_selections
                or selection_ref not in allowed_selection_refs
                or subject_ref in self._derived_subjects
                or subject_ref in child_profiles_by_problem_ref
                or provider_profile.model_id != old_profile.model_id
                or provider_profile.source_recording_id != old_profile.source_recording_id
                or provider_profile.source_recording_content_hash
                != old_profile.source_recording_content_hash
                or provider_profile.usage_basis != old_profile.usage_basis
                or source_receipts(provider_profile) != source_receipts(old_profile)
            ):
                raise ValueError("synthetic_provider_reissued_child_currentness_mismatch")

            replacement_subjects = dict(self._derived_subjects)
            del replacement_subjects[previous_subject_ref]
            replacement_subjects[subject_ref] = (parent_ref, result_ref, selection_ref)
            replacement_bindings = dict(child_profiles_by_problem_ref)
            del replacement_bindings[previous_subject_ref]
            replacement_bindings[subject_ref] = (selection_ref, provider_profile)
            replacement_sources = dict(child_sources_by_problem_ref)
            del replacement_sources[previous_subject_ref]
            replacement_sources[subject_ref] = reissued_child
            self._derived_subjects = replacement_subjects
            child_profiles_by_problem_ref.clear()
            child_profiles_by_problem_ref.update(replacement_bindings)
            child_sources_by_problem_ref.clear()
            child_sources_by_problem_ref.update(replacement_sources)
            allowed_selection_refs.add(selection_ref)

    @staticmethod
    def _validate_recording(recording: dict[str, object]) -> None:
        n4_contract._validate_recording_fixture(recording)  # type: ignore[arg-type]


def _source_role_shape_pair(
    recording: dict[str, Any],
    controlled: dict[str, Any],
    *,
    role: str,
    payload_key: str,
    payload_type: type,
) -> tuple[int, dict[str, Any], dict[str, Any]]:
    """Select a matching source/overlay row by role and parsed payload shape."""
    source_rows = recording.get("responses")
    controlled_rows = controlled.get("responses")
    if (
        not isinstance(source_rows, list)
        or not isinstance(controlled_rows, list)
        or len(source_rows) != len(controlled_rows)
    ):
        raise ValueError("synthetic_provider_stage_response_set_mismatch")
    model_id = recording.get("model_id")
    candidates: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    for index, (source, selected) in enumerate(zip(source_rows, controlled_rows, strict=True)):
        if not isinstance(source, dict) or not isinstance(selected, dict):
            continue
        if (
            source.get("role") != role
            or selected.get("role") != role
            or source.get("status") != "success"
            or selected.get("status") != "success"
        ):
            continue
        if source.get("model_id") != model_id or selected.get("model_id") != model_id:
            raise ValueError("synthetic_provider_stage_model_identity_mismatch:" + role)
        payloads: list[dict[str, Any]] = []
        for row in (source, selected):
            raw = row.get("raw_response")
            if not isinstance(raw, str) or not raw.strip():
                raise ValueError("synthetic_provider_stage_response_bytes_missing:" + role)
            if row.get("raw_response_hash") != gy_content_hash(raw):
                raise ValueError("synthetic_provider_stage_response_hash_mismatch:" + role)
            try:
                payload = extract_llm_json_object(raw)
            except (TypeError, ValueError):
                break
            if not isinstance(payload.get(payload_key), payload_type):
                break
            payloads.append(payload)
        if len(payloads) == 2:
            candidates.append((index, source, selected))
    if not candidates:
        raise ValueError("synthetic_provider_stage_role_shape_not_established:" + role)
    if role == "formalizer":
        # The final successful formalizer occurrence is the producer output
        # consumed by the candidate path; earlier rows can be intermediate.
        return candidates[-1]
    return candidates[0]


def _bind_synthetic_scope_review_to_expected_frame(
    report: dict[str, Any],
    user_message: str,
    *,
    expected_problem_frame_id: str,
) -> str:
    """Bind one new synthetic scope review to its caller's exact problem frame."""
    if (
        report.get("report_id") != _SYNTHETIC_SCOPE_REVIEW_ID
        or "ir_ref" in report
        or "problem_frame_ref" in report
    ):
        raise ValueError("synthetic_scope_critic_response_not_new_unbound_review")
    content = _synthetic_scope_review(
        report,
        {"messages": [{"role": "user", "content": user_message}]},
    )
    bound_report = extract_llm_json_object(content)
    if bound_report.get("problem_frame_ref") != expected_problem_frame_id:
        raise ValueError("synthetic_scope_critic_wrong_problem_frame")
    return content


class _ControlledSyntheticScopeCriticReplayClient:
    """Replay a controlled fixture while binding only its newly authored critic row."""

    def __init__(
        self,
        recording: dict[str, Any],
        controlled: dict[str, Any],
        *,
        expected_problem_frame_id: str,
    ) -> None:
        n4_contract._validate_recording_fixture(recording)
        n4_contract._validate_recording_fixture(controlled)
        if (
            controlled.get("recording_source") != "synthetic_controlled_overlay_of_recorded_capture"
            or controlled.get("derived_from_recording_id") != recording.get("recording_id")
            or controlled.get("derived_from_content_hash")
            != recording.get("recording_content_hash")
            or controlled.get("recording_id") == recording.get("recording_id")
        ):
            raise ValueError("synthetic_scope_critic_parent_mismatch")
        if not isinstance(expected_problem_frame_id, str) or not expected_problem_frame_id:
            raise ValueError("synthetic_scope_critic_expected_problem_frame_missing")

        critic_index, source, selected = _source_role_shape_pair(
            recording,
            controlled,
            role="critic",
            payload_key="issues",
            payload_type=list,
        )
        if (
            source is selected
            or selected.get("derived_from_response_hash") != source.get("raw_response_hash")
            or selected.get("raw_response_hash") == source.get("raw_response_hash")
            or selected.get("call_index") != source.get("call_index")
        ):
            raise ValueError("synthetic_scope_critic_requires_fresh_overlay")
        report = extract_llm_json_object(str(selected.get("raw_response") or ""))
        if (
            report.get("report_id") != _SYNTHETIC_SCOPE_REVIEW_ID
            or "ir_ref" in report
            or "problem_frame_ref" in report
        ):
            raise ValueError("synthetic_scope_critic_response_not_new_unbound_review")

        self._critic_call_index = critic_index
        self._expected_problem_frame_id = expected_problem_frame_id
        self._replay = n4_contract.RecordedGenerationReplayClient(controlled)

    @property
    def _cursor(self) -> int:
        return self._replay._cursor

    @property
    def critic_call_index(self) -> int:
        """Return the sole replay position eligible for synthetic rebinding."""
        return self._critic_call_index

    async def list_model_ids(self, *, timeout: float | None = None) -> list[str]:
        return await self._replay.list_model_ids(timeout=timeout)

    async def generate(self, **kwargs: Any) -> Any:
        replay_index = self._replay._cursor
        response = await self._replay.generate(**kwargs)
        if replay_index != self._critic_call_index:
            return response
        user_message = kwargs.get("user")
        if not isinstance(user_message, str):
            raise ValueError("synthetic_scope_critic_current_request_missing")
        report = extract_llm_json_object(response.content)
        content = _bind_synthetic_scope_review_to_expected_frame(
            report,
            user_message,
            expected_problem_frame_id=self._expected_problem_frame_id,
        )
        if not isinstance(response.raw, dict):
            raise ValueError("synthetic_scope_critic_raw_response_unavailable")
        raw = dict(response.raw)
        raw["content"] = content
        return replace(response, content=content, raw=raw)


def _controlled_synthetic_scope_critic_replay_client(
    recording: dict[str, Any],
    controlled: dict[str, Any],
    *,
    expected_problem_frame_id: str,
) -> _ControlledSyntheticScopeCriticReplayClient:
    """Create the guarded replay client for a validated synthetic child review."""
    return _ControlledSyntheticScopeCriticReplayClient(
        recording,
        controlled,
        expected_problem_frame_id=expected_problem_frame_id,
    )


def _expected_compiled_profile_selection_ref(
    problem: DesignProblem,
    *,
    compiler_context: Mapping[str, object],
    trusted_source_context: Mapping[str, object | None] | None,
) -> str:
    """Precompute the compiler's exact profile scope from the configured fixture reply.

    The owner reader is applied before execution. Runtime admission later compares its
    independently produced problem with this fixed fixture-derived selection reference;
    it never adopts an arbitrary compiler result after the request has run.
    """
    from types import SimpleNamespace

    from polisyos.runtime.http.services.control.nl_pipeline import (
        _DESIGN_PROBLEM_TOOL_NAME,
        read_design_problem_compiler_response,
    )
    from polisyos.runtime.quality.cycle_substrate import cycle_job_profile_selection_ref

    raw_request = problem.nl_provenance.raw_request
    if not isinstance(raw_request, str) or not raw_request:
        raise ValueError("synthetic_provider_compiler_request_missing")
    configured_reply = problem.model_dump(mode="json")
    response = SimpleNamespace(
        tool_calls=(
            SimpleNamespace(
                name=_DESIGN_PROBLEM_TOOL_NAME,
                arguments=configured_reply,
            ),
        )
    )
    expected_compiled_problem = read_design_problem_compiler_response(
        response=response,
        nl_request=raw_request,
        context=compiler_context,
        trusted_source_context=trusted_source_context,
    )
    return cycle_job_profile_selection_ref(expected_compiled_problem)


def synthetic_controlled_candidate_provider_profile(
    recording: dict[str, Any],
    controlled: dict[str, Any],
    *,
    problem: DesignProblem,
    evidence_root: Path,
) -> SyntheticCandidateProviderProfile:
    """Declare new stage inputs from the exact controlled capture's parent rows.

    The selected successful bodies remain candidate software fixtures. Token
    magnitudes are explicitly new synthetic quantities, not recovered historical
    usage or billing; the normal traced client computes the current estimate.
    Compiler scope preapproval belongs to the gateway after it installs this profile.
    """
    n4_contract._validate_recording_fixture(recording)
    n4_contract._validate_recording_fixture(controlled)
    if (
        controlled.get("derived_from_recording_id") != recording["recording_id"]
        or controlled.get("derived_from_content_hash") != recording["recording_content_hash"]
        or len(controlled["responses"]) != len(recording["responses"])
    ):
        raise ValueError("synthetic_provider_controlled_parent_mismatch")
    # Provider stage bindings follow recorded role and typed payload shape;
    # capture positions differ across retained provider histories.
    stage_rows = (
        (
            "draft",
            _source_role_shape_pair(
                recording, controlled, role="draft", payload_key="interventions", payload_type=list
            ),
            "draft",
        ),
        (
            "drafter_multipass",
            _source_role_shape_pair(
                recording,
                controlled,
                role="drafter_multipass",
                payload_key="findings",
                payload_type=list,
            ),
            "drafter_multipass",
        ),
        (
            "drafter_consolidation",
            _source_role_shape_pair(
                recording, controlled, role="draft", payload_key="interventions", payload_type=list
            ),
            "draft",
        ),
        (
            "formalizer",
            _source_role_shape_pair(
                recording,
                controlled,
                role="formalizer",
                payload_key="policy_spec",
                payload_type=dict,
            ),
            "formalizer",
        ),
        (
            "critic",
            _source_role_shape_pair(
                recording, controlled, role="critic", payload_key="issues", payload_type=list
            ),
            "critic",
        ),
    )
    from polisyos.scientist.agent.drafter_models import _ConsolidationPayload

    rows = []
    for stage, (_index, source, selected), parent_role in stage_rows:
        source_raw = source["raw_response"]
        selected_raw = selected["raw_response"]
        selected_hash = selected["raw_response_hash"]
        if stage == "drafter_consolidation":
            # The retained draft identity belongs to the draft stage. A new
            # consolidated reply carries only the native consolidation fields.
            fields = _ConsolidationPayload.model_fields
            consolidation = {
                name: value
                for name, value in extract_llm_json_object(selected_raw).items()
                if name in fields
            }
            selected_raw = json.dumps(consolidation, sort_keys=True, separators=(",", ":"))
            selected_hash = gy_content_hash(selected_raw)
        quantity = _usage_quantity(source.get("usage"))
        if quantity.status != "known":
            raise ValueError("synthetic_provider_explicit_usage_values_invalid")
        row = {
            "status": "success",
            "source_model_id": recording["model_id"],
            "raw_response": selected_raw,
            "raw_response_hash": selected_hash,
            "usage": {
                "prompt_tokens": quantity.prompt_tokens,
                "completion_tokens": quantity.completion_tokens,
                "total_tokens": quantity.total_tokens,
                "usage_status": "known",
            },
            "legacy_counter_availability": "not_established",
            "usage_declaration": "new_synthetic_test_input_not_provider_measurement",
            "parent_role": parent_role,
            "parent_response_hash": source["raw_response_hash"],
        }
        rows.append((stage, json.dumps(row, sort_keys=True, separators=(",", ":"))))
    from polisyos.runtime.quality.cycle_substrate import cycle_job_profile_selection_ref

    return SyntheticCandidateProviderProfile(
        model_id=str(recording["model_id"]),
        profile_selection_ref=cycle_job_profile_selection_ref(problem),
        source_recording_id=str(recording["recording_id"]),
        source_recording_content_hash=str(recording["recording_content_hash"]),
        controlled_recording_content_hash=str(controlled["recording_content_hash"]),
        response_rows=tuple(rows),
        evidence_root=evidence_root,
    )


def _resolve_controlled_parent_slot(slot_id: str) -> str:
    """Resolve a test-parent alias using the existing controlled slot map."""

    from polisyos.ir.kernel import DEFAULT_SLOT_REGISTRY

    canonical_id = _CONTROLLED_SLOT_ALIASES.get(slot_id, slot_id)
    if canonical_id not in DEFAULT_SLOT_REGISTRY.slots:
        raise ValueError("controlled_n4_parent_slot_alias_not_established:" + slot_id)
    return canonical_id


def _current_compiler_problem(
    recording: dict[str, object],
    *,
    literal_constraint: bool = False,
    raw_request: str | None = None,
    outcome_variable: str | None = None,
    problem_statement: str | None = None,
):
    """Build a controlled current-schema parent without rewriting replay bytes.

    The selected recording supplies response bytes only; its historical problem
    scope remains unestablished and is never reused as the controlled parent identity.
    All callers receive this test fixture parent rather than an implied historical
    parent scope.
    """

    reconstructed = n4_contract._design_problem(recording)
    source_text = "all proposals remain candidate-only"
    assert source_text in reconstructed.nl_provenance.raw_request
    constraints = [
        constraint.model_copy(
            update={
                "description": (
                    source_text if literal_constraint else "All proposals remain candidate-only."
                ),
                "source_text": source_text,
            }
        )
        if constraint.constraint_id == "no_authority_without_a"
        else constraint
        for constraint in reconstructed.constraints
    ]
    problem_updates: dict[str, object] = {
        "schema_version": DESIGN_PROBLEM_CURRENT_SCHEMA_VERSION,
        "constraints": constraints,
    }
    if raw_request is not None:
        if source_text not in raw_request:
            raise ValueError("controlled_n4_parent_candidate_only_source_missing")
        problem_updates["nl_provenance"] = reconstructed.nl_provenance.model_copy(
            update={"raw_request": raw_request}
        )
    if outcome_variable is not None:
        problem_updates["outcome_of_interest"] = reconstructed.outcome_of_interest.model_copy(
            update={"target_variable": outcome_variable}
        )
    if problem_statement is not None:
        problem_updates["problem_statement"] = problem_statement
    problem = reconstructed.model_copy(update=problem_updates)
    # Controlled current-schema parents pass the complete owner validator;
    # fixture adapters must not rely on model_copy to establish validity.
    problem = DesignProblem.model_validate(problem.model_dump(mode="python"))
    recording_id = recording.get("recording_id")
    content_hash = recording.get("recording_content_hash")
    if not isinstance(recording_id, str) or not recording_id:
        raise ValueError("controlled_n4_parent_source_recording_id_missing")
    if not isinstance(content_hash, str) or not content_hash:
        raise ValueError("controlled_n4_parent_source_recording_hash_missing")

    source_levers = tuple(problem.candidate_lever_space.candidate_levers)
    resolved_levers = []
    lever_slot_resolutions: list[dict[str, str]] = []
    for lever in source_levers:
        canonical_slot = _resolve_controlled_parent_slot(lever.target_slot)
        resolved_levers.append(lever.model_copy(update={"target_slot": canonical_slot}))
        lever_slot_resolutions.append(
            {
                "lever_id": lever.lever_id,
                "operator_kind": lever.operator_kind,
                "instrument": lever.instrument,
                "source_target_slot": lever.target_slot,
                "resolved_target_slot": canonical_slot,
            }
        )
    if len(resolved_levers) != len(source_levers) or not resolved_levers:
        raise ValueError("controlled_n4_parent_lever_set_incomplete")

    scope_ref = gy_content_hash(
        {
            "schema_version": "controlled_n4_parent_scope_v1",
            "source_recording_id": recording_id,
            "source_recording_content_hash": content_hash,
            "reconstructed_problem": problem.model_dump(mode="json"),
            "allowed_operator_kinds": list(problem.candidate_lever_space.allowed_operator_kinds),
            "resolved_candidate_levers": [
                lever.model_dump(mode="json") for lever in resolved_levers
            ],
            "lever_slot_resolutions": lever_slot_resolutions,
        }
    )
    controlled_problem_id = "controlled_n4_parent_" + scope_ref.removeprefix("sha256:")[:24]
    scope_declaration = {
        "purpose": "controlled_test_fixture_only",
        "scope_status": "declared_controlled_fixture",
        "historical_scope_status": "not_established",
        "source_recording_id": recording_id,
        "source_recording_content_hash": content_hash,
        "reconstructed_problem_id": problem.design_problem_id,
        "parent_problem_id": controlled_problem_id,
        "parent_scope_ref": scope_ref,
        "lever_slot_resolutions": lever_slot_resolutions,
    }
    return problem.model_copy(
        update={
            "design_problem_id": controlled_problem_id,
            "candidate_lever_space": problem.candidate_lever_space.model_copy(
                update={"candidate_levers": resolved_levers}
            ),
            "runtime_hints": {
                **problem.runtime_hints,
                "n4_controlled_parent_scope": scope_declaration,
            },
        }
    )


def _controlled_formalizer_action(
    responses: object,
    response_index: int,
    *,
    expected_kind: str,
) -> tuple[dict[str, object], dict[str, Any], dict[str, Any]]:
    """Select one typed action from a hash-bound successful formalizer row."""
    if not isinstance(responses, list) or not 0 <= response_index < len(responses):
        raise ValueError("controlled_formalizer_response_index_unresolved")
    response = responses[response_index]
    if (
        not isinstance(response, dict)
        or response.get("role") != "formalizer"
        or response.get("status") != "success"
    ):
        raise ValueError("controlled_formalizer_response_role_or_status_mismatch")
    raw = response.get("raw_response")
    recorded_hash = response.get("raw_response_hash")
    if not isinstance(raw, str) or not raw.strip() or recorded_hash != gy_content_hash(raw):
        raise ValueError("controlled_formalizer_response_bytes_not_hash_bound")
    payload = dict(extract_llm_json_object(raw))
    policy_spec = payload.get("policy_spec")
    if not isinstance(policy_spec, dict):
        raise ValueError("controlled_formalizer_policy_spec_not_object")
    interventions = policy_spec.get("interventions")
    if not isinstance(interventions, list) or any(
        not isinstance(row, dict) for row in interventions
    ):
        raise ValueError("controlled_formalizer_interventions_not_typed_list")
    selected = [row for row in interventions if row.get("kind") == expected_kind]
    if len(selected) != 1:
        raise ValueError("controlled_formalizer_expected_action_not_unique:" + expected_kind)
    if not isinstance(selected[0].get("params"), dict) or not isinstance(
        selected[0].get("notes"), list
    ):
        raise ValueError("controlled_formalizer_action_shape_not_established:" + expected_kind)
    return response, payload, selected[0]


def _replace_controlled_formalizer_payload(
    response: dict[str, object], payload: dict[str, Any]
) -> None:
    """Bind each rewritten controlled response and extracted payload to its new bytes."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    response["raw_response"] = encoded
    response["raw_response_hash"] = gy_content_hash(encoded)
    response["raw_llm_response"] = copy.deepcopy(payload)
    response["parsed"] = copy.deepcopy(payload)


def _controlled_formalizer_action_indices(
    responses: object, *, expected_kind: str
) -> tuple[int, ...]:
    """Select successful formalizer rows by parsed action shape, never position."""
    if not isinstance(responses, list):
        raise ValueError("controlled_formalizer_response_list_unresolved")
    indices: list[int] = []
    for index, response in enumerate(responses):
        if not isinstance(response, dict):
            continue
        if response.get("role") != "formalizer" or response.get("status") != "success":
            continue
        raw = response.get("raw_response")
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("controlled_formalizer_response_bytes_missing")
        if response.get("raw_response_hash") != gy_content_hash(raw):
            raise ValueError("controlled_formalizer_response_bytes_not_hash_bound")
        try:
            payload = extract_llm_json_object(raw)
        except (TypeError, ValueError):
            continue
        policy_spec = payload.get("policy_spec")
        if not isinstance(policy_spec, dict):
            continue
        interventions = policy_spec.get("interventions")
        if not isinstance(interventions, list) or any(
            not isinstance(row, dict) for row in interventions
        ):
            continue
        selected = [row for row in interventions if row.get("kind") == expected_kind]
        if not selected:
            continue
        if len(selected) != 1:
            raise ValueError("controlled_formalizer_expected_action_not_unique:" + expected_kind)
        if not isinstance(selected[0].get("params"), dict) or not isinstance(
            selected[0].get("notes"), list
        ):
            raise ValueError("controlled_formalizer_action_shape_not_established:" + expected_kind)
        indices.append(index)
    if not indices:
        raise ValueError("controlled_formalizer_expected_action_not_found:" + expected_kind)
    return tuple(indices)


def _declare_synthetic_scope_objection(scenario_critic: dict[str, Any]) -> None:
    """Issue a new, explicitly synthetic critique of a changed experimental target."""
    if scenario_critic.get("role") != "critic" or scenario_critic.get("status") != "success":
        raise ValueError("controlled_candidate_critic_source_invalid")
    scenario_critic["derived_from_response_hash"] = scenario_critic["raw_response_hash"]
    _replace_controlled_formalizer_payload(
        scenario_critic,
        {
            "report_id": _SYNTHETIC_SCOPE_REVIEW_ID,
            "verdict": "NEEDS_REVISION",
            "issues": [
                {
                    "issue_id": "unverified_eligibility",
                    "category": "alignment",
                    "severity": "warning",
                    "message": "The experiment has no independently established eligibility finding.",
                    "suggestion": "Establish the authorized population before use.",
                }
            ],
            "reflexion_hint": "Review the experimental target population.",
        },
    )


def _declare_controlled_draft(
    recording: dict[str, Any],
    controlled: dict[str, Any],
    *,
    overrides: dict[str, dict[str, Any]],
    new_scope_review: bool = False,
) -> None:
    """Declare the synthetic experiment before formalization, from the parent draft only.

    These are simulation inputs with no promise about historical eligibility or duration.
    Preserve the source row as a parent, never derive intent from a generated action.
    """
    _, source, selected = _source_role_shape_pair(
        recording, controlled, role="draft", payload_key="interventions", payload_type=list
    )
    if source is selected or selected["raw_response_hash"] != source["raw_response_hash"]:
        raise ValueError("controlled_draft_requires_fresh_overlay")
    draft = extract_llm_json_object(source["raw_response"])
    expected = {"tax_relief_rate", "procurement_shock_intensity", "credit_guarantee"}
    rows = draft["interventions"]
    if (
        len(rows) != len(expected)
        or {row.get("mechanism_type") for row in rows} != expected
        or not overrides.keys() <= expected
    ):
        raise ValueError("controlled_draft_source_actions_changed")
    actions = []
    for row in rows:
        kind = row["mechanism_type"]
        parameters = dict(row["parameters"])
        if kind == "tax_relief_rate":
            parameters.pop("duration_months", None)
        actions.append(
            {
                "name": row["name"],
                "description": f"Synthetic {kind} input for the candidate simulation.",
                "mechanism_type": kind,
                "parameters": overrides.get(kind, parameters),
            }
        )
    draft.update(
        draft_id="synthetic_controlled_draft",
        narrative="Evaluate the declared candidate actions in the simulation.",
        rationale="No historical population, duration or empirical effect is established.",
        alternatives_considered=[],
        interventions=actions,
    )
    _replace_controlled_formalizer_payload(selected, draft)
    # Sibling overlays still need the original issues to verify their own
    # source transformations. Only the final synthetic experiment opts in.
    if not new_scope_review:
        return
    _, source_review, selected_review = _source_role_shape_pair(
        recording, controlled, role="critic", payload_key="issues", payload_type=list
    )
    if source_review is selected_review:
        raise ValueError("controlled_candidate_critic_requires_fresh_overlay")
    _declare_synthetic_scope_objection(selected_review)


def _controlled_registered_tax_recording(
    recording: dict[str, object],
    *,
    outcome_variable: str,
    rate: int = 0,
    new_scope_review: bool = False,
) -> dict[str, object]:
    """Build a test-only tax action in the registered global slot and legal range.

    The source capture remains immutable and is retained as the overlay's parent.
    Integer zero is both inside the registered 0..0.5 action range and accepted by
    the existing exact-set-to candidate profile; this creates no real-world claim.
    """

    if type(rate) is not int or rate != 0:
        raise ValueError("controlled_registered_tax_rate_test_value_unsupported")
    controlled = copy.deepcopy(recording)
    base_recording_id = str(controlled.get("recording_id") or "recording")
    base_content_hash = str(controlled.get("recording_content_hash") or "")
    responses = controlled.get("responses")
    _declare_controlled_draft(
        recording,
        controlled,
        overrides={"tax_relief_rate": {"rate": rate}},
        new_scope_review=new_scope_review,
    )
    for index in _controlled_formalizer_action_indices(responses, expected_kind="tax_relief_rate"):
        response, trinity, tax_action = _controlled_formalizer_action(
            responses, index, expected_kind="tax_relief_rate"
        )
        tax_action["params"] = {"rate": rate}
        tax_action["notes"] = [
            "do.target=global.tax_rate sign=decrease "
            f"outcome={outcome_variable} "
            f"effect_path=global.tax_rate,{outcome_variable}"
        ]
        _replace_controlled_formalizer_payload(response, trinity)

    identity_seed = gy_content_hash(
        {
            "base_recording_id": base_recording_id,
            "base_content_hash": base_content_hash,
            "response_hashes": [
                item.get("raw_response_hash") for item in responses if isinstance(item, dict)
            ],
            "outcome_variable": outcome_variable,
            "rate": rate,
        }
    ).removeprefix("sha256:")[:20]
    fixture_id = f"synthetic_controlled_registered_tax_n4_{identity_seed}"
    controlled["fixture_id"] = fixture_id
    controlled["recording_id"] = fixture_id
    controlled["recording_source"] = "synthetic_controlled_overlay_of_recorded_capture"
    controlled["derived_from_recording_id"] = base_recording_id
    controlled["derived_from_content_hash"] = base_content_hash
    controlled["recording_content_hash"] = gy_content_hash(
        {key: value for key, value in controlled.items() if key != "recording_content_hash"}
    )
    n4_contract._validate_recording_fixture(controlled)
    return controlled


def _controlled_procurement_recording(
    recording: dict[str, object],
    *,
    outcome_variable: str,
    intensity: int = 1,
    new_scope_review: bool = False,
) -> dict[str, object]:
    """Return a new synthetic fixture identity for a controlled N4 replay overlay."""

    from polisyos.pdc import gy_content_hash

    controlled = copy.deepcopy(recording)
    base_recording_id = str(controlled.get("recording_id") or "recording")
    base_content_hash = str(controlled.get("recording_content_hash") or "")
    responses = controlled.get("responses")
    _declare_controlled_draft(
        recording,
        controlled,
        overrides={"procurement_shock_intensity": {"intensity": intensity}},
        new_scope_review=new_scope_review,
    )
    for index in _controlled_formalizer_action_indices(
        responses, expected_kind="procurement_shock_intensity"
    ):
        response, trinity, procurement = _controlled_formalizer_action(
            responses, index, expected_kind="procurement_shock_intensity"
        )
        procurement["params"] = {"intensity": intensity}
        procurement["notes"] = [
            "do.target=cells.distress_score sign=decrease "
            f"outcome={outcome_variable} "
            f"effect_path=cells.distress_score,{outcome_variable}"
        ]
        _replace_controlled_formalizer_payload(response, trinity)

    # Edited provider bytes are a synthetic test fixture, not the historical
    # provider capture. Give the overlay an identity derived from its changed
    # bytes and retain an explicit lineage pointer to the immutable source.
    identity_seed = gy_content_hash(
        {
            "base_recording_id": base_recording_id,
            "base_content_hash": base_content_hash,
            "response_hashes": [
                item.get("raw_response_hash") for item in responses if isinstance(item, dict)
            ],
            "outcome_variable": outcome_variable,
            "intensity": intensity,
        }
    ).removeprefix("sha256:")[:20]
    fixture_id = f"synthetic_controlled_n4_{identity_seed}"
    controlled["fixture_id"] = fixture_id
    controlled["recording_id"] = fixture_id
    controlled["recording_source"] = "synthetic_controlled_overlay_of_recorded_capture"
    controlled["derived_from_recording_id"] = base_recording_id
    controlled["derived_from_content_hash"] = base_content_hash

    controlled["recording_content_hash"] = gy_content_hash(
        {key: value for key, value in controlled.items() if key != "recording_content_hash"}
    )
    n4_contract._validate_recording_fixture(controlled)
    return controlled


_CONTROLLED_SLOT_ALIASES = {
    "agents_income": "agents.income",
    "agents_is_employed": "agents.is_employed",
    "cells_distress_score": "cells.distress_score",
    "employment_retention": "cells.employment",
    "employment_retention_rate": "cells.employment",
    "global_tax_rate": "global.tax_rate",
    "government_balance": "government.balance",
}


def _controlled_direct_ncm_outcome_state_paths(outcome_variable: str) -> dict[str, str]:
    """Name an explicit toy path only when the selected outcome has no registered path."""
    from polisyos.ir.kernel import DEFAULT_SLOT_REGISTRY

    canonical_id = _CONTROLLED_SLOT_ALIASES.get(outcome_variable, outcome_variable)
    if canonical_id in DEFAULT_SLOT_REGISTRY.slots:
        return {}
    return {outcome_variable: "market.total_supply"}


def _controlled_ncm_outcome_baseline_is_compatible(baseline: object, value_type: object) -> bool:
    """Check scalar baselines without conflating booleans and numbers."""
    value_type_name = getattr(value_type, "value", value_type)
    if value_type_name == "bool":
        return isinstance(baseline, bool)
    if value_type_name == "int":
        if isinstance(baseline, bool) or not isinstance(baseline, int):
            return False
    elif value_type_name == "decimal":
        if isinstance(baseline, bool) or not isinstance(baseline, (int, float, Decimal)):
            return False
    else:
        return False
    try:
        return math.isfinite(float(baseline))
    except (OverflowError, TypeError, ValueError):
        return False


def _controlled_ncm_outcome_payload_value(
    *,
    payload: Mapping[str, object],
    slot_spec: SlotSpec,
    baseline: object,
) -> object:
    """Materialize a scalar fixture baseline only on its registered state axis.

    The selected slot's owner-derived family must agree with its declared scope.
    Global outcomes remain scalar. A scoped outcome can use a scalar NCM
    baseline only when the exact registered state path already carries a
    singleton entity axis in the fixture seed. This is a candidate-only
    representation rule, not aggregation or broadcast semantics.
    """
    from polisyos.ir.kernel import SlotRegistry
    from polisyos.ir.kernel.slots import build_slot_family_manifest

    state_path = slot_spec.state_path
    if not isinstance(state_path, str) or not state_path.strip():
        raise ValueError("controlled_wmr_ncm_outcome_state_path_not_declared")
    parts = state_path.split(".")
    if any(not part for part in parts):
        raise ValueError("controlled_wmr_ncm_outcome_state_path_invalid")
    registry = SlotRegistry(slots={slot_spec.slot_id: slot_spec})
    family_manifest = build_slot_family_manifest(registry)
    (family,) = family_manifest.families.values()
    scope_name = getattr(slot_spec.scope, "value", slot_spec.scope)
    family_scope_name = getattr(family.scope, "value", family.scope)
    if family.scope != slot_spec.scope:
        raise ValueError(
            "controlled_wmr_ncm_outcome_scope_state_path_mismatch:"
            f"{scope_name}:{family_scope_name}:{state_path}"
        )

    current: object = payload
    missing = object()
    for part in parts:
        if not isinstance(current, Mapping) or part not in current:
            current = missing
            break
        current = current[part]
    if scope_name == "global":
        if current is not missing and isinstance(current, (list, tuple)):
            raise ValueError(
                "controlled_wmr_ncm_outcome_global_scope_entity_axis_mismatch:" + state_path
            )
        return baseline
    if current is missing or not isinstance(current, (list, tuple)):
        raise ValueError("controlled_wmr_ncm_outcome_entity_axis_not_established:" + state_path)
    if len(current) != 1:
        raise ValueError(
            "controlled_wmr_ncm_outcome_entity_axis_cardinality_not_supported:"
            f"{state_path}:{len(current)}"
        )
    if isinstance(current, list):
        return [baseline]
    return (baseline,)


def _controlled_auto_binding_id(slot_id: str) -> str:
    """Mirror the data-plane auto-binding identifier for collision checks."""
    return f"auto.{slot_id.replace('.', '_')}"


def _controlled_resolve_policy_slot_ids(
    policy_slot_ids: Sequence[str],
) -> tuple[tuple[str, str], ...]:
    """Preserve each requested identity and reject ambiguous fixture aliases."""
    resolved: list[tuple[str, str]] = []
    by_binding_id: dict[str, str] = {}
    by_canonical_id: dict[str, str] = {}
    for slot_id in policy_slot_ids:
        if not isinstance(slot_id, str) or not slot_id.strip():
            raise ValueError("controlled_wmr_policy_slot_id_invalid")
        if any(selected_id == slot_id for selected_id, _ in resolved):
            continue
        canonical_id = _CONTROLLED_SLOT_ALIASES.get(slot_id, slot_id)
        binding_id = _controlled_auto_binding_id(slot_id)
        prior_binding_id = by_binding_id.get(binding_id)
        if prior_binding_id is not None and prior_binding_id != slot_id:
            raise ValueError(
                "controlled_wmr_auto_binding_identity_collision:"
                f"{prior_binding_id}:{slot_id}:{binding_id}"
            )
        prior_canonical_id = by_canonical_id.get(canonical_id)
        if prior_canonical_id is not None and prior_canonical_id != slot_id:
            raise ValueError(
                "controlled_wmr_selected_slot_alias_collision:"
                f"{prior_canonical_id}:{slot_id}:{canonical_id}"
            )
        by_binding_id[binding_id] = slot_id
        by_canonical_id[canonical_id] = slot_id
        resolved.append((slot_id, canonical_id))
    return tuple(resolved)


def _controlled_selected_slot_specs(
    *,
    policy_slot_ids: Sequence[str],
    declared_ncm_outcomes: frozenset[str],
    candidate_baseline_state: Mapping[str, object] | None,
    candidate_outcome_state_paths: Mapping[str, str] | None,
    candidate_model_unit_ids: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build selected slots, preserving explicit candidate model unit assumptions."""
    from polisyos.ir.kernel import DEFAULT_SLOT_REGISTRY, SlotSpec, UnitRef

    resolved = _controlled_resolve_policy_slot_ids(policy_slot_ids)
    if not resolved:
        raise ValueError("controlled_wmr_policy_slots_missing")
    if candidate_baseline_state is not None and not isinstance(candidate_baseline_state, Mapping):
        raise ValueError("controlled_wmr_candidate_baseline_state_invalid")
    if candidate_outcome_state_paths is not None and not isinstance(
        candidate_outcome_state_paths, Mapping
    ):
        raise ValueError("controlled_wmr_candidate_outcome_state_paths_invalid")
    state_paths = dict(candidate_outcome_state_paths or {})
    requested_ids = {slot_id for slot_id, _ in resolved}
    if set(state_paths) - requested_ids:
        raise ValueError("controlled_wmr_unselected_candidate_outcome_state_path")
    if candidate_model_unit_ids is not None and not isinstance(candidate_model_unit_ids, Mapping):
        raise ValueError("controlled_wmr_candidate_model_units_invalid")
    model_units = dict(candidate_model_unit_ids or {})
    if any(
        not isinstance(slot_id, str)
        or not slot_id.strip()
        or not isinstance(unit_id, str)
        or not unit_id.strip()
        for slot_id, unit_id in model_units.items()
    ):
        raise ValueError("controlled_wmr_candidate_model_units_invalid")
    if set(model_units) - requested_ids:
        raise ValueError("controlled_wmr_unselected_candidate_model_unit")

    specs: dict[str, Any] = {}
    selected_state_paths: dict[str, str] = {}
    for slot_id, canonical_id in resolved:
        if canonical_id in DEFAULT_SLOT_REGISTRY.slots:
            canonical_slot = DEFAULT_SLOT_REGISTRY.slots[canonical_id]
            slot_spec = canonical_slot.model_copy(update={"slot_id": slot_id})
            declared_unit = model_units.get(slot_id)
            if declared_unit is not None:
                if canonical_slot.unit is not None and canonical_slot.unit.unit_id != declared_unit:
                    raise ValueError("controlled_wmr_registered_model_unit_mismatch:" + slot_id)
                if canonical_slot.unit is None:
                    slot_spec = slot_spec.model_copy(
                        update={"unit": UnitRef(unit_id=declared_unit)}
                    )
            if slot_id in declared_ncm_outcomes:
                value_type_name = getattr(
                    canonical_slot.value_type, "value", canonical_slot.value_type
                )
                if value_type_name not in {"bool", "int", "decimal"}:
                    raise ValueError(
                        "controlled_wmr_ncm_outcome_value_type_not_supported:" + slot_id
                    )
                baseline = (candidate_baseline_state or {}).get(slot_id)
                if not _controlled_ncm_outcome_baseline_is_compatible(
                    baseline, canonical_slot.value_type
                ):
                    raise ValueError(
                        "controlled_wmr_ncm_outcome_baseline_not_established:" + slot_id
                    )
                if not isinstance(slot_spec.state_path, str) or not slot_spec.state_path.strip():
                    raise ValueError(
                        "controlled_wmr_ncm_outcome_state_path_not_declared:" + slot_id
                    )
                if slot_id in state_paths and state_paths[slot_id] != slot_spec.state_path:
                    raise ValueError(
                        "controlled_wmr_registered_ncm_outcome_state_path_mismatch:" + slot_id
                    )
            elif slot_id in state_paths:
                raise ValueError(
                    "controlled_wmr_candidate_outcome_state_path_not_ncm_output:" + slot_id
                )
        else:
            baseline = (candidate_baseline_state or {}).get(slot_id)
            state_path = state_paths.get(slot_id)
            if slot_id not in declared_ncm_outcomes:
                raise ValueError("controlled_wmr_ncm_outcome_not_declared:" + slot_id)
            if not _controlled_ncm_outcome_baseline_is_compatible(baseline, "decimal"):
                raise ValueError("controlled_wmr_ncm_outcome_baseline_not_established:" + slot_id)
            if not isinstance(state_path, str) or not state_path.strip():
                raise ValueError("controlled_wmr_ncm_outcome_state_path_not_declared:" + slot_id)
            template = DEFAULT_SLOT_REGISTRY.slots["global.tax_rate"]
            slot_spec = SlotSpec.model_validate(
                {
                    **template.model_dump(mode="python"),
                    "slot_id": slot_id,
                    "unit": UnitRef(unit_id=model_units.get(slot_id, "synthetic_score")),
                    "kind": "stock",
                    "state_path": state_path,
                    "description": (
                        "Explicit candidate-only toy outcome input from the selected persisted "
                        "NCM baseline; it carries no measurement or calibration claim."
                    ),
                    "reset_rule": "carry",
                }
            )
        if slot_spec.state_path is not None:
            prior_slot = selected_state_paths.get(slot_spec.state_path)
            if prior_slot is not None and prior_slot != slot_id:
                raise ValueError(
                    "controlled_wmr_selected_state_path_collision:"
                    f"{prior_slot}:{slot_id}:{slot_spec.state_path}"
                )
            selected_state_paths[slot_spec.state_path] = slot_id
        specs[slot_id] = slot_spec
    direct_outcome_ids = {
        slot_id
        for slot_id, canonical_id in resolved
        if canonical_id not in DEFAULT_SLOT_REGISTRY.slots
    }
    if not direct_outcome_ids.issubset(state_paths):
        raise ValueError("controlled_wmr_candidate_outcome_state_paths_mismatch")
    if set(specs) != requested_ids:
        raise ValueError("controlled_wmr_selected_slot_registry_incomplete")
    return specs


def _controlled_declared_ncm_outcomes(
    *,
    artifact_store: ArtifactStore,
    ncm_view_refs: Sequence[Any],
    tenant_id: str,
    cell_id: str,
) -> frozenset[str]:
    """Read selected NCM declarations from their exact owner-persisted CAS refs."""
    if not ncm_view_refs:
        return frozenset()
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.ir.analytics.ncm import load_ncm_spec

    declared: set[str] = set()
    ir_store = _ensure_ir_artifact_store(artifact_store)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        for ref in ncm_view_refs:
            manifest = artifact_store.get_manifest(ref)
            if (
                getattr(manifest, "kind", None) != "ir.ncm_spec"
                or getattr(manifest, "media_type", None) != "application/json"
            ):
                raise ValueError("controlled_wmr_selected_ncm_ref_kind_mismatch")
            selected_ncm = load_ncm_spec(ir_store, ref)
            equation_variables = {
                equation.variable for equation in selected_ncm.structural_equations
            }
            declared.update(set(selected_ncm.endogenous_vars) & equation_variables)
    return frozenset(declared)


def _controlled_set_payload_path(
    payload: dict[str, Any], path: str, value: object, *, replace_existing: bool = False
) -> None:
    """Set one validated candidate path, optionally replacing its fixture baseline leaf."""
    parts = path.split(".")
    if any(not part for part in parts):
        raise ValueError("controlled_wmr_candidate_outcome_state_path_invalid")
    current = payload
    for part in parts[:-1]:
        child = current.setdefault(part, {})
        if not isinstance(child, dict):
            raise ValueError("controlled_wmr_candidate_outcome_state_path_conflict:" + path)
        current = child
    if parts[-1] in current and not replace_existing:
        raise ValueError("controlled_wmr_candidate_outcome_state_path_conflict:" + path)
    current[parts[-1]] = value


_CONTROLLED_SYNTHETIC_SKG_VERSION_ID = 1
_CONTROLLED_SYNTHETIC_SKG_VERSION_COUNT = 1


@dataclass(frozen=True)
class ControlledSKGSourceSelection:
    """Exact owner-resolved identity for one read-only controlled SKG source."""

    db_path: Path
    version_id: int
    snapshot_ref: str
    sha256: str
    schema_sha256: str


def _controlled_skg_source_observation(db_path: Path) -> tuple[int, str, str, str]:
    """Observe version, ref, bytes, and schema through read-only owner APIs."""
    import duckdb

    from polisyos.data_forge.read_api.academic import SKGQuery

    resolved_path = db_path.resolve()
    if not resolved_path.is_file():
        raise ValueError("controlled_selected_skg_source_missing")
    if resolved_path.with_name(resolved_path.name + ".wal").exists():
        raise ValueError("controlled_selected_skg_source_wal_unbound")
    before_stat = resolved_path.stat()
    before_identity = (
        before_stat.st_dev,
        before_stat.st_ino,
        before_stat.st_size,
        before_stat.st_mtime_ns,
    )
    before_sha256 = hashlib.sha256(resolved_path.read_bytes()).hexdigest()
    try:
        with duckdb.connect(str(resolved_path), read_only=True) as connection:
            schema_rows = tuple(
                (str(table), str(column), str(data_type))
                for table, column, data_type in connection.execute(
                    "SELECT table_name, column_name, data_type "
                    "FROM information_schema.columns "
                    "WHERE table_catalog=current_database() AND table_schema='main' "
                    "ORDER BY table_name, ordinal_position"
                ).fetchall()
            )
            versions = tuple(
                int(row[0])
                for row in connection.execute(
                    "SELECT version_id FROM main.ac_skg_versions ORDER BY version_id"
                ).fetchall()
            )
    except (duckdb.Error, OSError, TypeError, ValueError) as exc:
        raise ValueError("controlled_selected_skg_source_schema_unresolved") from exc
    required_columns = {
        ("ac_skg_edges", "edge_id"),
        ("ac_skg_edges", "src"),
        ("ac_skg_edges", "dst"),
        ("ac_skg_variables", "canonical_name"),
        ("ac_skg_versions", "version_id"),
    }
    if not required_columns.issubset({(table, column) for table, column, _ in schema_rows}):
        raise ValueError("controlled_selected_skg_source_schema_incomplete")
    if versions != (_CONTROLLED_SYNTHETIC_SKG_VERSION_ID,):
        raise ValueError("controlled_selected_skg_source_version_set_mismatch")
    query = SKGQuery(db_path=resolved_path, index_dir=resolved_path.parent / "index")
    try:
        version_id = query.latest_skg_version_id()
        if version_id is None or not query.has_skg_version_id(version_id=version_id):
            raise ValueError("controlled_selected_skg_source_version_unresolved")
        snapshot_ref = query.skg_snapshot_ref(version_id=version_id)
    finally:
        query.close()
    if version_id != _CONTROLLED_SYNTHETIC_SKG_VERSION_ID or snapshot_ref is None:
        raise ValueError("controlled_selected_skg_source_version_unresolved")
    after_stat = resolved_path.stat()
    after_identity = (
        after_stat.st_dev,
        after_stat.st_ino,
        after_stat.st_size,
        after_stat.st_mtime_ns,
    )
    after_sha256 = hashlib.sha256(resolved_path.read_bytes()).hexdigest()
    if before_identity != after_identity or before_sha256 != after_sha256:
        raise ValueError("controlled_selected_skg_source_changed_during_read")
    schema_sha256 = hashlib.sha256(
        json.dumps(schema_rows, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    return version_id, snapshot_ref, before_sha256, schema_sha256


def _capture_controlled_skg_source(db_path: Path) -> ControlledSKGSourceSelection:
    """Bind the new controlled source only after its real reader resolves it."""
    version_id, snapshot_ref, sha256, schema_sha256 = _controlled_skg_source_observation(db_path)
    return ControlledSKGSourceSelection(
        db_path=db_path.resolve(),
        version_id=version_id,
        snapshot_ref=snapshot_ref,
        sha256=sha256,
        schema_sha256=schema_sha256,
    )


def _validate_controlled_skg_source(
    selected_source: ControlledSKGSourceSelection,
) -> ControlledSKGSourceSelection:
    """Refuse any changed, malformed, or differently versioned selected source."""
    from polisyos.runtime.quality.world_model_record import _parse_skg_snapshot_ref

    if type(selected_source) is not ControlledSKGSourceSelection:
        raise TypeError("controlled_selected_skg_source_untyped")
    parsed = _parse_skg_snapshot_ref(selected_source.snapshot_ref)
    if (
        parsed.db_path.resolve() != selected_source.db_path.resolve()
        or parsed.version_id != selected_source.version_id
    ):
        raise ValueError("controlled_selected_skg_source_ref_mismatch")
    version_id, snapshot_ref, sha256, schema_sha256 = _controlled_skg_source_observation(
        selected_source.db_path
    )
    if version_id != selected_source.version_id or snapshot_ref != selected_source.snapshot_ref:
        raise ValueError("controlled_selected_skg_source_version_mismatch")
    if schema_sha256 != selected_source.schema_sha256:
        raise ValueError("controlled_selected_skg_source_schema_mismatch")
    if sha256 != selected_source.sha256:
        raise ValueError("controlled_selected_skg_source_bytes_mismatch")
    return selected_source


def _persist_controlled_data_snapshot(
    *,
    artifact_store: ArtifactStore,
    payload_ref: Any,
    snapshot_id: str,
) -> Any:
    """Persist one controlled snapshot with its exact canonical source lineage."""
    from polisyos.core.artifacts import (
        CanonInfo,
        PutOptions,
        SchemaInfo,
        input_ref_from_artifact_ref,
    )
    from polisyos.core.canon import CanonSpec
    from polisyos.core.contracts import DataSnapshot

    canon_spec = CanonSpec(forbid_floats=False)
    expected_canon = CanonInfo.from_spec(canon_spec)
    expected_schema = SchemaInfo(
        name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
        version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
    )
    payload_input = input_ref_from_artifact_ref(payload_ref, role="data_ref")
    payload_profile = getattr(payload_ref, "manifest_profile_sha256", None)
    if type(payload_profile) is not str or not payload_profile.startswith("sha256:"):
        raise ValueError("controlled_data_snapshot_payload_profile_missing")

    snapshot = DataSnapshot(
        data_ref=payload_ref,
        stats={"snapshot_id": snapshot_id},
        notes=["snapshot_id:" + snapshot_id, "controlled_candidate_only"],
    )
    selected_ref = artifact_store.put_json(
        snapshot,
        PutOptions(
            kind=DataSnapshot.ARTIFACT_KIND,
            media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
            schema=expected_schema,
            inputs=[payload_input],
            canon=expected_canon,
        ),
        canon_spec=canon_spec,
        return_selected_profile=True,
    )
    selected_profile = getattr(selected_ref, "manifest_profile_sha256", None)
    if type(selected_profile) is not str or not selected_profile.startswith("sha256:"):
        raise ValueError("controlled_data_snapshot_selected_profile_missing")
    _read_controlled_data_snapshot_source(
        artifact_store=artifact_store,
        snapshot_ref=selected_ref,
        payload_ref=payload_ref,
        expected_canon=expected_canon,
        expected_schema=expected_schema,
    )
    return selected_ref


def _read_controlled_data_snapshot_source(
    *,
    artifact_store: ArtifactStore,
    snapshot_ref: Any,
    payload_ref: Any,
    expected_canon: Any | None = None,
    expected_schema: Any | None = None,
) -> Any:
    """Read one exact typed snapshot view and verify its selected manifest inputs."""
    from polisyos.core.artifacts import (
        CanonInfo,
        SchemaInfo,
        input_ref_from_artifact_ref,
        load_core_json_artifact,
    )
    from polisyos.core.canon import CanonSpec
    from polisyos.core.contracts import DataSnapshot

    selected_profile = getattr(snapshot_ref, "manifest_profile_sha256", None)
    if type(selected_profile) is not str or not selected_profile.startswith("sha256:"):
        raise ValueError("controlled_data_snapshot_selected_profile_missing")

    canon = expected_canon or CanonInfo.from_spec(CanonSpec(forbid_floats=False))
    schema = expected_schema or SchemaInfo(
        name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
        version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
    )
    value = DataSnapshot.model_validate(load_core_json_artifact(artifact_store, snapshot_ref))
    manifest = artifact_store.get_manifest(snapshot_ref)
    if manifest.canon != canon:
        raise ValueError("controlled_data_snapshot_canon_profile_mismatch")
    if manifest.artifact_schema != schema:
        raise ValueError("controlled_data_snapshot_schema_mismatch")
    expected_input = input_ref_from_artifact_ref(payload_ref, role="data_ref")
    if manifest.inputs != [expected_input]:
        raise ValueError("controlled_data_snapshot_input_binding_mismatch")

    observed_payload_ref = (
        str(value.data_ref.artifact_id),
        value.data_ref.kind,
        value.data_ref.media_type,
        value.data_ref.manifest_profile_sha256,
    )
    expected_payload_ref = (
        str(payload_ref.artifact_id),
        payload_ref.kind,
        payload_ref.media_type,
        payload_ref.manifest_profile_sha256,
    )
    if observed_payload_ref != expected_payload_ref:
        raise ValueError("controlled_data_snapshot_payload_view_mismatch")
    return value


def _materialize_controlled_world_model_build(
    *,
    source_world_model_record: Any,
    artifact_store: ArtifactStore,
    tmp_path: Path,
    source_root: Path | None = None,
    substrate_registry: Any,
    selected_registry_entry_hashes: Sequence[str],
    substrate_registry_ref: Any,
    policy_slot_ids: Sequence[str],
    selected_skg_source: ControlledSKGSourceSelection,
    tenant_id: str,
    cell_id: str,
    ncm_view_refs: Sequence[Any] = (),
    candidate_baseline_state: Mapping[str, object] | None = None,
    candidate_outcome_state_paths: Mapping[str, str] | None = None,
    candidate_model_unit_ids: Mapping[str, str] | None = None,
    candidate_model_time_semantics: Any | None = None,
    candidate_model_port_declaration_ref: ArtifactRef | None = None,
    candidate_population_scope: str | None = None,
    candidate_resolution: str | None = None,
) -> Any:
    """Build a source-bound, limited WMR from real local owner artifacts.

    The synthetic fixture aliases its explicit controlled variables onto existing
    canonical runtime paths. It never represents an empirical or live source.
    """
    admitted_source_root = (
        Path(source_root).resolve()
        if source_root is not None
        else tmp_path / "controlled-candidate-source"
    )
    selected_skg_path = selected_skg_source.db_path.resolve()
    expected_skg_path = admitted_source_root / "academic-skg.duckdb"
    # Explicit source owners can retain their actual directory layout. The
    # immutable source capture and reader checks below still bind the exact DB;
    # an implicit fixture keeps its original, single admitted source path.
    if (source_root is None and selected_skg_path != expected_skg_path.resolve()) or (
        source_root is not None and not selected_skg_path.is_relative_to(admitted_source_root)
    ):
        raise ValueError("controlled_selected_skg_source_path_mismatch")
    _validate_controlled_skg_source(selected_skg_source)

    from polisyos.core.artifacts import ArtifactRef, PutOptions
    from polisyos.core.canon import CanonSpec
    from polisyos.core.registry import build_registry_bundle, load_registry_bundle_content
    from polisyos.data_forge.kernel.pipeline.manifests import write_publish_manifest
    from polisyos.data_forge.kernel.snapshot import finalize_snapshot
    from polisyos.fabric.world import (
        WorldSnapshotFactWrite,
        WorldSnapshotNodeWrite,
        WorldSnapshotWriteRequest,
        write_world_snapshot,
    )
    from polisyos.ir.kernel import (
        DEFAULT_CONSTRAINT_REGISTRY,
        DEFAULT_MECHANISM_REGISTRY,
        DEFAULT_MERGE_RULE_REGISTRY,
        DEFAULT_METRIC_REGISTRY,
        DEFAULT_SELECTOR_FIELD_REGISTRY,
        DEFAULT_SLOT_REGISTRY,
        DEFAULT_UNITS_REGISTRY,
        GenericUnit,
        SlotRegistry,
        UnitsRegistry,
    )
    from polisyos.ir.model_layer.model_spec import ModelSpec
    from polisyos.pdc import WorldModelLimitations
    from polisyos.runtime.quality.substrate_registry import SubstrateRegistry
    from polisyos.runtime.quality.world_model_record import (
        BranchMode,
        FabricWorldRef,
        SkgCausalPriorRef,
        build_world_model_record,
        load_world_model_record,
    )

    if not selected_registry_entry_hashes:
        raise ValueError("controlled_wmr_selected_registry_entries_missing")
    if (candidate_population_scope is None) != (candidate_resolution is None):
        raise ValueError("controlled_wmr_candidate_scope_incomplete")
    if candidate_population_scope is not None and (
        not candidate_population_scope.strip()
        or not candidate_resolution
        or not candidate_resolution.strip()
    ):
        raise ValueError("controlled_wmr_candidate_scope_invalid")
    registry = SubstrateRegistry.model_validate(substrate_registry.model_dump(mode="json"))
    selected_hashes = tuple(dict.fromkeys(str(item) for item in selected_registry_entry_hashes))
    selected_entries = tuple(
        entry for entry in registry.entries if entry.entry_content_hash in selected_hashes
    )
    if {entry.entry_content_hash for entry in selected_entries} != set(selected_hashes):
        raise ValueError("controlled_wmr_selected_registry_entry_unresolved")
    supplied_registry_ref = ArtifactRef.model_validate(
        substrate_registry_ref.model_dump(mode="python")
    )

    declared_ncm_outcomes = _controlled_declared_ncm_outcomes(
        artifact_store=artifact_store,
        ncm_view_refs=ncm_view_refs,
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    controlled_slot_specs = _controlled_selected_slot_specs(
        policy_slot_ids=policy_slot_ids,
        declared_ncm_outcomes=declared_ncm_outcomes,
        candidate_baseline_state=candidate_baseline_state,
        candidate_outcome_state_paths=candidate_outcome_state_paths,
        candidate_model_unit_ids=candidate_model_unit_ids,
    )
    controlled_slot_registry = SlotRegistry.model_validate(
        {
            "schema_version": DEFAULT_SLOT_REGISTRY.schema_version,
            "slots": controlled_slot_specs,
            "notes": [
                "Selected fixture slots derive from the requested policy plus owner-read NCM refs; "
                "all are candidate-only and carry no empirical or authority claim.",
            ],
        }
    )
    controlled_unit_registry = UnitsRegistry.model_validate(
        {
            **DEFAULT_UNITS_REGISTRY.model_dump(mode="python"),
            "units": {
                **DEFAULT_UNITS_REGISTRY.units,
                "synthetic_score": GenericUnit(
                    label="controlled candidate-fixture value",
                    description=(
                        "Candidate-only fixture unit; physical measurement semantics "
                        "are not established."
                    ),
                ),
            },
            "notes": [
                *DEFAULT_UNITS_REGISTRY.notes,
                "synthetic_score is limited to controlled candidate fixtures.",
            ],
        }
    )

    # The admitted SKG is read-only input; generated artifacts retain their
    # independent fixture output owner, including when source_root is explicit.
    output_root = tmp_path / "controlled-candidate-source"
    snapshot_id = "controlled-candidate-source-v1"
    fabric_root = output_root / "fabric-world"
    fabric_db = output_root / "fabric-world.duckdb"
    data_forge_root = output_root / "data-forge" / snapshot_id
    academic_artifact = data_forge_root / "academic" / "academic.jsonl"
    academic_artifact.parent.mkdir(parents=True, exist_ok=True)
    academic_artifact.write_text(
        '{"snapshot_id":"' + snapshot_id + '"}\n',
        encoding="utf-8",
    )
    write_publish_manifest(
        manifest_path=data_forge_root / "academic" / "publish" / "manifest.json",
        pipeline="academic",
        artifacts=(academic_artifact,),
        published_at="2026-05-24T08:30:00+00:00",
        extra={
            "corpus_id": "controlled-candidate-source",
            "builder_revision": "fixture:controlled-candidate-source-v1",
            "lineage_refs": ["fixture://controlled-candidate-source"],
        },
    )
    finalize_snapshot(
        data_forge_root,
        update_latest_symlink=False,
        pipelines=("academic",),
    )

    visible_time = "2026-05-24T00:00:00+00:00"
    transaction_time = "2026-05-24T12:00:00+00:00"
    node_id = "world.controlled.candidate-fixture"
    write_world_snapshot(
        fabric_db,
        WorldSnapshotWriteRequest(
            snapshot_root=fabric_root,
            snapshot_id=snapshot_id,
            branch_name="main",
            as_of_valid_time=visible_time,
            as_of_tx_time=transaction_time,
            provenance={"source": "controlled_candidate_fixture"},
            nodes=(
                WorldSnapshotNodeWrite(
                    node_id=node_id,
                    kind="claim",
                    label="Controlled candidate fixture",
                    artifact_id=None,
                    props_ref=None,
                ),
            ),
            facts=(
                WorldSnapshotFactWrite(
                    fact_id=f"fact:{snapshot_id}:controlled-candidate",
                    schema_version="1.0",
                    subject_id=node_id,
                    predicate_id="world.kind",
                    object_value="claim",
                    target_id=None,
                    valid_time=visible_time,
                    tx_time=transaction_time,
                    provenance_json={"source": "controlled_candidate_fixture"},
                    trust_json=None,
                    legal_json=None,
                    segment_id=f"seg:{snapshot_id}:controlled-candidate",
                ),
            ),
        ),
    )

    from polisyos.core.security.tenant_context import tenant_scope

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        canon_spec = CanonSpec(forbid_floats=False)
        payload = {
            "agents": {
                "income": [1200.0],
                "is_employed": [True],
            },
            "cells": {
                "distress_score": [0.0],
                "employment": [1.0],
            },
            "government_balance": 0.0,
            "tax_rate": 0.0,
        }
        for slot_id, slot_spec in controlled_slot_specs.items():
            if slot_id not in declared_ncm_outcomes:
                continue
            baseline = (candidate_baseline_state or {}).get(slot_id)
            if baseline is None:
                raise ValueError("controlled_wmr_candidate_outcome_input_unbound:" + slot_id)
            if not isinstance(slot_spec.state_path, str) or not slot_spec.state_path.strip():
                raise ValueError("controlled_wmr_candidate_outcome_input_unbound:" + slot_id)
            canonical_id = _CONTROLLED_SLOT_ALIASES.get(slot_id, slot_id)
            canonical_slot = DEFAULT_SLOT_REGISTRY.slots.get(canonical_id)
            registered_path = canonical_slot.state_path if canonical_slot is not None else None
            payload_baseline = _controlled_ncm_outcome_payload_value(
                payload=payload,
                slot_spec=slot_spec,
                baseline=baseline,
            )
            _controlled_set_payload_path(
                payload,
                slot_spec.state_path,
                payload_baseline,
                replace_existing=(registered_path == slot_spec.state_path),
            )
        payload_ref = artifact_store.put_json(
            payload,
            PutOptions(kind="fabric.world_payload", media_type="application/json"),
            canon_spec=canon_spec,
            return_selected_profile=True,
        )
        data_snapshot_ref = _persist_controlled_data_snapshot(
            artifact_store=artifact_store,
            payload_ref=payload_ref,
            snapshot_id=snapshot_id,
        )
        registry_bundle = build_registry_bundle(
            artifact_store,
            slot_registry=controlled_slot_registry,
            merge_registry=DEFAULT_MERGE_RULE_REGISTRY,
            mechanism_registry=DEFAULT_MECHANISM_REGISTRY,
            constraint_registry=DEFAULT_CONSTRAINT_REGISTRY,
            selector_field_registry=DEFAULT_SELECTOR_FIELD_REGISTRY,
            metric_registry=DEFAULT_METRIC_REGISTRY,
            units_registry=controlled_unit_registry,
        )
        persisted_registry = load_registry_bundle_content(
            artifact_store,
            registry_bundle.bundle_ref,
        )
        if (
            persisted_registry.slot_registry != controlled_slot_registry
            or persisted_registry.units_registry != controlled_unit_registry
        ):
            raise ValueError("controlled_wmr_registry_readback_mismatch")

    model_spec = ModelSpec(
        model_id="model_controlled_candidate_source",
        data_snapshot_ref=str(data_snapshot_ref.artifact_id),
        registry_bundle_ref=str(registry_bundle.bundle_ref.artifact_id),
        calibrated=False,
        time_semantics=candidate_model_time_semantics,
        notes=["controlled candidate-only source fixture"],
    )
    if candidate_model_port_declaration_ref is not None:
        model_spec = ModelSpec.model_validate(
            {
                **model_spec.model_dump(mode="json"),
                "schema_version": "1.1",
                "model_input_port_declaration_ref": (
                    candidate_model_port_declaration_ref.model_dump(mode="json")
                ),
            }
        )

    skg_version_id = selected_skg_source.version_id
    skg_snapshot_ref = selected_skg_source.snapshot_ref

    selected_sources = tuple(dict.fromkeys(entry.source_id for entry in selected_entries))
    selected_families = tuple(dict.fromkeys(entry.family_id for entry in selected_entries))
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        built = build_world_model_record(
            artifact_store,
            fabric_world_ref=FabricWorldRef(
                snapshot_root=str(fabric_root),
                snapshot_id=snapshot_id,
                branch="main",
                as_of_valid_time=visible_time,
                as_of_tx_time=transaction_time,
                world_query_policy="default_allow_public",
                provenance_manifest_ref="fixture://controlled-candidate-source-v1",
            ),
            data_forge_snapshot_binding_path=(data_forge_root / "data_forge_snapshot_binding.json"),
            data_snapshot_ref=ArtifactRef.model_validate(
                data_snapshot_ref.model_dump(mode="python")
            ),
            model_spec=model_spec,
            skg_causal_prior_ref=SkgCausalPriorRef(
                skg_snapshot_ref=skg_snapshot_ref,
                skg_version_id=str(skg_version_id),
                source_data_snapshot_id=snapshot_id,
            ),
            substrate_registry=registry,
            region_or_jurisdiction=source_world_model_record.region_or_jurisdiction,
            population_scope=(
                candidate_population_scope
                if candidate_population_scope is not None
                else source_world_model_record.population_scope
            ),
            policy_domain=source_world_model_record.policy_domain,
            valid_time_scope=source_world_model_record.valid_time_scope,
            tx_time_scope=source_world_model_record.tx_time_scope,
            resolution=(
                candidate_resolution
                if candidate_resolution is not None
                else source_world_model_record.resolution
            ),
            branch_mode=BranchMode.SCENARIO,
            policy_slot_ids=tuple(controlled_slot_specs),
            producer_ref=(
                "tests._helpers.controlled_candidate_profile."
                "materialize_controlled_world_model_record"
            ),
            required_substrate_sources=selected_sources,
            required_substrate_families=selected_families,
            substrate_registry_artifact_ref=supplied_registry_ref,
            registry_bundle_artifact_ref=registry_bundle.bundle_ref,
            ncm_refs=tuple(str(ref.artifact_id) for ref in ncm_view_refs),
            ncm_view_refs=tuple(ncm_view_refs),
            limitations=WorldModelLimitations(
                admissibility_blockers=(
                    "source_time_not_established",
                    "source_to_target_measurement_contract_not_established",
                    "causal_coupling_not_established",
                )
            ),
            candidate_only=True,
            return_selected_profile=True,
        )
        persisted_record = load_world_model_record(artifact_store, built.record_ref)
        if persisted_record != built.record:
            raise ValueError("controlled_wmr_source_reader_mismatch")

    return built


def _materialize_controlled_world_model_record(
    *,
    source_world_model_record: Any,
    artifact_store: ArtifactStore,
    tmp_path: Path,
    source_root: Path | None = None,
    substrate_registry: Any,
    selected_registry_entry_hashes: Sequence[str],
    substrate_registry_ref: Any,
    policy_slot_ids: Sequence[str],
    selected_skg_source: ControlledSKGSourceSelection,
    tenant_id: str,
    cell_id: str,
    ncm_view_refs: Sequence[Any] = (),
    candidate_baseline_state: Mapping[str, object] | None = None,
    candidate_outcome_state_paths: Mapping[str, str] | None = None,
    candidate_model_unit_ids: Mapping[str, str] | None = None,
    candidate_model_time_semantics: Any | None = None,
) -> Any:
    """Return the exact WMR from its owner build result for existing callers."""

    built = _materialize_controlled_world_model_build(
        source_world_model_record=source_world_model_record,
        artifact_store=artifact_store,
        tmp_path=tmp_path,
        source_root=source_root,
        substrate_registry=substrate_registry,
        selected_registry_entry_hashes=selected_registry_entry_hashes,
        substrate_registry_ref=substrate_registry_ref,
        policy_slot_ids=policy_slot_ids,
        selected_skg_source=selected_skg_source,
        tenant_id=tenant_id,
        cell_id=cell_id,
        ncm_view_refs=ncm_view_refs,
        candidate_baseline_state=candidate_baseline_state,
        candidate_outcome_state_paths=candidate_outcome_state_paths,
        candidate_model_unit_ids=candidate_model_unit_ids,
        candidate_model_time_semantics=candidate_model_time_semantics,
    )
    return built.record


def _seed_controlled_selected_skg_source(
    tmp_path: Path,
    *,
    recorded_problem: DesignProblem,
    source_root: Path | None = None,
) -> ControlledSKGSourceSelection:
    """Build a variable-identity-only SKG through its canonical owner.

    The synthetic estimates admit variable identities for a controlled fixture;
    they do not create causal claims or establish source authority.
    """
    from polisyos.data_forge.domains.academic.knowledge.types import (
        EstimateCandidate,
        WorkRecord,
    )
    from tests._helpers.academic_skg import build_synthetic_academic_skg_source

    admitted_source_root = source_root or tmp_path / "controlled-candidate-source"
    admitted_source_root.mkdir(parents=True, exist_ok=True)
    db_path = admitted_source_root / "academic-skg.duckdb"
    outcome_variable = recorded_problem.outcome_of_interest.target_variable
    selected_slots = tuple(
        dict.fromkeys(
            [lever.target_slot for lever in recorded_problem.candidate_lever_space.candidate_levers]
            + ["global.tax_rate", "government.balance", "cells.distress_score", outcome_variable]
        )
    )
    variables = tuple(
        dict.fromkeys(_CONTROLLED_SLOT_ALIASES.get(slot_id, slot_id) for slot_id in selected_slots)
    )
    record = WorkRecord(
        id="controlled-candidate-source-v1",
        title="Synthetic candidate variable-identity fixture",
        abstract=(
            "Synthetic fixture identities only; no causal or production claim is established."
        ),
        year=2026,
        estimates=[
            EstimateCandidate(
                value=0.0,
                pattern_name="controlled_candidate_variable_identity",
                variable_hint=variable,
            )
            for variable in variables
        ],
        metadata={"synthetic": True, "fixture_scope": "candidate_only"},
    )
    build_stats = build_synthetic_academic_skg_source(records=(record,), db_path=db_path)
    if build_stats.skg_versions != _CONTROLLED_SYNTHETIC_SKG_VERSION_COUNT:
        raise ValueError("controlled_selected_skg_source_build_version_set_mismatch")
    return _capture_controlled_skg_source(db_path)


def _seed_controlled_candidate_l6_source(source_owner_root: Path) -> Path:
    """Create fresh, empty candidate L6 data without inventing a lever or law.

    Only source/WMR fixture consumers use this bounded input. The real L6 owner
    still reads its authority manifest from the code root, verifies all hashes,
    and refuses an operator absent from the empty knob dictionary. This fixture
    does not establish an intervention, legal permission, or empirical grounding.
    """
    from polisyos.runtime.quality.intervention_substrate import default_l6_bundle_paths

    root = Path(source_owner_root)
    root.mkdir(parents=True, exist_ok=False)
    root = root.resolve(strict=True)
    paths = default_l6_bundle_paths(REPO_ROOT, source_owner_root=root)
    for name in (
        "intervention_knob_dictionary",
        "lex_intervention_map",
        "observation_to_contract_manifest",
    ):
        path = paths[name]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n", encoding="utf-8")
    return root


@dataclass(frozen=True)
class _ControlledCandidateNCMParameters:
    """Scalar candidate assumptions shared by the model and its declaration."""

    target_world_slot: str
    outcome_variable: str
    target_baseline: float
    outcome_baseline: float
    outcome_per_target_unit: float
    outcome_noise_stddev: float


def _build_configured_procurement_profile(
    *,
    recorded_problem: DesignProblem,
    artifact_store: ArtifactStore,
    tenant_id: str,
    cell_id: str,
    tmp_path: Path,
    source_root: Path | None = None,
    selected_skg_source: ControlledSKGSourceSelection | None = None,
    repo_root: Path | None = None,
    basis_repo_root: Path | None = None,
    l6_source_owner_root: Path | None = None,
    rule_operator_kind: str = "procurement_shock_intensity",
    rule_parameter_id: str = "intensity",
    rule_target_world_slot: str = "cells.distress_score",
    rule_unit_id: str = "synthetic_score",
    rule_minimum: int = 0,
    rule_maximum: int = 1,
    target_baseline: float = 0.0,
    outcome_baseline: float = 0.0,
    invocation_quota_policy: Any | None = None,
    prepared_substrate_registry: Any | None = None,
    use_prepared_substrate_registry_as_is: bool = False,
    candidate_model_time_semantics: Any | None = None,
    candidate_model_port_declaration_ref: ArtifactRef | None = None,
    candidate_outcome_state_path: str | None = None,
    candidate_outcome_unit_id: str | None = None,
    candidate_outcome_noise_stddev: float = 0.01,
    candidate_population_scope: str | None = None,
    candidate_resolution: str | None = None,
) -> tuple[Any, Any, Any]:
    """Build a candidate profile from its exact owner-persisted WMR source.

    ``candidate_outcome_state_path`` and ``candidate_outcome_unit_id`` let a
    narrowly scoped candidate fixture bind an unregistered outcome to an
    explicit scenario WMR path and model unit. They never mutate or extend the
    shared default slot registry.
    """

    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.ir.analytics.ncm import (
        candidate_ncm_spec_from_declaration,
        load_ncm_spec,
        persist_ncm_spec,
    )
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.candidate_simulation import (
        CandidateScenarioN5Config,
        CandidateScenarioSetToRule,
        CandidateSimulationContextInputs,
        CandidateSimulationScenarioProfile,
        CandidateSimulationSyntheticModelDeclarationV1,
        candidate_simulation_profile_ref,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        cycle_job_profile_selection_ref,
    )
    from polisyos.runtime.quality.intervention_substrate import (
        load_l6_intervention_substrate,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import HorizonSpec
    from polisyos.runtime.quality.substrate_registry import persist_substrate_registry

    product_root = repo_root or REPO_ROOT
    _, base_context = _controlled_profile_cycle_basis(
        recorded_problem,
        repo_root=basis_repo_root or product_root,
        prepared_substrate_registry=prepared_substrate_registry,
        use_prepared_substrate_registry_as_is=use_prepared_substrate_registry_as_is,
    )
    outcome_variable = recorded_problem.outcome_of_interest.target_variable
    if candidate_outcome_state_path is not None and (
        not isinstance(candidate_outcome_state_path, str)
        or not candidate_outcome_state_path.strip()
    ):
        raise ValueError("controlled_candidate_outcome_state_path_invalid")
    if candidate_outcome_unit_id is not None and (
        not isinstance(candidate_outcome_unit_id, str) or not candidate_outcome_unit_id.strip()
    ):
        raise ValueError("controlled_candidate_outcome_unit_id_invalid")
    if (
        isinstance(candidate_outcome_noise_stddev, bool)
        or not isinstance(candidate_outcome_noise_stddev, (int, float))
        or not math.isfinite(float(candidate_outcome_noise_stddev))
        or candidate_outcome_noise_stddev < 0.0
    ):
        raise ValueError("controlled_candidate_outcome_noise_stddev_invalid")
    rule = CandidateScenarioSetToRule(
        operator_kind=rule_operator_kind,
        parameter_id=rule_parameter_id,
        target_world_slot=rule_target_world_slot,
        unit_id=rule_unit_id,
        minimum=rule_minimum,
        maximum=rule_maximum,
    )
    model_parameters = _ControlledCandidateNCMParameters(
        target_world_slot=rule.target_world_slot,
        outcome_variable=outcome_variable,
        target_baseline=target_baseline,
        outcome_baseline=outcome_baseline,
        outcome_per_target_unit=0.5,
        outcome_noise_stddev=float(candidate_outcome_noise_stddev),
    )
    ncm = candidate_ncm_spec_from_declaration(model_parameters)
    from polisyos.ir.kernel import DEFAULT_SLOT_REGISTRY

    outcome_slot_id = _CONTROLLED_SLOT_ALIASES.get(outcome_variable, outcome_variable)
    outcome_slot = DEFAULT_SLOT_REGISTRY.slots.get(outcome_slot_id)
    outcome_unit_id = candidate_outcome_unit_id or (
        outcome_slot.unit.unit_id
        if outcome_slot is not None and outcome_slot.unit is not None
        else rule.unit_id
    )
    # These units are the explicit synthetic-model assumption, not a claim that
    # a canonical unknown slot has acquired empirical measurement semantics.
    model_unit_ids = {
        rule.target_world_slot: rule.unit_id,
        outcome_variable: outcome_unit_id,
    }
    selected_source = selected_skg_source or _seed_controlled_selected_skg_source(
        tmp_path,
        source_root=source_root,
        recorded_problem=recorded_problem,
    )
    candidate_slots = tuple(
        dict.fromkeys(
            [lever.target_slot for lever in recorded_problem.candidate_lever_space.candidate_levers]
            + ["global.tax_rate", "cells.distress_score", rule.target_world_slot, outcome_variable]
        )
    )
    baseline_state = {
        model_parameters.target_world_slot: model_parameters.target_baseline,
        model_parameters.outcome_variable: model_parameters.outcome_baseline,
    }
    n5 = CandidateScenarioN5Config(
        budget_ref="budget://r1/controlled-candidate-n5",
        horizon=HorizonSpec(start=0, end=0, step=1),
        baseline_state=baseline_state,
        seed=11,
        replications=2,
        **(
            {"invocation_quota_policy": invocation_quota_policy, "invocation_purpose": "standard"}
            if invocation_quota_policy is not None
            else {}
        ),
    )
    candidate_outcome_state_paths = _controlled_direct_ncm_outcome_state_paths(outcome_variable)
    if candidate_outcome_state_path is not None:
        candidate_outcome_state_paths[outcome_variable] = candidate_outcome_state_path
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        ncm_ref = persist_ncm_spec(_ensure_ir_artifact_store(artifact_store), ncm)
        substrate_registry_ref = persist_substrate_registry(
            artifact_store,
            base_context.substrate_registry,
        )
    world_build = _materialize_controlled_world_model_build(
        source_world_model_record=base_context.world_model_record,
        artifact_store=artifact_store,
        tmp_path=tmp_path,
        source_root=source_root,
        substrate_registry=base_context.substrate_registry,
        selected_registry_entry_hashes=base_context.selected_registry_entry_hashes,
        substrate_registry_ref=substrate_registry_ref,
        policy_slot_ids=candidate_slots,
        selected_skg_source=selected_source,
        tenant_id=tenant_id,
        cell_id=cell_id,
        ncm_view_refs=(ncm_ref,),
        candidate_baseline_state=n5.baseline_state,
        candidate_outcome_state_paths=candidate_outcome_state_paths,
        candidate_model_unit_ids=model_unit_ids,
        candidate_model_time_semantics=candidate_model_time_semantics,
        candidate_model_port_declaration_ref=candidate_model_port_declaration_ref,
        candidate_population_scope=candidate_population_scope,
        candidate_resolution=candidate_resolution,
    )
    world = world_build.record
    context_inputs = CandidateSimulationContextInputs(
        substrate_registry=base_context.substrate_registry,
        selected_registry_entry_hashes=base_context.selected_registry_entry_hashes,
        world_model_record=world,
        intervention_substrate=(
            load_l6_intervention_substrate(product_root)
            if l6_source_owner_root is None
            else load_l6_intervention_substrate(
                product_root,
                source_owner_root=l6_source_owner_root,
            )
        ),
        source_pack_content_hash=base_context.source_pack_content_hash,
        substrate_input_content_hash=base_context.substrate_input_content_hash,
    )
    fields = {
        "schema_version": "policyos.runtime.candidate_simulation_profile.v2",
        "profile_id": "r1.controlled.synthetic.procurement",
        "profile_selection_ref": cycle_job_profile_selection_ref(recorded_problem),
        "context_inputs": context_inputs,
        "rule": rule,
        "n5": n5,
        "limitations": (
            "scenario_only",
            "real_profile_not_established",
            "real_time_not_established",
            "grounding_not_established",
            "s8_blocked",
            "n9_not_admitted",
        ),
    }
    draft_profile = CandidateSimulationScenarioProfile.model_construct(
        **fields,
        content_hash="sha256:" + "0" * 64,
    )
    profile = CandidateSimulationScenarioProfile.model_validate(
        {
            **fields,
            "content_hash": gy_content_hash(
                draft_profile.model_dump(mode="json", exclude={"content_hash"})
            ),
        }
    )
    declaration_fields = {
        "schema_version": ("policyos.runtime.candidate_simulation.synthetic_model_declaration.v1"),
        "profile_config_ref": candidate_simulation_profile_ref(profile),
        "profile_content_hash": profile.content_hash,
        "profile_selection_ref": profile.profile_selection_ref,
        "target_world_slot": model_parameters.target_world_slot,
        "outcome_variable": model_parameters.outcome_variable,
        "target_unit_id": rule.unit_id,
        "outcome_unit_id": outcome_unit_id,
        "target_baseline": model_parameters.target_baseline,
        "outcome_baseline": model_parameters.outcome_baseline,
        "outcome_per_target_unit": model_parameters.outcome_per_target_unit,
        "outcome_noise_stddev": model_parameters.outcome_noise_stddev,
        "assumption": "declared_candidate_scm_not_empirically_grounded",
    }
    declaration_draft = CandidateSimulationSyntheticModelDeclarationV1.model_construct(
        **declaration_fields,
        content_hash="sha256:" + "0" * 64,
    )
    declaration = CandidateSimulationSyntheticModelDeclarationV1.model_validate(
        {
            **declaration_fields,
            "content_hash": gy_content_hash(
                declaration_draft.model_dump(mode="json", exclude={"content_hash"})
            ),
        }
    )
    if profile.context_inputs.world_model_record != world_build.record:
        raise ValueError("controlled_candidate_profile_wmr_binding_mismatch")
    if (
        rule.target_world_slot != model_parameters.target_world_slot
        or n5.baseline_state != baseline_state
        or declaration.target_world_slot != model_parameters.target_world_slot
        or declaration.outcome_variable != model_parameters.outcome_variable
        or declaration.target_baseline != model_parameters.target_baseline
        or declaration.outcome_baseline != model_parameters.outcome_baseline
        or declaration.outcome_per_target_unit != model_parameters.outcome_per_target_unit
        or declaration.outcome_noise_stddev != model_parameters.outcome_noise_stddev
    ):
        raise ValueError("controlled_candidate_profile_ncm_declaration_binding_mismatch")
    declared_ncm = candidate_ncm_spec_from_declaration(declaration)
    if declared_ncm != ncm:
        raise ValueError("controlled_candidate_profile_ncm_declaration_binding_mismatch")
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        persisted_ncm = load_ncm_spec(_ensure_ir_artifact_store(artifact_store), ncm_ref)
    if persisted_ncm != declared_ncm:
        raise ValueError("controlled_candidate_profile_persisted_ncm_binding_mismatch")
    return profile, declaration, world_build


def _configured_procurement_profile(
    *,
    recorded_problem: DesignProblem,
    artifact_store: ArtifactStore,
    tenant_id: str,
    cell_id: str,
    tmp_path: Path,
    source_root: Path | None = None,
    selected_skg_source: ControlledSKGSourceSelection | None = None,
    repo_root: Path | None = None,
    basis_repo_root: Path | None = None,
    l6_source_owner_root: Path | None = None,
    rule_operator_kind: str = "procurement_shock_intensity",
    rule_parameter_id: str = "intensity",
    rule_target_world_slot: str = "cells.distress_score",
    rule_unit_id: str = "synthetic_score",
    rule_minimum: int = 0,
    rule_maximum: int = 1,
    target_baseline: float = 0.0,
    outcome_baseline: float = 0.0,
) -> tuple[Any, Any]:
    """Return the profile and declaration from the exact owner-built WMR."""

    profile, declaration, _ = _build_configured_procurement_profile(
        recorded_problem=recorded_problem,
        artifact_store=artifact_store,
        tenant_id=tenant_id,
        cell_id=cell_id,
        tmp_path=tmp_path,
        source_root=source_root,
        selected_skg_source=selected_skg_source,
        repo_root=repo_root,
        basis_repo_root=basis_repo_root,
        l6_source_owner_root=l6_source_owner_root,
        rule_operator_kind=rule_operator_kind,
        rule_parameter_id=rule_parameter_id,
        rule_target_world_slot=rule_target_world_slot,
        rule_unit_id=rule_unit_id,
        rule_minimum=rule_minimum,
        rule_maximum=rule_maximum,
        target_baseline=target_baseline,
        outcome_baseline=outcome_baseline,
    )
    return profile, declaration


@dataclass(frozen=True)
class _Atom:
    intervention_id: str
    content_hash: str
    status: str = "candidate_unverified"
    world_model_record_ref: str | None = "world_model_record_test"
    target_world_slots: tuple[str, ...] = ("firm_survival",)
    problem_frame_ref: str | None = None


@dataclass(frozen=True)
class _Candidate:
    candidate_id: str
    atom: _Atom | InterventionAtomBinding
    diversity_key: tuple[str, str, str, str]
    status: str = "candidate_unverified"


@dataclass(frozen=True)
class _Ranking:
    candidate_id: str
    score: float
    voi_estimate: float
    trust_level: str = "search_guiding"
    promotion_allowed: bool = False


@dataclass(frozen=True)
class _GenerationResult:
    status: str
    candidates: tuple[_Candidate, ...]
    surrogate_rankings: tuple[_Ranking, ...]
    grounding_dispositions: tuple[Any, ...] = ()
    design_problem_ref: str | None = None


@dataclass(frozen=True)
class _CertificateChain:
    cg1_certificate_id: str = "cg1_cert_test"
    cg1_content_hash: str = "sha256:" + "a" * 64
    cg2_certificate_id: str = "cg2_cert_test"
    cg2_content_hash: str = "sha256:" + "b" * 64
    cg3_certificate_id: str = "cg3_cert_test"
    cg3_content_hash: str = "sha256:" + "c" * 64
    cg4_proxy_gap_risk_id: str | None = None
    cg4_proxy_gap_content_hash: str | None = None
    cg4_quarantine_handoff_id: str | None = None
    cg4_quarantine_handoff_hash: str | None = None
    cg5_action_certificate_id: str | None = None
    cg5_action_content_hash: str | None = None
    cg5_ticket_id: str | None = None
    cg5_ticket_hash: str | None = None


@dataclass(frozen=True)
class _GroundingDisposition:
    proposal_id: str
    candidate_id: str | None
    raw_candidate_hash: str
    disposition: str
    selected_relation: str
    shadow_atom_content_hash: str | None = None
    identified_atom_id: str | None = "atom_test"
    cg2_decision: str | None = "shadow_frozen"
    cg2_reason: str | None = "cg2_frozen_until_cg6"
    cg3_decision: str | None = "shadow"
    cg3_reason: str | None = "cg3_shadow_only"
    rejected_cause: dict[str, Any] | None = None
    certificate_chain: _CertificateChain = _CertificateChain()
    bridge_missing_records: tuple[dict[str, Any], ...] = ()


class _SameCandidateNewBasisGenerator:
    """Return one candidate identity with a distinct content occurrence per cycle."""

    def __init__(self) -> None:
        self.problems: list[DesignProblem] = []

    async def __call__(
        self,
        problem: DesignProblem,
        *,
        cycle_index: int,
    ) -> _GenerationResult:
        self.problems.append(problem)
        candidate = _Candidate(
            candidate_id="candidate_same_subject",
            atom=_Atom(
                "candidate_same_subject",
                "sha256:" + ("1" if cycle_index == 0 else "2") * 64,
            ),
            diversity_key=("grant", "firms", "same_subject", f"cycle_{cycle_index}"),
        )
        return _GenerationResult(
            status="generated",
            candidates=(candidate,),
            surrogate_rankings=(
                _Ranking(
                    candidate_id=candidate.candidate_id,
                    score=0.93 if cycle_index == 0 else 0.31,
                    voi_estimate=0.82 if cycle_index == 0 else 0.41,
                ),
            ),
        )


class _AlwaysLowGrounding:
    def __call__(
        self,
        *,
        candidate: Any,
        problem: DesignProblem,
        cycle_index: int,
        generation_result: Any | None = None,
    ) -> CandidateGroundingObservation:
        del problem, generation_result
        return CandidateGroundingObservation(
            candidate_id=str(candidate.candidate_id),
            status="grounding_gap",
            grounding_score=0.2 if cycle_index == 0 else 0.68,
            issue_codes=("missing_supporting_data",) if cycle_index == 0 else (),
            evidence_refs=() if cycle_index == 0 else ("evidence://supporting-data",),
            current_valid=False,
        )


class _StableShadowGrounding:
    def __call__(
        self,
        *,
        candidate: Any,
        problem: DesignProblem,
        cycle_index: int,
        generation_result: Any | None = None,
    ) -> CandidateGroundingObservation:
        del problem, cycle_index, generation_result
        return CandidateGroundingObservation(
            candidate_id=str(candidate.candidate_id),
            status="grounded_shadow",
            grounding_score=0.8,
            evidence_refs=("evidence://b29/stable-shadow",),
            current_valid=False,
            report_ref="grounding://b29/stable-shadow",
            grounding_source="cgf_firewall",
            grounding_disposition="shadow_bound",
        )


class _CgfGenerationPort:
    def __init__(
        self,
        *,
        missing_owner_target: bool = False,
        proxy_gap: bool = False,
        target_world_slots: tuple[str, ...] = ("firm_survival",),
    ) -> None:
        self._missing_owner_target = missing_owner_target
        self._proxy_gap = proxy_gap
        self._target_world_slots = target_world_slots

    async def __call__(
        self,
        problem: DesignProblem,
        *,
        cycle_index: int,
    ) -> _GenerationResult:
        del cycle_index
        problem_ref = gy_content_hash(problem.model_dump(mode="json"))
        candidate = _Candidate(
            candidate_id="candidate_cgf_shadow",
            atom=_Atom(
                "candidate_cgf_shadow",
                "sha256:" + "4" * 64,
                target_world_slots=() if self._missing_owner_target else self._target_world_slots,
                problem_frame_ref=problem_ref,
            ),
            diversity_key=("grant", "firms", "cgf_shadow", "baseline"),
        )
        chain = _CertificateChain(
            cg4_proxy_gap_risk_id="cg4_proxy_gap_deadbeefdeadbeef" if self._proxy_gap else None,
            cg4_proxy_gap_content_hash="sha256:" + "d" * 64 if self._proxy_gap else None,
            cg4_quarantine_handoff_id="cg4_quarantine_deadbeefdeadbeef"
            if self._proxy_gap
            else None,
            cg4_quarantine_handoff_hash="sha256:" + "e" * 64 if self._proxy_gap else None,
            cg5_action_certificate_id="cg5_action_deadbeefdeadbeef" if self._proxy_gap else None,
            cg5_action_content_hash="sha256:" + "f" * 64 if self._proxy_gap else None,
        )
        disposition = _GroundingDisposition(
            proposal_id="proposal.cgf_shadow",
            candidate_id=candidate.candidate_id,
            raw_candidate_hash="sha256:" + "5" * 64,
            disposition="shadow_bound",
            selected_relation="exact",
            shadow_atom_content_hash=candidate.atom.content_hash,
            certificate_chain=chain,
            bridge_missing_records=(
                {
                    "pattern": "bridge_missing",
                    "owner": "CG4",
                    "integration_status": "handoff_artifact_n6_direct_intake_not_wired",
                },
            )
            if self._proxy_gap
            else (),
        )
        return _GenerationResult(
            status="generated",
            candidates=(candidate,),
            surrogate_rankings=(
                _Ranking(candidate_id=candidate.candidate_id, score=0.91, voi_estimate=0.6),
            ),
            grounding_dispositions=(disposition,),
            design_problem_ref=problem_ref,
        )


def _problem(problem_id: str = "generic_cycle_problem") -> DesignProblem:
    return DesignProblem(
        design_problem_id=problem_id,
        problem_statement="Improve firm survival with grounded support under fiscal constraints.",
        domain="generic_policy",
        nl_provenance=NLProvenance(
            raw_request="Improve firm survival with grounded support.",
            source_surface="test_generation_cycle",
        ),
        authority_profile=AuthorityProfile(
            requester_authority="research_lab",
            requested_authority_level="research",
            mandate="test-only research mandate",
        ),
        jurisdiction_time=JurisdictionTimeSemantics(
            region="UA",
            valid_time="2026",
            as_of="2026-06-29",
            policy_time="2026",
            data_time="2026",
        ),
        objectives=[
            DesignObjective(
                objective_id="firm_survival",
                description="Improve firm survival",
                metric_id="firm_survival",
            )
        ],
        constraints=[
            DesignConstraint(
                constraint_id="shadow_only",
                description="Generated candidates remain shadow until A/N9 certification.",
                hard=True,
                admissibility_basis="request_text",
                source_text="Do not promote generated candidates.",
            )
        ],
        stakeholders=[
            DesignStakeholder(
                stakeholder_id="firms",
                name="Firms",
                role="target_population",
            )
        ],
        outcome_of_interest=OutcomeOfInterest(
            target_variable="firm_survival",
            metric_id="firm_survival",
            estimand="average_treatment_effect",
        ),
        candidate_lever_space=CandidateLeverSpace(
            allowed_operator_kinds=["grant", "tax_relief"],
            candidate_levers=[
                CandidateLever(
                    lever_id="grant",
                    operator_kind="grant",
                    instrument="Targeted grant",
                    target_slot="government_balance",
                )
            ],
        ),
        evidence_acquisition_needs=EvidenceAcquisitionNeeds(
            needs=[
                EvidenceNeed(
                    need_id="supporting_data",
                    question="Which data grounds this effect?",
                    required_for="A-side grounding",
                )
            ]
        ),
    )


def _budget(max_usd: str = "5.0") -> BudgetState:
    return BudgetState(
        limits={"run": BudgetLimit(key="run", max_usd=Decimal(max_usd))},
    )


def _controlled_profile_cycle_basis(
    problem_seed: DesignProblem,
    *,
    runtime_hints: dict[str, Any] | None = None,
    repo_root: Path | None = None,
    prepared_substrate_registry: Any | None = None,
    use_prepared_substrate_registry_as_is: bool = False,
) -> tuple[DesignProblem, Any]:
    """Build only the owner-bound cycle context consumed by the profile fixture."""
    from polisyos.runtime.quality.cycle_substrate import build_cycle_substrate_context
    from polisyos.runtime.quality.generation_cycle import _build_boundary_world_model_record
    from polisyos.runtime.quality.substrate_registry import (
        SubstrateCoverage,
        SubstrateLayer,
        SubstrateRegistration,
        SubstrateRegistry,
        SubstrateSchemaRegime,
        SubstrateTrustTier,
        build_substrate_registry,
        build_substrate_registry_entry,
    )

    hints: dict[str, Any] = {
        "joint_simulation_budget_ref": f"budget://cyc-01/{uuid4().hex}/n5",
        "joint_simulation_horizon": {"start": 0, "end": 3, "step": 1},
        "joint_simulation_resource": "ncm_parallel_worlds",
    }
    if runtime_hints:
        hints.update(runtime_hints)
    problem = problem_seed.model_copy(update={"runtime_hints": hints})
    domain = problem.domain
    registration = SubstrateRegistration(
        source_id="l2_cyc:serializable_n5_builder.duckdb",
        family_id=f"{domain}_causal_priors",
        layer=SubstrateLayer.L2,
        coverage=SubstrateCoverage(
            coverage_score=0.74,
            coverage_kind="lane0.causal_claim_coverage",
            coverage_rule_ref=f"lane0://{domain}/coverage",
            observation_count=7,
            metric_binding_count=3,
        ),
        trust_tier=SubstrateTrustTier(
            tier="derived_proxy",
            trust_cap=0.5,
            trust_multiplier=0.6,
            min_coverage=0.0,
            max_coverage=1.0,
            authority_ref=f"lane0://{domain}/trust",
        ),
        identification_mode="causal_prior_candidate",
        schema_regime=SubstrateSchemaRegime(
            schema_regime_id=f"{domain}_schema_v1",
            authority_ref=f"lane0://{domain}/schema",
            source_version="1",
        ),
        data_version=f"{domain}-data-v1",
        snapshot_id=f"{domain}-snapshot-v1",
        source_snapshot_id=f"{domain}-snapshot-v1",
        provenance_refs=(f"lane0://{domain}/causal-claims",),
        authority_refs=(f"lane0://{domain}/registry-owner",),
    )
    if type(use_prepared_substrate_registry_as_is) is not bool:
        raise TypeError("controlled_profile_prepared_registry_mode_invalid")
    prepared_entries = ()
    if prepared_substrate_registry is not None:
        if type(prepared_substrate_registry) is not SubstrateRegistry:
            raise TypeError("controlled_profile_prepared_substrate_registry_untyped")
        prepared_entries = tuple(prepared_substrate_registry.entries)
        if not any(entry.family_id == "macro_state" for entry in prepared_entries):
            raise ValueError("controlled_profile_prepared_macro_state_missing")
    if use_prepared_substrate_registry_as_is:
        if prepared_substrate_registry is None:
            raise ValueError("controlled_profile_prepared_registry_required")
        registry = prepared_substrate_registry
    else:
        entries = [build_substrate_registry_entry(registration), *prepared_entries]
        catalog_refs = list(registration.authority_refs)
        if prepared_substrate_registry is not None:
            catalog_refs = list(
                dict.fromkeys((*prepared_substrate_registry.source_catalog_refs, *catalog_refs))
            )
        registry = build_substrate_registry(
            tuple(entries),
            producer_ref="tests.unit.runtime.quality.test_generation_cycle",
            source_catalog_refs=tuple(catalog_refs),
        )
    selected_hashes = tuple(entry.entry_content_hash for entry in registry.entries)
    world = _build_boundary_world_model_record(
        repo_root=repo_root or REPO_ROOT,
        problem=problem,
        outcome="firm_survival",
        policy_slot_ids=("agents.income", "government.balance", "firm_survival"),
        substrate_registry=registry,
        selected_registry_entry_hashes=selected_hashes,
    )
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    substrate_input_hash = gy_content_hash(
        {"domain": problem.domain, "registry": registry.content_hash}
    )
    context = build_cycle_substrate_context(
        design_problem_ref=problem_ref,
        domain=problem.domain,
        substrate_registry=registry,
        selected_registry_entry_hashes=selected_hashes,
        world_model_record=world,
        intervention_substrate=None,
        candidate_levers=(),
        transport_context=None,
        source_pack_content_hash=gy_content_hash("cyc-n5-builder-pack"),
        substrate_input_content_hash=substrate_input_hash,
    )
    return problem, context


def _compact_configured_procurement_fixture(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded_problem: Any,
    artifact_store: Any,
    tenant_id: str,
    cell_id: str,
    include_synthetic_legal_reference: bool = False,
) -> SimpleNamespace:
    """Bind the ordinary numeric scenario to real, fixture-owned source owners.

    The source root changes this software fixture's inputs, not the declared
    model or its numerical oracle. Its synthetic citation, if requested, supplies
    no real law. Synthetic academic rows confer no empirical authority.
    """
    from polisyos.runtime.quality import credal_reference, design_generation
    from polisyos.runtime.quality.substrate_registry import catalog_serving_source_scope
    from tests._helpers.candidate_cycle_source_profile import (
        bind_candidate_cycle_kref_builder_root,
        build_candidate_cycle_catalog_serving_source,
        build_candidate_cycle_substrate_route_inputs,
        install_candidate_cycle_l6_source_root_reader,
    )
    from tests._helpers.generic_n4_served_replay import _declared_generic_component_knobs

    source_inputs = build_candidate_cycle_substrate_route_inputs(
        tmp_path / "configured-procurement-source",
        include_owner_slot_manifest=True,
        owner_knob_dictionary=_declared_generic_component_knobs("controlled_overlay"),
    )
    source_root = source_inputs.root
    assert source_root.is_relative_to(tmp_path.resolve())
    assert source_root != REPO_ROOT.resolve()
    if include_synthetic_legal_reference:
        import duckdb

        from polisyos.runtime.quality.substrate_registry import DEFAULT_L3_LEX_KG_PATH

        # One explicitly synthetic citation exercises L3 selection and hashing.
        # The separate empty-graph test keeps its full zero-row denominator.
        legal_path = (source_root / DEFAULT_L3_LEX_KG_PATH).resolve(strict=True)
        assert legal_path.is_relative_to(source_root)
        with duckdb.connect(str(legal_path)) as connection:
            assert connection.execute("SELECT count(*) FROM lex_reference_edges").fetchone() == (0,)
            connection.execute(
                """
                INSERT INTO lex_reference_edges (
                    reference_edge_id, source_doc_id, source_doc_family_id,
                    source_anchor, target_doc_id, target_doc_family_id,
                    target_doc_reestr_code, target_doc_number, target_doc_type,
                    target_doc_date_acc, target_doc_status, target_anchor,
                    relation_type, matched_by, resolution_confidence,
                    resolution_status, version_id, metadata
                ) VALUES (
                    'synthetic-ref', 'synthetic-a', 'fixture-a', 'section-a',
                    'synthetic-b', 'fixture-b', 'fixture', 'b', 'law',
                    '2020-01-01', 'active', 'section-b', 'cites', 'exact',
                    0.9, 'resolved', 7, '{"fixture_only":true}'
                )
                """
            )
            assert connection.execute(
                "SELECT reference_edge_id FROM lex_reference_edges"
            ).fetchall() == [("synthetic-ref",)]
    catalog_selection, catalog_source = build_candidate_cycle_catalog_serving_source(source_root)
    l6_reads, bind_l6_source, assert_l6_reader = install_candidate_cycle_l6_source_root_reader(
        monkeypatch,
        code_root=REPO_ROOT,
        source_owner_root=source_root,
    )
    selected_skg = _seed_controlled_selected_skg_source(
        tmp_path, source_root=source_root, recorded_problem=recorded_problem
    )
    with catalog_serving_source_scope(catalog_source):
        profile, declaration = _configured_procurement_profile(
            recorded_problem=recorded_problem,
            tmp_path=tmp_path,
            artifact_store=artifact_store,
            tenant_id=tenant_id,
            cell_id=cell_id,
            source_root=source_root,
            repo_root=source_root,
            basis_repo_root=source_root,
            selected_skg_source=selected_skg,
        )
    l6_witness = bind_l6_source(profile.context_inputs.intervention_substrate)
    actual_kref_roots: list[str] = []
    source_bound_builder = bind_candidate_cycle_kref_builder_root(
        credal_reference.build_credal_reference,
        expected_repo_root=source_root,
        observed_repo_roots=actual_kref_roots,
        mismatch_code="configured_procurement_kref_source_root_mismatch",
    )
    monkeypatch.setattr(credal_reference, "build_credal_reference", source_bound_builder)
    monkeypatch.setattr(design_generation, "build_credal_reference", source_bound_builder)
    assert_l6_reader()
    return SimpleNamespace(
        source_root=source_root,
        catalog_selection=catalog_selection,
        selected_skg=selected_skg,
        catalog_source=catalog_source,
        profile=profile,
        declaration=declaration,
        actual_kref_roots=actual_kref_roots,
        l6_reads=l6_reads,
        l6_witness=l6_witness,
        assert_l6_reader=assert_l6_reader,
    )
