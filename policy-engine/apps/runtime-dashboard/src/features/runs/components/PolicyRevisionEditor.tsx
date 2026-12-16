import {
  useEffect,
  useId,
  useRef,
  useState,
  type ChangeEvent,
  type RefObject,
} from "react";
import { createPortal } from "react-dom";
import { Link, useLocation, useSearchParams } from "react-router-dom";

import {
  governedQueryOptions,
  useGovernedQuery,
} from "@/api/governedQueryPolicy";
import { isRuntimeApiRequestError, RuntimeApiRequestError } from "@/api/http";
import { captureAuthSessionGuard } from "@/app/auth/authSession";
import { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import { triggerPrint } from "@/shared/export/printExport";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { useMaybeNetworkStatus } from "@/shared/network";
import { exportCsv } from "@/shared/ui/dataExport";
import { Button, Card } from "@polisyos/atlas-ui";

import {
  confirmPolicyRevision,
  preparePolicyRevisionOffline,
  previewPolicyRevision,
  readPolicyRevision,
  readPolicyRevisionBranch,
  retainPolicyRevisionBranch,
  type PolicyRevision,
  type PolicyRevisionDocument,
  type PolicyRevisionKeepDecision,
  type PolicyRevisionLocator,
  type PolicyRevisionOfflineGrant,
  type PolicyRevisionPreview,
  type PolicyRevisionSubmission,
} from "../api/policyRevision";
import { buildRunDetailHref } from "../domain/searchParams";

const EDITION_PARAM = "policyRevision";
const CALCULATION_BASIS_ID = "policy-revision-calculation-basis";
const BRANCH_PARAM = "policyBranch";
const BRANCH_PROFILE_PARAM = "policyBranchProfile";
const MAX_DOCUMENT_BYTES = 16_384;
const INPUT_CLASS = "w-full rounded-lg border border-line bg-surface p-2";
const OFFLINE_DOCUMENT_SCHEMA = "policy_revision.offline_document.v1";

type OfflineFailureKey =
  | "policyRevision.offlineAuthorityUnavailable"
  | "policyRevision.branchSaveFailed";

type LocalEdit = {
  source: PolicyRevisionDocument;
  title: string;
  maximumWaitDays: string;
  sourceBranch?: PolicyRevisionLocator;
  sourceBranchBaseEdition?: number;
  sourceVerified?: boolean;
  offlineSubmission?: PolicyRevisionSubmission;
  offlineFailure?: OfflineFailureKey;
};

function CalculationBasis({
  edition,
  scope,
}: {
  edition: PolicyRevision;
  scope: string;
}) {
  const { t } = useI18n();
  const basis = edition.comparison_basis;
  if (!basis)
    return <p className="mt-3">{t("policyRevision.basisUnavailable")}</p>;

  const facts = [
    ["policyRevision.scope", scope],
    ["policyRevision.basisVersion", basis.comparison_version],
    ["policyRevision.basisMeasure", basis.measurement_version],
    [
      "policyRevision.basisPreviousDays",
      basis.previous_stage_planned_days ?? t("common.unavailable"),
    ],
  ] as const;
  const dates = [
    ["policyRevision.basisEffectiveOn", basis.effective_on],
    ["policyRevision.basisKnownOn", basis.known_on],
    ["policyRevision.basisObservedThrough", basis.observed_through],
    ["policyRevision.basisHorizonOn", basis.horizon_on],
  ] as const;

  return (
    <div className="mt-3 space-y-3">
      <p className="font-medium">
        {t("policyRevision.basisProjected", {
          completed: edition.outcome.completed_cases,
          selected: edition.outcome.selected_cases,
        })}
      </p>
      <p>
        {t("policyRevision.basisRule", {
          title: basis.rule_title,
          revision: basis.rule_revision,
        })}
      </p>
      <p>{basis.rule_text}</p>
      <dl className="grid gap-2 sm:grid-cols-2">
        {facts.map(([label, value]) => (
          <div key={label}>
            <dt>{t(label)}</dt>
            <dd>{value}</dd>
          </div>
        ))}
        {dates.map(([label, date]) => (
          <div key={label}>
            <dt>{t(label)}</dt>
            <dd>
              <time dateTime={date}>{date}</time>
            </dd>
          </div>
        ))}
      </dl>
      <dl className="space-y-2">
        <div>
          <dt>{t("policyRevision.basisExactComparison")}</dt>
          <dd className="text-xs">
            <code>{edition.comparison.artifact_id}</code>
            <br />
            <code>{edition.comparison.manifest_profile_sha256}</code>
          </dd>
        </div>
        {basis.sources.map((source) => (
          <div key={source.role}>
            <dt>{t(`policyRevision.basisSources.${source.role}`)}</dt>
            <dd className="text-xs">
              <code>{source.artifact_id}</code>
              <br />
              <code>{source.manifest_profile_sha256}</code>
            </dd>
          </div>
        ))}
      </dl>
    </div>
  );
}

function sameTarget(
  left: PolicyRevisionDocument,
  right: PolicyRevisionDocument,
) {
  return (
    left.schema_version === right.schema_version &&
    left.run_id === right.run_id &&
    left.variant_id === right.variant_id &&
    left.stage === right.stage &&
    left.district === right.district &&
    left.group === right.group &&
    left.channel === right.channel
  );
}

function sameBase(left: PolicyRevisionDocument, right: PolicyRevisionDocument) {
  return (
    sameTarget(left, right) &&
    left.base_edition === right.base_edition &&
    left.base.artifact_id === right.base.artifact_id &&
    left.base.manifest_profile_sha256 === right.base.manifest_profile_sha256
  );
}

function LocalConflictResolution({
  edit,
  current,
  apply,
  keep,
}: {
  edit: LocalEdit;
  current: PolicyRevisionDocument;
  apply: (title: string, maximumWaitDays: string) => void;
  keep: () => void;
}) {
  const { t } = useI18n();
  const titleGroup = useId();
  const waitGroup = useId();
  const [titleChoice, setTitleChoice] = useState<"current" | "local" | null>(
    null,
  );
  const [waitChoice, setWaitChoice] = useState<"current" | "local" | null>(
    null,
  );
  const titleChanged = edit.title !== edit.source.title;
  const waitChanged =
    !edit.maximumWaitDays.trim() ||
    Number(edit.maximumWaitDays) !== edit.source.maximum_wait_days;
  const titleConflict =
    titleChanged &&
    current.title !== edit.source.title &&
    current.title !== edit.title;
  const waitConflict =
    waitChanged &&
    current.maximum_wait_days !== edit.source.maximum_wait_days &&
    current.maximum_wait_days !== Number(edit.maximumWaitDays);
  const requiresChoice =
    (titleConflict && !titleChoice) || (waitConflict && !waitChoice);
  return (
    <section
      className="border-line space-y-2 rounded-lg border p-3"
      aria-label={t("policyRevision.localConflict")}
    >
      <h3>{t("policyRevision.localConflict")}</h3>
      <p>
        {t("policyRevision.localBase")} {edit.source.base_edition}
      </p>
      {titleChanged ? (
        <p>
          {t("policyRevision.localTitleComparison")} {current.title} /{" "}
          {edit.title}
        </p>
      ) : null}
      {waitChanged ? (
        <p>
          {t("policyRevision.localWaitComparison")} {current.maximum_wait_days}{" "}
          / {edit.maximumWaitDays}
        </p>
      ) : null}
      {titleConflict ? (
        <fieldset>
          <legend>{t("policyRevision.chooseTitle")}</legend>
          <label>
            <input
              type="radio"
              name={titleGroup}
              checked={titleChoice === "current"}
              onChange={() => setTitleChoice("current")}
            />{" "}
            {t("policyRevision.chooseCurrent")} {current.title}
          </label>
          <label>
            <input
              type="radio"
              name={titleGroup}
              checked={titleChoice === "local"}
              onChange={() => setTitleChoice("local")}
            />{" "}
            {t("policyRevision.chooseLocal")} {edit.title}
          </label>
        </fieldset>
      ) : null}
      {waitConflict ? (
        <fieldset>
          <legend>{t("policyRevision.chooseWait")}</legend>
          <label>
            <input
              type="radio"
              name={waitGroup}
              checked={waitChoice === "current"}
              onChange={() => setWaitChoice("current")}
            />{" "}
            {t("policyRevision.chooseCurrent")} {current.maximum_wait_days}
          </label>
          <label>
            <input
              type="radio"
              name={waitGroup}
              checked={waitChoice === "local"}
              onChange={() => setWaitChoice("local")}
            />{" "}
            {t("policyRevision.chooseLocal")} {edit.maximumWaitDays}
          </label>
        </fieldset>
      ) : null}
      <p>
        {t(
          edit.sourceBranch
            ? "policyRevision.localRebaseHelp"
            : "policyRevision.localRebaseDraftHelp",
        )}
      </p>
      <div className="flex flex-wrap gap-2">
        <Button
          type="button"
          disabled={requiresChoice}
          onClick={() => {
            const title =
              titleChanged && (!titleConflict || titleChoice === "local")
                ? edit.title
                : current.title;
            const days =
              waitChanged && (!waitConflict || waitChoice === "local")
                ? edit.maximumWaitDays
                : String(current.maximum_wait_days);
            apply(title, days);
          }}
        >
          {t("policyRevision.localApply")}
        </Button>
        <Button type="button" variant="ghost" onClick={keep}>
          {t("policyRevision.localKeep")}
        </Button>
      </div>
    </section>
  );
}

async function readStaleLocalEdit(runId: string, contents: string) {
  const parsed: unknown = JSON.parse(contents);
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed))
    return null;
  const candidate = parsed as Record<string, unknown>;
  if (
    typeof candidate.base_edition !== "number" ||
    !Number.isSafeInteger(candidate.base_edition) ||
    candidate.base_edition < 1 ||
    typeof candidate.title !== "string" ||
    !candidate.title.trim() ||
    typeof candidate.maximum_wait_days !== "number" ||
    !Number.isInteger(candidate.maximum_wait_days) ||
    candidate.maximum_wait_days < 0 ||
    candidate.maximum_wait_days > 3650 ||
    !candidate.base ||
    typeof candidate.base !== "object" ||
    Array.isArray(candidate.base)
  )
    return null;

  const historical = await readPolicyRevision(runId, candidate.base_edition);
  const original = historical?.document;
  if (!original) return null;
  const base = candidate.base as Record<string, unknown>;
  if (
    base.artifact_id !== original.base.artifact_id ||
    base.manifest_profile_sha256 !== original.base.manifest_profile_sha256 ||
    !sameTarget(candidate as PolicyRevisionDocument, original)
  )
    return null;
  return {
    source: original,
    title: candidate.title,
    maximumWaitDays: String(candidate.maximum_wait_days),
    sourceVerified: true,
  } satisfies LocalEdit;
}

function downloadDocument(
  document: PolicyRevisionDocument,
  local = false,
  offline?: PolicyRevisionOfflineGrant,
) {
  const contents = offline
    ? {
        schema_version: OFFLINE_DOCUMENT_SCHEMA,
        grant: offline.grant,
        expires_at: offline.expires_at,
        document,
      }
    : document;
  const blob = new Blob([JSON.stringify(contents, null, 2)], {
    type: "application/json",
  });
  const url = URL.createObjectURL(blob);
  const link = window.document.createElement("a");
  link.href = url;
  const suffix = offline ? "-offline" : local ? "-local" : "";
  link.download = `${document.run_id}-edition-${document.base_edition}${suffix}.json`;
  link.click();
  URL.revokeObjectURL(url);
}

function fileSubmission(contents: string): PolicyRevisionSubmission {
  const parsed: unknown = JSON.parse(contents);
  if (
    typeof parsed === "object" &&
    parsed !== null &&
    "schema_version" in parsed &&
    parsed.schema_version === OFFLINE_DOCUMENT_SCHEMA
  ) {
    const grant = "grant" in parsed ? parsed.grant : null;
    if (
      !grant ||
      typeof grant !== "object" ||
      !("artifact_id" in grant) ||
      typeof grant.artifact_id !== "string" ||
      !("manifest_profile_sha256" in grant) ||
      typeof grant.manifest_profile_sha256 !== "string" ||
      !("document" in parsed) ||
      !parsed.document ||
      typeof parsed.document !== "object"
    ) {
      throw new RuntimeApiRequestError(null, 422, "Invalid offline file");
    }
    return {
      origin: "offline_reconnect",
      document: JSON.stringify(parsed.document),
      offline_grant: {
        artifact_id: grant.artifact_id,
        manifest_profile_sha256: grant.manifest_profile_sha256,
      },
    };
  }
  return { origin: "editable_document", document: contents };
}

function offlineCandidateEdit(
  submission: PolicyRevisionSubmission,
  current: PolicyRevisionDocument,
): LocalEdit | null {
  if (submission.origin !== "offline_reconnect") return null;
  const grant = submission.offline_grant;
  if (!grant) return null;
  try {
    const parsed: unknown = JSON.parse(submission.document);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed))
      return null;
    const candidate = parsed as Record<string, unknown>;
    const base = candidate.base;
    if (
      candidate.schema_version !== "policy_revision.document.v1" ||
      candidate.run_id !== current.run_id ||
      typeof candidate.base_edition !== "number" ||
      !Number.isSafeInteger(candidate.base_edition) ||
      candidate.base_edition < 1 ||
      typeof candidate.title !== "string" ||
      !candidate.title.trim() ||
      typeof candidate.maximum_wait_days !== "number" ||
      !Number.isSafeInteger(candidate.maximum_wait_days) ||
      candidate.maximum_wait_days < 0 ||
      candidate.maximum_wait_days > 3650 ||
      !base ||
      typeof base !== "object" ||
      Array.isArray(base)
    )
      return null;
    const locator = base as Record<string, unknown>;
    if (
      typeof locator.artifact_id !== "string" ||
      !/^sha256:[0-9a-f]{64}$/.test(locator.artifact_id) ||
      typeof locator.manifest_profile_sha256 !== "string" ||
      !/^sha256:[0-9a-f]{64}$/.test(locator.manifest_profile_sha256) ||
      grant.artifact_id !== locator.artifact_id ||
      grant.manifest_profile_sha256 !== locator.manifest_profile_sha256
    )
      return null;
    const document = candidate as PolicyRevisionDocument;
    if (!sameTarget(document, current)) return null;
    const sourceVerified = sameBase(document, current);
    return {
      source: sourceVerified ? current : document,
      title: document.title,
      maximumWaitDays: String(document.maximum_wait_days),
      sourceVerified,
      offlineSubmission: submission,
    };
  } catch {
    return null;
  }
}

function errorKey(error: unknown) {
  if (isRuntimeApiRequestError(error)) {
    if (error.code === "policy_revision_offline_window_closed")
      return "policyRevision.offlineWindowClosed";
    if (
      error.code === "policy_revision_offline_grant_required" ||
      error.code === "policy_revision_offline_grant_unverified" ||
      error.code === "policy_revision_offline_scope_mismatch"
    )
      return "policyRevision.offlineGrantInvalid";
    if (error.status === 403) return "policyRevision.denied";
    if (error.code === "policy_revision_stale_base")
      return "policyRevision.stale";
    if (error.code === "policy_revision_branch_resolution_mismatch")
      return "policyRevision.branchMismatch";
    if (
      error.code.startsWith("policy_revision_document_") ||
      error.code === "policy_revision_base_or_target_mismatch" ||
      error.status === 422
    ) {
      return "policyRevision.invalidDocument";
    }
  }
  return "policyRevision.unavailable";
}

function PolicyRevisionForm({
  edition,
  historyLink,
  canEdit,
  refresh,
  headingRef,
  localEdit,
  setLocalEdit,
  markOfflineFailure,
  revalidationRequired,
  branchLink,
  clearBranch,
  resolvedEditions,
  keepDecisions,
}: {
  edition: PolicyRevision;
  historyLink: (revision?: number) => string;
  canEdit: boolean;
  refresh: () => Promise<unknown>;
  headingRef: RefObject<HTMLHeadingElement | null>;
  localEdit: LocalEdit | null;
  setLocalEdit: (edit: LocalEdit | null) => void;
  markOfflineFailure: (key: OfflineFailureKey) => void;
  revalidationRequired: boolean;
  branchLink: (branch: PolicyRevisionLocator) => string;
  clearBranch: () => void;
  resolvedEditions: readonly number[] | undefined;
  keepDecisions: readonly PolicyRevisionKeepDecision[] | undefined;
}) {
  const { t } = useI18n();
  const { hash } = useLocation();
  const network = useMaybeNetworkStatus();
  const online =
    network?.online ?? (typeof navigator === "undefined" || navigator.onLine);
  const headingId = useId();
  const editionId = useId();
  const editReasonId = useId();
  const confirmationId = useId();
  const statusId = useId();
  const proposalHeadingRef = useRef<HTMLHeadingElement>(null);
  const reviewButton = useRef<HTMLButtonElement>(null);
  const basisRef = useRef<HTMLDetailsElement>(null);
  const { document, outcome } = edition;
  const historical = document.base_edition !== edition.current_edition;
  const mayEdit = !historical && edition.can_edit && canEdit;
  const matchingEdit =
    localEdit && sameBase(localEdit.source, document) ? localEdit : null;
  const [title, setTitle] = useState(matchingEdit?.title ?? document.title);
  const [days, setDays] = useState(
    matchingEdit?.maximumWaitDays ?? String(document.maximum_wait_days),
  );
  const [proposal, setProposal] = useState<PolicyRevisionPreview | null>(null);
  const [proposalRecordsKeep, setProposalRecordsKeep] = useState(false);
  const [offlineGrant, setOfflineGrant] =
    useState<PolicyRevisionOfflineGrant | null>(null);
  const [operation, setOperation] = useState<
    "preview" | "confirm" | "offline" | null
  >(null);
  const [message, setMessage] = useState<string | null>(null);
  const displayedMessage =
    message ?? (!operation ? (localEdit?.offlineFailure ?? null) : null);
  const value = Number(days);
  const usableInput =
    title.trim().length > 0 &&
    days !== "" &&
    Number.isInteger(value) &&
    value >= 0 &&
    value <= 3650;
  const cannotPreview =
    !mayEdit ||
    !usableInput ||
    operation !== null ||
    !online ||
    revalidationRequired;
  const localChanged =
    title !== document.title || value !== document.maximum_wait_days;
  const canResolveLocal =
    mayEdit &&
    operation === null &&
    online &&
    !revalidationRequired &&
    localEdit !== null &&
    !sameBase(localEdit.source, document) &&
    localEdit.sourceVerified !== false &&
    sameTarget(localEdit.source, document);
  const scope = [document.district, document.group, document.channel]
    .filter(Boolean)
    .join(" · ");
  const basisHref = new URL(
    `${buildRunDetailHref(encodeURIComponent(document.run_id))}${historyLink(document.base_edition)}#${CALCULATION_BASIS_ID}`,
    window.location.href,
  ).href;
  const limitations = outcome.limitations.filter(
    (finding) =>
      finding !== "candidate_timing_requires_process_owner_confirmation",
  );

  useEffect(() => {
    if (proposal) proposalHeadingRef.current?.focus();
  }, [proposal]);

  useEffect(() => {
    const details = basisRef.current;
    if (hash === `#${CALCULATION_BASIS_ID}` && details) {
      details.open = true;
      details.querySelector("summary")?.focus();
    }
  }, [hash]);

  async function retainLocalEdit(
    submission: PolicyRevisionSubmission,
    requireSession: () => void,
  ) {
    const retained = await readStaleLocalEdit(
      document.run_id,
      submission.document,
    );
    requireSession();
    if (!retained) {
      setMessage("policyRevision.invalidDocument");
      return false;
    }
    setLocalEdit(
      submission.origin === "offline_reconnect"
        ? { ...retained, offlineSubmission: submission }
        : retained,
    );
    const branch = await retainPolicyRevisionBranch(
      document.run_id,
      submission,
    );
    requireSession();
    if (
      !sameBase(branch.before, retained.source) ||
      !sameBase(branch.after, retained.source) ||
      branch.after.title !== retained.title ||
      branch.after.maximum_wait_days !== Number(retained.maximumWaitDays)
    ) {
      throw new TypeError("Retained candidate differs from the local file");
    }
    setLocalEdit({
      ...retained,
      sourceBranch: branch.branch,
      sourceBranchBaseEdition: branch.before.base_edition,
      sourceVerified: true,
    });
    return true;
  }

  async function review(command: () => Promise<PolicyRevisionSubmission>) {
    if (!mayEdit || operation || !online || revalidationRequired) return;
    const requireSession = captureAuthSessionGuard();
    setProposal(null);
    setMessage(null);
    setOperation("preview");
    let submission: Awaited<ReturnType<typeof command>> | null = null;
    try {
      submission = await command();
      requireSession();
      if (submission.origin === "offline_reconnect") {
        if (await retainLocalEdit(submission, requireSession)) {
          setMessage("policyRevision.offlineRestored");
        }
        return;
      }
      const next = await previewPolicyRevision(document.run_id, submission);
      requireSession();
      setProposalRecordsKeep(
        next.effect === "unchanged" && Boolean(submission.source_branch),
      );
      setProposal(next);
    } catch (error) {
      if (
        isRuntimeApiRequestError(error) &&
        error.code === "policy_revision_stale_base" &&
        submission?.origin === "editable_document"
      ) {
        try {
          if (!(await retainLocalEdit(submission, requireSession))) return;
        } catch {
          setMessage("policyRevision.branchSaveFailed");
          return;
        }
      }
      if (
        submission?.origin === "offline_reconnect" &&
        isRuntimeApiRequestError(error) &&
        error.status === 503
      ) {
        const failureKey: OfflineFailureKey =
          error.code === "organization_authority_unavailable"
            ? "policyRevision.offlineAuthorityUnavailable"
            : "policyRevision.branchSaveFailed";
        markOfflineFailure(failureKey);
        setMessage(failureKey);
      } else {
        setMessage(errorKey(error));
      }
    } finally {
      setOperation(null);
    }
  }

  function reviewFile(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file || !mayEdit || operation || !online || revalidationRequired)
      return;
    if (
      !file.name.toLowerCase().endsWith(".json") ||
      file.size > MAX_DOCUMENT_BYTES
    ) {
      setProposal(null);
      setMessage("policyRevision.invalidDocument");
      return;
    }
    void review(async () => {
      try {
        const contents = new TextDecoder("utf-8", { fatal: true }).decode(
          await file.arrayBuffer(),
        );
        const submission = fileSubmission(contents);
        if (submission.origin === "offline_reconnect") {
          const candidate = offlineCandidateEdit(submission, document);
          if (!candidate)
            throw new RuntimeApiRequestError(null, 422, "Invalid offline file");
          setLocalEdit(candidate);
          if (candidate.sourceVerified) {
            setTitle(candidate.title);
            setDays(candidate.maximumWaitDays);
          }
        }
        return submission;
      } catch {
        throw new RuntimeApiRequestError(null, 422, "Invalid UTF-8 JSON");
      }
    });
  }

  async function prepareOffline() {
    if (
      !online ||
      !mayEdit ||
      !edition.can_prepare_offline ||
      !usableInput ||
      operation ||
      revalidationRequired
    )
      return;
    const requireSession = captureAuthSessionGuard();
    setOperation("offline");
    setMessage(null);
    try {
      const grant = await preparePolicyRevisionOffline(
        document.run_id,
        document.base,
      );
      requireSession();
      setOfflineGrant(grant);
      downloadDocument(
        { ...document, title, maximum_wait_days: value },
        true,
        grant,
      );
      setMessage("policyRevision.offlinePrepared");
    } catch (error) {
      setMessage(errorKey(error));
    } finally {
      setOperation(null);
    }
  }

  async function confirm() {
    if (!proposal || !mayEdit || operation || !online || revalidationRequired)
      return;
    const requireSession = captureAuthSessionGuard();
    setMessage(null);
    setOperation("confirm");
    try {
      const result = await confirmPolicyRevision(
        document.run_id,
        proposal.preview,
      );
      requireSession();
      setProposal(null);
      if (!proposalRecordsKeep) setLocalEdit(null);
      await refresh();
      requireSession();
      if (result.document.base_edition === document.base_edition) {
        setMessage(
          proposalRecordsKeep
            ? "policyRevision.keepRecorded"
            : "policyRevision.unchanged",
        );
        headingRef.current?.focus();
      }
    } catch (error) {
      setProposal(null);
      setMessage(errorKey(error));
    } finally {
      setOperation(null);
    }
  }

  const actionReason = historical
    ? "policyRevision.historicalReadOnly"
    : !mayEdit
      ? "policyRevision.denied"
      : operation
        ? "policyRevision.pending"
        : !online
          ? "policyRevision.offlineReview"
          : revalidationRequired
            ? "policyRevision.checkingCurrent"
            : !usableInput
              ? "policyRevision.invalidFields"
              : "policyRevision.reviewHelp";
  const editionNumber = { edition: document.base_edition };
  const editionName = historical
    ? t("policyRevision.historicalEdition", editionNumber)
    : !online
      ? `${t("policyRevision.offlineEdition")} ${document.base_edition}`
      : revalidationRequired
        ? t("policyRevision.checkingCurrent")
        : t("policyRevision.currentEdition", editionNumber);
  const editionFacts = [
    ["policyRevision.scope", scope],
    ["policyRevision.maximumWait", document.maximum_wait_days],
    ["policyRevision.selectedCases", outcome.selected_cases],
    ["policyRevision.completedCases", outcome.completed_cases],
    ["policyRevision.alteredCases", outcome.altered_cases],
  ] as const;
  const printId = `${editionId}-print`;

  function downloadEditionCsv() {
    const columns = [
      ["policyRevision.heading", editionName],
      ...editionFacts.map(
        ([key, value]) =>
          [
            key,
            typeof value === "string" && /^(\s*[=+\-@]|[\t\r\n])/u.test(value)
              ? `'${value}`
              : value,
          ] as const,
      ),
      ["policyRevision.evidenceLimits", t("policyRevision.limited")],
      ["policyRevision.calculationBasis", basisHref],
    ] as const;
    exportCsv(
      `policy-revision-${document.base_edition}.csv`,
      [document.base],
      columns.map(([key, value]) => ({
        key,
        header: t(key),
        exportValue: () => value,
      })),
    );
  }

  return (
    <Card
      role="region"
      aria-labelledby={headingId}
      className="space-y-4 [overflow-wrap:anywhere] [&_button]:whitespace-normal"
      data-testid="policy-revision-editor"
    >
      {createPortal(
        <article
          id={printId}
          style={{ display: "none" }}
          data-print-document="true"
          data-policy-revision-print="true"
          data-testid="policy-revision-print"
        >
          <h1>{t("policyRevision.heading")}</h1>
          <h2>{editionName}</h2>
          {edition.selected_by && edition.selected_at ? (
            <p>
              {t("policyRevision.selection", { actor: edition.selected_by })} ·{" "}
              <time dateTime={edition.selected_at}>{edition.selected_at}</time>
            </p>
          ) : null}
          <dl>
            {editionFacts.map(([key, value]) => (
              <div key={key}>
                <dt>{t(key)}</dt>
                <dd>{value}</dd>
              </div>
            ))}
          </dl>
          <p>{t("policyRevision.limited")}</p>
          {outcome.next_action ? <p>{outcome.next_action}</p> : null}
          <p>
            <a className="[overflow-wrap:anywhere]" href={basisHref}>
              {t("policyRevision.calculationBasis")}
            </a>
          </p>
          <p className="[overflow-wrap:anywhere]">
            <code>{edition.comparison.artifact_id}</code>
            <br />
            <code>{edition.comparison.manifest_profile_sha256}</code>
          </p>
        </article>,
        window.document.body,
      )}
      <header>
        <h2
          id={headingId}
          ref={headingRef}
          tabIndex={-1}
          aria-describedby={editionId}
        >
          {t("policyRevision.heading")}
        </h2>
        <p id={editionId} className="text-muted text-sm">
          {editionName}
        </p>
        {edition.selected_by && edition.selected_at ? (
          <p className="text-muted text-sm">
            {t("policyRevision.selection", { actor: edition.selected_by })} ·{" "}
            <time dateTime={edition.selected_at}>{edition.selected_at}</time>
          </p>
        ) : null}
      </header>
      {edition.predecessor_edition !== null || historical ? (
        <nav
          className="flex flex-wrap gap-3 text-sm"
          aria-label={t("policyRevision.history")}
        >
          {edition.predecessor_edition !== null ? (
            <Link
              className="underline"
              to={historyLink(edition.predecessor_edition)}
            >
              {t("policyRevision.previous")}
            </Link>
          ) : null}
          {historical ? (
            <Link className="underline" to={historyLink()}>
              {t("policyRevision.current")}
            </Link>
          ) : null}
        </nav>
      ) : null}
      <details
        id={CALCULATION_BASIS_ID}
        ref={basisRef}
        data-testid={CALCULATION_BASIS_ID}
        className="min-w-0 text-sm [overflow-wrap:anywhere]"
      >
        <summary className="cursor-pointer font-medium underline">
          {t("policyRevision.calculationBasis")}
        </summary>
        <CalculationBasis edition={edition} scope={scope} />
      </details>
      <dl className="grid gap-3 text-sm sm:grid-cols-2 xl:grid-cols-5">
        <div>
          <dt>{t("policyRevision.scope")}</dt>
          <dd>{scope}</dd>
        </div>
        <div>
          <dt>{t("policyRevision.selectedCases")}</dt>
          <dd>{outcome.selected_cases}</dd>
        </div>
        <div>
          <dt>{t("policyRevision.completedCases")}</dt>
          <dd>{outcome.completed_cases}</dd>
        </div>
        <div>
          <dt>{t("policyRevision.alteredCases")}</dt>
          <dd>{outcome.altered_cases}</dd>
        </div>
        <div>
          <dt>{t("policyRevision.projectedCompletion")}</dt>
          <dd>
            {outcome.latest_projected_completion_on ?? t("common.unavailable")}
          </dd>
        </div>
      </dl>
      <div className="border-line border-l-2 pl-3 text-sm">
        <p>{t("policyRevision.limited")}</p>
        {outcome.next_action ? <p>{outcome.next_action}</p> : null}
        {limitations.length ? (
          <details>
            <summary>{t("policyRevision.evidenceLimits")}</summary>
            <ul className="list-disc pl-5">
              {limitations.map((finding) => {
                const key = `policyRevision.findings.${finding}`;
                const description = t(key);
                return (
                  <li key={finding}>
                    {description === key ? finding : description}
                  </li>
                );
              })}
            </ul>
          </details>
        ) : null}
      </div>
      {canResolveLocal && localEdit ? (
        <LocalConflictResolution
          key={JSON.stringify([
            localEdit.source.base.artifact_id,
            localEdit.title,
            localEdit.maximumWaitDays,
          ])}
          edit={localEdit}
          current={document}
          apply={(resolvedTitle, resolvedDays) => {
            setTitle(resolvedTitle);
            setDays(resolvedDays);
            setProposal(null);
            setLocalEdit({
              source: document,
              title: resolvedTitle,
              maximumWaitDays: resolvedDays,
              sourceBranch: localEdit.sourceBranch,
              sourceBranchBaseEdition: localEdit.sourceBranchBaseEdition,
            });
            setMessage("policyRevision.localApplied");
          }}
          keep={() => {
            if (!localEdit.sourceBranch) {
              setLocalEdit(null);
              return;
            }
            void review(() =>
              Promise.resolve({
                origin: "form",
                document: JSON.stringify(document),
                source_branch: localEdit.sourceBranch,
              }),
            );
          }}
        />
      ) : null}
      {localEdit?.sourceBranch ? (
        <section className="border-line space-y-1 rounded-lg border p-3">
          <p>{t("policyRevision.branchSaved")}</p>
          <p>
            {t("policyRevision.localBase")} {localEdit.sourceBranchBaseEdition}
          </p>
          <p>
            {localEdit.title} · {localEdit.maximumWaitDays}
          </p>
          <Link className="underline" to={branchLink(localEdit.sourceBranch)}>
            {t("policyRevision.branchLink")}
          </Link>
          {resolvedEditions ? (
            <p>
              {resolvedEditions.length
                ? `${t("policyRevision.branchResolved")} ${resolvedEditions.join(", ")}`
                : !keepDecisions?.length &&
                  t("policyRevision.branchUnresolved")}
            </p>
          ) : null}
          {keepDecisions?.map((decision) => (
            <p key={decision.decision.artifact_id}>
              {t("policyRevision.keepDecision", {
                edition: decision.edition,
                actor: decision.selected_by,
              })}{" "}
              ·{" "}
              <time dateTime={decision.selected_at}>
                {decision.selected_at}
              </time>
            </p>
          ))}
          {matchingEdit && mayEdit ? (
            <Button
              type="button"
              variant="ghost"
              onClick={() => {
                clearBranch();
                setLocalEdit({
                  source: document,
                  title,
                  maximumWaitDays: days,
                });
              }}
            >
              {t("policyRevision.branchUnlink")}
            </Button>
          ) : null}
        </section>
      ) : null}
      <form
        className="space-y-3"
        onSubmit={(event) => {
          event.preventDefault();
          if (cannotPreview) return;
          void review(() =>
            Promise.resolve({
              origin: "form",
              document: JSON.stringify({
                ...document,
                title,
                maximum_wait_days: value,
              }),
              ...(matchingEdit?.sourceBranch
                ? { source_branch: matchingEdit.sourceBranch }
                : {}),
            }),
          );
        }}
      >
        <div className="grid gap-3 sm:grid-cols-2">
          <label className="space-y-1">
            <span>{t("policyRevision.title")}</span>
            <input
              className={INPUT_CLASS}
              value={title}
              readOnly={!mayEdit || operation !== null}
              maxLength={160}
              onChange={(event) => {
                const nextTitle = event.target.value;
                setTitle(nextTitle);
                setLocalEdit({
                  source: document,
                  title: nextTitle,
                  maximumWaitDays: days,
                  sourceBranch: matchingEdit?.sourceBranch,
                  sourceBranchBaseEdition:
                    matchingEdit?.sourceBranchBaseEdition,
                });
                setProposal(null);
                setMessage(null);
              }}
            />
          </label>
          <label className="space-y-1">
            <span>{t("policyRevision.maximumWait")}</span>
            <input
              className={INPUT_CLASS}
              value={days}
              readOnly={!mayEdit || operation !== null}
              type="number"
              min={0}
              max={3650}
              step={1}
              onChange={(event) => {
                const nextDays = event.target.value;
                setDays(nextDays);
                setLocalEdit({
                  source: document,
                  title,
                  maximumWaitDays: nextDays,
                  sourceBranch: matchingEdit?.sourceBranch,
                  sourceBranchBaseEdition:
                    matchingEdit?.sourceBranchBaseEdition,
                });
                setProposal(null);
                setMessage(null);
              }}
            />
          </label>
        </div>
        <p id={editReasonId} role="status" className="text-muted text-sm">
          {t(actionReason)}
        </p>
        {localChanged ? (
          <p role="status" className="text-muted text-sm">
            {t("policyRevision.localUnsynced")}
          </p>
        ) : null}
        <Button
          type="submit"
          ref={reviewButton}
          disabled={cannotPreview}
          aria-describedby={editReasonId}
        >
          {t("policyRevision.review")}
        </Button>
      </form>
      <div className="flex flex-wrap items-end gap-3">
        <Button
          type="button"
          variant="ghost"
          onClick={() => downloadDocument(document)}
        >
          {t("policyRevision.download")}
        </Button>
        <Button
          type="button"
          variant="ghost"
          disabled={online && revalidationRequired}
          onClick={downloadEditionCsv}
        >
          {t("common.exportCsv")}
        </Button>
        <Button
          type="button"
          variant="ghost"
          disabled={online && revalidationRequired}
          onClick={() =>
            triggerPrint({
              contentSelector: `[id="${printId}"]`,
              title: editionName,
            })
          }
        >
          {t("pages.artifacts.bureaucratic.print")}
        </Button>
        {mayEdit ? (
          <Button
            type="button"
            variant="ghost"
            disabled={!usableInput || operation !== null}
            onClick={() => {
              downloadDocument(
                { ...document, title, maximum_wait_days: value },
                true,
                offlineGrant ?? undefined,
              );
              setMessage("policyRevision.localPrepared");
            }}
          >
            {t("policyRevision.downloadLocal")}
          </Button>
        ) : null}
        {mayEdit && edition.can_prepare_offline && online ? (
          <Button
            type="button"
            variant="ghost"
            disabled={
              !usableInput || operation !== null || revalidationRequired
            }
            onClick={() => void prepareOffline()}
          >
            {t("policyRevision.downloadOffline")}
          </Button>
        ) : null}
        {mayEdit ? (
          <label className="grid max-w-full min-w-0 gap-1 text-sm">
            {t("policyRevision.upload")}
            <input
              type="file"
              className="max-w-full min-w-0"
              accept=".json,application/json"
              disabled={operation !== null || !online || revalidationRequired}
              aria-describedby={editReasonId}
              onChange={reviewFile}
            />
          </label>
        ) : null}
      </div>
      {proposal ? (
        <div className="border-line space-y-2 rounded-lg border p-3">
          <h3 ref={proposalHeadingRef} tabIndex={-1}>
            {t("policyRevision.proposedChange")}
          </h3>
          <div id={confirmationId} role="status" className="space-y-1 text-sm">
            <p>
              {t(
                proposalRecordsKeep
                  ? "policyRevision.confirmKeep"
                  : `policyRevision.effects.${proposal.effect}`,
              )}
            </p>
            {proposal.before.title === proposal.after.title ? null : (
              <p>
                <del>{proposal.before.title}</del>{" "}
                <ins>{proposal.after.title}</ins>
              </p>
            )}
            {proposal.before.maximum_wait_days ===
            proposal.after.maximum_wait_days ? null : (
              <p>
                {t("policyRevision.waitChange", {
                  before: proposal.before.maximum_wait_days,
                  after: proposal.after.maximum_wait_days,
                })}
              </p>
            )}
            {proposal.effect === "recalculation" ? (
              <>
                <p>{t("policyRevision.recalculationBasis")}</p>
                <p>
                  {t("policyRevision.scope")} {scope} ·{" "}
                  {proposal.selected_cases}
                </p>
                <p>
                  {t("policyRevision.readers")}{" "}
                  {proposal.affected_readers
                    .map((reader) => t(`policyRevision.audience.${reader}`))
                    .join(", ")}
                </p>
              </>
            ) : null}
            {operation === "confirm" ? (
              <p>{t("policyRevision.pending")}</p>
            ) : null}
          </div>
          <div className="flex flex-wrap gap-2">
            <Button
              type="button"
              aria-describedby={confirmationId}
              disabled={
                operation !== null ||
                !mayEdit ||
                !online ||
                revalidationRequired
              }
              onClick={() => void confirm()}
            >
              {t("policyRevision.confirm")}
            </Button>
            <Button
              type="button"
              variant="ghost"
              disabled={operation !== null}
              onClick={() => {
                setProposal(null);
                setMessage("policyRevision.declined");
                reviewButton.current?.focus();
              }}
            >
              {t("policyRevision.decline")}
            </Button>
          </div>
        </div>
      ) : null}
      {displayedMessage ? (
        <div className="text-sm">
          <p id={statusId} role="status">
            {t(displayedMessage)}
          </p>
          {localEdit?.offlineSubmission && localEdit.offlineFailure ? (
            <div className="mt-2 space-y-2">
              <p>
                {t("policyRevision.localBase")} {localEdit.source.base_edition}
                {" · "}
                {localEdit.title} · {localEdit.maximumWaitDays}
              </p>
              <Button
                type="button"
                variant="ghost"
                disabled={
                  operation !== null ||
                  !online ||
                  !mayEdit ||
                  revalidationRequired
                }
                aria-describedby={statusId}
                onClick={() =>
                  void review(() =>
                    Promise.resolve(localEdit.offlineSubmission!),
                  )
                }
              >
                {t("policyRevision.retryOffline")}
              </Button>
            </div>
          ) : null}
          {displayedMessage === "policyRevision.stale" ||
          displayedMessage === "policyRevision.unavailable" ? (
            <Button
              type="button"
              variant="ghost"
              aria-describedby={statusId}
              onClick={() => void refresh()}
            >
              {t("policyRevision.current")}
            </Button>
          ) : null}
        </div>
      ) : null}
    </Card>
  );
}

export function PolicyRevisionEditor({
  runId,
  readOnly = false,
}: {
  runId: string;
  readOnly?: boolean;
}) {
  const authz = useMaybeAuthz();
  const decision = authz?.decision;
  const network = useMaybeNetworkStatus();
  const online =
    network?.online ?? (typeof navigator === "undefined" || navigator.onLine);
  const { t } = useI18n();
  const [search, setSearch] = useSearchParams();
  const requested = search.get(EDITION_PARAM);
  const branchId = search.get(BRANCH_PARAM);
  const branchProfile = search.get(BRANCH_PROFILE_PARAM);
  const branchRequested = branchId !== null || branchProfile !== null;
  const validBranch =
    branchId !== null &&
    branchProfile !== null &&
    /^sha256:[0-9a-f]{64}$/.test(branchId) &&
    /^sha256:[0-9a-f]{64}$/.test(branchProfile);
  const revision = Number(requested);
  const valid =
    requested === null ||
    (/^\d+$/.test(requested) &&
      Number.isSafeInteger(revision) &&
      revision >= 1);
  const canView = decision?.kind === "verified" && decision.can("runs.view");
  const canEdit =
    !readOnly && decision?.kind === "verified" && decision.can("runs.launch");
  const generation = authz?.sessionGeneration ?? null;
  const scopeKey =
    authz?.user?.tenant_id && authz.user.cell_id && authz.user.user_id
      ? JSON.stringify([
          authz.user.tenant_id,
          authz.user.cell_id,
          authz.user.user_id,
        ])
      : null;
  const [requiresRevalidation, setRequiresRevalidation] = useState(false);
  const [retainedEdit, setRetainedEdit] = useState<{
    generation: number;
    runId: string;
    scopeKey: string;
    edit: LocalEdit;
  } | null>(null);
  const heldOfflineEdit =
    retainedEdit &&
    retainedEdit.generation === generation &&
    retainedEdit.runId === runId &&
    retainedEdit.scopeKey === scopeKey &&
    retainedEdit.edit.offlineSubmission
      ? retainedEdit.edit
      : null;
  const headingRef = useRef<HTMLHeadingElement>(null);
  const previousEdition = useRef<string | undefined>(undefined);
  const query = useGovernedQuery(
    governedQueryOptions(
      {
        queryKey: [
          "runtime",
          "run",
          runId,
          "policy-revision",
          requested,
          generation,
          scopeKey,
        ],
        queryFn: () =>
          readPolicyRevision(runId, requested === null ? undefined : revision),
        enabled: valid && canView && generation !== null,
        retry: false,
      },
      { kind: "never_cache_authority" },
    ),
  );
  const branchQuery = useGovernedQuery(
    governedQueryOptions(
      {
        queryKey: [
          "runtime",
          "run",
          runId,
          "policy-revision-branch",
          branchId,
          branchProfile,
          generation,
          scopeKey,
        ],
        queryFn: () =>
          readPolicyRevisionBranch(runId, {
            artifact_id: branchId!,
            manifest_profile_sha256: branchProfile!,
          }),
        enabled: validBranch && canView && generation !== null && online,
        retry: false,
      },
      { kind: "never_cache_authority" },
    ),
  );
  const refetch = query.refetch;
  useEffect(() => {
    if (!online) {
      setRequiresRevalidation(true);
      return;
    }
    if (!requiresRevalidation || !canView || generation === null || !valid)
      return;
    let active = true;
    void refetch().then((response) => {
      if (active && !response.isError && response.data)
        setRequiresRevalidation(false);
    });
    return () => {
      active = false;
    };
  }, [
    online,
    requiresRevalidation,
    canView,
    generation,
    valid,
    runId,
    requested,
    refetch,
  ]);
  const selectedEdition = query.data?.document.base.artifact_id;
  useEffect(() => {
    if (!selectedEdition) return;
    if (
      previousEdition.current &&
      selectedEdition !== previousEdition.current
    ) {
      headingRef.current?.focus();
    }
    previousEdition.current = selectedEdition;
  }, [selectedEdition]);

  function historyLink(edition?: number) {
    const changed = new URLSearchParams(search);
    changed.delete(BRANCH_PARAM);
    changed.delete(BRANCH_PROFILE_PARAM);
    const selected =
      edition ?? (readOnly ? query.data?.current_edition : undefined);
    if (selected === undefined) changed.delete(EDITION_PARAM);
    else changed.set(EDITION_PARAM, String(selected));
    return `?${changed.toString()}`;
  }

  function branchLink(branch: PolicyRevisionLocator) {
    const changed = new URLSearchParams();
    changed.set(BRANCH_PARAM, branch.artifact_id);
    changed.set(BRANCH_PROFILE_PARAM, branch.manifest_profile_sha256);
    return `/runs/${encodeURIComponent(runId)}/overview?${changed.toString()}`;
  }

  function clearBranch() {
    if (!branchRequested) return;
    const changed = new URLSearchParams(search);
    changed.delete(BRANCH_PARAM);
    changed.delete(BRANCH_PROFILE_PARAM);
    setSearch(changed, { replace: true });
  }

  function markOfflineFailure(key: OfflineFailureKey) {
    setRetainedEdit((current) =>
      current &&
      current.generation === generation &&
      current.runId === runId &&
      current.scopeKey === scopeKey &&
      current.edit.offlineSubmission
        ? {
            ...current,
            edit: { ...current.edit, offlineFailure: key },
          }
        : current,
    );
  }

  if (!canView || generation === null || (requested === null && !query.data))
    return null;
  if (!valid || query.isError || query.isPaused || query.data === null) {
    return (
      <Card role="status" className="space-y-2">
        {heldOfflineEdit ? (
          <>
            <p>
              {t(
                heldOfflineEdit.offlineFailure ?? "policyRevision.unavailable",
              )}
            </p>
            <p>
              {t("policyRevision.localBase")}{" "}
              {heldOfflineEdit.source.base_edition}
              {" · "}
              {heldOfflineEdit.title} · {heldOfflineEdit.maximumWaitDays}
            </p>
          </>
        ) : (
          <p>{t("policyRevision.unavailable")}</p>
        )}
        <Link className="underline" to={historyLink()}>
          {t("policyRevision.current")}
        </Link>
      </Card>
    );
  }
  if (!query.data) return <p role="status">{t("common.loading")}</p>;
  if (
    branchRequested &&
    (!validBranch ||
      branchQuery.isError ||
      (branchQuery.data &&
        (!sameBase(branchQuery.data.before, branchQuery.data.after) ||
          !sameTarget(branchQuery.data.before, query.data.document))))
  ) {
    return (
      <Card role="status" className="space-y-2">
        <p>{t("policyRevision.branchUnavailable")}</p>
        <Link className="underline" to={historyLink()}>
          {t("policyRevision.current")}
        </Link>
      </Card>
    );
  }
  if (branchRequested && !branchQuery.data)
    return <p role="status">{t("common.loading")}</p>;
  const reopenedEdit: LocalEdit | null = branchQuery.data
    ? {
        source: branchQuery.data.before,
        title: branchQuery.data.after.title,
        maximumWaitDays: String(branchQuery.data.after.maximum_wait_days),
        sourceBranch: branchQuery.data.branch,
        sourceBranchBaseEdition: branchQuery.data.before.base_edition,
      }
    : null;
  const currentEdit =
    scopeKey &&
    retainedEdit?.generation === generation &&
    retainedEdit.runId === runId &&
    retainedEdit.scopeKey === scopeKey &&
    (!branchRequested ||
      (retainedEdit.edit.sourceBranch?.artifact_id === branchId &&
        retainedEdit.edit.sourceBranch?.manifest_profile_sha256 ===
          branchProfile))
      ? retainedEdit.edit
      : reopenedEdit;
  return (
    <PolicyRevisionForm
      key={`${generation}:${scopeKey}:${query.data.document.base.artifact_id}:${branchId ?? ""}:${branchProfile ?? ""}`}
      edition={query.data}
      canEdit={canEdit}
      historyLink={historyLink}
      refresh={query.refetch}
      headingRef={headingRef}
      branchLink={branchLink}
      clearBranch={clearBranch}
      resolvedEditions={branchQuery.data?.resolved_editions}
      keepDecisions={branchQuery.data?.keep_decisions}
      revalidationRequired={
        online && (requiresRevalidation || query.isFetching)
      }
      localEdit={currentEdit}
      markOfflineFailure={markOfflineFailure}
      setLocalEdit={(edit) => {
        if (!edit) clearBranch();
        setRetainedEdit(
          edit && scopeKey ? { generation, runId, scopeKey, edit } : null,
        );
      }}
    />
  );
}
