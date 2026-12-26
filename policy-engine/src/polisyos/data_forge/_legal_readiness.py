"""Shared lightweight legal readiness errors and candidate disposition."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, NoReturn

from polisyos.core.errors import ErrorCategory, PolicyOSError


class LexError(PolicyOSError):
    """Compatibility error base for legal corpus workflows owned by Data Forge."""

    default_stage = "lex"
    default_category = ErrorCategory.FATAL

    def __init__(
        self,
        message: str,
        *,
        stage: str | None = None,
        doc_source_id: str | None = None,
        doc_version_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message,
            stage=stage or self.default_stage,
            category=self.default_category,
            details=details,
        )
        self.doc_source_id = doc_source_id
        self.doc_version_id = doc_version_id


class LexValidationError(LexError):
    """Validation failure raised by legal corpus semantic guards."""

    default_stage = "validation"
    default_category = ErrorCategory.VALIDATION


class LexIngestError(LexError):
    """Failure raised while ingesting raw legal source material."""

    default_stage = "ingest"


class LexStructureError(LexError):
    """Failure raised while structuring provisions from legal text."""

    default_stage = "structure"


class LexVersioningError(LexError):
    """Failure raised while indexing or resolving document versions."""

    default_stage = "versioning"


class LexIndexError(LexError):
    """Failure raised by legal corpus index operations."""

    default_stage = "index"


class LexNotReadyError(LexError):
    """Failure raised when required legal assets are missing or incomplete."""

    default_stage = "not_ready"


LegalSourceRelationStatus = Literal["verification_missing"]
LegalSourceRelationRefusalCode = Literal["legal_source_relation_verification_not_established"]
LegalCandidateTrustTier = Literal["search_candidate"]

LEGAL_SOURCE_RELATION_REFUSAL_CODE: LegalSourceRelationRefusalCode = (
    "legal_source_relation_verification_not_established"
)


@dataclass(frozen=True, slots=True)
class LegalSourceRelationRefusal:
    """Typed reason that a Lex SPO claim cannot currently be projected as authority."""

    code: LegalSourceRelationRefusalCode = LEGAL_SOURCE_RELATION_REFUSAL_CODE
    status: LegalSourceRelationStatus = "verification_missing"

    def to_payload(self) -> dict[str, str]:
        """Return the stable, minimal public projection of this refusal."""
        return {"code": self.code, "status": self.status}


@dataclass(frozen=True, slots=True)
class LegalSourceRelationDisposition:
    """Current writer disposition while claim-to-source verification is absent."""

    trust_tier: LegalCandidateTrustTier = "search_candidate"
    refusal: LegalSourceRelationRefusal = LegalSourceRelationRefusal()


LEGAL_SOURCE_RELATION_REFUSAL = LegalSourceRelationRefusal()
CURRENT_LEGAL_SOURCE_RELATION_DISPOSITION = LegalSourceRelationDisposition()


class LegalSourceRelationVerificationMissingError(LexNotReadyError):
    """Typed refusal raised when a consumer requests unverified legal authority."""

    def __init__(self) -> None:
        self.refusal = LEGAL_SOURCE_RELATION_REFUSAL
        super().__init__(
            "Legal claim-to-source relation verification is not established.",
            details=self.refusal.to_payload(),
        )


def current_legal_source_relation_disposition() -> LegalSourceRelationDisposition:
    """Return the current fail-closed SPO disposition without inventing proof."""
    return CURRENT_LEGAL_SOURCE_RELATION_DISPOSITION


def require_legal_source_relation_verification() -> NoReturn:
    """Refuse an authority projection until an independent relation receipt exists."""
    raise LegalSourceRelationVerificationMissingError()


__all__ = [
    "CURRENT_LEGAL_SOURCE_RELATION_DISPOSITION",
    "LEGAL_SOURCE_RELATION_REFUSAL",
    "LEGAL_SOURCE_RELATION_REFUSAL_CODE",
    "ErrorCategory",
    "LegalCandidateTrustTier",
    "LegalSourceRelationDisposition",
    "LegalSourceRelationRefusal",
    "LegalSourceRelationRefusalCode",
    "LegalSourceRelationStatus",
    "LegalSourceRelationVerificationMissingError",
    "LexError",
    "LexIndexError",
    "LexIngestError",
    "LexNotReadyError",
    "LexStructureError",
    "LexValidationError",
    "LexVersioningError",
    "PolicyOSError",
    "current_legal_source_relation_disposition",
    "require_legal_source_relation_verification",
]
