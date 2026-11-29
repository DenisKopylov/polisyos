import { useParams } from "react-router-dom";

import { useRunDetails } from "@/api/hooks/useRunDetails";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { formatDate, formatDuration } from "@/shared/lib/utils";
import { Badge, Button, Card } from "@polisyos/atlas-ui";

export default function ClerkRunSummaryPage() {
  const { label, locale, t } = useI18n();
  const { runId } = useParams<{ runId: string }>();
  const runQuery = useRunDetails(runId ?? "", { resolveCurrentAlias: true });
  const cachedRun = runQuery.data?.run;
  const resolvingCurrentAlias =
    typeof cachedRun?.run_id === "string" &&
    cachedRun.run_id !== runId &&
    runQuery.isFetching;
  const run =
    !runQuery.isError &&
    !resolvingCurrentAlias &&
    cachedRun?.source_kind === "core_run" &&
    cachedRun.run_id.trim().length > 0
      ? cachedRun
      : undefined;

  if (runQuery.isLoading || resolvingCurrentAlias) {
    return (
      <Card className="p-8">
        <p className="text-[var(--slate)]">{t("common.loading")}</p>
      </Card>
    );
  }

  if (runQuery.isError || !run) {
    return (
      <Card className="p-8">
        <p className="text-[var(--danger)]">{t("common.requestFailed")}</p>
      </Card>
    );
  }

  return (
    <div className="mx-auto flex max-w-[860px] flex-col gap-6">
      <Card className="p-8">
        <div className="flex flex-col gap-4">
          <div className="flex items-center gap-3">
            <Badge kind="neutral" title={run.status || undefined}>
              {label(
                "runStatuses",
                run.status,
                t(run.status?.trim() ? "common.unknown" : "common.unavailable"),
              )}
            </Badge>
          </div>

          <h2 className="text-xl font-bold text-[var(--ink)]">{run.run_id}</h2>

          <div className="grid grid-cols-2 gap-4 text-sm">
            <div>
              <span className="text-[var(--slate)]">{t("clerk.started")}</span>
              <p className="font-semibold text-[var(--ink)]">
                {run.started_at ? formatDate(run.started_at, locale) : "-"}
              </p>
            </div>
            <div>
              <span className="text-[var(--slate)]">{t("clerk.duration")}</span>
              <p className="font-semibold text-[var(--ink)]">
                {formatDuration(run.duration_ms, locale)}
              </p>
            </div>
          </div>
        </div>
      </Card>

      <div className="flex gap-3">
        <Button variant="ghost" size="sm" to="/">
          {t("clerk.returnToChat")}
        </Button>
      </div>
    </div>
  );
}
