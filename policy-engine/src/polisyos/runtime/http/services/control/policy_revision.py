"""Recalculate an authorized policy edit and retain exact candidate editions."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactOwnershipError,
    ArtifactRef,
    ArtifactTenantContextInfo,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    input_ref_from_artifact_ref,
    read_core_json_artifact_bytes,
)
from polisyos.core.canon import fingerprint
from polisyos.core.security import tenant_scope
from polisyos.scientist.policy_design import (
    CurrentPolicyTrust,
    PolicyComparisonError,
    compare_current_policy,
    read_current_policy_comparison,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from polisyos.core.artifacts import FileSystemCAS, InputRef
    from polisyos.core.security import AccessScope

_SHA = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
_Text = Annotated[str, Field(min_length=1, max_length=160, pattern=r"\S")]
_EditionNumber = Annotated[int, Field(strict=True, ge=1)]
_Days = Annotated[int, Field(strict=True, ge=0, le=3650)]
_Effect = Literal["unchanged", "editorial", "recalculation"]
_PREVIEW = "runtime.policy_revision.preview"
_EDITION = "runtime.policy_revision.edition"
_BRANCH = "runtime.policy_revision.branch"
_VERSION = "policy_revision.wait_threshold.v1"
_PRODUCER = ProducerInfo(component="runtime.policy_revision", version=_VERSION)
_MAX_DOCUMENT_BYTES = 16_384
_MAX_PROFILE_BYTES = 65_536
_PROFILE_ENV = "POLISYOS_POLICY_REVISION_PROFILE_FILE"
_INDEX_ENV = "POLISYOS_POLICY_REVISION_SQLITE_PATH"


class PolicyRevisionUnavailableError(ValueError):
    """The run or selected edition has no readable revision enrollment."""


class PolicyRevisionForbiddenError(ValueError):
    """The current principal cannot perform the selected edit operation."""


class PolicyRevisionConflictError(ValueError):
    """The exact base, preview, or native evidence has changed."""


class PolicyRevisionConfigurationError(ValueError):
    """The operator-supplied enrollment or persistent index could not be opened."""


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class PolicyRevisionLocator(_Record):
    """Select the immutable bytes and manifest profile of an edition or a preview."""

    artifact_id: _SHA
    manifest_profile_sha256: _SHA

    @classmethod
    def selected(cls, ref: ArtifactRef) -> Self:
        """Require an explicit selected profile at the external boundary."""
        return cls.model_validate(
            {
                "artifact_id": str(ref.artifact_id),
                "manifest_profile_sha256": ref.manifest_profile_sha256,
            }
        )

    def ref(self, kind: str) -> ArtifactRef:
        """Reopen only the kind owned by the calling revision operation."""
        return ArtifactRef.model_validate(
            {**self.model_dump(), "kind": kind, "media_type": "application/json"}
        )


class PolicyRevisionEnrollment(_Record):
    """Select the run, exact signed baseline, editable variant, and recipient roles."""

    run_id: _Text
    tenant_id: _Text
    cell_id: _Text
    case_id: _Text
    variant_id: _Text
    initial_comparison: PolicyRevisionLocator
    trust: CurrentPolicyTrust
    reader_subjects: frozenset[_Text] = Field(min_length=1)
    editor_subjects: frozenset[_Text] = Field(min_length=1)

    @model_validator(mode="after")
    def _reader_coverage(self) -> Self:
        if not self.editor_subjects <= self.reader_subjects:
            raise ValueError("policy_revision_editor_read_missing")
        return self


class PolicyRevisionDocument(_Record):
    """An editable document bound to a selected run, scope, and base edition."""

    schema_version: Literal["policy_revision.document.v1"] = "policy_revision.document.v1"
    run_id: _Text
    base_edition: _EditionNumber
    base: PolicyRevisionLocator
    variant_id: _Text
    stage: Literal["intake", "eligibility", "delivery"]
    district: _Text | None
    group: _Text
    channel: _Text | None
    title: _Text
    maximum_wait_days: _Days


class PolicyRevisionSubmission(_Record):
    """Carry a bounded JSON document from the form or a local editable file."""

    origin: Literal["form", "editable_document"]
    media_type: Literal["application/json"] = "application/json"
    document: Annotated[str, Field(min_length=2, max_length=_MAX_DOCUMENT_BYTES)]
    source_branch: PolicyRevisionLocator | None = None


class PolicyRevisionBranch(_Record):
    """Expose a retained candidate and its exact historical base to authorized readers."""

    branch: PolicyRevisionLocator
    author: _Text
    recorded_at: AwareDatetime
    before: PolicyRevisionDocument
    after: PolicyRevisionDocument
    current_edition: _EditionNumber
    resolved_editions: tuple[_EditionNumber, ...] = ()
    authority_purpose: Literal["local_candidate_design"] = "local_candidate_design"


class PolicyRevisionPreview(_Record):
    """Describe an exact proposed edit before performing native calculation."""

    preview: PolicyRevisionLocator
    effect: _Effect
    before: PolicyRevisionDocument
    after: PolicyRevisionDocument
    selected_cases: int
    affected_readers: tuple[str, ...]


class PolicyRevisionOutcome(_Record):
    """Read only aggregate effects in the enrolled comparison scope."""

    selected_cases: int
    completed_cases: int
    altered_cases: int
    latest_projected_completion_on: str | None
    limitations: tuple[str, ...]
    next_action: str | None


class PolicyRevisionRead(_Record):
    """Expose exact edition history, current state, and the local authority limit."""

    document: PolicyRevisionDocument
    current_edition: int
    predecessor_edition: int | None
    comparison: PolicyRevisionLocator
    outcome: PolicyRevisionOutcome
    selected_by: str | None
    selected_at: AwareDatetime | None
    can_edit: bool
    authority_purpose: Literal["local_candidate_design"] = "local_candidate_design"


class _PreviewRecord(_Record):
    rule_version: Literal["policy_revision.wait_threshold.v1"] = _VERSION
    enrollment: str
    origin: Literal["form", "editable_document"]
    subject: _Text
    after: PolicyRevisionDocument
    source_branch: PolicyRevisionLocator | None = None


class _BranchRecord(_Record):
    rule_version: Literal["policy_revision.wait_threshold.v1"] = _VERSION
    enrollment: str
    origin: Literal["form", "editable_document"]
    subject: _Text
    recorded_at: AwareDatetime
    after: PolicyRevisionDocument


class _EditionRecord(_Record):
    rule_version: Literal["policy_revision.wait_threshold.v1"] = _VERSION
    enrollment: str
    number: _EditionNumber
    title: _Text
    maximum_wait_days: _Days
    comparison: PolicyRevisionLocator
    predecessor: PolicyRevisionLocator | None = None
    preview: PolicyRevisionLocator | None = None
    selected_by: str | None = None
    selected_at: AwareDatetime | None = None


@contextmanager
def _connection(path: Path, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(path, timeout=10)) as conn, conn:
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn


def _object_without_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate edit field")
        result[key] = value
    return result


def _document(submission: PolicyRevisionSubmission) -> PolicyRevisionDocument:
    try:
        if len(submission.document.encode("utf-8")) > _MAX_DOCUMENT_BYTES:
            raise ValueError("edit document too large")
        data = json.loads(submission.document, object_pairs_hook=_object_without_duplicates)
        if (
            not isinstance(data, dict)
            or data.get("schema_version") != "policy_revision.document.v1"
        ):
            raise ValueError("missing or unsupported edit schema")
        return PolicyRevisionDocument.model_validate(data)
    except (ValueError, RecursionError) as exc:
        raise PolicyRevisionConflictError("policy_revision_document_unbound") from exc


def _effect(before: PolicyRevisionDocument, after: PolicyRevisionDocument) -> _Effect:
    distinct = before.model_dump(exclude={"title", "maximum_wait_days"})
    if distinct != after.model_dump(exclude={"title", "maximum_wait_days"}):
        raise PolicyRevisionConflictError("policy_revision_base_or_target_mismatch")
    if before.maximum_wait_days != after.maximum_wait_days:
        return "recalculation"
    if before.title != after.title:
        return "editorial"
    return "unchanged"


def _branch_key(subject: str, origin: str, document: PolicyRevisionDocument) -> str:
    return fingerprint(
        {"subject": subject, "origin": origin, "document": document.model_dump(mode="json")}
    )


def _require_branch_resolution(
    current: PolicyRevisionDocument,
    after: PolicyRevisionDocument,
    branch: PolicyRevisionBranch,
) -> None:
    excluded = {"base", "base_edition", "title", "maximum_wait_days"}
    if current.model_dump(exclude=excluded) != branch.before.model_dump(exclude=excluded):
        raise PolicyRevisionConflictError("policy_revision_branch_target_mismatch")
    for field in ("title", "maximum_wait_days"):
        baseline = getattr(branch.before, field)
        local = getattr(branch.after, field)
        current_value = getattr(current, field)
        permitted = {current_value} if local == baseline else {current_value, local}
        if getattr(after, field) not in permitted:
            raise PolicyRevisionConflictError("policy_revision_branch_resolution_mismatch")


class PolicyRevisionService:
    """Use the Scientist comparison owner behind a scoped append-only edition index."""

    def __init__(
        self, *, path: Path, store: FileSystemCAS, profile: PolicyRevisionEnrollment
    ) -> None:
        """Install the known case, initial payload, and durable version index."""
        self._path = path
        self._store = store
        self._profile = profile
        self._tenant = ArtifactTenantContextInfo(
            tenant_id=profile.tenant_id, cell_id=profile.cell_id
        )
        self._identity = fingerprint(
            profile.model_dump(mode="json", exclude={"reader_subjects", "editor_subjects"})
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        with (
            tenant_scope(None, tenant_id=profile.tenant_id, cell_id=profile.cell_id),
            _connection(path, write=True) as conn,
        ):
            conn.execute("""
                CREATE TABLE IF NOT EXISTS policy_revision_editions (
                    enrollment TEXT NOT NULL,
                    number INTEGER NOT NULL CHECK (number >= 1),
                    locator TEXT NOT NULL,
                    preview TEXT,
                    PRIMARY KEY (enrollment, number),
                    UNIQUE (enrollment, preview)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS policy_revision_branches (
                    enrollment TEXT NOT NULL,
                    content_key TEXT NOT NULL,
                    locator TEXT NOT NULL,
                    PRIMARY KEY (enrollment, content_key),
                    UNIQUE (enrollment, locator)
                )
            """)
            present = conn.execute(
                "SELECT 1 FROM policy_revision_editions WHERE enrollment = ? AND number = 1",
                (self._identity,),
            ).fetchone()
            if present is None:
                _, variant, _, stage = self._native(profile.initial_comparison)
                first = _EditionRecord(
                    enrollment=self._identity,
                    number=1,
                    title=variant.label,
                    maximum_wait_days=stage.maximum_wait_days,
                    comparison=profile.initial_comparison,
                )
                self._append(conn, first)

    @classmethod
    def from_environment(cls, *, store: FileSystemCAS) -> Self | None:
        """Load an explicitly selected enrollment at ordinary Runtime app startup."""
        profile_file = os.environ.get(_PROFILE_ENV)
        index_file = os.environ.get(_INDEX_ENV)
        if profile_file is None and index_file is None:
            return None
        if not profile_file or not index_file:
            raise PolicyRevisionConfigurationError(
                f"Select both {_PROFILE_ENV} and {_INDEX_ENV} to enable policy revision."
            )
        try:
            with Path(profile_file).open("rb") as profile_stream:
                raw = profile_stream.read(_MAX_PROFILE_BYTES + 1)
            if len(raw) > _MAX_PROFILE_BYTES:
                raise PolicyRevisionConfigurationError("Policy revision enrollment exceeds 64 KiB.")
            profile = PolicyRevisionEnrollment.model_validate(
                json.loads(raw, object_pairs_hook=_object_without_duplicates)
            )
            return cls(path=Path(index_file), store=store, profile=profile)
        except (OSError, RecursionError, sqlite3.Error, ValueError) as exc:
            raise PolicyRevisionConfigurationError(
                "Policy revision enrollment or persistent index could not be opened."
            ) from exc

    @property
    def initial_comparison(self) -> ArtifactRef:
        """Expose the exact configured output to the route's owned run check."""
        return self._profile.initial_comparison.ref("scientist.current_policy_comparison")

    @contextmanager
    def _access(self, scope: AccessScope, run_id: str, *, write: bool) -> Iterator[None]:
        if run_id != self._profile.run_id:
            raise PolicyRevisionUnavailableError("policy_revision_run_unavailable")
        if (
            scope.principal_type != "user"
            or (scope.tenant_id, scope.cell_id) != (self._profile.tenant_id, self._profile.cell_id)
            or scope.user_sub not in self._profile.reader_subjects
        ):
            raise PolicyRevisionForbiddenError("policy_revision_reader_unavailable")
        if write and scope.user_sub not in self._profile.editor_subjects:
            raise PolicyRevisionForbiddenError("policy_revision_edit_not_permitted")
        with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
            yield

    def _native(self, locator: PolicyRevisionLocator):  # noqa: ANN202 - private native tuple
        try:
            native = read_current_policy_comparison(
                self._store,
                locator.ref("scientist.current_policy_comparison"),
                trust=self._profile.trust,
            )
        except ArtifactOwnershipError as exc:
            raise PolicyRevisionConflictError("policy_revision_comparison_unverified") from exc
        comparison = native.comparison
        if comparison is None or comparison.request.case_id != self._profile.case_id:
            raise PolicyRevisionConflictError("policy_revision_comparison_unverified")
        variant = next(
            (
                item
                for item in comparison.request.variants
                if item.variant_id == self._profile.variant_id
            ),
            None,
        )
        if variant is None or variant.stage_change is None or variant.stage_change.group is None:
            raise PolicyRevisionConflictError("policy_revision_scoped_threshold_unavailable")
        scenario = next(
            item for item in comparison.scenarios if item.variant_id == variant.variant_id
        )
        return comparison, variant, scenario, variant.stage_change

    def _inputs(self, record: _EditionRecord | _PreviewRecord | _BranchRecord) -> list[InputRef]:
        if isinstance(record, _PreviewRecord | _BranchRecord):
            inputs = [input_ref_from_artifact_ref(record.after.base.ref(_EDITION), role="base")]
            if isinstance(record, _PreviewRecord) and record.source_branch is not None:
                inputs.append(
                    input_ref_from_artifact_ref(
                        record.source_branch.ref(_BRANCH), role="source_branch"
                    )
                )
            return inputs
        refs = [
            input_ref_from_artifact_ref(
                record.comparison.ref("scientist.current_policy_comparison"), role="comparison"
            )
        ]
        if record.predecessor is not None and record.preview is not None:
            refs.extend(
                (
                    input_ref_from_artifact_ref(
                        record.predecessor.ref(_EDITION), role="predecessor"
                    ),
                    input_ref_from_artifact_ref(record.preview.ref(_PREVIEW), role="human_preview"),
                )
            )
        return refs

    def _put(
        self, record: _EditionRecord | _PreviewRecord | _BranchRecord, kind: str
    ) -> PolicyRevisionLocator:
        excluded = (
            {"source_branch"}
            if isinstance(record, _PreviewRecord) and record.source_branch is None
            else set()
        )
        return PolicyRevisionLocator.selected(
            self._store.put_json(
                record.model_dump(mode="json", exclude=excluded),
                PutOptions(
                    kind=kind,
                    schema=SchemaInfo(name=kind, version="1.0"),
                    media_type="application/json",
                    producer=_PRODUCER,
                    inputs=self._inputs(record),
                    tenant_context=self._tenant,
                ),
                return_selected_profile=True,
            )
        )

    def _open[T: (_EditionRecord, _PreviewRecord, _BranchRecord)](
        self, locator: PolicyRevisionLocator, kind: str, model: type[T]
    ) -> T:
        try:
            ref = locator.ref(kind)
            record = model.model_validate_json(read_core_json_artifact_bytes(self._store, ref))
            manifest = self._store.get_manifest(ref)
        except (OSError, ValueError) as exc:
            raise PolicyRevisionConflictError("policy_revision_snapshot_unavailable") from exc
        if (
            record.enrollment != self._identity
            or manifest.producer != _PRODUCER
            or tuple(manifest.inputs or ()) != tuple(self._inputs(record))
        ):
            raise PolicyRevisionConflictError("policy_revision_snapshot_mismatch")
        return record

    def _append(self, conn: sqlite3.Connection, record: _EditionRecord) -> PolicyRevisionLocator:
        locator = self._put(record, _EDITION)
        conn.execute(
            "INSERT INTO policy_revision_editions VALUES (?, ?, ?, ?)",
            (
                self._identity,
                record.number,
                locator.model_dump_json(),
                record.preview.model_dump_json() if record.preview else None,
            ),
        )
        return locator

    def _find(
        self, conn: sqlite3.Connection, number: int | None = None
    ) -> tuple[_EditionRecord, PolicyRevisionLocator]:
        if number is None:
            row = conn.execute(
                "SELECT number, locator FROM policy_revision_editions "
                "WHERE enrollment = ? ORDER BY number DESC LIMIT 1",
                (self._identity,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT number, locator FROM policy_revision_editions "
                "WHERE enrollment = ? AND number = ?",
                (self._identity, number),
            ).fetchone()
        if row is None:
            raise PolicyRevisionUnavailableError("policy_revision_edition_unavailable")
        locator = PolicyRevisionLocator.model_validate_json(row[1])
        record = self._open(locator, _EDITION, _EditionRecord)
        if record.number != row[0]:
            raise PolicyRevisionConflictError("policy_revision_index_mismatch")
        if record.number == 1:
            if (
                record.predecessor is not None
                or record.comparison != self._profile.initial_comparison
            ):
                raise PolicyRevisionConflictError("policy_revision_initial_mismatch")
        else:
            prior = conn.execute(
                "SELECT locator FROM policy_revision_editions WHERE enrollment = ? AND number = ?",
                (self._identity, record.number - 1),
            ).fetchone()
            if (
                prior is None
                or record.predecessor != PolicyRevisionLocator.model_validate_json(prior[0])
                or record.preview is None
                or record.selected_by is None
                or record.selected_at is None
            ):
                raise PolicyRevisionConflictError("policy_revision_predecessor_mismatch")
        return record, locator

    def _read(
        self, scope: AccessScope, record: _EditionRecord, locator: PolicyRevisionLocator, head: int
    ) -> PolicyRevisionRead:
        comparison, variant, scenario, stage = self._native(record.comparison)
        if stage.maximum_wait_days != record.maximum_wait_days:
            raise PolicyRevisionConflictError("policy_revision_threshold_mismatch")
        scopes = [item.outcome for item in scenario.scoped_outcomes if stage.applies(item.scope)]
        altered = [item for item in scenario.altered_cases if stage.applies(item.scope)]
        latest = max(
            (item.after.completed_on for item in altered if item.after.completed_on is not None),
            default=None,
        )
        return PolicyRevisionRead(
            document=PolicyRevisionDocument(
                run_id=self._profile.run_id,
                base_edition=record.number,
                base=locator,
                variant_id=variant.variant_id,
                stage=stage.stage,
                district=stage.district,
                group=stage.group,
                channel=stage.channel,
                title=record.title,
                maximum_wait_days=record.maximum_wait_days,
            ),
            current_edition=head,
            predecessor_edition=record.number - 1 if record.number > 1 else None,
            comparison=record.comparison,
            outcome=PolicyRevisionOutcome(
                selected_cases=sum(item.population_cases for item in scopes),
                completed_cases=sum(item.completed for item in scopes),
                altered_cases=len(altered),
                latest_projected_completion_on=latest.isoformat() if latest is not None else None,
                limitations=(
                    "candidate_timing_requires_process_owner_confirmation",
                    *comparison.findings,
                ),
                next_action=scenario.next_action,
            ),
            selected_by=record.selected_by,
            selected_at=record.selected_at,
            can_edit=record.number == head and scope.user_sub in self._profile.editor_subjects,
        )

    def read(
        self, scope: AccessScope, run_id: str, number: int | None = None
    ) -> PolicyRevisionRead:
        """Read current or historical evidence with the live recipient check."""
        with self._access(scope, run_id, write=False), _connection(self._path) as conn:
            current, locator = self._find(conn)
            observed = (current, locator) if number is None else self._find(conn, number)
            return self._read(scope, *observed, current.number)

    def _read_branch(
        self,
        scope: AccessScope,
        conn: sqlite3.Connection,
        selected: PolicyRevisionLocator,
        head: int,
    ) -> PolicyRevisionBranch:
        row = conn.execute(
            "SELECT content_key FROM policy_revision_branches WHERE enrollment = ? AND locator = ?",
            (self._identity, selected.model_dump_json()),
        ).fetchone()
        if row is None:
            raise PolicyRevisionUnavailableError("policy_revision_branch_unavailable")
        record = self._open(selected, _BRANCH, _BranchRecord)
        if row[0] != _branch_key(record.subject, record.origin, record.after):
            raise PolicyRevisionConflictError("policy_revision_branch_index_mismatch")
        base, locator = self._find(conn, record.after.base_edition)
        if locator != record.after.base:
            raise PolicyRevisionConflictError("policy_revision_branch_base_mismatch")
        before = self._read(scope, base, locator, head).document
        _effect(before, record.after)
        branch = PolicyRevisionBranch(
            branch=selected,
            author=record.subject,
            recorded_at=record.recorded_at,
            before=before,
            after=record.after,
            current_edition=head,
        )
        editions = conn.execute(
            "SELECT number, preview FROM policy_revision_editions "
            "WHERE enrollment = ? AND number >= 2 ORDER BY number",
            (self._identity,),
        ).fetchall()
        resolved = []
        for number, preview_json in editions:
            edition, _ = self._find(conn, number)
            try:
                preview = PolicyRevisionLocator.model_validate_json(preview_json)
            except ValueError as exc:
                raise PolicyRevisionConflictError(
                    "policy_revision_branch_resolution_unverified"
                ) from exc
            proposal = self._open(preview, _PREVIEW, _PreviewRecord)
            if proposal.source_branch != selected:
                continue
            previous, previous_ref = self._find(conn, number - 1)
            if (
                edition.preview != preview
                or edition.predecessor != previous_ref
                or edition.selected_by != proposal.subject
                or proposal.after.base != previous_ref
                or edition.title != proposal.after.title
                or edition.maximum_wait_days != proposal.after.maximum_wait_days
            ):
                raise PolicyRevisionConflictError("policy_revision_branch_resolution_unverified")
            prior_document = self._read(scope, previous, previous_ref, head).document
            _effect(prior_document, proposal.after)
            _require_branch_resolution(prior_document, proposal.after, branch)
            resolved.append(number)
        return branch.model_copy(update={"resolved_editions": tuple(resolved)})

    def create_branch(
        self,
        scope: AccessScope,
        run_id: str,
        submission: PolicyRevisionSubmission,
        *,
        revalidate: Callable[[], None] | None = None,
    ) -> PolicyRevisionBranch:
        """Retain one scoped candidate against a verified historical edition."""
        if submission.source_branch is not None:
            raise PolicyRevisionConflictError("policy_revision_branch_source_not_applicable")
        with self._access(scope, run_id, write=True), _connection(self._path, write=True) as conn:
            after = _document(submission)
            current, _ = self._find(conn)
            base, locator = self._find(conn, after.base_edition)
            if locator != after.base:
                raise PolicyRevisionConflictError("policy_revision_branch_base_mismatch")
            before = self._read(scope, base, locator, current.number).document
            _effect(before, after)
            key = _branch_key(scope.user_sub, submission.origin, after)
            row = conn.execute(
                "SELECT locator FROM policy_revision_branches "
                "WHERE enrollment = ? AND content_key = ?",
                (self._identity, key),
            ).fetchone()
            if row is None:
                if revalidate is not None:
                    revalidate()
                selected = self._put(
                    _BranchRecord(
                        enrollment=self._identity,
                        origin=submission.origin,
                        subject=scope.user_sub,
                        recorded_at=datetime.now(UTC),
                        after=after,
                    ),
                    _BRANCH,
                )
                conn.execute(
                    "INSERT INTO policy_revision_branches VALUES (?, ?, ?)",
                    (self._identity, key, selected.model_dump_json()),
                )
            else:
                selected = PolicyRevisionLocator.model_validate_json(row[0])
            branch = self._read_branch(scope, conn, selected, current.number)
            if revalidate is not None:
                revalidate()
            return branch

    def read_branch(
        self, scope: AccessScope, run_id: str, selected: PolicyRevisionLocator
    ) -> PolicyRevisionBranch:
        """Reopen an indexed candidate using the live reader and exact selected profile."""
        with self._access(scope, run_id, write=False), _connection(self._path) as conn:
            current, _ = self._find(conn)
            return self._read_branch(scope, conn, selected, current.number)

    def preview(
        self,
        scope: AccessScope,
        run_id: str,
        submission: PolicyRevisionSubmission,
        *,
        revalidate: Callable[[], None] | None = None,
    ) -> PolicyRevisionPreview:
        """Retain the exact proposed diff without advancing the accepted candidate."""
        with self._access(scope, run_id, write=True), _connection(self._path) as conn:
            after = _document(submission)
            current, locator = self._find(conn)
            if after.base_edition != current.number or after.base != locator:
                raise PolicyRevisionConflictError("policy_revision_stale_base")
            before = self._read(scope, current, locator, current.number)
            change = _effect(before.document, after)
            if submission.source_branch is not None:
                branch = self._read_branch(scope, conn, submission.source_branch, current.number)
                _require_branch_resolution(before.document, after, branch)
            if revalidate is not None:
                revalidate()
            receipt = self._put(
                _PreviewRecord(
                    enrollment=self._identity,
                    origin=submission.origin,
                    subject=scope.user_sub,
                    after=after,
                    source_branch=submission.source_branch,
                ),
                _PREVIEW,
            )
            result = PolicyRevisionPreview(
                preview=receipt,
                effect=change,
                before=before.document,
                after=after,
                selected_cases=before.outcome.selected_cases,
                affected_readers=("case_reviewer", "decision_reader")
                if change == "recalculation"
                else (),
            )
            if revalidate is not None:
                revalidate()
            return result

    def confirm(
        self,
        scope: AccessScope,
        run_id: str,
        selected: PolicyRevisionLocator,
        *,
        revalidate: Callable[[], None] | None = None,
    ) -> PolicyRevisionRead:
        """Record the actor's choice and advance only the still-current candidate."""
        with self._access(scope, run_id, write=True), _connection(self._path, write=True) as conn:
            proposal = self._open(selected, _PREVIEW, _PreviewRecord)
            if proposal.subject != scope.user_sub:
                raise PolicyRevisionForbiddenError("policy_revision_preview_actor_mismatch")
            current, locator = self._find(conn)
            existing = conn.execute(
                "SELECT number FROM policy_revision_editions WHERE enrollment = ? AND preview = ?",
                (self._identity, selected.model_dump_json()),
            ).fetchone()
            if existing is not None:
                if proposal.source_branch is not None:
                    branch = self._read_branch(scope, conn, proposal.source_branch, current.number)
                    base, base_locator = self._find(conn, proposal.after.base_edition)
                    if base_locator != proposal.after.base:
                        raise PolicyRevisionConflictError("policy_revision_branch_base_mismatch")
                    before = self._read(scope, base, base_locator, current.number).document
                    _effect(before, proposal.after)
                    _require_branch_resolution(before, proposal.after, branch)
                result = self._read(scope, *self._find(conn, existing[0]), current.number)
                if revalidate is not None:
                    revalidate()
                return result
            after = proposal.after
            if after.base_edition != current.number or after.base != locator:
                raise PolicyRevisionConflictError("policy_revision_stale_base")
            before = self._read(scope, current, locator, current.number)
            change = _effect(before.document, after)
            if proposal.source_branch is not None:
                branch = self._read_branch(scope, conn, proposal.source_branch, current.number)
                _require_branch_resolution(before.document, after, branch)
            if change == "unchanged":
                if revalidate is not None:
                    revalidate()
                return before
            comparison = current.comparison
            if change == "recalculation":
                native, variant, _scenario, stage = self._native(comparison)
                replaced = variant.model_copy(
                    update={
                        "stage_change": stage.model_copy(
                            update={"maximum_wait_days": after.maximum_wait_days}
                        )
                    }
                )
                request = native.request.model_copy(
                    update={
                        "variants": tuple(
                            replaced if row.variant_id == variant.variant_id else row
                            for row in native.request.variants
                        )
                    }
                )
                try:
                    comparison = PolicyRevisionLocator.selected(
                        compare_current_policy(self._store, request, trust=self._profile.trust)
                    )
                except (ArtifactOwnershipError, PolicyComparisonError) as exc:
                    raise PolicyRevisionConflictError(
                        "policy_revision_comparison_unverified"
                    ) from exc
            edition = _EditionRecord(
                enrollment=self._identity,
                number=current.number + 1,
                title=after.title,
                maximum_wait_days=after.maximum_wait_days,
                comparison=comparison,
                predecessor=locator,
                preview=selected,
                selected_by=scope.user_sub,
                selected_at=datetime.now(UTC),
            )
            if revalidate is not None:
                revalidate()
            new_locator = self._append(conn, edition)
            result = self._read(scope, edition, new_locator, edition.number)
            if revalidate is not None:
                revalidate()
            return result
