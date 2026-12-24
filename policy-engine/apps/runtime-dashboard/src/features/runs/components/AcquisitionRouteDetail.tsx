import type { ReactNode } from "react";
import type { StructuralRouteProjection } from "@polisyos/runtime-api-client";

import type { AcquisitionRouteProjection } from "@/features/runs/api/acquisitionRouteValidators";

import { presentRunAcquisitionRoute } from "@/features/runs/domain/acquisitionRoutePresentation";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { TimeSemanticsLabel } from "@/shared/ui/temporal/TimeSemanticsLabel";
import { Badge, Card } from "@polisyos/atlas-ui";

type AcquisitionRouteDetailProps =
  | Readonly<{
      action?: never;
      kind: "structural";
      route: StructuralRouteProjection;
    }>
  | Readonly<{
      action?: ReactNode;
      kind: "run";
      route: AcquisitionRouteProjection;
    }>;

function MeasurementRecommendation({
  route,
}: {
  route: Extract<
    AcquisitionRouteProjection,
    {
      schema_version:
        | "AcquisitionRouteProjection@1.1"
        | "AcquisitionRouteProjection@1.3";
    }
  >;
}) {
  const { t } = useI18n();
  const label = (key: string, vars?: Parameters<typeof t>[1]) =>
    t(`pages.cycleBoard.acquisition.route.measurement.${key}`, vars);
  const outcome = route.measurement_decision;
  const basis = outcome ?? route.measurement_request;
  const reason = route.measurement_decision_reason;
  const requestStatus =
    route.schema_version === "AcquisitionRouteProjection@1.3"
      ? route.measurement_request_status
      : null;
  const requestReason =
    route.schema_version === "AcquisitionRouteProjection@1.3"
      ? route.measurement_request_reason
      : null;
  if (
    !basis &&
    !reason &&
    (!requestStatus || requestStatus === "not_applicable")
  ) {
    return null;
  }

  const reasonMessage = {
    awaiting_admitted_observation: label("awaitingAdmittedObservation"),
    awaiting_world_reentry: label("awaitingWorldReentry"),
    world_readback_unverified: label("worldReadbackUnverified"),
  };
  const requestReasonMessage = {
    no_measurement_handoff: label("noMeasurementRequest"),
    current_recommendation: label("currentRecommendation"),
    current_world_readback: label("currentWorldReadback"),
    measurement_deadline_elapsed: label("measurementDeadlineElapsed"),
    measurement_scope_or_supplier_mismatch: label(
      "measurementScopeOrSupplierMismatch",
    ),
    measurement_cost_cap_exceeded: label("measurementCostCapExceeded"),
    measurement_recommendation_not_positive: label(
      "measurementRecommendationNotPositive",
    ),
    measurement_evidence_unverified: label("measurementEvidenceUnverified"),
  };
  const statusMessage = requestReason
    ? requestReasonMessage[requestReason]
    : null;
  const explanation = reason ? reasonMessage[reason] : null;
  const unestablished = new Set<string>(
    basis?.unestablished_requirements ?? [],
  );
  const hasSourceReview = [
    "source_freshness",
    "source_version",
    "acquisition_permission",
    "supplier_terms",
  ].some((item) => unestablished.has(item));
  const hasMethodReview = [
    "measurement_method",
    "sample_plan",
    "extraction_quality",
  ].some((item) => unestablished.has(item));
  const hasHandlingReview = ["privacy_storage_profile"].some((item) =>
    unestablished.has(item),
  );
  const hasSourceComparisonReview = unestablished.has(
    "rejected_source_comparison",
  );
  const hasOriginReview = unestablished.has("request_origin_span");

  return (
    <section
      aria-label={label("title")}
      className="space-y-2"
      data-testid="acquisition-measurement-recommendation"
    >
      <h3 className="font-semibold">{label("title")}</h3>
      {requestStatus && requestStatus !== "not_applicable" ? (
        <Badge
          kind={
            requestStatus === "candidate" || requestStatus === "current"
              ? "outline"
              : "warn"
          }
        >
          {label(`status.${requestStatus}`)}
        </Badge>
      ) : null}
      {statusMessage ? <p role="status">{statusMessage}</p> : null}
      {explanation ? <p role="status">{explanation}</p> : null}
      {basis ? (
        <>
          <Badge kind="outline">{label("recommendationOnly")}</Badge>
          <dl className="grid gap-2 text-sm md:grid-cols-2">
            <div>
              <dt className="font-semibold">{label("measurement")}</dt>
              <dd>
                {basis.canonical_variable_id} · {basis.canonical_unit}
              </dd>
            </div>
            <div>
              <dt className="font-semibold">{label("currentOptions")}</dt>
              <dd>{basis.options_before.join(", ")}</dd>
            </div>
            {basis.estimand ? (
              <div>
                <dt className="font-semibold">{label("estimand")}</dt>
                <dd>{basis.estimand}</dd>
              </div>
            ) : null}
            {basis.denominator ? (
              <div>
                <dt className="font-semibold">{label("denominator")}</dt>
                <dd>
                  {Object.entries(basis.denominator)
                    .map(([name, count]) => `${name}: ${count}`)
                    .join(", ")}
                </dd>
              </div>
            ) : null}
            {basis.horizon_days ? (
              <div>
                <dt className="font-semibold">{label("horizon")}</dt>
                <dd>{label("days", { count: basis.horizon_days })}</dd>
              </div>
            ) : null}
            {basis.required_precision ? (
              <div>
                <dt className="font-semibold">{label("requiredPrecision")}</dt>
                <dd>{basis.required_precision}</dd>
              </div>
            ) : null}
            {outcome ? (
              <>
                <div>
                  <dt className="font-semibold">{label("observedOptions")}</dt>
                  <dd>{outcome.options_after.join(", ")}</dd>
                </div>
                <div>
                  <dt className="font-semibold">{label("observation")}</dt>
                  <dd>
                    {outcome.observation_value} {outcome.canonical_unit} ·{" "}
                    {outcome.signal}
                  </dd>
                </div>
              </>
            ) : null}
            <div>
              <dt className="font-semibold">{label("scope")}</dt>
              <dd>
                {basis.population} · {basis.country_code} · {basis.year}
              </dd>
            </div>
            <div>
              <dt className="font-semibold">{label("requestDeadline")}</dt>
              <dd>
                <time dateTime={basis.request_deadline}>
                  {basis.request_deadline}
                </time>
              </dd>
            </div>
            <div>
              <dt className="font-semibold">{label("connectorCost")}</dt>
              <dd>USD {basis.connector_cost_basis_usd}</dd>
            </div>
            <div>
              <dt className="font-semibold">{label("connectorCap")}</dt>
              <dd>USD {basis.connector_cap_usd}</dd>
            </div>
            <div>
              <dt className="font-semibold">{label("lossCeiling")}</dt>
              <dd>
                {basis.measurement_cost_ceiling}{" "}
                {basis.measurement_cost_unit ?? basis.loss_unit}
              </dd>
            </div>
            {basis.gross_value !== undefined ? (
              <div>
                <dt className="font-semibold">{label("grossValue")}</dt>
                <dd>
                  {basis.gross_value} {basis.loss_unit}
                </dd>
              </div>
            ) : null}
            {basis.net_value !== undefined ? (
              <div>
                <dt className="font-semibold">{label("netValue")}</dt>
                <dd>
                  {basis.net_value} {basis.loss_unit}
                </dd>
              </div>
            ) : null}
            {basis.no_response_options ? (
              <div>
                <dt className="font-semibold">{label("noResponse")}</dt>
                <dd>{basis.no_response_options.join(", ")}</dd>
              </div>
            ) : null}
            {basis.changes_current_choice !== undefined ? (
              <div>
                <dt className="font-semibold">{label("choiceEffect")}</dt>
                <dd>
                  {label(
                    basis.changes_current_choice
                      ? "choiceMayChange"
                      : "choiceStable",
                  )}
                </dd>
              </div>
            ) : null}
            {route.schema_version === "AcquisitionRouteProjection@1.3" &&
            route.measurement_action_readiness ? (
              <div>
                <dt className="font-semibold">{label("nextStep")}</dt>
                <dd>{label(`action.${route.measurement_action_readiness}`)}</dd>
              </div>
            ) : null}
          </dl>
          {hasSourceReview ||
          hasMethodReview ||
          hasHandlingReview ||
          hasSourceComparisonReview ||
          hasOriginReview ? (
            <ul className="text-muted-foreground list-inside list-disc text-sm">
              {hasSourceReview ? <li>{label("sourceBasisReview")}</li> : null}
              {hasMethodReview ? <li>{label("methodPlanReview")}</li> : null}
              {hasHandlingReview ? <li>{label("handlingReview")}</li> : null}
              {hasSourceComparisonReview ? (
                <li>{label("sourceComparisonReview")}</li>
              ) : null}
              {hasOriginReview ? <li>{label("requestOriginReview")}</li> : null}
            </ul>
          ) : null}
          {outcome && outcome.world_limitations.length > 0 ? (
            <div className="text-sm">
              <h4 className="font-semibold">{label("worldLimitations")}</h4>
              <ul className="list-inside list-disc">
                {outcome.world_limitations.map((limitation) => (
                  <li key={limitation}>{limitation}</li>
                ))}
              </ul>
            </div>
          ) : null}
          <details className="text-sm">
            <summary>{label("references")}</summary>
            <dl className="grid gap-2 md:grid-cols-2">
              <div>
                <dt>{label("reportRef")}</dt>
                <dd className="font-mono break-all">
                  {basis.report_ref.artifact_id}
                </dd>
              </div>
              <div>
                <dt>{label("supplierRef")}</dt>
                <dd className="font-mono break-all">
                  {basis.supplier_ref.artifact_id}
                </dd>
              </div>
              {outcome ? (
                <>
                  <div>
                    <dt>{label("previousSnapshot")}</dt>
                    <dd className="font-mono break-all">
                      {outcome.previous_data_snapshot_ref.artifact_id}
                    </dd>
                  </div>
                  <div>
                    <dt>{label("currentState")}</dt>
                    <dd className="font-mono break-all">
                      {outcome.world_state_ref.artifact_id}
                    </dd>
                  </div>
                </>
              ) : null}
            </dl>
          </details>
        </>
      ) : null}
    </section>
  );
}

export function AcquisitionRouteDetail(props: AcquisitionRouteDetailProps) {
  const { t } = useI18n();
  if (props.kind === "structural") {
    return (
      <Card
        className="space-y-3 p-4"
        data-acquisition-raw={JSON.stringify(props.route)}
        data-action-eligibility={props.route.action_eligibility}
        data-testid={`acquisition-structural-route-${props.route.route_id}`}
      >
        <header className="flex flex-wrap items-start justify-between gap-2">
          <div>
            <p className="text-muted-foreground text-xs">
              {t("pages.cycleBoard.acquisition.route.structuralEyebrow")}
            </p>
            <h3 className="font-semibold">{props.route.route_id}</h3>
          </div>
          <Badge kind="warn">{props.route.action_eligibility}</Badge>
        </header>
        <div data-testid="acquisition-route-time-semantics">
          <TimeSemanticsLabel />
        </div>
        <dl className="grid gap-2 text-sm md:grid-cols-2">
          <div>
            <dt className="font-semibold">
              {t("pages.cycleBoard.acquisition.route.gapClass")}
            </dt>
            <dd>{props.route.gap_class}</dd>
          </div>
          <div>
            <dt className="font-semibold">
              {t("pages.cycleBoard.acquisition.route.routeClass")}
            </dt>
            <dd>{props.route.route_class}</dd>
          </div>
          <div>
            <dt className="font-semibold">
              {t("pages.cycleBoard.acquisition.route.witness")}
            </dt>
            <dd>{props.route.witness_kind}</dd>
          </div>
          <div>
            <dt className="font-semibold">
              {t("pages.cycleBoard.acquisition.route.missingLink")}
            </dt>
            <dd>{props.route.missing_link}</dd>
          </div>
        </dl>
        <p className="text-muted-foreground text-sm">
          {t("pages.cycleBoard.acquisition.route.structuralRefusal")}
        </p>
      </Card>
    );
  }

  const visible = presentRunAcquisitionRoute(props.route);
  const measurementRoute =
    props.route.schema_version === "AcquisitionRouteProjection@1.1" ||
    props.route.schema_version === "AcquisitionRouteProjection@1.3"
      ? props.route
      : null;
  const worldGrowthLabel = {
    not_established: t(
      "pages.cycleBoard.acquisition.route.growthStatus.notEstablished",
    ),
    no_growth: t("pages.cycleBoard.acquisition.route.growthStatus.noGrowth"),
    admitted_delta: t(
      "pages.cycleBoard.acquisition.route.growthStatus.admittedDelta",
    ),
  }[visible.worldGrowth];
  const priorPaidInput = visible.priorPaidInputAdmission;
  const priorPaidInputRefs = priorPaidInput
    ? [
        { name: "attempt", ref: priorPaidInput.attempt_ref },
        { name: "executingPhase", ref: priorPaidInput.executing_phase_ref },
        { name: "terminal", ref: priorPaidInput.terminal_ref },
        { name: "deferral", ref: priorPaidInput.deferral_ref },
        { name: "negativeReceipt", ref: priorPaidInput.negative_receipt_ref },
        { name: "preparedEpoch", ref: priorPaidInput.prepared_epoch_ref },
        {
          name: "ownerProfile",
          ref: priorPaidInput.owner_declared_profile_ref,
        },
      ]
    : [];
  const historicalCostAmount =
    typeof visible.cost.total_amount === "number"
      ? `${String(visible.cost.currency ?? "USD")} ${visible.cost.total_amount}`
      : "not_established";
  return (
    <Card
      className="space-y-4 p-4"
      data-acquisition-raw={JSON.stringify(props.route)}
      data-action-eligible={String(visible.actionEligible)}
      data-testid="acquisition-route-detail"
    >
      <header className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <p className="text-muted-foreground text-xs">
            {visible.acquisitionMode === "paid_input_admission_only"
              ? t("pages.cycleBoard.acquisition.route.priorPaidInput.title")
              : t("pages.cycleBoard.acquisition.route.runEyebrow")}
          </p>
          <h2 className="font-semibold">{props.route.planner_record_id}</h2>
        </div>
        <Badge kind="warn">{visible.authorityBadge}</Badge>
      </header>
      <div data-testid="acquisition-route-time-semantics">
        <TimeSemanticsLabel />
      </div>
      <dl className="grid gap-3 text-sm md:grid-cols-2">
        <div>
          <dt className="font-semibold">
            {t("pages.cycleBoard.acquisition.route.requirement")}
          </dt>
          <dd className="font-mono break-all">
            {props.route.replay_pins.design_problem_ref}
          </dd>
        </div>
        <div>
          <dt className="font-semibold">
            {t("pages.cycleBoard.acquisition.route.strategy")}
          </dt>
          <dd>{visible.strategy}</dd>
        </div>
        <div>
          <dt className="font-semibold">
            {t("pages.cycleBoard.acquisition.route.status")}
          </dt>
          <dd>
            {props.route.route_status ??
              t("pages.cycleBoard.acquisition.route.statusNotEstablished")}
          </dd>
        </div>
        <div>
          <dt className="font-semibold">
            {t("pages.cycleBoard.acquisition.route.worldGrowth")}
          </dt>
          <dd data-testid="acquisition-route-world-growth">
            {worldGrowthLabel}
          </dd>
        </div>
        {measurementRoute?.measurement_request ? null : (
          <div>
            <dt className="font-semibold">
              {t("pages.cycleBoard.acquisition.route.voi")}
            </dt>
            <dd>{visible.voiAvailability}</dd>
          </div>
        )}
      </dl>
      {measurementRoute ? (
        <MeasurementRecommendation route={measurementRoute} />
      ) : null}
      {priorPaidInput ? (
        <section
          aria-label={t(
            "pages.cycleBoard.acquisition.route.priorPaidInput.title",
          )}
          className="border-warning/40 space-y-2 rounded-md border p-4"
          data-testid="prior-paid-input-admission"
          role="status"
        >
          <h3 className="font-semibold">
            {t("pages.cycleBoard.acquisition.route.priorPaidInput.title")}
          </h3>
          <p className="text-sm">
            {t("pages.cycleBoard.acquisition.route.priorPaidInput.disclosure")}
          </p>
          <dl className="grid gap-2 text-sm md:grid-cols-2">
            <div>
              <dt className="font-semibold">
                {t(
                  "pages.cycleBoard.acquisition.route.priorPaidInput.originalAction",
                )}
              </dt>
              <dd className="font-mono break-all">
                {priorPaidInput.original_action_job_id}
              </dd>
            </div>
            {priorPaidInputRefs.map(({ name, ref }) => (
              <div key={name}>
                <dt className="font-semibold">
                  {t(
                    `pages.cycleBoard.acquisition.route.priorPaidInput.refs.${name}`,
                  )}
                </dt>
                <dd className="font-mono break-all">{ref.artifact_id}</dd>
                <dd className="text-muted-foreground text-xs break-all">
                  {ref.kind} · {ref.manifest_profile_sha256}
                </dd>
              </div>
            ))}
          </dl>
        </section>
      ) : null}
      <section className="space-y-2">
        <h3 className="font-semibold">
          {visible.costMeaning === "historical_prior_paid_basis"
            ? t("pages.cycleBoard.acquisition.route.historicalCostBasis")
            : t("pages.cycleBoard.acquisition.route.costedPlan")}
        </h3>
        {visible.costMeaning === "historical_prior_paid_basis" ? (
          <>
            <Badge kind="warn">
              {t("pages.cycleBoard.acquisition.route.historicalNotOffer")}
            </Badge>
            <p className="text-sm">
              {t("pages.cycleBoard.acquisition.route.historicalCostDisclosure")}
            </p>
            <dl className="grid gap-2 text-sm md:grid-cols-2">
              <div>
                <dt className="font-semibold">
                  {t("pages.cycleBoard.acquisition.route.historicalEstimate")}
                </dt>
                <dd>{historicalCostAmount}</dd>
              </div>
              <div>
                <dt className="font-semibold">
                  {t("pages.cycleBoard.acquisition.route.costBasisRecord")}
                </dt>
                <dd className="font-mono break-all">
                  {String(visible.cost.record_ref ?? "not_established")}
                </dd>
              </div>
            </dl>
          </>
        ) : (
          <>
            <Badge kind="outline">
              {visible.costEstablished ? "available" : "not_established"}
            </Badge>
            <pre className="overflow-x-auto text-xs whitespace-pre-wrap">
              {JSON.stringify(visible.cost, null, 2)}
            </pre>
          </>
        )}
      </section>
      {visible.actionEligible ? props.action : null}
    </Card>
  );
}
