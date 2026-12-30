import { useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { Badge, Button, Card } from "@polisyos/atlas-ui";

import { runtimeApiClient } from "@/api/client";
import type { components } from "@/api/types";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import {
  containedClockBoundary,
  readExplicitInstant,
  scheduleClockBoundary,
} from "@/shared/lib/domain/temporal";
import { AuthoredText } from "@/shared/ui/authored-text";

type CandidateReading = components["schemas"]["ContextCandidateReading"];
type CandidateProposal = components["schemas"]["ContextCandidateProposal"];
type CandidateConfirmation =
  components["schemas"]["ContextCandidateConfirmation"];
type CandidateCancellation =
  components["schemas"]["ContextCandidateCancellation"];
type CandidateAudit = NonNullable<CandidateReading["audit"]>;
type SelectedRef = { artifact: string; profile: string };

const PATH = "/api/v1/evidence/context-candidates/{case_id}";
const PROPOSAL_PATH = `${PATH}/proposal` as const;
const CONFIRM_PATH = `${PATH}/confirm` as const;
const CANCEL_PATH = `${PATH}/cancel` as const;
const CASE_ID = /^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$/;
const SHA256 = /^sha256:[a-f0-9]{64}$/;

export function ClerkContextCandidate() {
  const [params, setParams] = useSearchParams();
  const caseId = params.get("candidateCase");
  const artifact = params.get("candidate");
  const profile = params.get("candidateProfile");
  if (!caseId || !CASE_ID.test(caseId)) return null;
  const exact = Boolean(
    artifact && profile && SHA256.test(artifact) && SHA256.test(profile),
  );

  return (
    <CandidatePanel
      key={JSON.stringify([caseId, artifact, profile])}
      caseId={caseId}
      artifact={exact ? artifact : null}
      profile={exact ? profile : null}
      select={(ref) => {
        const next = new URLSearchParams(params);
        next.set("candidate", ref.artifact);
        next.set("candidateProfile", ref.profile);
        setParams(next, { replace: true });
      }}
    />
  );
}

function CandidatePanel({
  caseId,
  artifact,
  profile,
  select,
}: {
  caseId: string;
  artifact: string | null;
  profile: string | null;
  select: (ref: SelectedRef) => void;
}) {
  const { t } = useI18n();
  const [reading, setReading] = useState<CandidateReading | null>(null);
  const [proposal, setProposal] = useState<CandidateProposal | null>(null);
  const [proposalPending, setProposalPending] = useState(false);
  const [sendPending, setSendPending] = useState(false);
  const [cancelPending, setCancelPending] = useState(false);
  const [confirmationChecked, setConfirmationChecked] = useState(false);
  const [confirmableRequest, setConfirmableRequest] =
    useState<CandidateConfirmation | null>(null);
  const [proposalFresh, setProposalFresh] = useState(false);
  const [error, setError] = useState(false);
  const [cancelled, setCancelled] = useState<boolean | null>(null);
  const requestController = useRef<AbortController | null>(null);
  const cancellationController = useRef<AbortController | null>(null);
  const proposalInFlight = useRef(false);
  const requestInFlight = useRef(false);
  const cancellationInFlight = useRef(false);
  const confirmationRef = useRef<CandidateConfirmation | null>(null);

  useEffect(
    () => () => {
      requestController.current?.abort();
      cancellationController.current?.abort();
    },
    [],
  );

  useEffect(() => {
    if (!artifact || !profile) return;
    const controller = new AbortController();
    async function read(selectedArtifact: string, selectedProfile: string) {
      try {
        const { data, response } = await runtimeApiClient.GET(PATH, {
          cache: "no-store",
          signal: controller.signal,
          params: {
            path: { case_id: caseId },
            query: {
              artifact_id: selectedArtifact,
              manifest_profile_sha256: selectedProfile,
            },
          },
        });
        if (controller.signal.aborted) return;
        if (response.ok && data) {
          setReading(data);
        } else {
          setError(true);
        }
      } catch {
        if (!controller.signal.aborted) setError(true);
      }
    }
    void read(artifact, profile);
    return () => controller.abort();
  }, [artifact, caseId, profile]);

  async function requestProposal() {
    if (
      proposalInFlight.current ||
      proposalPending ||
      sendPending ||
      requestInFlight.current
    ) {
      return;
    }
    const controller = new AbortController();
    requestController.current = controller;
    proposalInFlight.current = true;
    setProposalPending(true);
    setProposal(null);
    setError(false);
    setCancelled(null);
    setConfirmationChecked(false);
    setConfirmableRequest(null);
    setProposalFresh(false);
    confirmationRef.current = null;
    try {
      const { data, response } = await runtimeApiClient.POST(PROPOSAL_PATH, {
        cache: "no-store",
        signal: controller.signal,
        params: { path: { case_id: caseId } },
      });
      if (controller.signal.aborted) return;
      if (response.ok && data) {
        setProposal(data);
        const expiresAt = containedClockBoundary(data.expires_at, "end");
        setProposalFresh(expiresAt !== null && expiresAt > Date.now());
      } else {
        setError(true);
      }
    } catch {
      if (!controller.signal.aborted) setError(true);
    } finally {
      proposalInFlight.current = false;
      if (!controller.signal.aborted) setProposalPending(false);
    }
  }

  useEffect(() => {
    if (!proposal || !proposalFresh) return;
    const expiresAt = containedClockBoundary(proposal.expires_at, "end");
    if (expiresAt === null) return;
    return scheduleClockBoundary(expiresAt, () => setProposalFresh(false));
  }, [proposal, proposalFresh]);

  const proposalSourceClasses =
    proposal?.source_classes.filter(isNonEmptyString) ?? [];
  const proposalToolNames = proposal?.tools.filter(isString) ?? [];
  const sourceClassesValid = Boolean(
    proposal &&
    proposalSourceClasses.length > 0 &&
    proposalSourceClasses.length === proposal.source_classes.length &&
    proposal.source_classes.length > 0,
  );
  const toolsAllowed = proposal?.tools.length === 0;
  const proposalTermsValid = sourceClassesValid && toolsAllowed;

  async function confirmProposal() {
    const proposalExpiresAt = proposal
      ? containedClockBoundary(proposal.expires_at, "end")
      : null;
    const freshAtConfirmation =
      proposal !== null &&
      proposalExpiresAt !== null &&
      proposalExpiresAt > Date.now();
    if (
      !proposal ||
      !proposalFresh ||
      !freshAtConfirmation ||
      !proposalTermsValid ||
      !confirmationChecked ||
      cancelled === true ||
      requestInFlight.current
    ) {
      if (proposal && !freshAtConfirmation) {
        setProposalFresh(false);
        setError(true);
      }
      return;
    }
    const confirmation: CandidateConfirmation = {
      proposal_id: proposal.proposal_id,
      digest: proposal.digest,
      profile_id: proposal.profile_id,
    };
    const controller = new AbortController();
    requestController.current = controller;
    requestInFlight.current = true;
    confirmationRef.current = confirmation;
    setConfirmableRequest(confirmation);
    setSendPending(true);
    setError(false);
    setCancelled(null);
    try {
      const { data, response } = await runtimeApiClient.POST(CONFIRM_PATH, {
        body: confirmation,
        cache: "no-store",
        signal: controller.signal,
        params: { path: { case_id: caseId } },
      });
      if (controller.signal.aborted) return;
      const selectedProfile = data?.manifest_profile_sha256;
      if (response.ok && data && selectedProfile) {
        select({ artifact: data.artifact_id, profile: selectedProfile });
      } else {
        setError(true);
      }
    } catch {
      if (!controller.signal.aborted) setError(true);
    } finally {
      requestInFlight.current = false;
      if (!controller.signal.aborted) setSendPending(false);
    }
  }

  async function cancelRequest() {
    const confirmation = confirmationRef.current;
    if (!confirmation || cancellationInFlight.current || cancelPending) return;
    const controller = new AbortController();
    cancellationController.current = controller;
    cancellationInFlight.current = true;
    setCancelPending(true);
    setCancelled(null);
    try {
      const { data, response } = await runtimeApiClient.POST(CANCEL_PATH, {
        body: confirmation,
        cache: "no-store",
        signal: controller.signal,
        params: { path: { case_id: caseId } },
      });
      if (controller.signal.aborted) return;
      const result: CandidateCancellation | undefined = data;
      if (response.ok && result?.cancelled === true) {
        setCancelled(true);
        requestController.current?.abort();
        requestInFlight.current = false;
        setConfirmableRequest(null);
        setSendPending(false);
      } else {
        setCancelled(false);
      }
    } catch {
      if (!controller.signal.aborted) setCancelled(false);
    } finally {
      cancellationInFlight.current = false;
      if (!controller.signal.aborted) setCancelPending(false);
    }
  }

  const hasExactSelection = Boolean(artifact && profile);
  const visible = reading?.status === "candidate_unverified";
  const calculation = reading?.independent_calculation;
  const candidateComparison = reading?.finite_comparison;
  const comparison =
    reading &&
    candidateComparison &&
    reading.status === "candidate_unverified" &&
    candidateComparison.scope === "selected_finite_menu" &&
    candidateComparison.basis_sha256 === reading.context_sha256 &&
    reading.independent_calculation == null &&
    reading.citations.some(
      (citation) =>
        citation.citation_id === candidateComparison.basis_citation_id,
    )
      ? candidateComparison
      : null;
  const audit = reading?.audit;
  const canCancel = sendPending && confirmableRequest !== null;

  return (
    <Card
      className="grid gap-3 p-4"
      aria-label={t("clerk.contextCandidate.title")}
    >
      <h3 className="text-sm font-semibold">
        {t("clerk.contextCandidate.title")}
      </h3>
      {!hasExactSelection && !proposal && (
        <Button
          size="sm"
          variant="ghost"
          disabled={proposalPending || sendPending}
          onClick={requestProposal}
        >
          {t("clerk.contextCandidate.request")}
        </Button>
      )}
      {proposalPending && (
        <p role="status" className="text-sm">
          {t("clerk.contextCandidate.proposalLoading")}
        </p>
      )}
      {proposal && !hasExactSelection && (
        <section
          className="grid gap-3"
          aria-label={t("clerk.contextCandidate.proposalTitle")}
        >
          <h4 className="font-semibold">
            {t("clerk.contextCandidate.proposalTitle")}
          </h4>
          <p className="text-sm">
            {t("clerk.contextCandidate.previewDataLimit")}
          </p>
          <dl className="grid gap-2 text-sm sm:grid-cols-[minmax(10rem,auto)_1fr]">
            <dt>{t("clerk.contextCandidate.caseId")}</dt>
            <dd>
              <code>{caseId}</code>
            </dd>
            <dt>{t("clerk.contextCandidate.proposalId")}</dt>
            <dd>
              <code className="break-all">{proposal.proposal_id}</code>
            </dd>
            <dt>{t("clerk.contextCandidate.proposalDigest")}</dt>
            <dd>
              <code className="break-all">{proposal.digest}</code>
            </dd>
            <dt>{t("clerk.contextCandidate.expiresAt")}</dt>
            <dd>
              {readExplicitInstant(proposal.expires_at) ? (
                <time dateTime={proposal.expires_at}>
                  {proposal.expires_at}
                </time>
              ) : (
                t("common.unknown")
              )}
            </dd>
            <dt>{t("clerk.contextCandidate.profileId")}</dt>
            <dd>
              <code>{proposal.profile_id}</code>
            </dd>
            <dt>{t("clerk.contextCandidate.provider")}</dt>
            <dd>{proposal.provider}</dd>
            <dt>{t("clerk.contextCandidate.model")}</dt>
            <dd>{proposal.model}</dd>
            <dt>{t("clerk.contextCandidate.endpoint")}</dt>
            <dd>
              <code className="break-all">{proposal.endpoint}</code>
            </dd>
            <dt>{t("clerk.contextCandidate.purpose")}</dt>
            <dd>{proposal.purpose}</dd>
            <dt>{t("clerk.contextCandidate.inputDigest")}</dt>
            <dd>
              <code className="break-all">{proposal.input_sha256}</code>
            </dd>
            <dt>{t("clerk.contextCandidate.grantDigest")}</dt>
            <dd>
              <code className="break-all">{proposal.grant_sha256}</code>
            </dd>
            <dt>{t("clerk.contextCandidate.operationBindingDigest")}</dt>
            <dd>
              <code className="break-all">{proposal.binding_sha256}</code>
            </dd>
            <dt>{t("clerk.contextCandidate.tariffDigest")}</dt>
            <dd>
              <code className="break-all">{proposal.tariff_sha256}</code>
            </dd>
            <dt>{t("clerk.contextCandidate.capUsd")}</dt>
            <dd>{proposal.cap_usd}</dd>
            <dt>{t("clerk.contextCandidate.maxRequestUsd")}</dt>
            <dd>{proposal.max_request_usd}</dd>
          </dl>
          <div className="grid gap-1 text-sm">
            <h5 className="font-semibold">
              {t("clerk.contextCandidate.sourceClasses")}
            </h5>
            {proposalSourceClasses.length ? (
              <ul className="list-disc ps-5">
                {proposalSourceClasses.map((value) => (
                  <li key={value}>
                    <code>{value}</code>
                  </li>
                ))}
              </ul>
            ) : (
              <p>{t("clerk.contextCandidate.noneReported")}</p>
            )}
          </div>
          <div className="grid gap-1 text-sm">
            <h5 className="font-semibold">
              {t("clerk.contextCandidate.tools")}
            </h5>
            {proposalToolNames.length ? (
              <ul className="list-disc ps-5">
                {proposalToolNames.map((value) => (
                  <li key={value}>
                    <code>{value}</code>
                  </li>
                ))}
              </ul>
            ) : (
              <p>{t("clerk.contextCandidate.noneReported")}</p>
            )}
            {!sourceClassesValid && (
              <p role="alert" className="text-sm">
                {t("clerk.contextCandidate.invalidProposalTerms")}
              </p>
            )}
            {!toolsAllowed && (
              <p role="alert" className="text-sm">
                {t("clerk.contextCandidate.unexpectedTools")}
              </p>
            )}
          </div>
          <AuthoredText
            author="drafter"
            className="text-sm whitespace-pre-wrap"
          >
            {t("clerk.contextCandidate.unknownProcessingTerms")}
          </AuthoredText>
          <p className="text-sm">{t("clerk.contextCandidate.noHiddenRetry")}</p>
          {!proposalFresh && (
            <p role="status" className="text-sm">
              {t("clerk.contextCandidate.proposalExpired")}
            </p>
          )}
          <label className="flex items-start gap-2 text-sm">
            <input
              type="checkbox"
              checked={confirmationChecked}
              disabled={!proposalFresh || sendPending || cancelled === true}
              onChange={(event) => setConfirmationChecked(event.target.checked)}
            />
            <span>{t("clerk.contextCandidate.exactConfirmation")}</span>
          </label>
          <div className="flex flex-wrap gap-2">
            <Button
              size="sm"
              variant="primary"
              disabled={
                !proposalFresh ||
                !proposalTermsValid ||
                !confirmationChecked ||
                proposalPending ||
                cancelled === true ||
                sendPending
              }
              onClick={confirmProposal}
            >
              {t("clerk.contextCandidate.confirmAndSend")}
            </Button>
            <Button
              size="sm"
              variant="ghost"
              disabled={proposalPending || sendPending}
              onClick={requestProposal}
            >
              {t("clerk.contextCandidate.refreshProposal")}
            </Button>
          </div>
        </section>
      )}
      {sendPending && (
        <p role="status" className="text-sm">
          {t("clerk.contextCandidate.sending")}
        </p>
      )}
      {canCancel && (
        <div className="grid gap-2">
          <Button
            size="sm"
            variant="ghost"
            disabled={cancelPending}
            onClick={cancelRequest}
          >
            {cancelPending
              ? t("clerk.contextCandidate.cancelPending")
              : t("clerk.contextCandidate.cancel")}
          </Button>
          <p className="text-xs">{t("clerk.contextCandidate.cancelLimit")}</p>
        </div>
      )}
      {cancelled !== null && (
        <p role="status" className="text-sm">
          {t(
            cancelled
              ? "clerk.contextCandidate.cancelAccepted"
              : "clerk.contextCandidate.cancelUnconfirmed",
          )}
        </p>
      )}
      {proposal && !hasExactSelection && !sendPending && cancelled === true && (
        <Button
          size="sm"
          variant="ghost"
          disabled={proposalPending}
          onClick={requestProposal}
        >
          {t("clerk.contextCandidate.refreshProposal")}
        </Button>
      )}
      {hasExactSelection && !reading && !error && (
        <p role="status" className="text-sm">
          {t("clerk.contextCandidate.loading")}
        </p>
      )}
      {error && (
        <p role="status" className="text-sm">
          {proposal && !proposalFresh
            ? t("clerk.contextCandidate.proposalExpired")
            : t("clerk.contextCandidate.unavailable")}
        </p>
      )}
      {reading && (
        <>
          <Badge kind="neutral">
            {t(
              visible
                ? "clerk.contextCandidate.unverified"
                : "clerk.contextCandidate.blocked",
            )}
          </Badge>
          {reading.reason && (
            <p className="text-sm">
              {t("clerk.contextCandidate.nextStep")}{" "}
              <code>{reading.reason}</code>
            </p>
          )}
          {reading.completion && (
            <section
              aria-label={t("clerk.contextCandidate.completionObservation")}
              className="border-border rounded-md border p-3 text-sm"
            >
              <h4 className="font-semibold">
                {t("clerk.contextCandidate.completionObservation")}
              </h4>
              <dl className="mt-2 grid gap-2 sm:grid-cols-2">
                <div>
                  <dt className="text-muted-foreground">
                    {t("clerk.contextCandidate.finishReason")}
                  </dt>
                  <dd>
                    {t(
                      `clerk.contextCandidate.finishReasons.${reading.completion.finish_reason}`,
                    )}
                  </dd>
                </div>
                <div>
                  <dt className="text-muted-foreground">
                    {t("clerk.contextCandidate.emptyResponse")}
                  </dt>
                  <dd>
                    {t(
                      reading.completion.empty
                        ? "clerk.contextCandidate.yes"
                        : "clerk.contextCandidate.no",
                    )}
                  </dd>
                </div>
                <div>
                  <dt className="text-muted-foreground">
                    {t("clerk.contextCandidate.reportedUsageVsLimit")}
                  </dt>
                  <dd>
                    {t(
                      `clerk.contextCandidate.completionRelation.${reading.completion.ceiling}`,
                    )}
                  </dd>
                </div>
                <div>
                  <dt className="text-muted-foreground">
                    {t("clerk.contextCandidate.requestedCompletionLimit")}
                  </dt>
                  <dd>{reading.completion.max_completion_tokens}</dd>
                </div>
              </dl>
            </section>
          )}
          {visible && reading.explanation && (
            <AuthoredText
              author="drafter"
              className="text-sm whitespace-pre-wrap"
            >
              {reading.explanation}
            </AuthoredText>
          )}
          {calculation && (
            <div className="text-sm">
              <h4 className="font-semibold">
                {t("clerk.contextCandidate.calculation")}
              </h4>
              <p>
                {calculation.specification.left.quantity}
                {" − "}
                {calculation.specification.right.quantity}
                {" = "}
                {calculation.difference} {calculation.specification.unit}
              </p>
            </div>
          )}
          {comparison && (
            <section
              aria-label={t("clerk.contextCandidate.finiteComparison")}
              className="border-border grid gap-3 rounded-md border p-3 text-sm"
            >
              <div>
                <h4 className="font-semibold">
                  {t("clerk.contextCandidate.finiteComparison")}
                </h4>
                <p className="text-muted-foreground">
                  {t("clerk.contextCandidate.finiteComparisonLimit")}
                </p>
              </div>
              <dl className="grid gap-2 sm:grid-cols-2">
                <div>
                  <dt className="text-muted-foreground">
                    {t("clerk.contextCandidate.finiteMenu")}
                  </dt>
                  <dd>
                    {comparison.case_id} · {comparison.case_edition}
                  </dd>
                </div>
                <div>
                  <dt className="text-muted-foreground">
                    {t("clerk.contextCandidate.finiteBasis")}
                  </dt>
                  <dd>
                    <code>{comparison.basis_citation_id}</code>
                  </dd>
                </div>
                <div>
                  <dt className="text-muted-foreground">
                    {t("clerk.contextCandidate.finiteBasisDigest")}
                  </dt>
                  <dd>
                    <code className="break-all">{comparison.basis_sha256}</code>
                  </dd>
                </div>
                <div>
                  <dt className="text-muted-foreground">
                    {t("clerk.contextCandidate.finiteTarget")}
                  </dt>
                  <dd>
                    {comparison.target} {comparison.outcome_unit}
                  </dd>
                </div>
                <div>
                  <dt className="text-muted-foreground">
                    {t("clerk.contextCandidate.finiteDenominator")}
                  </dt>
                  <dd>
                    {comparison.denominator} {comparison.outcome_unit}
                  </dd>
                </div>
              </dl>
              <div className="overflow-x-auto">
                <table className="w-full text-left">
                  <thead>
                    <tr>
                      <th scope="col" className="pe-3 pb-1">
                        {t("clerk.contextCandidate.finiteBudget")}
                      </th>
                      <th scope="col" className="pe-3 pb-1">
                        {t("clerk.contextCandidate.finiteChoice")}
                      </th>
                      <th scope="col" className="pe-3 pb-1">
                        {t("clerk.contextCandidate.finiteCost")}
                      </th>
                      <th scope="col" className="pe-3 pb-1">
                        {t("clerk.contextCandidate.finiteReach")}
                      </th>
                      <th scope="col" className="pb-1">
                        {t("clerk.contextCandidate.finiteShortfall")}
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {comparison.rows.map((row) => (
                      <tr
                        key={row.budget_id}
                        className="border-border border-t"
                      >
                        <th scope="row" className="py-2 pe-3 font-normal">
                          <code>{row.budget_id}</code>
                          <br />
                          {row.budget} {comparison.cost_unit}
                        </th>
                        {row.choice ? (
                          <>
                            <td className="py-2 pe-3">
                              <code>{row.choice.option_id}</code>
                            </td>
                            <td className="py-2 pe-3">
                              {row.choice.cost} {comparison.cost_unit}
                            </td>
                            <td className="py-2 pe-3">
                              {row.choice.reach} {comparison.outcome_unit}
                            </td>
                            <td className="py-2">
                              {row.choice.shortfall} {comparison.outcome_unit}
                            </td>
                          </>
                        ) : (
                          <td className="py-2" colSpan={4}>
                            {t("clerk.contextCandidate.finiteNoChoice")}
                          </td>
                        )}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          )}
          {reading.omissions?.length ? (
            <div className="grid gap-1 text-sm">
              <h4 className="font-semibold">
                {t("clerk.contextCandidate.excluded")}
              </h4>
              <ul className="list-disc ps-5">
                {reading.omissions.map((item) => (
                  <li key={`${item.citation_id}:${item.reason}`}>
                    <code>{item.citation_id}</code> ·{" "}
                    <span>
                      {t(
                        item.reason === "context_budget_exhausted"
                          ? "clerk.contextCandidate.contextLimit"
                          : "clerk.contextCandidate.selectedExcerpt",
                      )}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
          {reading.citations?.length ? (
            <div className="grid gap-2 text-sm">
              <h4 className="font-semibold">
                {t("clerk.contextCandidate.sources")}
              </h4>
              {reading.citations.map((citation) => (
                <details
                  key={citation.citation_id}
                  className="rounded border border-[var(--line)] p-2"
                >
                  <summary className="cursor-pointer">
                    {citation.source_type ?? t("clerk.contextCandidate.source")}{" "}
                    · {citation.doc_version_id}
                  </summary>
                  <blockquote className="my-2 whitespace-pre-wrap">
                    {citation.quote}
                  </blockquote>
                  <code className="text-xs break-all">
                    {citation.representation_ref.manifest_profile_sha256}
                  </code>
                </details>
              ))}
            </div>
          ) : null}
          {reading.loss && (
            <details className="text-sm">
              <summary className="cursor-pointer">
                {t("clerk.contextCandidate.contextAudit")}
              </summary>
              <p>
                {t(
                  reading.loss.disposition === "exact"
                    ? "clerk.contextCandidate.complete"
                    : reading.loss.disposition === "lossy_but_safe"
                      ? "clerk.contextCandidate.partial"
                      : "clerk.contextCandidate.materialOmission",
                )}
              </p>
              {reading.loss.rejected_choices.length > 0 && (
                <p>
                  {t("clerk.contextCandidate.excluded")} ·{" "}
                  {reading.loss.rejected_choices.join(", ")}
                </p>
              )}
              <code className="break-all">{reading.loss.receipt_ref}</code>
            </details>
          )}
          {audit && (
            <ContextAudit
              audit={audit}
              contextSha256={reading.context_sha256}
            />
          )}
        </>
      )}
    </Card>
  );
}

function ContextAudit({
  audit,
  contextSha256,
}: {
  audit: CandidateAudit;
  contextSha256: string | null | undefined;
}) {
  const { t } = useI18n();
  const billingStatus =
    audit.billing_status === "settled"
      ? t("clerk.contextCandidate.billingSettled")
      : audit.billing_status === "unknown"
        ? t("clerk.contextCandidate.billingUnknown")
        : audit.billing_status;
  const fields: Array<[string, string | null | undefined]> = [
    [
      t("clerk.contextCandidate.operationBindingStatus"),
      audit.operation_binding_status,
    ],
    [t("clerk.contextCandidate.producerEventId"), audit.producer_event_id],
    [t("clerk.contextCandidate.physicalAttemptId"), audit.physical_attempt_id],
    [t("clerk.contextCandidate.profileId"), audit.profile_id],
    [t("clerk.contextCandidate.billingStatus"), billingStatus],
    [
      t("clerk.contextCandidate.billedUsd"),
      audit.billed_usd ?? t("clerk.contextCandidate.billedUsdUnknown"),
    ],
    [t("clerk.contextCandidate.model"), audit.model],
    [
      t("clerk.contextCandidate.providerResponseId"),
      audit.provider_response_id,
    ],
    [t("clerk.contextCandidate.gatewayRequestId"), audit.gateway_request_id],
    [t("clerk.contextCandidate.ruleVersion"), audit.rule_version],
    [t("clerk.contextCandidate.contextDigest"), contextSha256],
  ];

  return (
    <details className="text-sm">
      <summary className="cursor-pointer">
        {t("clerk.contextCandidate.audit")}
      </summary>
      <dl className="mt-2 grid gap-2 sm:grid-cols-[minmax(10rem,auto)_1fr]">
        {fields
          .filter(([, value]) => value !== null && value !== undefined)
          .map(([label, value], index) => (
            <div key={`${label}:${index}`} className="contents">
              <dt>{label}</dt>
              <dd>
                <code className="break-all">{value}</code>
              </dd>
            </div>
          ))}
      </dl>
    </details>
  );
}

function isString(value: unknown): value is string {
  return typeof value === "string";
}

function isNonEmptyString(value: unknown): value is string {
  return typeof value === "string" && value.trim().length > 0;
}
