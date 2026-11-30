import { AsyncSection, Badge, Button, Card } from "@polisyos/atlas-ui";

import { useRuns } from "@/api/hooks/useRuns";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { formatDate } from "@/shared/lib/utils";
import { ApiErrorAlert } from "@/shared/ui/ApiErrorAlert";

export function ClerkHistoryList() {
  const { label, locale, t } = useI18n();
  const runsQuery = useRuns({ limit: 20 });

  const runs = runsQuery.data?.runs ?? [];
  const error = runsQuery.error;
  const showRetainedRuns = runsQuery.isRefetchError && runs.length > 0;
  const errorTitle = t("pages.runs.loadError");
  const errorSection = (
    <section aria-label={errorTitle} className="space-y-3">
      <ApiErrorAlert error={error} title={errorTitle} />
      {showRetainedRuns ? (
        <p className="text-sm text-[var(--slate)]">
          {t("clerk.historyRetainedNotice")}
        </p>
      ) : null}
      <Button
        type="button"
        variant="ghost"
        disabled={runsQuery.isFetching}
        onClick={() => {
          void runsQuery.refetch();
        }}
      >
        {t("common.retry")}
      </Button>
    </section>
  );

  return (
    <AsyncSection
      query={{
        isLoading: runsQuery.isLoading,
        isError: runsQuery.isError && !showRetainedRuns,
      }}
      loading={
        <Card className="p-8">
          <p className="text-[var(--slate)]">{t("common.loading")}</p>
        </Card>
      }
      renderError={() => errorSection}
      empty={runsQuery.isSuccess && runs.length === 0}
      emptyState={
        <div className="mx-auto flex max-w-[860px] flex-col items-center gap-4 pt-16 text-center">
          <h2 className="text-lg font-bold text-[var(--ink)]">
            {t("clerk.myAnalyses")}
          </h2>
          <p className="text-sm text-[var(--slate)]">
            {t("clerk.welcomeSubtitle")}
          </p>
          <Button variant="primary" to="/">
            {t("clerk.newAnalysis")}
          </Button>
        </div>
      }
    >
      <div className="mx-auto flex max-w-[860px] flex-col gap-4">
        <h2 className="text-lg font-bold text-[var(--ink)]">
          {t("clerk.myAnalyses")}
        </h2>
        {showRetainedRuns ? errorSection : null}
        {runs.map((run) => (
          <Card key={run.run_id} className="p-5">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-3">
                <Badge kind="neutral" title={run.status || undefined}>
                  {label(
                    "runStatuses",
                    run.status,
                    t(
                      run.status?.trim()
                        ? "common.unknown"
                        : "common.unavailable",
                    ),
                  )}
                </Badge>
                <span className="text-sm font-semibold text-[var(--ink)]">
                  {run.run_id.slice(0, 12)}...
                </span>
                <span className="text-xs text-[var(--slate)]">
                  {run.started_at ? formatDate(run.started_at, locale) : ""}
                </span>
              </div>
              <Button variant="ghost" size="sm" to={`/runs/${run.run_id}`}>
                {t("clerk.viewFullAnalysis")}
              </Button>
            </div>
          </Card>
        ))}
      </div>
    </AsyncSection>
  );
}
