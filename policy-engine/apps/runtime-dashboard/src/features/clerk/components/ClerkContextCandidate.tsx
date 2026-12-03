import { useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { Badge, Button, Card } from "@polisyos/atlas-ui";

import { runtimeApiClient } from "@/api/client";
import type { components } from "@/api/types";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { AuthoredText } from "@/shared/ui/authored-text";

type CandidateReading = components["schemas"]["ContextCandidateReading"];
type SelectedRef = { artifact: string; profile: string };

const PATH = "/api/v1/evidence/context-candidates/{case_id}";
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
  const [pending, setPending] = useState(false);
  const [error, setError] = useState(false);
  const pendingRequest = useRef<AbortController | null>(null);

  useEffect(() => () => pendingRequest.current?.abort(), []);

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

  async function produce() {
    const controller = new AbortController();
    pendingRequest.current = controller;
    setPending(true);
    setError(false);
    try {
      const { data, response } = await runtimeApiClient.POST(PATH, {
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
      if (!controller.signal.aborted) setPending(false);
    }
  }

  const hasExactSelection = Boolean(artifact && profile);
  const visible = reading?.status === "candidate_unverified";
  const calculation = reading?.independent_calculation;

  return (
    <Card
      className="grid gap-3 p-4"
      aria-label={t("clerk.contextCandidate.title")}
    >
      <h3 className="text-sm font-semibold">
        {t("clerk.contextCandidate.title")}
      </h3>
      {!hasExactSelection && (
        <Button size="sm" variant="ghost" disabled={pending} onClick={produce}>
          {t("clerk.contextCandidate.request")}
        </Button>
      )}
      {(pending || (hasExactSelection && !reading && !error)) && (
        <p role="status" className="text-sm">
          {t("clerk.contextCandidate.loading")}
        </p>
      )}
      {error && (
        <p role="status" className="text-sm">
          {t("clerk.contextCandidate.unavailable")}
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
          {reading.audit && (
            <details className="text-sm">
              <summary className="cursor-pointer">
                {t("clerk.contextCandidate.audit")}
              </summary>
              <ul className="list-disc ps-5">
                {[
                  reading.audit.model,
                  reading.audit.physical_attempt_id,
                  reading.audit.provider_response_id,
                  reading.audit.gateway_request_id,
                  reading.audit.rule_version,
                  reading.context_sha256,
                ]
                  .filter(Boolean)
                  .map((value) => (
                    <li key={value}>
                      <code className="break-all">{value}</code>
                    </li>
                  ))}
              </ul>
            </details>
          )}
        </>
      )}
    </Card>
  );
}
