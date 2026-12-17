import { onlineManager } from "@tanstack/react-query";
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { AcquisitionRouteMutationRequest } from "@polisyos/runtime-api-client";
import { useLocation, useNavigate } from "react-router-dom";

import { useControlJobStatus } from "@/api/hooks/useControlJobStatus";
import type {
  AcquisitionDecisionRequestResponseCurrent,
  AcquisitionExecutionResponseCurrent,
  AcquisitionRouteProjection,
} from "@/features/runs/api/acquisitionRouteValidators";
import {
  executeAcquisitionRoute,
  requestAcquisitionDecision,
  useAcquisitionGrowth,
  useAcquisitionRoute,
} from "@/features/runs/api/useAcquisitionRoutes";
import {
  fetchHumanDecisionEvidence,
  freezeHumanDecisionSubmissionContext,
  HumanDecisionRecoveryAttemptError,
  humanDecisionSubmissionScopeKey,
  type HumanDecisionCreateController,
  type HumanDecisionCreateReceipt,
  type HumanDecisionMutationRequest,
  type HumanDecisionReplaySelector,
  type HumanDecisionSubmissionResult,
  type HumanDecisionSubmissionScope,
  useCreateHumanDecision,
  useHumanDecisionGate,
  withoutHumanDecisionOwnedQuery,
} from "@/features/runs/api/useHumanDecisions";
import { AcquisitionRouteDetail } from "@/features/runs/components/AcquisitionRouteDetail";
import { HumanDecisionGate } from "@/features/runs/components/HumanDecisionGate";
import {
  buildHumanDecisionMutation,
  type HumanDecisionFormInput,
} from "@/features/runs/domain/humanDecisionPresentation";
import { presentRunAcquisitionRoute } from "@/features/runs/domain/acquisitionRoutePresentation";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { TimeSemanticsLabel } from "@/shared/ui/temporal/TimeSemanticsLabel";
import { exportCapturedResponseBytes } from "@/shared/ui/dataExport";
import { Button, Card } from "@polisyos/atlas-ui";

import { AcquisitionExecutionTimeline } from "./AcquisitionExecutionTimeline";
import { downloadAcquisitionRoutePacket } from "./acquisitionRouteExport";

export type HumanDecisionRecoveryContext = Readonly<{
  acquisitionRoute?: AcquisitionRouteProjection;
  body: HumanDecisionMutationRequest;
  continuation: HumanDecisionReplaySelector;
  exposureSessionRef: string;
  input: HumanDecisionFormInput;
  runId: string;
  scope: HumanDecisionSubmissionScope;
}>;

type AcquisitionApprovalFlowProps = Readonly<{
  canMutate: boolean;
  createDecision?: HumanDecisionCreateController<HumanDecisionRecoveryContext>;
  route: AcquisitionRouteProjection;
}>;

type AcquisitionApprovalFlowContentProps = Readonly<{
  canMutate: boolean;
  createDecision: HumanDecisionCreateController<HumanDecisionRecoveryContext>;
  route: AcquisitionRouteProjection;
}>;

function isRecord(value: unknown): value is Readonly<Record<string, unknown>> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function mutationForRoute(
  route: AcquisitionRouteProjection,
  humanDecisionRecordRef?: string,
): AcquisitionRouteMutationRequest {
  return {
    human_decision_record_ref: humanDecisionRecordRef,
    idempotency_key: humanDecisionRecordRef
      ? `${route.route_projection_hash}:${humanDecisionRecordRef}`
      : route.route_projection_hash,
    planner_report_hash: route.planner_report_hash,
    replay_pins: route.replay_pins,
    route_projection_hash: route.route_projection_hash,
  };
}

function jsonValuesEqual(left: unknown, right: unknown): boolean {
  if (Object.is(left, right)) return true;
  if (Array.isArray(left) || Array.isArray(right)) {
    return (
      Array.isArray(left) &&
      Array.isArray(right) &&
      left.length === right.length &&
      left.every((member, index) => jsonValuesEqual(member, right[index]))
    );
  }
  if (!isRecord(left) || !isRecord(right)) return false;
  const leftKeys = Object.keys(left)
    .filter((key) => left[key] !== undefined)
    .sort();
  const rightKeys = Object.keys(right)
    .filter((key) => right[key] !== undefined)
    .sort();
  return (
    leftKeys.length === rightKeys.length &&
    leftKeys.every(
      (key, index) =>
        key === rightKeys[index] && jsonValuesEqual(left[key], right[key]),
    )
  );
}

function sameRoute(
  expected: AcquisitionRouteProjection,
  actual: AcquisitionRouteProjection,
) {
  return jsonValuesEqual(expected, actual);
}

function surfacedError(error: unknown, fallbackCode?: string) {
  if (
    error &&
    typeof error === "object" &&
    "code" in error &&
    typeof error.code === "string" &&
    error.code.trim()
  ) {
    return error.code;
  }
  if (fallbackCode) return fallbackCode;
  return error instanceof Error
    ? error.message
    : "DS15-ACQUISITION-ACTION-FAILED";
}

function requireOnline() {
  if (!onlineManager.isOnline()) {
    throw new TypeError("DS15-OFFLINE-AUTHORITY");
  }
}

function sameSubmissionScope(
  left: HumanDecisionSubmissionScope,
  right: HumanDecisionSubmissionScope,
): boolean {
  return (
    left.actorKey === right.actorKey &&
    left.authorizationGeneration === right.authorizationGeneration &&
    left.authorized === right.authorized
  );
}

export function AcquisitionApprovalFlow(props: AcquisitionApprovalFlowProps) {
  return props.createDecision ? (
    <AcquisitionApprovalFlowContent
      canMutate={props.canMutate}
      createDecision={props.createDecision}
      route={props.route}
    />
  ) : (
    <AcquisitionApprovalFlowWithLocalController {...props} />
  );
}

function AcquisitionApprovalFlowWithLocalController({
  canMutate,
  route,
}: AcquisitionApprovalFlowProps) {
  const scope = useMemo<HumanDecisionSubmissionScope>(
    () => ({
      actorKey: "acquisition-flow:" + route.run_id,
      authorizationGeneration: Number(canMutate),
      authorized: canMutate,
    }),
    [canMutate, route.run_id],
  );
  const createDecision = useCreateHumanDecision<HumanDecisionRecoveryContext>(
    route.run_id,
    scope,
  );
  return (
    <AcquisitionApprovalFlowContent
      canMutate={canMutate}
      createDecision={createDecision}
      route={route}
    />
  );
}

function AcquisitionApprovalFlowContent({
  canMutate,
  createDecision,
  route,
}: AcquisitionApprovalFlowContentProps) {
  const { t } = useI18n();
  const location = useLocation();
  const navigate = useNavigate();
  const routeQuery = useAcquisitionRoute(route.run_id, route.route_id);
  const growthQuery = useAcquisitionGrowth();
  const gateQuery = useHumanDecisionGate(
    route.run_id,
    location.search,
    true,
    humanDecisionSubmissionScopeKey(createDecision.scope),
  );
  const [issued, setDecision] = useState<{
    decision: AcquisitionDecisionRequestResponseCurrent;
    route: AcquisitionRouteProjection;
  } | null>(null);
  const [humanDecision, setHumanDecision] =
    useState<HumanDecisionCreateReceipt | null>(null);
  const [submissionResult, setSubmissionResult] =
    useState<HumanDecisionSubmissionResult | null>(null);
  const [execution, setExecution] =
    useState<AcquisitionExecutionResponseCurrent | null>(null);
  const [flowError, setFlowError] = useState<{
    code: string;
    source: "parent" | "submission";
  } | null>(null);
  const [pending, setPending] = useState(false);
  const actionInFlight = useRef(false);
  const executionStarted = useRef(false);
  const recoveryContext = useRef<HumanDecisionRecoveryContext | null>(null);
  const activeRoute = useRef(route);
  const activeRunId = useRef(route.run_id);
  const activeScope = useRef(createDecision.scope);
  const canMutateRef = useRef(canMutate);
  useLayoutEffect(() => {
    activeRoute.current = route;
    activeRunId.current = route.run_id;
    activeScope.current = createDecision.scope;
    canMutateRef.current = canMutate;
  }, [route, createDecision.scope, canMutate]);
  const componentMounted = useRef(false);
  const reviewSurface = useRef<HTMLDivElement>(null);
  const reviewWasVisible = useRef(false);
  const refreshedJob = useRef<string | null>(null);
  const timelineFocus = useRef<HTMLDivElement>(null);
  const jobQuery = useControlJobStatus(execution?.job_id);

  useLayoutEffect(() => {
    componentMounted.current = true;
    return () => {
      componentMounted.current = false;
      recoveryContext.current = null;
    };
  }, []);

  useEffect(() => {
    recoveryContext.current = null;
    setDecision(null);
    setHumanDecision(null);
    setSubmissionResult(null);
    setExecution(null);
    setFlowError(null);
    if (!actionInFlight.current) setPending(false);
  }, [route.run_id]);

  useEffect(() => {
    setDecision(null);
    setHumanDecision(null);
    setSubmissionResult(null);
    setExecution(null);
    setFlowError(null);
  }, [
    createDecision.scope.actorKey,
    createDecision.scope.authorizationGeneration,
  ]);

  function assertCurrentRun(expectedRunId: string) {
    if (
      !componentMounted.current ||
      activeRunId.current !== expectedRunId ||
      route.run_id !== expectedRunId
    ) {
      throw new TypeError("DS15-SAME-CASE-MISMATCH");
    }
  }

  function isCurrentAuthority(
    expectedRunId: string,
    expectedScope: HumanDecisionSubmissionScope,
  ) {
    return (
      componentMounted.current &&
      activeRunId.current === expectedRunId &&
      route.run_id === expectedRunId &&
      canMutateRef.current &&
      activeScope.current.authorized &&
      sameSubmissionScope(activeScope.current, expectedScope)
    );
  }

  function isCurrentScope(
    expectedRunId: string,
    expectedScope: HumanDecisionSubmissionScope,
  ) {
    return (
      componentMounted.current &&
      activeRunId.current === expectedRunId &&
      route.run_id === expectedRunId &&
      sameSubmissionScope(activeScope.current, expectedScope)
    );
  }

  function assertCurrentScope(
    expectedRunId: string,
    expectedScope: HumanDecisionSubmissionScope,
  ) {
    assertCurrentRun(expectedRunId);
    if (!isCurrentScope(expectedRunId, expectedScope)) {
      throw new TypeError("human_decision_submission_scope_changed");
    }
  }

  function assertCurrentAuthority(
    expectedRunId: string,
    expectedScope: HumanDecisionSubmissionScope,
  ) {
    assertCurrentScope(expectedRunId, expectedScope);
    if (!isCurrentAuthority(expectedRunId, expectedScope)) {
      throw new TypeError("human_decision_submission_not_authorized");
    }
  }

  function assertCurrentSubmission(context: HumanDecisionRecoveryContext) {
    assertCurrentAuthority(context.runId, context.scope);
    if (
      !context.acquisitionRoute ||
      !sameRoute(context.acquisitionRoute, activeRoute.current)
    ) {
      throw new TypeError("DS15-STALE-DECISION-REPLAY");
    }
  }

  const recoveryPosture = createDecision.recoveryPosture;
  const recoveryStatusKey =
    submissionResult?.kind === "created"
      ? "created"
      : submissionResult?.kind === "recovered_committed"
        ? "recoveredCommitted"
        : submissionResult?.kind === "recovery_pending"
          ? "recoveryPending"
          : submissionResult?.kind === "recovery_not_established"
            ? "recoveryNotEstablished"
            : submissionResult?.kind === "recovered_expired"
              ? "recoveredExpired"
              : recoveryPosture?.kind === "recovery_pending"
                ? "recoveryPending"
                : recoveryPosture?.kind === "recovery_not_established"
                  ? "recoveryNotEstablished"
                  : recoveryPosture?.kind === "recovery_unavailable"
                    ? "recoveryUnavailable"
                    : null;

  async function finishHumanDecisionSubmission(
    result: HumanDecisionSubmissionResult,
    context: HumanDecisionRecoveryContext,
  ) {
    assertCurrentSubmission(context);
    if (
      context.runId !== route.run_id ||
      ("receipt" in result && result.receipt.run_id !== context.runId)
    ) {
      throw new TypeError("DS15-SAME-CASE-MISMATCH");
    }
    setSubmissionResult(result);
    setFlowError(null);
    if (
      result.kind === "recovery_pending" ||
      result.kind === "recovery_not_established"
    ) {
      recoveryContext.current = context;
      gateQuery.clear();
      return;
    }

    const receipt = result.receipt;
    setHumanDecision(receipt);
    gateQuery.clear();
    if (result.kind === "recovered_expired") {
      createDecision.resolvePending();
      recoveryContext.current = null;
      return;
    }
    if (context.input.action !== "approve") {
      createDecision.resolvePending();
      recoveryContext.current = null;
      return;
    }

    try {
      const fresh = await gateQuery.revalidate(context.continuation);
      assertCurrentSubmission(context);
      if (
        fresh.packet.run_id !== context.runId ||
        !jsonValuesEqual(fresh.packet.continuation, context.continuation)
      ) {
        throw new TypeError("DS15-SAME-CASE-MISMATCH");
      }
      const currentBody = buildHumanDecisionMutation(
        fresh.packet,
        context.input,
      );
      if (
        fresh.packet.exposure.exposure_session_ref !==
          context.exposureSessionRef ||
        !jsonValuesEqual(currentBody, context.body)
      ) {
        throw new TypeError("DS9-RECOVERED-DECISION-GATE-CHANGED");
      }
      const sourceRef = fresh.packet.source_ref;
      if (
        fresh.packet.source_kind !== "agent_action_authority" ||
        !sourceRef ||
        sourceRef !== context.body.source_ref
      ) {
        throw new TypeError("DS15-AUTHORITY-DECISION-REF-MISSING");
      }
      assertCurrentSubmission(context);
      await executeFresh(
        sourceRef,
        receipt.record_ref,
        context.runId,
        context.scope,
      );
      createDecision.resolvePending();
    } finally {
      recoveryContext.current = null;
    }
  }

  async function checkSavedHumanDecision() {
    if (actionInFlight.current) return;
    const context = createDecision.pendingContext ?? recoveryContext.current;
    if (!context || !createDecision.canRecoverPending) {
      setFlowError({
        code: "human_decision_recovery_not_pending",
        source: "parent",
      });
      return;
    }
    const recoveryScope = activeScope.current;
    if (context.scope.actorKey !== recoveryScope.actorKey) {
      return;
    }
    assertCurrentRun(context.runId);
    actionInFlight.current = true;
    setFlowError(null);
    setPending(true);
    try {
      const result = await createDecision.recoverPending();
      if (!isCurrentAuthority(context.runId, recoveryScope)) return;
      const currentContext = freezeHumanDecisionSubmissionContext({
        ...context,
        scope: recoveryScope,
      });
      await finishHumanDecisionSubmission(result, currentContext);
    } catch (error) {
      if (isCurrentAuthority(context.runId, recoveryScope)) {
        setFlowError({ code: surfacedError(error), source: "parent" });
      }
    } finally {
      actionInFlight.current = false;
      if (componentMounted.current) setPending(false);
    }
  }

  async function freshBoundRoute(
    expectedRunId = route.run_id,
    expectedScope = activeScope.current,
  ) {
    assertCurrentAuthority(expectedRunId, expectedScope);
    const result = await routeQuery.refetch();
    const fresh = result.data?.packet;
    assertCurrentAuthority(expectedRunId, expectedScope);
    if (
      result.isError ||
      result.isPaused ||
      !fresh ||
      fresh.run_id !== expectedRunId ||
      !sameRoute(route, fresh) ||
      !sameRoute(activeRoute.current, fresh)
    ) {
      throw new TypeError("DS15-STALE-DECISION-REPLAY");
    }
    return fresh;
  }

  async function executeFresh(
    authorityDecisionRef: string,
    humanDecisionRecordRef?: string,
    expectedRunId = route.run_id,
    expectedScope = activeScope.current,
  ) {
    if (executionStarted.current || execution) return;
    executionStarted.current = true;
    try {
      assertCurrentAuthority(expectedRunId, expectedScope);
      requireOnline();
      const fresh = await freshBoundRoute(expectedRunId, expectedScope);
      assertCurrentAuthority(expectedRunId, expectedScope);
      if (fresh.run_id !== expectedRunId) {
        throw new TypeError("DS15-SAME-CASE-MISMATCH");
      }
      const receipt = await executeAcquisitionRoute(
        fresh.run_id,
        fresh.route_id,
        mutationForRoute(fresh, humanDecisionRecordRef),
      );
      if (
        receipt.run_id !== fresh.run_id ||
        receipt.route_id !== fresh.route_id ||
        receipt.authority_decision_ref !== authorityDecisionRef
      ) {
        throw new TypeError("DS15-SAME-CASE-MISMATCH");
      }
      assertCurrentAuthority(expectedRunId, expectedScope);
      setExecution(receipt);
    } catch (error) {
      executionStarted.current = false;
      throw error;
    }
  }

  function openDecisionSelector(authorityDecisionRef: string) {
    const retained = withoutHumanDecisionOwnedQuery(location.search);
    const parameters = new URLSearchParams(
      retained.startsWith("?") ? retained.slice(1) : retained,
    );
    parameters.set("source_kind", "agent_action_authority");
    parameters.set("source_ref", authorityDecisionRef);
    navigate(
      {
        pathname: location.pathname,
        search: `?${parameters.toString()}`,
      },
      { replace: true },
    );
  }

  async function prepareDecision() {
    if (actionInFlight.current) return;
    const expectedScope = activeScope.current;
    assertCurrentAuthority(route.run_id, expectedScope);
    actionInFlight.current = true;
    setFlowError(null);
    setPending(true);
    try {
      requireOnline();
      const currentPresentation = presentRunAcquisitionRoute(route);
      if (!currentPresentation.costEstablished) {
        throw new TypeError("DS15-COST-NOT-ESTABLISHED");
      }
      if (!currentPresentation.actionEligible) {
        throw new TypeError("DS15-ROUTE-NOT-ELIGIBLE");
      }
      const fresh = await freshBoundRoute(route.run_id, expectedScope);
      assertCurrentAuthority(route.run_id, expectedScope);
      if (!presentRunAcquisitionRoute(fresh).actionEligible) {
        throw new TypeError("DS15-ROUTE-NOT-ELIGIBLE");
      }
      const response = await requestAcquisitionDecision(
        fresh.run_id,
        fresh.route_id,
        mutationForRoute(fresh),
      );
      if (
        response.run_id !== fresh.run_id ||
        response.route_id !== fresh.route_id
      ) {
        throw new TypeError("DS15-SAME-CASE-MISMATCH");
      }
      assertCurrentAuthority(route.run_id, expectedScope);
      if (!sameRoute(activeRoute.current, fresh)) {
        throw new TypeError("DS15-STALE-DECISION-REPLAY");
      }
      setDecision({ decision: response, route: structuredClone(fresh) });
      if (response.outcome === "decision_available") {
        await executeFresh(
          response.authority_decision_ref,
          undefined,
          route.run_id,
          expectedScope,
        );
      } else {
        openDecisionSelector(response.authority_decision_ref);
      }
    } catch (error) {
      if (isCurrentAuthority(route.run_id, expectedScope)) {
        setFlowError({ code: surfacedError(error), source: "parent" });
      }
    } finally {
      actionInFlight.current = false;
      if (componentMounted.current) setPending(false);
    }
  }

  useEffect(() => {
    const job = jobQuery.data;
    if (
      !job ||
      job.state !== "completed" ||
      refreshedJob.current === job.job_id
    ) {
      return;
    }
    refreshedJob.current = job.job_id;
    void Promise.all([routeQuery.refetch(), growthQuery.refetch()]).catch(
      (error: unknown) =>
        setFlowError({ code: surfacedError(error), source: "parent" }),
    );
  }, [growthQuery, jobQuery.data, routeQuery]);

  const capturedGate = gateQuery.data;
  useEffect(() => {
    if (!capturedGate) {
      reviewWasVisible.current = false;
      return;
    }
    if (reviewWasVisible.current) return;
    reviewWasVisible.current = true;
    reviewSurface.current
      ?.querySelector<HTMLElement>("#human-decision-accountability")
      ?.focus();
  }, [capturedGate]);

  useEffect(() => {
    if (execution) timelineFocus.current?.focus();
  }, [execution]);

  if (routeQuery.isError || routeQuery.isPaused || !routeQuery.data) {
    return (
      <Card role="status">
        <p>
          {t(
            routeQuery.isPending && !routeQuery.isPaused
              ? "pages.cycleBoard.acquisition.route.currentRouteChecking"
              : "pages.cycleBoard.acquisition.route.currentRouteUnavailable",
          )}
        </p>
      </Card>
    );
  }

  const routeDetail = routeQuery.data.packet;
  const routePresentation = presentRunAcquisitionRoute(routeDetail);
  const costEstablished = routePresentation.costEstablished;

  return (
    <section
      className="w-[min(42rem,calc(100vw-3rem))] min-w-0 space-y-4 overflow-hidden [&_pre]:max-w-full [&_pre]:break-all"
      data-testid="acquisition-approval-flow"
    >
      <div data-testid="acquisition-approval-time-semantics">
        <TimeSemanticsLabel />
      </div>
      <AcquisitionRouteDetail
        action={
          <div className="space-y-2">
            <Button
              disabled={
                !canMutate ||
                !costEstablished ||
                !routePresentation.actionEligible ||
                pending ||
                createDecision.isPending ||
                createDecision.hasUnresolvedSubmission ||
                Boolean(execution)
              }
              onClick={() => void prepareDecision()}
              type="button"
              variant="primary"
            >
              {t(
                routePresentation.acquisitionMode ===
                  "paid_input_admission_only"
                  ? "pages.cycleBoard.acquisition.action.requestAdmissionReview"
                  : "pages.cycleBoard.acquisition.action.requestReview",
              )}
            </Button>
            {!costEstablished ? (
              <p
                className="font-mono text-sm"
                data-testid="acquisition-cost-refusal"
              >
                {t("pages.cycleBoard.acquisition.action.costNotEstablished")}
              </p>
            ) : null}
          </div>
        }
        kind="run"
        route={routeDetail}
      />

      {routeQuery.data ? (
        <Button
          onClick={() =>
            downloadAcquisitionRoutePacket(
              route.run_id,
              routeQuery.data.rawPacketBytes,
            )
          }
          type="button"
          variant="ghost"
        >
          {t("pages.cycleBoard.acquisition.action.exportRoute")}
        </Button>
      ) : null}

      {capturedGate ? (
        <div className="space-y-3" ref={reviewSurface}>
          <Button
            onClick={() =>
              exportCapturedResponseBytes(
                `policyos-run-${route.run_id}-human-decision.json`,
                capturedGate.rawPacketBytes,
                "application/json",
              )
            }
            type="button"
            variant="ghost"
          >
            {t("pages.cycleBoard.acquisition.action.exportReview")}
          </Button>
          <HumanDecisionGate
            canMutate={
              canMutate &&
              issued !== null &&
              sameRoute(issued.route, route) &&
              sameRoute(issued.route, routeDetail) &&
              !pending &&
              !createDecision.isPending &&
              !createDecision.hasUnresolvedSubmission
            }
            captured={capturedGate}
            onOpenEvidence={async (artifactDigest) => {
              const expectedScope = activeScope.current;
              assertCurrentScope(route.run_id, expectedScope);
              const current = gateQuery.data?.packet;
              const continuation = current?.continuation;
              const exposureSessionRef = current?.exposure.exposure_session_ref;
              if (!continuation || !exposureSessionRef) {
                throw new TypeError(
                  "DS9-EVIDENCE-REVALIDATION-SELECTOR-MISSING",
                );
              }
              const evidence = await fetchHumanDecisionEvidence(
                route.run_id,
                artifactDigest,
                exposureSessionRef,
              );
              assertCurrentScope(route.run_id, expectedScope);
              exportCapturedResponseBytes(
                "policyos-run-" +
                  route.run_id +
                  "-evidence-" +
                  artifactDigest.replace(":", "-"),
                evidence.bytes,
                evidence.mediaType,
              );
              await gateQuery.revalidate(continuation);
              assertCurrentScope(route.run_id, expectedScope);
            }}
            onSubmit={async (input) => {
              if (actionInFlight.current) return;
              const expectedScope = activeScope.current;
              assertCurrentAuthority(route.run_id, expectedScope);
              actionInFlight.current = true;
              setFlowError(null);
              setPending(true);
              let context: HumanDecisionRecoveryContext | null = null;
              try {
                requireOnline();
                if (
                  !issued ||
                  !sameRoute(issued.route, activeRoute.current) ||
                  !sameRoute(issued.route, routeDetail)
                ) {
                  throw new TypeError("DS15-STALE-DECISION-REPLAY");
                }
                const continuation = gateQuery.data?.packet.continuation;
                if (!continuation) {
                  throw new TypeError(
                    "DS9-SUBMISSION-REVALIDATION-SELECTOR-MISSING",
                  );
                }
                assertCurrentAuthority(route.run_id, expectedScope);
                const freshGate = await gateQuery.revalidate(continuation);
                assertCurrentAuthority(route.run_id, expectedScope);
                if (
                  freshGate.packet.run_id !== route.run_id ||
                  !sameRoute(issued.route, activeRoute.current) ||
                  freshGate.packet.source_ref !==
                    issued.decision.authority_decision_ref ||
                  !jsonValuesEqual(freshGate.packet.continuation, continuation)
                ) {
                  throw new TypeError("DS15-SAME-CASE-MISMATCH");
                }
                const exposureSessionRef =
                  freshGate.packet.exposure.exposure_session_ref;
                if (!exposureSessionRef) {
                  throw new TypeError("DS9-EXPOSURE-SESSION-MISSING");
                }
                const body = freezeHumanDecisionSubmissionContext(
                  buildHumanDecisionMutation(freshGate.packet, input),
                );
                const exactInput = freezeHumanDecisionSubmissionContext({
                  ...input,
                });
                const exactContinuation = freezeHumanDecisionSubmissionContext({
                  ...continuation,
                }) as HumanDecisionReplaySelector;
                context = freezeHumanDecisionSubmissionContext({
                  body,
                  acquisitionRoute: issued.route,
                  continuation: exactContinuation,
                  exposureSessionRef,
                  input: exactInput,
                  runId: route.run_id,
                  scope: expectedScope,
                });
                recoveryContext.current = context;
                const result = await createDecision.mutateAsync({
                  body,
                  context,
                  exposureSessionRef,
                  runId: route.run_id,
                });
                assertCurrentSubmission(context);
                if (
                  (result.kind === "created" ||
                    result.kind === "recovered_committed" ||
                    result.kind === "recovered_expired") &&
                  result.receipt.run_id !== route.run_id
                ) {
                  throw new TypeError("DS15-SAME-CASE-MISMATCH");
                }
                await finishHumanDecisionSubmission(result, context);
              } catch (error) {
                if (isCurrentAuthority(route.run_id, expectedScope)) {
                  setFlowError({
                    code: surfacedError(error),
                    source: "submission",
                  });
                }
                if (
                  isCurrentAuthority(route.run_id, expectedScope) &&
                  error instanceof HumanDecisionRecoveryAttemptError
                ) {
                  gateQuery.clear();
                } else if (
                  isCurrentAuthority(route.run_id, expectedScope) &&
                  !createDecision.recoveryPosture
                ) {
                  recoveryContext.current = null;
                }
                throw error;
              } finally {
                actionInFlight.current = false;
                if (componentMounted.current) setPending(false);
              }
            }}
          />
        </div>
      ) : null}

      {gateQuery.hasSelector && gateQuery.isLoading ? (
        <Card aria-live="polite">
          {t("pages.cycleBoard.acquisition.action.loadingReview")}
        </Card>
      ) : null}
      {gateQuery.hasSelector && gateQuery.isError ? (
        <>
          <p role="alert" className="text-sm">
            {t("pages.runs.report.humanDecision.unavailableBody")}
          </p>
          <details>
            <summary>{t("shared.ui.apiErrorAlert.technicalDetails")}</summary>
            <code>
              {surfacedError(
                gateQuery.error,
                "DS15-ACCOUNTABLE-REVIEW-UNAVAILABLE",
              )}
            </code>
          </details>
        </>
      ) : null}
      {recoveryStatusKey ? (
        <Card
          className="space-y-2"
          data-testid="human-decision-submission-status"
          role="status"
        >
          <p>
            {t(
              `pages.runs.report.humanDecision.submission.${recoveryStatusKey}`,
            )}
          </p>
          {submissionResult?.kind === "recovery_pending" ? (
            <code>{submissionResult.recovery.reservation_id}</code>
          ) : recoveryPosture?.kind === "recovery_pending" ? (
            <code>{recoveryPosture.recovery.reservation_id}</code>
          ) : null}
          {submissionResult?.kind === "recovery_not_established" ? (
            <code>{submissionResult.recovery.reason_code}</code>
          ) : recoveryPosture?.kind === "recovery_not_established" ? (
            <code>{recoveryPosture.recovery.reason_code}</code>
          ) : null}
          {recoveryPosture?.kind === "recovery_unavailable" ? (
            <code>{recoveryPosture.code}</code>
          ) : null}
          {createDecision.canRecoverPending ? (
            <Button
              disabled={pending}
              onClick={() => void checkSavedHumanDecision()}
              type="button"
              variant="secondary"
            >
              {t("pages.runs.report.humanDecision.submission.checkStatus")}
            </Button>
          ) : null}
        </Card>
      ) : null}
      {flowError && (flowError.source === "parent" || !capturedGate) ? (
        <>
          <p className="text-sm" role="alert">
            {t(
              flowError.source === "submission"
                ? "pages.runs.report.humanDecision.gate.actionOutcomeUnconfirmed"
                : "pages.runs.report.humanDecision.gate.actionFailed",
            )}
          </p>
          <details>
            <summary>{t("shared.ui.apiErrorAlert.technicalDetails")}</summary>
            <code>{flowError.code}</code>
          </details>
        </>
      ) : null}

      <div
        data-testid="acquisition-timeline-focus-target"
        ref={timelineFocus}
        tabIndex={-1}
      >
        <AcquisitionExecutionTimeline
          decision={
            issued && sameRoute(issued.route, routeDetail)
              ? issued.decision
              : null
          }
          execution={execution}
          growthHistory={growthQuery.data?.payload.n13b_history}
          humanDecision={humanDecision}
          humanDecisionSubmissionKind={submissionResult?.kind}
          job={jobQuery.data}
          route={routeDetail}
        />
      </div>
    </section>
  );
}
