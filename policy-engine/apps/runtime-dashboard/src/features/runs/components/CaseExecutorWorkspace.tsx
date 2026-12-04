import { useId } from "react";
import { Link } from "react-router-dom";

import { useRunDesignWorkspaceExecutor } from "@/features/runs/api/useRunDesignWorkspace";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { Card, EmptyState } from "@polisyos/atlas-ui";

export function CaseExecutorWorkspace({ runId }: { runId: string }) {
  const headingId = useId();
  const { t } = useI18n();
  const { projection, loading } = useRunDesignWorkspaceExecutor(runId);
  const text = (key: string) => t(`pages.runs.designWorkspace.${key}`);

  if (loading) {
    return <Card role="status">{t("common.loading")}</Card>;
  }
  if (!projection) {
    return (
      <Card data-testid="case-inspection-access-denied">
        <EmptyState
          body={t("pages.cycleBoard.accessDeniedBody")}
          title={t("pages.cycleBoard.accessDeniedTitle")}
        />
      </Card>
    );
  }
  const candidate = projection.candidate_strategy_id;
  const scope = projection.scope;
  return (
    <Card
      aria-labelledby={headingId}
      className="min-w-0 space-y-3 p-4 [overflow-wrap:anywhere]"
      data-testid="case-executor-workspace"
    >
      <h2 className="text-xl font-semibold" id={headingId}>
        {text("executor.title")}
      </h2>
      <p>{projection.case_id}</p>
      <p>{[scope.district, scope.group, scope.channel].join(" · ")}</p>
      <p>{text(`bundle.${projection.status}`)}</p>
      {candidate ? (
        <p>
          {text("candidate")} · {text(`strategy.${candidate}`)}
        </p>
      ) : null}
      {projection.assumed_incremental_effect !== null ? (
        <p>
          {text("projectedChange")} {projection.assumed_incremental_effect}{" "}
          {projection.outcome_unit}
        </p>
      ) : null}
      {projection.stop_condition ? (
        <p>
          {text("stop")} · {projection.stop_condition}
        </p>
      ) : null}
      <p>{text(`executor.action.${projection.next_action}`)}</p>
      {projection.next_signal ? (
        <p>
          {text("nextSignal")} · {projection.next_signal}
        </p>
      ) : null}
      <p>{text("releaseHeld")}</p>
      <dl className="space-y-1">
        <dt>{text("run")}</dt>
        <dd>{projection.run_manifest_ref.artifact_id}</dd>
        {projection.claim_ledger_ref && (
          <>
            <dt>{text("claimLedger")}</dt>
            <dd>{projection.claim_ledger_ref.artifact_id}</dd>
          </>
        )}
      </dl>
      <Link className="underline" to={`/runs/${runId}/overview`}>
        {text("executor.openRun")}
      </Link>
    </Card>
  );
}
