import {
  useEffect,
  useId,
  useRef,
  useState,
  type ChangeEvent,
  type RefObject,
} from "react";
import { Link, useSearchParams } from "react-router-dom";

import {
  governedQueryOptions,
  useGovernedQuery,
} from "@/api/governedQueryPolicy";
import { isRuntimeApiRequestError, RuntimeApiRequestError } from "@/api/http";
import { captureAuthSessionGuard } from "@/app/auth/authSession";
import { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import { buildArtifactHref } from "@/features/artifacts";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { Button, Card } from "@polisyos/atlas-ui";

import {
  confirmPolicyRevision,
  previewPolicyRevision,
  readPolicyRevision,
  type PolicyRevision,
  type PolicyRevisionDocument,
  type PolicyRevisionPreview,
} from "../api/policyRevision";

const EDITION_PARAM = "policyRevision";
const MAX_DOCUMENT_BYTES = 16_384;
const INPUT_CLASS = "w-full rounded-lg border border-line bg-surface p-2";

function downloadDocument(document: PolicyRevisionDocument) {
  const blob = new Blob([JSON.stringify(document, null, 2)], {
    type: "application/json",
  });
  const url = URL.createObjectURL(blob);
  const link = window.document.createElement("a");
  link.href = url;
  link.download = `${document.run_id}-edition-${document.base_edition}.json`;
  link.click();
  URL.revokeObjectURL(url);
}

function errorKey(error: unknown) {
  if (isRuntimeApiRequestError(error)) {
    if (error.status === 403) return "policyRevision.denied";
    if (error.code === "policy_revision_stale_base")
      return "policyRevision.stale";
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
}: {
  edition: PolicyRevision;
  historyLink: (revision?: number) => string;
  canEdit: boolean;
  refresh: () => Promise<unknown>;
  headingRef: RefObject<HTMLHeadingElement | null>;
}) {
  const { t } = useI18n();
  const headingId = useId();
  const editionId = useId();
  const editReasonId = useId();
  const confirmationId = useId();
  const statusId = useId();
  const proposalHeadingRef = useRef<HTMLHeadingElement>(null);
  const reviewButton = useRef<HTMLButtonElement>(null);
  const { document, outcome } = edition;
  const historical = document.base_edition !== edition.current_edition;
  const mayEdit = !historical && edition.can_edit && canEdit;
  const [title, setTitle] = useState(document.title);
  const [days, setDays] = useState(String(document.maximum_wait_days));
  const [proposal, setProposal] = useState<PolicyRevisionPreview | null>(null);
  const [operation, setOperation] = useState<"preview" | "confirm" | null>(
    null,
  );
  const [message, setMessage] = useState<string | null>(null);
  const value = Number(days);
  const usableInput =
    title.trim().length > 0 &&
    days !== "" &&
    Number.isInteger(value) &&
    value >= 0 &&
    value <= 3650;
  const cannotPreview = !mayEdit || !usableInput || operation !== null;
  const scope = [document.district, document.group, document.channel]
    .filter(Boolean)
    .join(" · ");
  const limitations = outcome.limitations.filter(
    (finding) =>
      finding !== "candidate_timing_requires_process_owner_confirmation",
  );

  useEffect(() => {
    if (proposal) proposalHeadingRef.current?.focus();
  }, [proposal]);

  async function review(
    command: () => Promise<{
      origin: "form" | "editable_document";
      document: string;
    }>,
  ) {
    if (!mayEdit || operation) return;
    const requireSession = captureAuthSessionGuard();
    setProposal(null);
    setMessage(null);
    setOperation("preview");
    try {
      const submission = await command();
      requireSession();
      const next = await previewPolicyRevision(document.run_id, submission);
      requireSession();
      setProposal(next);
    } catch (error) {
      setMessage(errorKey(error));
    } finally {
      setOperation(null);
    }
  }

  function reviewFile(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file || !mayEdit || operation) return;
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
        return {
          origin: "editable_document",
          document: new TextDecoder("utf-8", { fatal: true }).decode(
            await file.arrayBuffer(),
          ),
        };
      } catch {
        throw new RuntimeApiRequestError(null, 422, "Invalid UTF-8 JSON");
      }
    });
  }

  async function confirm() {
    if (!proposal || !mayEdit || operation) return;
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
      await refresh();
      requireSession();
      if (result.document.base_edition === document.base_edition) {
        setMessage("policyRevision.unchanged");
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
        : !usableInput
          ? "policyRevision.invalidFields"
          : "policyRevision.reviewHelp";

  return (
    <Card
      role="region"
      aria-labelledby={headingId}
      className="space-y-4"
      data-testid="policy-revision-editor"
    >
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
          {t(
            historical
              ? "policyRevision.historicalEdition"
              : "policyRevision.currentEdition",
            {
              edition: document.base_edition,
            },
          )}
        </p>
        {edition.selected_by && edition.selected_at ? (
          <p className="text-muted text-sm">
            {t("policyRevision.selection", { actor: edition.selected_by })} ·{" "}
            <time dateTime={edition.selected_at}>{edition.selected_at}</time>
          </p>
        ) : null}
      </header>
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
        <Link
          className="underline"
          to={buildArtifactHref(edition.comparison.artifact_id, {
            artifactRef: {
              ...edition.comparison,
              kind: "scientist.current_policy_comparison",
              media_type: "application/json",
            },
          })}
        >
          {t("policyRevision.calculationBasis")}
        </Link>
      </nav>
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
                setTitle(event.target.value);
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
                setDays(event.target.value);
                setProposal(null);
                setMessage(null);
              }}
            />
          </label>
        </div>
        <p id={editReasonId} className="text-muted text-sm">
          {t(actionReason)}
        </p>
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
        {mayEdit ? (
          <label className="grid gap-1 text-sm">
            {t("policyRevision.upload")}
            <input
              type="file"
              accept=".json,application/json"
              disabled={operation !== null}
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
            <p>{t(`policyRevision.effects.${proposal.effect}`)}</p>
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
              disabled={operation !== null || !mayEdit}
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
      {message ? (
        <div className="text-sm">
          <p id={statusId} role="status">
            {t(message)}
          </p>
          {message === "policyRevision.stale" ||
          message === "policyRevision.unavailable" ? (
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

export function PolicyRevisionEditor({ runId }: { runId: string }) {
  const authz = useMaybeAuthz();
  const decision = authz?.decision;
  const { t } = useI18n();
  const [search] = useSearchParams();
  const requested = search.get(EDITION_PARAM);
  const revision = Number(requested);
  const valid =
    requested === null ||
    (/^\d+$/.test(requested) &&
      Number.isSafeInteger(revision) &&
      revision >= 1);
  const canView = decision?.kind === "verified" && decision.can("runs.view");
  const canEdit = decision?.kind === "verified" && decision.can("runs.launch");
  const generation = authz?.sessionGeneration ?? null;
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
        ],
        queryFn: () =>
          readPolicyRevision(runId, requested === null ? undefined : revision),
        enabled: valid && canView && generation !== null,
        retry: false,
      },
      { kind: "never_cache_authority" },
    ),
  );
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
    if (edition === undefined) changed.delete(EDITION_PARAM);
    else changed.set(EDITION_PARAM, String(edition));
    return `?${changed.toString()}`;
  }

  if (!canView || generation === null || (requested === null && !query.data))
    return null;
  if (!valid || query.isError || query.isPaused || query.data === null) {
    return (
      <Card role="status" className="space-y-2">
        <p>{t("policyRevision.unavailable")}</p>
        <Link className="underline" to={historyLink()}>
          {t("policyRevision.current")}
        </Link>
      </Card>
    );
  }
  if (!query.data) return <p role="status">{t("common.loading")}</p>;
  return (
    <PolicyRevisionForm
      key={`${generation}:${query.data.document.base.artifact_id}`}
      edition={query.data}
      canEdit={canEdit}
      historyLink={historyLink}
      refresh={query.refetch}
      headingRef={headingRef}
    />
  );
}
