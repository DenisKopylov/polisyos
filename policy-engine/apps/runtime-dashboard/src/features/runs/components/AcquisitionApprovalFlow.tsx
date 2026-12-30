import { onlineManager } from "@tanstack/react-query";
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { AcquisitionRouteMutationRequest } from "@polisyos/runtime-api-client";
import { useLocation } from "react-router-dom";

import { useControlJobStatus } from "@/api/hooks/useControlJobStatus";
import type {
  AcquisitionDecisionRequestResponseCurrent,
  AcquisitionExecutionResponseCurrent,
  AcquisitionRouteListItem,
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
  type HumanDecisionGateResponse,
  type HumanDecisionMutationRequest,
  type HumanDecisionReplaySelector,
  type HumanDecisionSubmissionResult,
  type HumanDecisionSubmissionScope,
  useCreateHumanDecision,
  useHumanDecisionGate,
} from "@/features/runs/api/useHumanDecisions";
import { AcquisitionRouteDetail } from "@/features/runs/components/AcquisitionRouteDetail";
import { HumanDecisionGate } from "@/features/runs/components/HumanDecisionGate";
import {
  buildHumanDecisionMutation,
  type HumanDecisionFormInput,
} from "@/features/runs/domain/humanDecisionPresentation";
import { presentRunAcquisitionRoute } from "@/features/runs/domain/acquisitionRoutePresentation";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import {
  epochNonreceipt,
  TimeSemanticsLabel,
} from "@/shared/ui/temporal/TimeSemanticsLabel";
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
  onPendingChange?: (pending: boolean) => void;
  route: AcquisitionRouteProjection;
  routeCurrent?: boolean;
}>;

type AcquisitionApprovalFlowContentProps = AcquisitionApprovalFlowProps &
  Readonly<{
    createDecision: HumanDecisionCreateController<HumanDecisionRecoveryContext>;
  }>;

function isRecord(value: unknown): value is Readonly<Record<string, unknown>> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function mutationForRoute(
  route: AcquisitionRouteProjection,
): AcquisitionRouteMutationRequest {
  return {
    // The owner binds the DS9 record to the mandate. Editing either selector
    // after review would identify a different protected resource.
    // Preserve the original omission, including its serialized body digest.
    idempotency_key: route.route_projection_hash,
    planner_report_hash: route.planner_report_hash,
    replay_pins: route.replay_pins,
    route_projection_hash: route.route_projection_hash,
  };
}

// Interoperate with AcquisitionActionService._job_id_for_request. This only
// identifies the deferred job. The server independently establishes permission.
async function requestedJobId(
  route: AcquisitionRouteProjection,
  body: AcquisitionRouteMutationRequest,
): Promise<string> {
  const fields = [
    route.tenant_id,
    route.cell_id,
    route.run_id,
    route.route_id,
    body.planner_report_hash,
    body.idempotency_key,
    body.human_decision_record_ref ?? "",
  ];
  if (route.route_id !== body.route_projection_hash) {
    fields.push("current-projection", body.route_projection_hash);
  }
  if (fields.some((field) => field.includes("\0"))) {
    throw new TypeError("DS15-SAME-CASE-MISMATCH");
  }
  const bytes = new TextEncoder().encode(fields.join("\0"));
  const digest = await globalThis.crypto.subtle.digest("SHA-256", bytes);
  return (
    "acquisition-" +
    Array.from(new Uint8Array(digest), (x) =>
      x.toString(16).padStart(2, "0"),
    ).join("")
  );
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

/** Compare the complete read-back basis of two acquisition routes. */
export function sameAcquisitionRoute(
  expected: AcquisitionRouteListItem,
  actual: AcquisitionRouteListItem,
): boolean {
  return jsonValuesEqual(expected, actual);
}

/** Identify the Runtime action kind reserved for the acquisition review flow. */
export function isAcquisitionReview(
  packet: HumanDecisionGateResponse,
): boolean {
  const continuation = packet.continuation;
  const actionKind =
    continuation?.source_kind === "agent_action_authority"
      ? continuation.action_kind
      : packet.mandate?.action_kind;
  return actionKind === "runtime.evidence.acquisition.execute";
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
      {...props}
      createDecision={props.createDecision}
    />
  ) : (
    <AcquisitionApprovalFlowWithLocalController {...props} />
  );
}

function AcquisitionApprovalFlowWithLocalController({
  canMutate,
  onPendingChange,
  route,
  routeCurrent = true,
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
      onPendingChange={onPendingChange}
      route={route}
      routeCurrent={routeCurrent}
    />
  );
}

function AcquisitionApprovalFlowContent({
  canMutate,
  createDecision,
  onPendingChange,
  route,
  routeCurrent = true,
}: AcquisitionApprovalFlowContentProps) {
  const { t } = useI18n();
  const location = useLocation();
  const scopeKey = humanDecisionSubmissionScopeKey(createDecision.scope);
  const routeQuery = useAcquisitionRoute(
    route.run_id,
    route.route_id,
    undefined,
    scopeKey,
  );
  const capturedRoute = routeQuery.data;
  const routeDetail = capturedRoute?.packet;
  const detailAvailable =
    !routeQuery.isError &&
    !routeQuery.isPaused &&
    routeDetail?.run_id === route.run_id &&
    routeDetail.route_id === route.route_id;
  const detailMatchesRoute =
    detailAvailable && sameAcquisitionRoute(route, routeDetail);
  const reviewBasisAvailable = routeCurrent && detailMatchesRoute;
  const authorityWindow = useMemo(
    () => ({ authorized: canMutate && reviewBasisAvailable }),
    [canMutate, reviewBasisAvailable],
  );
  const growthQuery = useAcquisitionGrowth();
  const [issued, setDecision] = useState<{
    decision: AcquisitionDecisionRequestResponseCurrent;
    route: AcquisitionRouteProjection;
    scope: HumanDecisionSubmissionScope;
  } | null>(null);
  const currentDecision =
    reviewBasisAvailable &&
    issued &&
    sameAcquisitionRoute(issued.route, route) &&
    sameSubmissionScope(issued.scope, createDecision.scope)
      ? issued
      : null;
  const requestedReviewRef =
    currentDecision?.decision.outcome === "decision_required"
      ? currentDecision.decision.authority_decision_ref
      : null;
  const gateQuery = useHumanDecisionGate(
    route.run_id,
    requestedReviewRef
      ? `?source_kind=agent_action_authority&source_ref=${encodeURIComponent(requestedReviewRef)}`
      : location.search,
    routeCurrent && detailAvailable,
    JSON.stringify([scopeKey, route.route_id, route.route_projection_hash]),
  );
  const [humanDecision, setHumanDecision] =
    useState<HumanDecisionCreateReceipt | null>(null);
  const [submissionResult, setSubmissionResult] =
    useState<HumanDecisionSubmissionResult | null>(null);
  const [accepted, setAccepted] = useState<{
    receipt: AcquisitionExecutionResponseCurrent;
    decision: AcquisitionDecisionRequestResponseCurrent;
    expectedJobId: string;
  } | null>(null);
  const [awaitingOwner, setAwaitingOwner] = useState(false);
  const execution = accepted?.receipt ?? null;
  const [flowError, setFlowError] = useState<{
    code: string;
    source: "parent" | "submission";
  } | null>(null);
  const [pending, setPending] = useState(false);
  useLayoutEffect(() => {
    onPendingChange?.(pending);
  }, [pending, onPendingChange]);
  const actionInFlight = useRef(false);
  const executionStarted = useRef(false);
  const [recoveryContext, setRecoveryContext] =
    useState<HumanDecisionRecoveryContext | null>(null);
  const activeRoute = useRef(route);
  const activeRunId = useRef(route.run_id);
  const activeScope = useRef(createDecision.scope);
  const activeAuthorityWindow = useRef(authorityWindow);
  useLayoutEffect(() => {
    activeRoute.current = route;
    activeRunId.current = route.run_id;
    activeScope.current = createDecision.scope;
    activeAuthorityWindow.current = authorityWindow;
  }, [route, createDecision.scope, authorityWindow]);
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
    };
  }, []);

  useEffect(() => {
    setRecoveryContext(null);
    setDecision(null);
    setAwaitingOwner(false);
    setHumanDecision(null);
    setSubmissionResult(null);
    setAccepted(null);
    setFlowError(null);
    if (!actionInFlight.current) setPending(false);
  }, [route.run_id]);

  useEffect(() => {
    setDecision(null);
    setAwaitingOwner(false);
    setRecoveryContext(null);
    setHumanDecision(null);
    setSubmissionResult(null);
    setAccepted(null);
    setFlowError(null);
  }, [
    createDecision.scope.actorKey,
    createDecision.scope.authorizationGeneration,
  ]);

  useEffect(() => {
    if (reviewBasisAvailable) return;
    setDecision(null);
  }, [reviewBasisAvailable]);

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
      activeAuthorityWindow.current === authorityWindow &&
      authorityWindow.authorized &&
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
      !sameAcquisitionRoute(context.acquisitionRoute, activeRoute.current)
    ) {
      throw new TypeError("DS15-STALE-DECISION-REPLAY");
    }
  }

  const savedRecoveryContext = createDecision.pendingContext ?? recoveryContext;
  const recoveryMatchesRoute =
    detailMatchesRoute &&
    savedRecoveryContext?.acquisitionRoute &&
    savedRecoveryContext.scope.actorKey === createDecision.scope.actorKey &&
    sameAcquisitionRoute(savedRecoveryContext.acquisitionRoute, route);
  const recoveryPosture = recoveryMatchesRoute
    ? createDecision.recoveryPosture
    : null;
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
      setRecoveryContext(context);
      gateQuery.clear();
      return;
    }

    const receipt = result.receipt;
    setHumanDecision(receipt);
    gateQuery.clear();
    if (result.kind === "recovered_expired") {
      createDecision.resolvePending();
      setRecoveryContext(null);
      return;
    }
    if (context.input.action !== "approve") {
      createDecision.resolvePending();
      setRecoveryContext(null);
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
      setDecision(null);
      setAwaitingOwner(true);
      createDecision.resolvePending();
      await requestCurrentDecision(context.runId, context.scope, true);
    } finally {
      setRecoveryContext(null);
    }
  }

  async function checkSavedHumanDecision() {
    if (actionInFlight.current) return;
    const context = createDecision.pendingContext ?? recoveryContext;
    if (
      !context?.acquisitionRoute ||
      !sameAcquisitionRoute(context.acquisitionRoute, activeRoute.current) ||
      !createDecision.canRecoverPending
    ) {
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
    assertCurrentAuthority(context.runId, recoveryScope);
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
      !sameAcquisitionRoute(route, fresh) ||
      !sameAcquisitionRoute(activeRoute.current, fresh)
    ) {
      throw new TypeError("DS15-STALE-DECISION-REPLAY");
    }
    return fresh;
  }

  async function executeFresh(
    preparedDecision: AcquisitionDecisionRequestResponseCurrent,
    expectedRunId: string,
    expectedScope: HumanDecisionSubmissionScope,
  ) {
    if (executionStarted.current || execution) return;
    executionStarted.current = true;
    try {
      assertCurrentAuthority(expectedRunId, expectedScope);
      requireOnline();
      const fresh = await freshBoundRoute(expectedRunId, expectedScope);
      assertCurrentAuthority(expectedRunId, expectedScope);
      if (
        fresh.run_id !== expectedRunId ||
        preparedDecision.outcome !== "decision_available" ||
        preparedDecision.route_id !== fresh.route_id ||
        preparedDecision.run_id !== expectedRunId
      ) {
        throw new TypeError("DS15-SAME-CASE-MISMATCH");
      }
      const body = mutationForRoute(fresh);
      const expectedJobId = await requestedJobId(fresh, body);
      assertCurrentAuthority(expectedRunId, expectedScope);
      if (!sameAcquisitionRoute(activeRoute.current, fresh)) {
        throw new TypeError("DS15-STALE-DECISION-REPLAY");
      }
      requireOnline();
      const receipt = await executeAcquisitionRoute(
        fresh.run_id,
        fresh.route_id,
        body,
      );
      if (
        receipt.run_id !== fresh.run_id ||
        receipt.route_id !== fresh.route_id ||
        receipt.job_id !== expectedJobId ||
        (receipt.receipt_phase !== "requested" &&
          !receipt.selected_receipt_ref &&
          receipt.authority_decision_ref !==
            preparedDecision.authority_decision_ref)
      ) {
        throw new TypeError("DS15-SAME-CASE-MISMATCH");
      }
      assertCurrentScope(expectedRunId, expectedScope);
      setAccepted({ receipt, decision: preparedDecision, expectedJobId });
      setAwaitingOwner(false);
    } catch (error) {
      executionStarted.current = false;
      throw error;
    }
  }

  async function requestCurrentDecision(
    expectedRunId: string,
    expectedScope: HumanDecisionSubmissionScope,
    afterHumanReview: boolean,
  ) {
    assertCurrentAuthority(expectedRunId, expectedScope);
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
    if (!sameAcquisitionRoute(activeRoute.current, fresh)) {
      throw new TypeError("DS15-STALE-DECISION-REPLAY");
    }
    // A recorded human opinion has no authority to release a job. While
    // the mandate owner is attaching it, withhold a duplicate review form.
    if (afterHumanReview && response.outcome !== "decision_available") {
      setDecision(null);
      return;
    }
    setDecision({
      decision: response,
      route: structuredClone(fresh),
      scope: expectedScope,
    });
    if (response.outcome === "decision_available") {
      await executeFresh(response, expectedRunId, expectedScope);
    }
  }

  async function prepareDecision() {
    if (actionInFlight.current || execution) return;
    const expectedScope = activeScope.current;
    actionInFlight.current = true;
    setFlowError(null);
    setPending(true);
    try {
      await requestCurrentDecision(route.run_id, expectedScope, awaitingOwner);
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

  const gatePacket = gateQuery.data?.packet;
  const capturedGate =
    routeCurrent &&
    !awaitingOwner &&
    !execution &&
    gatePacket &&
    !gateQuery.isError &&
    !gateQuery.isPaused &&
    (requestedReviewRef
      ? gatePacket.source_kind === "agent_action_authority" &&
        gatePacket.source_ref === requestedReviewRef
      : !isAcquisitionReview(gatePacket))
      ? gateQuery.data
      : undefined;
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

  if (!routeCurrent || !detailAvailable) {
    if (!routeCurrent && !execution) return null;
    return (
      <Card role="status" className="space-y-2 text-sm">
        {routeCurrent ? (
          <div>
            {t(
              routeQuery.isPending && !routeQuery.isPaused
                ? "pages.cycleBoard.acquisition.route.currentRouteChecking"
                : "pages.cycleBoard.acquisition.route.currentRouteUnavailable",
            )}
          </div>
        ) : null}
        {execution ? (
          <>
            <div data-testid="acquisition-approval-time-semantics">
              <TimeSemanticsLabel epochSemantics={epochNonreceipt()} />
            </div>
            <dl
              className="space-y-1"
              data-testid="acquisition-accepted-receipt"
            >
              <dt>{t("common.admissionRecovery.job")}</dt>
              <dd className="font-mono break-all">{execution.job_id}</dd>
              <dt>{t("common.admissionRecovery.status")}</dt>
              <dd className="font-mono">
                {execution.status} · {execution.receipt_phase}
              </dd>
            </dl>
          </>
        ) : null}
      </Card>
    );
  }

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
                !detailMatchesRoute ||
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
                awaitingOwner
                  ? "pages.cycleBoard.acquisition.action.checkOwner"
                  : routePresentation.acquisitionMode ===
                      "paid_input_admission_only"
                    ? "pages.cycleBoard.acquisition.action.requestAdmissionReview"
                    : "pages.cycleBoard.acquisition.action.requestReview",
              )}
            </Button>
            {awaitingOwner ? (
              <p role="status">
                {t("pages.cycleBoard.acquisition.action.waitingOwner")}
              </p>
            ) : null}
            {!costEstablished ? (
              <p
                className="font-mono text-sm"
                data-testid="acquisition-cost-refusal"
              >
                {t("pages.cycleBoard.acquisition.action.costNotEstablished")}
              </p>
            ) : null}
            {!detailMatchesRoute && !execution ? (
              <p role="status" className="text-sm">
                {t("pages.cycleBoard.acquisition.route.selectionChanged")}
              </p>
            ) : null}
          </div>
        }
        kind="run"
        route={routeDetail}
      />

      {capturedRoute ? (
        <Button
          onClick={() =>
            downloadAcquisitionRoutePacket(
              route.run_id,
              capturedRoute.rawPacketBytes,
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
              requestedReviewRef !== null &&
              capturedGate.packet.source_ref === requestedReviewRef &&
              detailMatchesRoute &&
              !pending &&
              !createDecision.isPending &&
              !createDecision.hasUnresolvedSubmission
            }
            captured={capturedGate}
            key={JSON.stringify([
              capturedGate.packet.source_kind,
              capturedGate.packet.source_ref,
            ])}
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
                  !currentDecision ||
                  !requestedReviewRef ||
                  !sameAcquisitionRoute(
                    currentDecision.route,
                    activeRoute.current,
                  ) ||
                  !detailMatchesRoute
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
                  freshGate.packet.source_kind !== "agent_action_authority" ||
                  !sameAcquisitionRoute(
                    currentDecision.route,
                    activeRoute.current,
                  ) ||
                  freshGate.packet.source_ref !== requestedReviewRef ||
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
                  acquisitionRoute: currentDecision.route,
                  continuation: exactContinuation,
                  exposureSessionRef,
                  input: exactInput,
                  runId: route.run_id,
                  scope: expectedScope,
                });
                await freshBoundRoute(route.run_id, expectedScope);
                assertCurrentSubmission(context);
                setRecoveryContext(context);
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
                const staleRoute =
                  error instanceof Error &&
                  error.message === "DS15-STALE-DECISION-REPLAY";
                if (isCurrentAuthority(route.run_id, expectedScope)) {
                  setFlowError({
                    code: surfacedError(error),
                    source: staleRoute ? "parent" : "submission",
                  });
                }
                if (
                  isCurrentAuthority(route.run_id, expectedScope) &&
                  (staleRoute ||
                    error instanceof HumanDecisionRecoveryAttemptError)
                ) {
                  gateQuery.clear();
                } else if (
                  isCurrentAuthority(route.run_id, expectedScope) &&
                  !createDecision.recoveryPosture
                ) {
                  setRecoveryContext(null);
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
          {recoveryMatchesRoute && createDecision.canRecoverPending ? (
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
          decision={accepted?.decision ?? currentDecision?.decision ?? null}
          expectedJobId={accepted?.expectedJobId}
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
