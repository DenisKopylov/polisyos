"""Exports LLM pricing, retry, tracing, and response-normalization helpers."""

from .context_schema import (
    CONTEXT_CITATIONS_PER_WINDOW,
    CONTEXT_LEGACY_JSON_CHARS,
    ConnectionProbeProfile,
    ContextBudgetAnswer,
    ContextBudgetChoice,
    ContextBudgetDecision,
    ContextBudgetLimit,
    ContextBudgetOption,
    ContextDecisionUnit,
    ContextOutputProfile,
    ContextProbeProfile,
    context_candidate_format,
    explanation_limit,
    read_context_budget_answer,
)
from .context_schema import _ModelOutput as ContextCandidateOutput
from .cost import estimate_cost, estimate_cost_from_text, estimate_cost_from_tokens
from .protocols import LLMClientProtocol
from .response import LLMResponseData, extract_llm_response_data
from .response import _capture_usage_observation as capture_llm_usage_observation
from .response import _recorded_usage_payload as recorded_llm_usage_payload
from .response import _replay_usage_payload as replay_llm_usage_payload
from .response import _usage_quantity as parse_llm_usage_quantity
from .response import _UsageQuantity as LLMUsageQuantity
from .retry import retry_async
from .sanitization import (
    SECRET_AND_PII_SCAN_SCOPES,
    SECRET_PII_DETECTOR_VERSION,
    PromptSanitizer,
    SanitizationRule,
    SecretAndPIIScanReport,
    SecretPIIScanResult,
    scan_secret_and_pii,
)
from .traced_client import LLMAccountingError, PreparedLLMInput, TracedLLMClient

__all__ = [
    "CONTEXT_CITATIONS_PER_WINDOW",
    "CONTEXT_LEGACY_JSON_CHARS",
    "SECRET_AND_PII_SCAN_SCOPES",
    "SECRET_PII_DETECTOR_VERSION",
    "ConnectionProbeProfile",
    "ContextBudgetAnswer",
    "ContextBudgetChoice",
    "ContextBudgetDecision",
    "ContextBudgetLimit",
    "ContextBudgetOption",
    "ContextCandidateOutput",
    "ContextDecisionUnit",
    "ContextOutputProfile",
    "ContextProbeProfile",
    "LLMAccountingError",
    "LLMClientProtocol",
    "LLMResponseData",
    "LLMUsageQuantity",
    "PreparedLLMInput",
    "PromptSanitizer",
    "SanitizationRule",
    "SecretAndPIIScanReport",
    "SecretPIIScanResult",
    "TracedLLMClient",
    "capture_llm_usage_observation",
    "context_candidate_format",
    "estimate_cost",
    "estimate_cost_from_text",
    "estimate_cost_from_tokens",
    "explanation_limit",
    "extract_llm_response_data",
    "parse_llm_usage_quantity",
    "read_context_budget_answer",
    "recorded_llm_usage_payload",
    "replay_llm_usage_payload",
    "retry_async",
    "scan_secret_and_pii",
]

# Exact owner routes added for the E02 deep-import migration.
from polisyos.core.llm.response import (
    normalize_llm_cost_evidence as normalize_llm_cost_evidence,
)
from polisyos.core.llm.settlement import (
    LLMManagedProducerOutcomeError as LLMManagedProducerOutcomeError,
)
from polisyos.core.llm.settlement import (
    LLMProducerAdmissionGuard as LLMProducerAdmissionGuard,
)
from polisyos.core.llm.settlement import (
    LLMProducerEvent as LLMProducerEvent,
)
from polisyos.core.llm.settlement import (
    LLMProducerIntent as LLMProducerIntent,
)
from polisyos.core.llm.settlement import (
    LLMProducerOperationBinding as LLMProducerOperationBinding,
)
from polisyos.core.llm.settlement import (
    LLMProducerSettlement as LLMProducerSettlement,
)
from polisyos.core.llm.settlement import (
    LLMSettledResponse as LLMSettledResponse,
)
from polisyos.core.llm.settlement import (
    LLMSettlementAck as LLMSettlementAck,
)
from polisyos.core.llm.settlement import (
    LLMSettlementIntegrityError as LLMSettlementIntegrityError,
)
from polisyos.core.llm.settlement import (
    LLMSettlementOwnershipError as LLMSettlementOwnershipError,
)
from polisyos.core.llm.settlement import (
    producer_operation_binding_digest as producer_operation_binding_digest,
)
from polisyos.core.llm.settlement import (
    producer_structured_response_digest as producer_structured_response_digest,
)
from polisyos.core.llm.settlement import (
    verify_producer_operation_binding as verify_producer_operation_binding,
)
from polisyos.core.llm.traced_client import (
    has_managed_prepared_producer_request as has_managed_prepared_producer_request,
)

__all__.extend(
    [
        "LLMManagedProducerOutcomeError",
        "LLMProducerAdmissionGuard",
        "LLMProducerEvent",
        "LLMProducerIntent",
        "LLMProducerOperationBinding",
        "LLMProducerSettlement",
        "LLMSettledResponse",
        "LLMSettlementAck",
        "LLMSettlementIntegrityError",
        "LLMSettlementOwnershipError",
        "has_managed_prepared_producer_request",
        "normalize_llm_cost_evidence",
        "producer_operation_binding_digest",
        "producer_structured_response_digest",
        "verify_producer_operation_binding",
    ]
)
