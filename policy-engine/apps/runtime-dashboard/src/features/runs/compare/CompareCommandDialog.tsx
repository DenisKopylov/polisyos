import { useEffect, useState, type SyntheticEvent } from "react";
import { GitCompareArrows } from "lucide-react";
import { useNavigate, useSearchParams } from "react-router-dom";

import { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import { useCompareCandidates } from "@/api/hooks/useCompareRuns";
import { toApiTemporalParams } from "@/shared/lib/domain/temporal";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { useMaybeTemporalCursor } from "@/shared/ui/temporal/TemporalRuntimeBridge";
import { Button } from "@polisyos/atlas-ui";

import { buildPolicyDiffHref } from "../domain/searchParams";

type CompareCommandDialogProps = {
  currentRunId?: string;
  targetRunId?: string;
};

export function CompareCommandDialog({
  currentRunId,
  targetRunId,
}: CompareCommandDialogProps) {
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  const [runA, setRunA] = useState(currentRunId ?? "");
  const [runB, setRunB] = useState(targetRunId ?? "");
  const authz = useMaybeAuthz();
  const temporalCursor = useMaybeTemporalCursor();
  const temporalScope = temporalCursor?.committedScope ?? null;
  const temporalScopeKey = JSON.stringify(toApiTemporalParams(temporalScope));
  const authorizationScopeKey =
    authz?.status === "ready" && authz.user
      ? JSON.stringify([
          authz.user.tenant_id,
          authz.user.cell_id ?? null,
          authz.user.user_id,
          authz.user.principal_type,
          authz.user.auth_session_revision ?? null,
          authz.sessionGeneration,
          [...authz.roles].sort(),
          [...authz.permissions].sort(),
        ])
      : null;
  const candidateScopeKey = JSON.stringify([
    currentRunId ?? null,
    temporalScopeKey,
    authorizationScopeKey,
  ]);
  const [candidatePageSelection, setCandidatePageSelection] = useState<{
    scopeKey: string;
    cursor?: string;
  }>(() => ({ scopeKey: candidateScopeKey }));
  const candidateCursor =
    candidatePageSelection.scopeKey === candidateScopeKey
      ? candidatePageSelection.cursor
      : undefined;
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const candidatesQuery = useCompareCandidates(currentRunId, {
    enabled:
      open &&
      Boolean(currentRunId) &&
      (authz === null || authz.status === "ready"),
    temporalScope,
    cursor: candidateCursor,
    authorizationScopeKey,
  });
  const candidatesPage =
    authz !== null && authz.status !== "ready"
      ? undefined
      : candidatesQuery.isFetching || candidatesQuery.isError
        ? undefined
        : candidatesQuery.data;

  useEffect(() => {
    setCandidatePageSelection((current) =>
      current.scopeKey === candidateScopeKey
        ? current
        : { scopeKey: candidateScopeKey },
    );
  }, [candidateScopeKey]);

  function selectCandidateCursor(cursor?: string) {
    setCandidatePageSelection({ scopeKey: candidateScopeKey, cursor });
  }

  function submit(event: SyntheticEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!runA.trim() || !runB.trim()) {
      return;
    }
    setOpen(false);
    navigate(buildPolicyDiffHref(runA.trim(), runB.trim(), searchParams));
  }

  return (
    <div className="relative">
      <Button
        type="button"
        variant="ghost"
        leading={<GitCompareArrows className="size-4" aria-hidden="true" />}
        onClick={() => {
          setRunA(currentRunId ?? runA);
          setRunB(targetRunId ?? runB);
          selectCandidateCursor();
          setOpen((value) => !value);
        }}
        aria-expanded={open}
      >
        {t("pages.runs.policyDiff.compareRuns")}
      </Button>
      {open ? (
        <div
          role="dialog"
          aria-label={t("pages.runs.policyDiff.compareRuns")}
          className="border-line bg-surface absolute right-0 z-20 mt-2 w-[min(92vw,420px)] rounded-[var(--radius-panel)] border p-4 shadow-xl"
        >
          <form className="space-y-3" onSubmit={submit}>
            <div>
              <label className="text-sm font-semibold" htmlFor="compare-run-a">
                {t("pages.runs.policyDiff.runA")}
              </label>
              <input
                id="compare-run-a"
                className="border-line bg-background mt-1 w-full rounded-md border px-3 py-2 text-sm"
                value={runA}
                onChange={(event) => setRunA(event.target.value)}
              />
            </div>
            <div>
              <label className="text-sm font-semibold" htmlFor="compare-run-b">
                {t("pages.runs.policyDiff.runB")}
              </label>
              <input
                id="compare-run-b"
                className="border-line bg-background mt-1 w-full rounded-md border px-3 py-2 text-sm"
                value={runB}
                onChange={(event) => setRunB(event.target.value)}
              />
            </div>
            {candidatesQuery.isFetching ||
            (authz !== null &&
              (authz.status === "loading" || authz.status === "unverified")) ? (
              <p role="status" className="text-muted text-sm">
                {t("pages.runs.policyDiff.loadingComparators")}
              </p>
            ) : null}
            {candidatesQuery.isError ||
            (authz !== null && authz.status === "error") ? (
              <div className="space-y-2" role="status">
                <p className="text-muted text-sm">
                  {t("pages.runs.policyDiff.comparatorPageUnavailable")}
                </p>
                {authz === null || authz.status === "ready" ? (
                  <Button
                    type="button"
                    variant="ghost"
                    onClick={() => {
                      if (candidateCursor == null) {
                        void candidatesQuery.refetch();
                      } else {
                        selectCandidateCursor();
                      }
                    }}
                  >
                    {t("pages.runs.policyDiff.restartComparators")}
                  </Button>
                ) : null}
              </div>
            ) : null}
            {candidatesPage ? (
              <div className="space-y-2">
                <p className="text-muted text-xs font-semibold uppercase">
                  {t("pages.runs.policyDiff.suggestedComparators")}
                </p>
                <p className="text-muted text-xs" aria-live="polite">
                  {t("pages.runs.policyDiff.comparatorPageScope", {
                    count: candidatesPage.page.count,
                    total: candidatesPage.page.total,
                  })}
                </p>
                <div
                  className="max-h-64 space-y-2 overflow-y-auto"
                  role="region"
                  aria-label={t("pages.runs.policyDiff.suggestedComparators")}
                >
                  {candidatesPage.candidates.map((candidate) => (
                    <button
                      key={candidate.run_id}
                      type="button"
                      className="border-line hover:bg-muted/30 w-full rounded-md border px-2 py-2 text-left text-sm"
                      onClick={() => setRunB(candidate.run_id)}
                    >
                      <span className="font-semibold">{candidate.run_id}</span>
                      <span className="text-muted block text-xs">
                        {t(
                          `pages.runs.policyDiff.relation.${candidate.relation}`,
                        )}{" "}
                        · {candidate.comparability.status}
                      </span>
                    </button>
                  ))}
                  {candidatesPage.candidates.length === 0 ? (
                    <p className="text-muted text-sm">
                      {t("pages.runs.policyDiff.noComparators")}
                    </p>
                  ) : null}
                </div>
                <div className="flex justify-between gap-2">
                  {candidateCursor != null ? (
                    <Button
                      type="button"
                      variant="ghost"
                      onClick={() => selectCandidateCursor()}
                    >
                      {t("pages.runs.policyDiff.restartComparators")}
                    </Button>
                  ) : null}
                  {candidatesPage.page.next_cursor ? (
                    <Button
                      type="button"
                      variant="ghost"
                      onClick={() =>
                        selectCandidateCursor(
                          candidatesPage.page.next_cursor ?? undefined,
                        )
                      }
                    >
                      {t("pages.runs.policyDiff.nextComparatorPage")}
                    </Button>
                  ) : null}
                </div>
              </div>
            ) : null}
            <div className="flex justify-end gap-2 pt-2">
              <Button
                type="button"
                variant="ghost"
                onClick={() => setOpen(false)}
              >
                {t("common.cancel")}
              </Button>
              <Button type="submit" variant="primary">
                {t("pages.runs.policyDiff.openDiff")}
              </Button>
            </div>
          </form>
        </div>
      ) : null}
    </div>
  );
}
