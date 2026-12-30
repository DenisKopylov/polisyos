import { useState } from "react";

import { Card } from "@polisyos/atlas-ui";

import { useRunModelInputUseN5Result } from "@/api/hooks/useRunModelInputUseN5Result";
import type {
  RunModelInputInitialObservation,
  RunModelInputInitialObservationsProjection,
  RunModelInputUseActionsProjection,
  RunModelInputUseN5SuccessorProjection,
} from "@/api/validators";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import {
  epochNonreceipt,
  TimeSemanticsLabel,
} from "@/shared/ui/temporal/TimeSemanticsLabel";
import { useModelInputInventoryPager } from "./useModelInputInventoryPager";

function ResultCard({
  projection,
}: {
  projection: RunModelInputUseN5SuccessorProjection;
}) {
  const { t } = useI18n();
  const [bodyExpanded, setBodyExpanded] = useState(false);
  const isV2 =
    projection.schema_version ===
    "policyos.runtime.run_model_input_use_n5_successor_projection.v2";
  const frontierSelection = isV2
    ? (projection.frontier_selection ?? "not_established")
    : "not_established";
  const limitations = [
    projection.limitation_code,
    ...projection.semantic_input_limitation_codes,
    ...(isV2 ? projection.current_basis_limitations : []),
    ...(isV2 ? projection.selected_basis_limitations : []),
  ].filter((code): code is string => Boolean(code));

  return (
    <article
      className="space-y-2 border-t pt-3"
      data-testid="model-input-use-result-row"
      data-frontier-selection={frontierSelection}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h5 className="font-semibold">
          {t("pages.runs.modelInputUse.action", {
            actionJobId: projection.action_job_id,
          })}
        </h5>
        <span className="rounded-full border px-2 py-1 text-xs">
          {t("pages.runs.modelInputUse.actionStatus", {
            status: projection.action_status,
          })}
        </span>
      </div>
      {isV2 ? (
        <p data-testid="model-input-use-frontier-selection">
          {t("pages.runs.modelInputUse.frontier", {
            status: frontierSelection,
            revision: String(projection.frontier_revision ?? "unknown"),
          })}
        </p>
      ) : (
        <p data-testid="model-input-use-frontier-selection">
          {t("pages.runs.modelInputUse.selectionNotEstablished")}
        </p>
      )}
      {isV2 && projection.evaluation_provenance ? (
        <p data-testid="model-input-use-evaluation-provenance">
          {t("pages.runs.modelInputUse.provenance", {
            provenance: projection.evaluation_provenance,
          })}
        </p>
      ) : null}
      {isV2 && projection.basis_comparison_result ? (
        <p data-testid="model-input-use-basis-comparison">
          {t("pages.runs.modelInputUse.basisComparison", {
            result: projection.basis_comparison_result,
            provenance: projection.predicate_provenance ?? "not_established",
          })}
        </p>
      ) : null}
      <p data-testid="model-input-use-result-status">
        {t("pages.runs.modelInputUse.resultStatus", {
          status: projection.result_status,
        })}
      </p>
      <div data-testid="model-input-use-currentness">
        <p>
          {t("pages.runs.modelInputUse.currentness", {
            status: t(`epochChrome.status.${projection.currentness_status}`),
          })}
        </p>
        <TimeSemanticsLabel
          className="mt-2"
          epochSemantics={epochNonreceipt()}
        />
      </div>
      <p data-testid="model-input-use-units-not-supplied">
        {t("pages.runs.modelInputUse.resultUnitNotSupplied")}
      </p>
      <p className="text-muted text-sm" data-testid="model-input-use-scope">
        {t("pages.runs.modelInputUse.candidateScope")}
      </p>
      {limitations.length > 0 ? (
        <ul
          className="list-disc space-y-1 pl-5 text-sm"
          data-testid="model-input-use-limitations"
        >
          {[...new Set(limitations)].map((code) => (
            <li key={code}>{code}</li>
          ))}
        </ul>
      ) : null}
      <p data-testid="model-input-use-references-withheld">
        {t("pages.runs.modelInputUse.referencesWithheld")}
      </p>
      {projection.result_status === "resolved" && projection.result_body ? (
        <details
          className="text-sm"
          onToggle={(event) => setBodyExpanded(event.currentTarget.open)}
        >
          <summary className="cursor-pointer font-medium">
            {t("pages.runs.modelInputUse.resultBody")}
          </summary>
          {bodyExpanded ? (
            <pre
              className="bg-muted mt-2 max-h-96 overflow-auto rounded p-3 text-xs"
              data-testid="model-input-use-result-body"
            >
              {JSON.stringify(projection.result_body, null, 2)}
            </pre>
          ) : null}
        </details>
      ) : (
        <p data-testid="model-input-use-body-unavailable">
          {t("pages.runs.genericCycleSimulation.bodyUnavailable")}
        </p>
      )}
    </article>
  );
}

function ModelInputInventoryPageScan({
  page,
  displayed,
  testId,
}: {
  page: { count: number; limit: number; total: number };
  displayed: number;
  testId: string;
}) {
  const { t } = useI18n();
  return (
    <dl className="grid gap-2 text-sm sm:grid-cols-4" data-testid={testId}>
      <div>
        <dt className="text-muted">
          {t("pages.runs.modelInputUse.pageScanned")}
        </dt>
        <dd data-testid={`${testId}-scanned`}>{page.count}</dd>
      </div>
      <div>
        <dt className="text-muted">
          {t("pages.runs.modelInputUse.pageLimit")}
        </dt>
        <dd data-testid={`${testId}-limit`}>{page.limit}</dd>
      </div>
      <div>
        <dt className="text-muted">
          {t("pages.runs.modelInputUse.pageDisplayed")}
        </dt>
        <dd data-testid={`${testId}-displayed`}>{displayed}</dd>
      </div>
      <div>
        <dt className="text-muted">
          {t("pages.runs.modelInputUse.pageTotal")}
        </dt>
        <dd data-testid={`${testId}-total`}>{page.total}</dd>
      </div>
    </dl>
  );
}

export function ModelInputUseN5ResultHistory({ runId }: { runId: string }) {
  const { t } = useI18n();
  const [selectionState, setSelectionState] = useState<{
    actionJobId: string;
    cursor: string | null;
    scopeKey: string;
  } | null>(null);
  const pager = useModelInputInventoryPager(runId, "actions");
  const inventory = pager.inventory as
    | RunModelInputUseActionsProjection
    | undefined;
  const selectedActionJobId =
    selectionState?.scopeKey === pager.scopeKey &&
    selectionState.cursor === pager.cursor
      ? selectionState.actionJobId
      : null;
  const selectedAction = inventory?.actions.find(
    (action) => action.action_job_id === selectedActionJobId,
  );
  const resultQuery = useRunModelInputUseN5Result(
    inventory,
    selectedActionJobId,
  );

  if (!pager.authorized) {
    return null;
  }

  if (pager.isLoading) {
    return (
      <Card className="space-y-4" data-testid="model-input-use-history">
        <h4>{t("pages.runs.modelInputUse.title")}</h4>
        <p role="status" data-testid="model-input-use-page-loading">
          {t("pages.runs.modelInputUse.loadingPage")}
        </p>
      </Card>
    );
  }

  if (pager.isError) {
    return (
      <Card className="space-y-4" data-testid="model-input-use-history">
        <h4>{t("pages.runs.modelInputUse.title")}</h4>
        <p role="alert" data-testid="model-input-use-page-unavailable">
          {t("pages.runs.modelInputUse.pageUnavailable")}
        </p>
        <button
          type="button"
          onClick={() => {
            setSelectionState(null);
            pager.restart();
          }}
          data-testid="model-input-use-restart-page"
        >
          {t("pages.runs.modelInputUse.restartPage")}
        </button>
      </Card>
    );
  }

  if (!inventory) return null;

  const isLimited =
    inventory.inventory_status === "limited" || inventory.inventory_truncated;

  return (
    <Card className="space-y-4" data-testid="model-input-use-history">
      <div className="panel-header">
        <div>
          <h4>{t("pages.runs.modelInputUse.title")}</h4>
        </div>
      </div>
      <p className="text-muted text-sm">
        {t("pages.runs.modelInputUse.discoveryScope")}
      </p>
      <p className="text-sm" data-testid="model-input-use-source-job">
        {t("pages.runs.modelInputUse.runSource", {
          runId: inventory.run_id,
          sourceJobId: inventory.source_job_id,
        })}
      </p>
      {inventory.page ? (
        <ModelInputInventoryPageScan
          page={inventory.page}
          displayed={inventory.actions.length}
          testId="model-input-use-page-scope"
        />
      ) : null}
      {isLimited ? (
        <div role="status" data-testid="model-input-use-inventory-limited">
          <p>{t("pages.runs.modelInputUse.inventoryLimited")}</p>
          {inventory.limitation_codes.length > 0 ? (
            <ul className="list-disc pl-5">
              {inventory.limitation_codes.map((code) => (
                <li key={code}>{code}</li>
              ))}
            </ul>
          ) : null}
        </div>
      ) : null}
      {inventory.actions.length === 0 ? (
        <p data-testid="model-input-use-history-empty">
          {isLimited
            ? t("pages.runs.modelInputUse.noActionsLimited")
            : t("pages.runs.modelInputUse.noActions")}
        </p>
      ) : (
        <>
          <ul className="space-y-2" data-testid="model-input-use-action-list">
            {inventory.actions.map((action) => {
              const isExpanded = selectedActionJobId === action.action_job_id;
              return (
                <li key={action.action_job_id}>
                  <button
                    type="button"
                    className="flex w-full items-center justify-between gap-3 rounded border px-3 py-2 text-left"
                    aria-expanded={isExpanded}
                    data-testid="model-input-use-action-selector"
                    data-action-job-id={action.action_job_id}
                    onClick={() =>
                      setSelectionState(
                        isExpanded
                          ? null
                          : {
                              actionJobId: action.action_job_id,
                              cursor: pager.cursor,
                              scopeKey: pager.scopeKey,
                            },
                      )
                    }
                  >
                    <span>
                      {t("pages.runs.modelInputUse.action", {
                        actionJobId: action.action_job_id,
                      })}
                    </span>
                    <span className="text-muted text-sm">
                      {t("pages.runs.modelInputUse.actionStatus", {
                        status: action.job_state,
                      })}
                    </span>
                  </button>
                </li>
              );
            })}
          </ul>
          {selectedAction ? (
            <section
              className="space-y-3"
              data-testid="model-input-use-selected-action"
            >
              {resultQuery.isFetching ? (
                <p role="status" data-testid="model-input-use-result-loading">
                  {t("common.loading")} {selectedAction.action_job_id}
                </p>
              ) : resultQuery.isError || !resultQuery.data ? (
                <p
                  role="status"
                  data-testid="model-input-use-result-unavailable"
                >
                  {t("pages.runs.modelInputUse.resultUnavailable", {
                    actionJobId: selectedAction.action_job_id,
                    jobState: selectedAction.job_state,
                  })}
                </p>
              ) : (
                <ResultCard projection={resultQuery.data} />
              )}
            </section>
          ) : (
            <p data-testid="model-input-use-action-not-selected">
              {t("pages.runs.modelInputUse.chooseAction")}
            </p>
          )}
        </>
      )}
      {inventory.page || pager.cursor !== null ? (
        <div
          className="flex flex-wrap gap-2"
          data-testid="model-input-use-page-controls"
        >
          {pager.nextCursor !== null ? (
            <button
              type="button"
              disabled={pager.isFetching}
              onClick={() => {
                setSelectionState(null);
                pager.nextPage();
              }}
              data-testid="model-input-use-next-page"
            >
              {t("pages.runs.modelInputUse.nextPage")}
            </button>
          ) : null}
          <button
            type="button"
            disabled={pager.isFetching}
            onClick={() => {
              setSelectionState(null);
              pager.restart();
            }}
            data-testid="model-input-use-restart-page"
          >
            {t("pages.runs.modelInputUse.restartPage")}
          </button>
        </div>
      ) : null}
    </Card>
  );
}

function ObservationRow({
  observation,
}: {
  observation: RunModelInputInitialObservation;
}) {
  const { t } = useI18n();
  return (
    <article
      className="space-y-2 border-t pt-3"
      data-testid="model-input-initial-observation-row"
    >
      <h5 className="font-semibold">
        {t("pages.runs.modelInputUse.observationSource")}{" "}
        {observation.source_run_id}
      </h5>
      <dl className="grid gap-1 text-sm sm:grid-cols-2">
        <div>
          <dt className="text-muted">
            {t("pages.runs.modelInputUse.observationOriginLabel")}
          </dt>
          <dd>{observation.observation_origin}</dd>
        </div>
        <div>
          <dt className="text-muted">
            {t("pages.runs.modelInputUse.executionJobLabel")}
          </dt>
          <dd>{observation.execution_job_id}</dd>
        </div>
        <div>
          <dt className="text-muted">
            {t("pages.runs.modelInputUse.actualRunLabel")}
          </dt>
          <dd>{observation.actual_run_id}</dd>
        </div>
        <div>
          <dt className="text-muted">
            {t("pages.runs.modelInputUse.replayStatusLabel")}
          </dt>
          <dd>{observation.historical_replay_status}</dd>
        </div>
        <div>
          <dt className="text-muted">
            {t("pages.runs.modelInputUse.currentnessLabel")}
          </dt>
          <dd>{observation.currentness_status}</dd>
        </div>
      </dl>
      <p data-testid="model-input-initial-observation-candidate-only">
        {t("pages.runs.modelInputUse.observationCandidateOnly")}
      </p>
      <p data-testid="model-input-initial-observation-authority">
        {t("pages.runs.modelInputUse.observationAuthority")}
      </p>
      <div className="grid gap-3 sm:grid-cols-2">
        <div>
          <h6 className="font-medium">
            {t("pages.runs.modelInputUse.observationLimitations")}
          </h6>
          <ul
            className="list-disc space-y-1 pl-5 text-sm"
            data-testid="model-input-initial-observation-limitations"
          >
            {observation.limitations.map((limitation) => (
              <li key={limitation}>{limitation}</li>
            ))}
          </ul>
        </div>
        <div>
          <h6 className="font-medium">
            {t("pages.runs.modelInputUse.observationClosureResiduals")}
          </h6>
          <ul
            className="list-disc space-y-1 pl-5 text-sm"
            data-testid="model-input-initial-observation-closure-residuals"
          >
            {observation.closure_residuals.map((residual) => (
              <li key={residual}>{residual}</li>
            ))}
          </ul>
        </div>
      </div>
    </article>
  );
}

export function ModelInputInitialObservationHistory({
  runId,
}: {
  runId: string;
}) {
  const { t } = useI18n();
  const pager = useModelInputInventoryPager(runId, "observations");
  const inventory = pager.inventory as
    | RunModelInputInitialObservationsProjection
    | undefined;

  if (!pager.authorized) return null;

  if (pager.isLoading) {
    return (
      <Card
        className="space-y-4"
        data-testid="model-input-initial-observations"
      >
        <h4>{t("pages.runs.modelInputUse.observationsTitle")}</h4>
        <p role="status" data-testid="model-input-observations-page-loading">
          {t("pages.runs.modelInputUse.loadingPage")}
        </p>
      </Card>
    );
  }

  if (pager.isError) {
    return (
      <Card
        className="space-y-4"
        data-testid="model-input-initial-observations"
      >
        <h4>{t("pages.runs.modelInputUse.observationsTitle")}</h4>
        <p role="alert" data-testid="model-input-observations-page-unavailable">
          {t("pages.runs.modelInputUse.pageUnavailable")}
        </p>
        <button
          type="button"
          onClick={pager.restart}
          data-testid="model-input-observations-restart-page"
        >
          {t("pages.runs.modelInputUse.restartPage")}
        </button>
      </Card>
    );
  }

  if (!inventory) return null;
  const isLimited =
    inventory.inventory_status === "limited" || inventory.inventory_truncated;

  return (
    <Card className="space-y-4" data-testid="model-input-initial-observations">
      <div className="panel-header">
        <h4>{t("pages.runs.modelInputUse.observationsTitle")}</h4>
      </div>
      <p
        className="text-muted text-sm"
        data-testid="model-input-observations-scope"
      >
        {t("pages.runs.modelInputUse.observationsScope")}
      </p>
      <TimeSemanticsLabel className="mt-2" epochSemantics={epochNonreceipt()} />
      <p className="text-sm" data-testid="model-input-observations-source-job">
        {t("pages.runs.modelInputUse.observationsSourceJob")}{" "}
        {inventory.source_job_id}
      </p>
      {inventory.page ? (
        <ModelInputInventoryPageScan
          page={inventory.page}
          displayed={inventory.observations.length}
          testId="model-input-observations-page-scope"
        />
      ) : null}
      {isLimited ? (
        <div
          role="status"
          data-testid="model-input-observations-inventory-limited"
        >
          <p>{t("pages.runs.modelInputUse.observationsLimited")}</p>
          {inventory.limitation_codes.length > 0 ? (
            <ul className="list-disc pl-5">
              {inventory.limitation_codes.map((code) => (
                <li key={code}>{code}</li>
              ))}
            </ul>
          ) : null}
        </div>
      ) : null}
      {inventory.observations.length === 0 ? (
        <p data-testid="model-input-observations-empty">
          {isLimited
            ? t("pages.runs.modelInputUse.noObservationsLimited")
            : t("pages.runs.modelInputUse.noObservations")}
        </p>
      ) : (
        <div className="space-y-3" data-testid="model-input-observation-list">
          {inventory.observations.map((observation) => (
            <ObservationRow
              key={observation.frontier_ref}
              observation={observation}
            />
          ))}
        </div>
      )}
      {inventory.page || pager.cursor !== null ? (
        <div
          className="flex flex-wrap gap-2"
          data-testid="model-input-observations-page-controls"
        >
          {pager.nextCursor !== null ? (
            <button
              type="button"
              disabled={pager.isFetching}
              onClick={pager.nextPage}
              data-testid="model-input-observations-next-page"
            >
              {t("pages.runs.modelInputUse.nextPage")}
            </button>
          ) : null}
          <button
            type="button"
            disabled={pager.isFetching}
            onClick={pager.restart}
            data-testid="model-input-observations-restart-page"
          >
            {t("pages.runs.modelInputUse.restartPage")}
          </button>
        </div>
      ) : null}
    </Card>
  );
}
