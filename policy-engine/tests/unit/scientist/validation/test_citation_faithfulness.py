from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from polisyos.scientist.validation.citation_faithfulness import (
    BLOCKING_CITATION_LABELS,
    SCHEMA_VERSION,
    _tool_call_arguments,
    build_citation_faithfulness_report,
    build_policy_context_citation_faithfulness_report,
    build_span_support_replay_manifest,
    evaluate_span_claim_entailment,
    explain_span_support_replay_drift,
)

GOLDEN_PATH = (
    Path(__file__).parents[3] / "_golden" / "quality" / "citation_faithfulness" / "cases.json"
)


def _golden() -> dict[str, object]:
    return json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))


def _cases() -> list[dict[str, object]]:
    return list(_golden()["cases"])  # type: ignore[index]


class _DeterministicSpanSupportClient:
    def __init__(self, *, decision: str, confidence: float) -> None:
        self.decision = decision
        self.confidence = confidence
        self.calls: list[dict[str, object]] = []

    async def generate(
        self,
        *,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        temperature: float | None = None,
        seed: int | None = None,
    ) -> SimpleNamespace:
        self.calls.append(
            {
                "messages": messages,
                "tools": tools,
                "temperature": temperature,
                "seed": seed,
            }
        )
        return SimpleNamespace(
            content="",
            model="test-raw-gateway-model",
            provider="test-gateway-provider",
            request_id="test-gateway-request",
            tool_calls=[
                SimpleNamespace(
                    id="call-span-support",
                    name="layer3_gy_record_span_support_judgment",
                    arguments={
                        "decision": self.decision,
                        "confidence": self.confidence,
                        "rationale": "deterministic test judgment",
                    },
                )
            ],
            usage=SimpleNamespace(total_tokens=7),
            raw={"deterministic_replay_key": "test-only"},
        )


class _GatewayWitnessClient(_DeterministicSpanSupportClient):
    provider = "openai"


class _SimulatedSpanSupportClient(_DeterministicSpanSupportClient):
    provider = "simulated"


class _RecordedSpanSupportClient(_DeterministicSpanSupportClient):
    provider = "recorded-replay"


class _ContentSpanSupportClient:
    def __init__(self, content: str) -> None:
        self.content = content

    async def generate(self, **kwargs: object) -> SimpleNamespace:
        del kwargs
        return SimpleNamespace(
            content=self.content,
            model="content-judge",
            provider="test",
            request_id="content-request",
            tool_calls=[],
            usage=SimpleNamespace(total_tokens=4),
            raw={},
        )


def test_span_support_tool_arguments_remain_strict() -> None:
    arguments = _tool_call_arguments(
        {
            "function": {
                "arguments": (
                    '<think>judge reasoning</think>{"decision":"supported","confidence":0.9}'
                )
            }
        }
    )

    assert arguments == {}


def _causal_claim(text: str, *, direction: str = "positive") -> dict[str, object]:
    return {
        "claim_id": "claim.audit",
        "claim_family": "causal",
        "claim_text": text,
        "direction": direction,
        "data_refs": ["openalex:test"],
        "source_attribution": "openalex:test",
        "method_refs": ["did"],
        "identification_strategy": "did",
        "citation_refs": ["span.audit"],
    }


def _span(text: str) -> dict[str, object]:
    return {
        "ref_id": "span.audit",
        "source_id": "openalex:test",
        "section": "abstract",
        "text": text,
        "source_content_sha256": "sha256:test",
    }


@pytest.mark.parametrize("case", _cases(), ids=lambda case: case["case_id"])
def test_golden_cases_label_cited_evidence_offline(case: dict[str, object]) -> None:
    report = build_citation_faithfulness_report(
        claims=[case["claim"]],
        evidence=case["evidence"],
    )

    labels_by_ref = {
        citation["citation_ref"]: citation["label"]
        for claim in report["claims"]
        for citation in claim["citations"]
    }

    assert report["schema_version"] == SCHEMA_VERSION
    assert report["status"] == case["expected_status"]
    assert labels_by_ref == case["expected_labels"]
    assert report["live_llm_judging_enabled"] is False


def test_required_mismatch_dimensions_are_represented_in_fixtures() -> None:
    golden = _golden()
    represented = {
        str(case.get("mismatch_dimension")) for case in _cases() if case.get("mismatch_dimension")
    }

    assert represented == set(golden["required_mismatch_dimensions"])


def test_public_factual_and_legal_claims_cannot_pass_with_bad_refs() -> None:
    bad_public_cases = [
        case
        for case in _cases()
        if case["case_id"]
        in {
            "contradicts_public_legal_claim",
            "irrelevant_public_factual_claim",
        }
    ]

    for case in bad_public_cases:
        report = build_citation_faithfulness_report(
            claims=[case["claim"]],
            evidence=case["evidence"],
        )
        labels = {
            citation["label"] for claim in report["claims"] for citation in claim["citations"]
        }
        blocking_codes = {issue["code"] for issue in report["issues"]}

        assert report["status"] == "fail"
        assert labels & BLOCKING_CITATION_LABELS
        assert "public_claim_has_unfaithful_citation" in blocking_codes


def test_public_factual_claim_without_citation_fails_claim_status() -> None:
    report = build_citation_faithfulness_report(
        claims=[
            {
                "claim_id": "fact.no_cite",
                "claim_family": "factual",
                "public": True,
                "text": "The programme increased firm survival rates.",
            }
        ],
        evidence=[],
    )

    assert report["status"] == "fail"
    assert report["claims"][0]["status"] == "fail"
    assert {issue["code"] for issue in report["issues"]} == {"public_claim_missing_citation"}


def test_unverified_summary_alone_cannot_support_a_public_claim() -> None:
    claim_text = "The rule authorizes a universal grant for all firms."
    report = build_citation_faithfulness_report(
        claims=[
            {
                "claim_id": "legal.summary_only",
                "claim_family": "legal",
                "public": True,
                "text": claim_text,
                "citation_refs": ["norm.summary_only"],
            }
        ],
        evidence=[{"ref_id": "norm.summary_only", "summary": claim_text}],
    )

    citation = report["claims"][0]["citations"][0]
    assert report["status"] == "fail"
    assert citation["label"] == "unverifiable"
    assert citation["reason_codes"] == ["source_not_verifiable"]


def test_policy_context_helper_builds_offline_evidence_from_runtime_payloads() -> None:
    report = build_policy_context_citation_faithfulness_report(
        claims=[
            {
                "claim_id": "legal.supported",
                "claim_family": "legal",
                "public": True,
                "text": "The rule authorizes targeted credit support.",
                "norm_refs": ["norm.ua.credit_eligibility"],
            }
        ],
        normative_evidence={
            "applied_norms": [
                {
                    "norm_id": "norm.ua.credit_eligibility",
                    "legal_text": "The rule authorizes targeted credit support for eligible firms.",
                }
            ]
        },
        fabric_retrieval_trace={"selected_sources": []},
    )

    assert report["status"] == "pass"
    assert report["claims"][0]["citations"][0]["label"] == "supports"
    assert report["live_llm_judging_enabled"] is False


def test_policy_context_does_not_self_attest_support_from_a_shared_norm_reference() -> None:
    report = build_policy_context_citation_faithfulness_report(
        claims=[
            {
                "claim_id": "legal.overstated",
                "claim_family": "legal",
                "public": True,
                "text": "The law guarantees a universal tax exemption to every firm.",
                "norm_refs": ["norm.ua.credit_eligibility"],
            }
        ],
        normative_evidence={
            "applied_norms": [
                {
                    "norm_id": "norm.ua.credit_eligibility",
                    "legal_text": (
                        "The law authorizes a targeted credit grant only for eligible "
                        "microenterprises."
                    ),
                }
            ]
        },
    )

    citation = report["claims"][0]["citations"][0]
    assert report["status"] == "fail"
    assert citation["label"] == "irrelevant"
    assert citation["reason_codes"] == ["low_lexical_overlap"]


@pytest.mark.parametrize(
    ("evidence_kind", "field"),
    [
        ("norm", "title"),
        ("norm", "summary"),
        ("norm", "description"),
        ("norm", "relevance_rationale"),
        ("norm", "locator"),
        ("source", "title"),
        ("source", "summary"),
        ("source", "source_family"),
        ("source", "locator"),
    ],
)
def test_policy_context_locator_metadata_and_unverified_summary_do_not_support_claims(
    evidence_kind: str,
    field: str,
) -> None:
    claim_text = "The rule authorizes a universal grant for all firms."
    if evidence_kind == "norm":
        ref = claim_text if field == "locator" else "norm.ua.metadata_only"
        row = {"norm_id": ref}
        row[field] = claim_text
        report = build_policy_context_citation_faithfulness_report(
            claims=[
                {
                    "claim_id": "legal.metadata_only",
                    "claim_family": "legal",
                    "public": True,
                    "text": claim_text,
                    "norm_refs": [ref],
                }
            ],
            normative_evidence={"applied_norms": [row]},
        )
    else:
        ref = claim_text if field == "locator" else "source.metadata_only"
        row = {"source_id": ref}
        row[field] = claim_text
        report = build_policy_context_citation_faithfulness_report(
            claims=[
                {
                    "claim_id": "legal.metadata_only",
                    "claim_family": "legal",
                    "public": True,
                    "text": claim_text,
                    "citation_refs": [ref],
                }
            ],
            fabric_retrieval_trace={"selected_sources": [row]},
        )

    citation = report["claims"][0]["citations"][0]
    assert report["status"] == "fail"
    assert citation["label"] == "unverifiable"
    assert citation["citation_ref"] == ref


@pytest.mark.parametrize("field", ["text", "snippet"])
def test_policy_context_genuine_selected_source_text_remains_positive(field: str) -> None:
    claim_text = "The pilot increased firm survival."
    report = build_policy_context_citation_faithfulness_report(
        claims=[
            {
                "claim_id": "fact.source_text",
                "claim_family": "factual",
                "public": True,
                "text": claim_text,
                "citation_refs": ["source.current"],
            }
        ],
        fabric_retrieval_trace={
            "selected_sources": [{"source_id": "source.current", field: claim_text, "status": "ok"}]
        },
    )

    citation = report["claims"][0]["citations"][0]
    assert report["status"] == "pass"
    assert citation["label"] == "supports"


@pytest.mark.parametrize(
    "failure_location",
    [
        "row_status",
        "row_quality_status",
        "freshness_status",
        "freshness_quality_status",
    ],
)
def test_policy_context_fabric_source_selection_failures_block_source_support(
    failure_location: str,
) -> None:
    claim_text = "The pilot increased firm survival."
    source: dict[str, object] = {"source_id": "source.failed", "text": claim_text}
    if failure_location == "row_status":
        source["status"] = "fail"
    elif failure_location == "row_quality_status":
        source["quality_status"] = "fail"
    elif failure_location == "freshness_status":
        source["freshness"] = {"status": "fail"}
    elif failure_location == "freshness_quality_status":
        source["freshness"] = {"quality_status": "fail"}
    report = build_policy_context_citation_faithfulness_report(
        claims=[
            {
                "claim_id": "fact.failed_source",
                "claim_family": "factual",
                "public": True,
                "text": claim_text,
                "citation_refs": ["source.failed"],
            }
        ],
        fabric_retrieval_trace={"selected_sources": [source]},
    )

    citation = report["claims"][0]["citations"][0]
    assert report["status"] == "fail"
    assert citation["label"] == "unverifiable"
    assert citation["reason_codes"] == ["source_not_verifiable"]


def test_policy_context_lex_source_quote_remains_genuine_source_text() -> None:
    claim_text = "Закон надає грант малим підприємствам."
    report = build_policy_context_citation_faithfulness_report(
        claims=[
            {
                "claim_id": "legal.lex_source_quote",
                "claim_family": "legal",
                "public": True,
                "text": claim_text,
                "norm_refs": ["norm.ua.source_quote"],
            }
        ],
        normative_evidence={
            "applied_norms": [
                {
                    "norm_id": "norm.ua.source_quote",
                    "source_quote_uk": claim_text,
                }
            ]
        },
    )

    citation = report["claims"][0]["citations"][0]
    assert report["status"] == "pass"
    assert citation["label"] == "supports"


@pytest.mark.parametrize(
    ("scope", "status"),
    [
        ("norm_row", "stale"),
        ("norm_row_conflicting_status", "stale"),
        ("source_row", "unavailable"),
        ("source_freshness", "stale"),
        ("source_diagnostics_freshness", "unavailable"),
        ("norm_report", "stale"),
        ("trace_report", "unavailable"),
    ],
)
def test_policy_context_explicit_stale_or_unavailable_status_blocks_support(
    scope: str,
    status: str,
) -> None:
    claim_text = "The rule authorizes a universal grant for all firms."
    if scope.startswith("norm"):
        row: dict[str, object] = {"norm_id": "norm.ua.statused", "legal_text": claim_text}
        report_status: dict[str, object] = {"applied_norms": [row]}
        if scope == "norm_row":
            row["fetch_status"] = status
        elif scope == "norm_row_conflicting_status":
            row["fetch_status"] = "ok"
            row["status"] = status
        elif scope == "norm_report":
            report_status["status"] = status
        report = build_policy_context_citation_faithfulness_report(
            claims=[
                {
                    "claim_id": "legal.statused",
                    "claim_family": "legal",
                    "public": True,
                    "text": claim_text,
                    "norm_refs": ["norm.ua.statused"],
                }
            ],
            normative_evidence=report_status,
        )
    else:
        row = {"source_id": "source.statused", "text": claim_text}
        trace: dict[str, object] = {"selected_sources": [row]}
        if scope == "source_row":
            row["status"] = status
        elif scope == "source_freshness":
            row["freshness"] = {"status": status}
        elif scope == "source_diagnostics_freshness":
            row["diagnostics"] = {"freshness": {"status": status}}
        elif scope == "trace_report":
            trace["status"] = status
        report = build_policy_context_citation_faithfulness_report(
            claims=[
                {
                    "claim_id": "legal.statused",
                    "claim_family": "legal",
                    "public": True,
                    "text": claim_text,
                    "citation_refs": ["source.statused"],
                }
            ],
            fabric_retrieval_trace=trace,
        )

    citation = report["claims"][0]["citations"][0]
    assert report["status"] == "fail"
    assert citation["label"] == "unverifiable"
    assert citation["reason_codes"] == ["source_not_verifiable"]


def test_policy_context_trace_failure_is_scoped_to_unavailable_source() -> None:
    stale_claim = "The rule authorizes a universal grant for all firms."
    current_claim = "The pilot increased firm survival."
    report = build_policy_context_citation_faithfulness_report(
        claims=[
            {
                "claim_id": "legal.stale",
                "claim_family": "legal",
                "public": True,
                "text": stale_claim,
                "citation_refs": ["source.stale"],
            },
            {
                "claim_id": "fact.current",
                "claim_family": "factual",
                "public": True,
                "text": current_claim,
                "citation_refs": ["source.current"],
            },
        ],
        fabric_retrieval_trace={
            "status": "fail",
            "quality_status": "fail",
            "selected_sources": [
                {"source_id": "source.stale", "text": stale_claim, "fetch_status": "stale"},
                {"source_id": "source.current", "text": current_claim, "status": "ok"},
            ],
        },
    )

    claims = {item["claim_id"]: item for item in report["claims"]}
    assert report["status"] == "fail"
    assert claims["legal.stale"]["citations"][0]["label"] == "unverifiable"
    assert claims["fact.current"]["status"] == "pass"
    assert claims["fact.current"]["citations"][0]["label"] == "supports"


def test_policy_context_duplicate_alias_with_conflicting_status_is_unverifiable() -> None:
    ambiguous_claim = "The rule authorizes a universal grant for all firms."
    independent_claim = "The pilot increased firm survival."
    report = build_policy_context_citation_faithfulness_report(
        claims=[
            {
                "claim_id": "legal.ambiguous_source",
                "claim_family": "legal",
                "public": True,
                "text": ambiguous_claim,
                "citation_refs": ["source.shared"],
            },
            {
                "claim_id": "fact.independent_source",
                "claim_family": "factual",
                "public": True,
                "text": independent_claim,
                "citation_refs": ["source.independent"],
            },
        ],
        fabric_retrieval_trace={
            "selected_sources": [
                {"source_id": "source.shared", "text": ambiguous_claim, "status": "ok"},
                {"source_id": "source.shared", "title": ambiguous_claim, "fetch_status": "stale"},
                {"source_id": "source.independent", "text": independent_claim, "status": "ok"},
            ]
        },
    )

    claims = {item["claim_id"]: item for item in report["claims"]}
    assert report["status"] == "fail"
    assert claims["legal.ambiguous_source"]["citations"][0]["label"] == "unverifiable"
    assert claims["fact.independent_source"]["status"] == "pass"
    assert claims["fact.independent_source"]["citations"][0]["label"] == "supports"


def test_policy_context_identical_duplicate_aliases_preserve_text_support() -> None:
    claim_text = "The pilot increased firm survival."
    source = {"source_id": "source.shared", "text": claim_text, "status": "ok"}
    report = build_policy_context_citation_faithfulness_report(
        claims=[
            {
                "claim_id": "fact.duplicate_source",
                "claim_family": "factual",
                "public": True,
                "text": claim_text,
                "citation_refs": ["source.shared"],
            }
        ],
        fabric_retrieval_trace={"selected_sources": [source, dict(source)]},
    )

    citation = report["claims"][0]["citations"][0]
    assert report["status"] == "pass"
    assert citation["label"] == "supports"


def test_claim_direction_drift_blocks_support_with_the_same_citation_and_support_id() -> None:
    evidence = {
        "ref_id": "span.direction",
        "text": "The pilot increased firm survival.",
        "supports_claim_ids": ["fact.direction"],
    }
    supported = build_citation_faithfulness_report(
        claims=[
            {
                "claim_id": "fact.direction",
                "claim_family": "factual",
                "public": True,
                "text": "The pilot increased firm survival.",
                "direction": "increase",
                "citation_refs": ["span.direction"],
            }
        ],
        evidence=[evidence],
    )
    changed_direction = build_citation_faithfulness_report(
        claims=[
            {
                "claim_id": "fact.direction",
                "claim_family": "factual",
                "public": True,
                "text": "The pilot increased firm survival.",
                "direction": "decrease",
                "citation_refs": ["span.direction"],
            }
        ],
        evidence=[evidence],
    )

    assert supported["status"] == "pass"
    assert supported["claims"][0]["citations"][0]["label"] == "supports"
    assert changed_direction["status"] == "fail"
    assert changed_direction["claims"][0]["citations"][0]["label"] == "contradicts"
    assert changed_direction["claims"][0]["citations"][0]["reason_codes"] == [
        "claim_direction_mismatch"
    ]


def test_textual_direction_drift_blocks_a_near_match_without_changing_the_citation() -> None:
    evidence = {
        "ref_id": "span.direction-text",
        "text": "The pilot increased firm survival.",
        "supports_claim_ids": ["fact.direction-text"],
    }
    report = build_citation_faithfulness_report(
        claims=[
            {
                "claim_id": "fact.direction-text",
                "claim_family": "factual",
                "public": True,
                "text": "The pilot decreased firm survival.",
                "citation_refs": ["span.direction-text"],
            }
        ],
        evidence=[evidence],
    )

    citation = report["claims"][0]["citations"][0]
    assert report["status"] == "fail"
    assert citation["label"] == "contradicts"
    assert citation["reason_codes"] == ["lexical_contradiction_proxy"]


@pytest.mark.parametrize(
    ("claim_text", "direction", "evidence_text", "expected_label", "expected_reason"),
    [
        (
            "The pilot increased firm survival.",
            None,
            "The pilot did not increase firm survival.",
            "contradicts",
            "lexical_contradiction_proxy",
        ),
        (
            "The pilot increased firm survival.",
            "increase",
            "The pilot did not increase firm survival.",
            "contradicts",
            "claim_direction_mismatch",
        ),
        (
            "The pilot increased firm survival.",
            "increase",
            "The pilot didn't improve firm survival.",
            "contradicts",
            "claim_direction_mismatch",
        ),
        (
            "The pilot increased firm survival.",
            "increase",
            "The pilot may increase firm survival.",
            "partially_supports",
            "claim_direction_uncertain",
        ),
        (
            "The pilot increased firm survival.",
            "increase",
            "The pilot may not increase firm survival.",
            "partially_supports",
            "claim_direction_uncertain",
        ),
        (
            "The pilot decreased firm survival.",
            "decrease",
            "The pilot did not increase firm survival.",
            "partially_supports",
            "claim_direction_uncertain",
        ),
        (
            "The pilot increased firm survival.",
            "increase",
            "The pilot did not decrease firm survival.",
            "partially_supports",
            "claim_direction_uncertain",
        ),
        (
            "The pilot increased firm survival.",
            "increase",
            "The pilot not only increased firm survival, but also improved retention.",
            "supports",
            "lexical_support_proxy",
        ),
        (
            "The pilot increased firm survival.",
            "increase",
            "The pilot's increase in firm survival was not statistically significant.",
            "partially_supports",
            "claim_direction_uncertain",
        ),
    ],
)
def test_directional_negation_and_uncertainty_do_not_invert_or_overstate_evidence(
    claim_text: str,
    direction: str | None,
    evidence_text: str,
    expected_label: str,
    expected_reason: str,
) -> None:
    report = build_citation_faithfulness_report(
        claims=[
            {
                "claim_id": "fact.directional",
                "claim_family": "factual",
                "public": True,
                "text": claim_text,
                "direction": direction,
                "citation_refs": ["span.directional"],
            }
        ],
        evidence=[{"ref_id": "span.directional", "text": evidence_text}],
    )

    citation = report["claims"][0]["citations"][0]
    assert citation["label"] == expected_label
    assert citation["reason_codes"] == [expected_reason]


def test_claim_id_without_source_text_cannot_make_evidence_verifiable() -> None:
    report = build_citation_faithfulness_report(
        claims=[
            {
                "claim_id": "fact.empty_span",
                "claim_family": "factual",
                "public": True,
                "text": "The program increased firm survival.",
                "citation_refs": ["span.empty"],
            }
        ],
        evidence=[
            {
                "ref_id": "span.empty",
                "text": "",
                "supports_claim_ids": ["fact.empty_span"],
            }
        ],
    )

    citation = report["claims"][0]["citations"][0]
    assert report["status"] == "fail"
    assert citation["label"] == "unverifiable"
    assert citation["reason_codes"] == ["source_not_verifiable"]


def test_checker_reports_residual_risk_and_false_pass_limits() -> None:
    case = next(item for item in _cases() if item["case_id"] == "supports_public_legal_claim")

    report = build_citation_faithfulness_report(
        claims=[case["claim"]],
        evidence=case["evidence"],
    )

    assert report["residual_risk"]["level"] == "medium"
    assert report["residual_risk"]["deterministic_only"] is True
    assert report["false_pass_limits"]
    assert "semantic_paraphrase_not_proven" in report["false_pass_limits"]
    assert "metadata_omission_can_hide_scope_mismatch" in report["false_pass_limits"]
    assert (
        "provided_evidence_bytes_are_not_resolved_or_rehashed_here" in report["false_pass_limits"]
    )


def test_span_claim_support_keeps_agent_judgment_candidate_only() -> None:
    non_entailing_client = _DeterministicSpanSupportClient(
        decision="neutral",
        confidence=0.96,
    )
    copied_method_span = "We estimate the effect of cash transfers on school attendance."

    rejected = evaluate_span_claim_entailment(
        claim=_causal_claim(
            copied_method_span + " Therefore, cash transfers increased school attendance."
        ),
        evidence=_span(copied_method_span),
        client=non_entailing_client,
    )

    assert non_entailing_client.calls
    assert rejected["status"] == "fail"
    assert rejected["label"] == "unverifiable"
    assert "span_support_agent_neutral_candidate" in rejected["reason_codes"]
    assert rejected["agent_judgment_disposition"] == "candidate_unverified"

    paraphrase_client = _DeterministicSpanSupportClient(
        decision="entails",
        confidence=0.91,
    )
    candidate = evaluate_span_claim_entailment(
        claim=_causal_claim("School attendance improved after the stipend program."),
        evidence=_span("We find that the program raised student participation."),
        client=paraphrase_client,
    )

    assert candidate["status"] == "fail"
    assert candidate["label"] == "unverifiable"
    assert candidate["score"] == pytest.approx(0.91)
    assert candidate["agent_judgment"]["decision"] == "entails"
    assert candidate["agent_judgment_disposition"] == "candidate_unverified"
    assert "span_support_agent_entails_candidate" in candidate["reason_codes"]
    assert candidate["grounded_result_or_abstention"]["outcome"] == "g5_grounded_abstention"


def test_span_support_requires_present_unchanged_citation_ref_before_judging() -> None:
    client = _DeterministicSpanSupportClient(decision="entails", confidence=0.99)
    claim = _causal_claim("School attendance improved after the stipend program.")
    claim.pop("citation_refs")

    missing = evaluate_span_claim_entailment(
        claim=claim,
        evidence=_span("The program raised student participation."),
        client=client,
    )

    assert missing["status"] == "fail"
    assert missing["label"] == "unverifiable"
    assert "claim_citation_ref_missing" in missing["reason_codes"]
    assert not client.calls

    changed_claim = _causal_claim("School attendance improved after the stipend program.")
    changed_claim["citation_refs"] = ["span.changed"]
    changed = evaluate_span_claim_entailment(
        claim=changed_claim,
        evidence=_span("The program raised student participation."),
        client=client,
    )

    assert changed["status"] == "fail"
    assert changed["label"] == "unverifiable"
    assert "claim_citation_ref_mismatch" in changed["reason_codes"]
    assert not client.calls


def test_span_claim_support_content_judge_parses_think_prefixed_json() -> None:
    content = "<think>entailment reasoning</think>" + json.dumps(
        {
            "decision": "entails",
            "confidence": 0.93,
            "rationale": "The span supports the claim.",
        }
    )

    result = evaluate_span_claim_entailment(
        claim=_causal_claim("School attendance improved after the stipend program."),
        evidence=_span("The stipend program increased school attendance."),
        client=_ContentSpanSupportClient(content),
    )

    assert result["status"] == "fail"
    assert result["label"] == "unverifiable"
    assert result["score"] == pytest.approx(0.93)
    assert result["agent_judgment_disposition"] == "candidate_unverified"


def test_span_claim_support_content_judge_abstains_on_invalid_response() -> None:
    result = evaluate_span_claim_entailment(
        claim=_causal_claim("School attendance improved after the stipend program."),
        evidence=_span("The stipend program increased school attendance."),
        client=_ContentSpanSupportClient("no judgment object"),
    )

    assert result["status"] == "fail"
    assert "span_support_agent_abstained" in result["reason_codes"]


def test_span_claim_support_fails_closed_without_real_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import polisyos.scientist.validation.citation_faithfulness as cf

    monkeypatch.setattr(cf, "_create_default_span_support_client", lambda: None)

    result = evaluate_span_claim_entailment(
        claim=_causal_claim("Cash transfers increased school attendance."),
        evidence=_span("We find that cash transfers increased school attendance."),
    )

    assert result["status"] == "fail"
    assert result["label"] == "unverifiable"
    assert "entailment_verifier_unavailable" in result["reason_codes"]
    assert "layer3_gy_span_support_unverified" in result["blocker_codes"]


def test_span_claim_support_default_path_constructs_gateway_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import polisyos.runtime.quality.proving_ground.bounded_request_agent as g6

    client = _GatewayWitnessClient(decision="entails", confidence=0.92)
    created: list[dict[str, object]] = []

    def _create(**kwargs: object) -> _GatewayWitnessClient:
        created.append(kwargs)
        return client

    monkeypatch.setattr(g6, "create_traced_gateway_client", _create)

    result = evaluate_span_claim_entailment(
        claim=_causal_claim("School attendance improved after the stipend program."),
        evidence=_span("The program raised student participation."),
    )

    assert created == [
        {
            "model_name": "MiniMaxAI/MiniMax-M2.7",
            "provider_hint": "polisyos-gy-span-support",
            "run_id": "layer3-gy-span-support-runtime",
            "model_variant_id": "layer3-gy-span-support-judge-v1",
        }
    ]
    assert client.calls
    assert client.calls[0]["temperature"] == 0.0
    assert client.calls[0]["seed"] == 0
    assert result["status"] == "fail"
    assert result["label"] == "unverifiable"
    assert result["agent_judgment_disposition"] == "candidate_unverified"
    assert result["agent_judgment"]["model_id"] == "test-raw-gateway-model"
    assert result["agent_judgment"]["provider"] == "test-gateway-provider"
    assert result["agent_judgment"]["request_id"] == "test-gateway-request"


def test_span_claim_support_default_path_honors_gateway_model_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import polisyos.runtime.quality.proving_ground.bounded_request_agent as g6

    client = _GatewayWitnessClient(decision="entails", confidence=0.92)
    created: list[dict[str, object]] = []

    def _create(**kwargs: object) -> _GatewayWitnessClient:
        created.append(kwargs)
        return client

    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_SPAN_SUPPORT_MODEL", "custom/live-model")
    monkeypatch.setattr(g6, "create_traced_gateway_client", _create)

    result = evaluate_span_claim_entailment(
        claim=_causal_claim("School attendance improved after the stipend program."),
        evidence=_span("The program raised student participation."),
    )

    assert created[0]["model_name"] == "custom/live-model"
    assert created[0]["model_variant_id"] == "layer3-gy-span-support-judge-v1"
    assert result["status"] == "fail"
    assert result["label"] == "unverifiable"
    assert result["agent_judgment_disposition"] == "candidate_unverified"


@pytest.mark.parametrize(
    "client",
    [
        _SimulatedSpanSupportClient(decision="entails", confidence=0.99),
        _RecordedSpanSupportClient(decision="entails", confidence=0.99),
    ],
)
def test_span_claim_support_rejects_non_production_default_clients(
    monkeypatch: pytest.MonkeyPatch,
    client: _DeterministicSpanSupportClient,
) -> None:
    import polisyos.runtime.quality.proving_ground.bounded_request_agent as g6

    monkeypatch.setattr(g6, "create_traced_gateway_client", lambda **_: client)

    result = evaluate_span_claim_entailment(
        claim=_causal_claim("School attendance improved after the stipend program."),
        evidence=_span("The stipend program increased school attendance."),
    )

    assert not client.calls
    assert result["status"] == "fail"
    assert result["label"] == "unverifiable"
    assert "entailment_verifier_unavailable" in result["reason_codes"]
    assert "layer3_gy_span_support_unverified" in result["blocker_codes"]


def test_span_support_replay_manifest_explains_judgment_drift() -> None:
    claim = _causal_claim("School attendance improved after the stipend program.")
    evidence = _span("The program raised student participation.")
    baseline = build_span_support_replay_manifest(
        claim=claim,
        evidence=evidence,
        judgment={"decision": "entails", "confidence": 0.91},
    )
    replay = build_span_support_replay_manifest(
        claim=claim,
        evidence=evidence,
        judgment={"decision": "neutral", "confidence": 0.91},
    )

    drift = explain_span_support_replay_drift(
        baseline_manifest=baseline,
        replay_manifest=replay,
    )

    assert drift["status"] == "unexplained_drift"
    assert drift["production_readiness"] == "fail"
    assert {difference["path"] for difference in drift["differences"]} >= {
        "$.prompt_tool_parser_ledger.judgment.decision"
    }
