"""Server-owned, tenant/cell-scoped O2 candidate selection for Control NL intake."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from polisyos.core.artifacts import FileSystemCAS
from polisyos.core.contracts import ExploratoryQuestionSelection
from polisyos.runtime.quality.exploratory_monitoring import (
    ExploratoryMonitoringTrust,
    ExploratoryQuestionCaseOpening,
    resolve_exploratory_question_case_opening,
)

if TYPE_CHECKING:
    from datetime import datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class ExploratoryQuestionCaseSelectionOwner:
    """Resolve O2 selections only from one deployment-pinned local tenant/cell store."""

    store: FileSystemCAS
    trust: ExploratoryMonitoringTrust
    candidate_model_id: str

    def __post_init__(self) -> None:
        if type(self.store) is not FileSystemCAS:
            raise TypeError("exploratory_question_case_store_must_be_filesystem_cas")
        if type(self.trust) is not ExploratoryMonitoringTrust:
            raise TypeError("exploratory_question_case_trust_must_be_typed")
        if self.trust.tenant_id is None or self.trust.cell_id is None:
            raise ValueError("exploratory_question_case_trust_scope_required")
        if (
            not isinstance(self.candidate_model_id, str)
            or not self.candidate_model_id
            or self.candidate_model_id != self.candidate_model_id.strip()
            or len(self.candidate_model_id) > 128
        ):
            raise ValueError("exploratory_question_case_candidate_model_invalid")

    @property
    def tenant_id(self) -> str:
        """Return the one tenant whose candidate store and trust profile are pinned here."""
        tenant_id = self.trust.tenant_id
        if tenant_id is None:
            raise RuntimeError("exploratory_question_case_trust_scope_lost")
        return tenant_id

    @property
    def cell_id(self) -> str:
        """Return the one cell whose candidate store and trust profile are pinned here."""
        cell_id = self.trust.cell_id
        if cell_id is None:
            raise RuntimeError("exploratory_question_case_trust_scope_lost")
        return cell_id

    def resolve(
        self,
        selection: ExploratoryQuestionSelection,
        *,
        recipient_identity: str,
        tenant_id: str,
        cell_id: str,
        now: datetime | None = None,
    ) -> ExploratoryQuestionCaseOpening:
        """Reopen a current candidate and require exact commissioned and caller scope."""
        if type(selection) is not ExploratoryQuestionSelection:
            raise TypeError("exploratory_question_case_selection_must_be_typed")
        if tenant_id != self.tenant_id or cell_id != self.cell_id:
            raise ValueError("research_question_case_trust_scope_mismatch")
        if selection.action != "open_candidate_case":
            raise ValueError("research_question_case_action_invalid")
        return resolve_exploratory_question_case_opening(
            self.store,
            result_ref=selection.result_ref,
            candidate_id=selection.candidate_id,
            recipient_identity=recipient_identity,
            tenant_id=tenant_id,
            cell_id=cell_id,
            trust=self.trust,
            now=now,
        )
