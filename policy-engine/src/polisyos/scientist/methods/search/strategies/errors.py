"""Custom exceptions for search strategies."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from polisyos.scientist.methods.search.contracts import GenerationNotice, GenerationTransition

if TYPE_CHECKING:
    from polisyos.scientist.methods.search.strategies.types import PolicyCandidate


class StrategyError(RuntimeError):
    """Base class for strategy-related failures."""


class StrategyExhaustedError(GenerationNotice, StrategyError):
    """Raised when a finite strategy has no more candidates."""

    def __init__(self, reason: str) -> None:
        super().__init__(GenerationTransition.EXHAUSTED, reason)


class StrategyAttemptLimitError(GenerationNotice, StrategyError):
    """A strategy spent its declared proposal budget without proving source exhaustion."""

    def __init__(self, reason: str) -> None:
        super().__init__(GenerationTransition.ATTEMPT_LIMIT, reason)


class BayesianProposalExhaustedError(StrategyError):
    """Carry the native outcome and any valid prefix, before serving codecs run."""

    def __init__(
        self,
        reason: Literal["finite_domain_exhausted", "proposal_search_budget_exhausted"],
        partial_candidates: tuple[PolicyCandidate, ...] = (),
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.partial_candidates = partial_candidates
        self.transition = {
            "finite_domain_exhausted": GenerationTransition.EXHAUSTED,
            "proposal_search_budget_exhausted": GenerationTransition.ATTEMPT_LIMIT,
        }[reason]


class OptionalDependencyUnavailableError(StrategyError):
    """Raised when strategy requires missing optional dependencies."""
