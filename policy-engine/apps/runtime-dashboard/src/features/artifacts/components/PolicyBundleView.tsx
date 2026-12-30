import { useQuery } from "@tanstack/react-query";
import { Badge, Card } from "@polisyos/atlas-ui";

import { runtimeApiClient } from "@/api/client";
import {
  readInArtifactScope,
  scopedArtifactReadKey,
  useArtifactReadScope,
} from "@/api/hooks/useArtifactReadScope";
import { createRuntimeApiError } from "@/api/http";
import { type components } from "@/api/types";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { API_BASE_URL } from "@/shared/lib/constants";
import {
  artifactRefMatchesResolvedView,
  ArtifactViewMismatchError,
} from "@/shared/lib/domain/evidence";
import { formatDate } from "@/shared/lib/utils";
import { ApiErrorAlert } from "@/shared/ui";
import {
  epochNonreceipt,
  TimeSemanticsLabel,
} from "@/shared/ui/temporal/TimeSemanticsLabel";

type PolicyBundle = components["schemas"]["PolicyBundleView"];
type EditionStatus = components["schemas"]["DecisionValidityStatus"];
type DecisionReadiness = components["schemas"]["DecisionReadiness"];
type SelectedPacket = {
  artifact_id: string;
  kind: string;
  media_type: string;
  manifest_profile_sha256: string;
};

const messages = {
  en: {
    title: "Candidate policy edition",
    error: "Policy edition unavailable",
    statusAtIssue: "Reported validity at issue",
    currentStatus: "Reported current validity",
    evaluationTime: "Evaluated at",
    timeSemanticsNotice:
      "These reported statuses and evaluation times do not establish an admitted policy epoch or effective date.",
    readiness: "Candidate readiness",
    nextAction: "Permitted next step",
    uncertainty: "Uncertainty",
    constraints: "Constraint findings",
    assumptions: "Assumptions",
    notEstablished: "Not established",
    statuses: {
      active: "active",
      warning: "warning",
      stale: "stale",
      review_required: "review required",
      superseded: "superseded",
      reissued: "reissued",
      withdrawn: "withdrawn",
      revoked: "revoked",
      requires_human_review: "human review required",
    } satisfies Record<EditionStatus, string>,
    readinessStates: {
      research_artifact: "research artifact",
      analyst_advisory: "analyst advisory",
      external_briefing: "external briefing",
      simulation_ready: "ready for simulation",
      recommendation_ready: "ready for recommendation",
      deployment_ready: "ready for deployment",
    } satisfies Record<DecisionReadiness, string>,
    actions: {
      read_candidate: "Read the candidate",
      review_basis: "Review the basis before use",
      check_current_validity: "Check current validity",
    },
  },
  uk: {
    title: "Редакція проєкту політики",
    error: "Редакція політики недоступна",
    statusAtIssue: "Повідомлена чинність на момент випуску",
    currentStatus: "Повідомлена поточна чинність",
    evaluationTime: "Оцінено",
    timeSemanticsNotice:
      "Ці повідомлені стани й часи оцінки не встановлюють допущену епоху політики чи дату набрання чинності.",
    readiness: "Готовність проєкту",
    nextAction: "Дозволений наступний крок",
    uncertainty: "Невизначеність",
    constraints: "Висновки щодо обмежень",
    assumptions: "Припущення",
    notEstablished: "Не встановлено",
    statuses: {
      active: "активна",
      warning: "є попередження",
      stale: "застаріла",
      review_required: "потрібен перегляд",
      superseded: "замінена новою редакцією",
      reissued: "перевидана",
      withdrawn: "знята з використання",
      revoked: "відкликана",
      requires_human_review: "потрібен розгляд людиною",
    } satisfies Record<EditionStatus, string>,
    readinessStates: {
      research_artifact: "дослідницький матеріал",
      analyst_advisory: "аналітична довідка",
      external_briefing: "зовнішня довідка",
      simulation_ready: "готовий до моделювання",
      recommendation_ready: "готовий до рекомендації",
      deployment_ready: "готовий до впровадження",
    } satisfies Record<DecisionReadiness, string>,
    actions: {
      read_candidate: "Прочитати проєкт",
      review_basis: "Перевірити підстави перед використанням",
      check_current_validity: "Перевірити поточну чинність",
    },
  },
} as const;

const evaluationTimeFormat = {
  day: "numeric",
  hour: "numeric",
  minute: "2-digit",
  month: "short",
  timeZone: "UTC",
  timeZoneName: "short",
  year: "numeric",
} satisfies Intl.DateTimeFormatOptions;

async function readPolicyBundle(
  packet: SelectedPacket,
  signal: AbortSignal,
): Promise<PolicyBundle> {
  const { data, error, response } = await runtimeApiClient.GET(
    "/api/v1/artifacts/{artifact_id}/policy-view",
    {
      baseUrl: API_BASE_URL || globalThis.location?.origin,
      cache: "no-store",
      params: {
        path: { artifact_id: packet.artifact_id },
        query: { manifest_profile_sha256: packet.manifest_profile_sha256 },
      },
      signal,
    },
  );
  if (!data || error || !response.ok) {
    throw createRuntimeApiError(response, error, "Policy edition unavailable");
  }
  if (!artifactRefMatchesResolvedView(packet, data.selected_packet)) {
    throw new ArtifactViewMismatchError("content");
  }
  return data;
}

/** Display the exact protected reading produced for the authenticated recipient. */
export function PolicyBundleView({ packet }: { packet: SelectedPacket }) {
  const scope = useArtifactReadScope();
  const { locale, t } = useI18n();
  const copy = messages[locale];
  const view = useQuery({
    queryKey: scopedArtifactReadKey(
      [
        "runtime",
        "artifact",
        packet.artifact_id,
        "policy-view",
        packet.manifest_profile_sha256,
      ],
      scope,
    ),
    queryFn: ({ signal }) =>
      readInArtifactScope(scope, () => readPolicyBundle(packet, signal)),
    enabled: scope !== null,
    gcTime: 0,
    refetchOnMount: "always",
    refetchOnWindowFocus: "always",
    retry: false,
  });
  if (scope === null) return null;
  if (view.isError) {
    return <ApiErrorAlert title={copy.error} error={view.error} />;
  }
  if (view.isFetching || !view.data) {
    return <p role="status">{t("common.loading")}</p>;
  }
  const { data } = view;
  const { issue_status: issueStatus, current_status: currentStatus } =
    data.validity;
  const readiness = data.candidate_readiness;
  const readinessText = Object.hasOwn(copy.readinessStates, readiness)
    ? copy.readinessStates[readiness as DecisionReadiness]
    : readiness.replaceAll("_", " ");
  const findings = [
    { label: copy.uncertainty, values: data.uncertainty },
    { label: copy.constraints, values: data.constraint_notes },
    { label: copy.assumptions, values: data.assumptions },
  ];
  return (
    <Card data-testid="policy-bundle-view" data-audience={data.audience}>
      <h2 className="mb-2 text-lg font-semibold">{copy.title}</h2>
      <h3 className="font-semibold">{data.title}</h3>
      <p className="mb-3 text-sm">{data.executive_summary}</p>
      <section className="mb-3 space-y-2">
        <p className="text-sm">{copy.timeSemanticsNotice}</p>
        <TimeSemanticsLabel epochSemantics={epochNonreceipt()} />
      </section>
      <dl className="grid gap-3 text-sm sm:grid-cols-2">
        <div>
          <dt className="text-muted">{copy.statusAtIssue}</dt>
          <dd data-validity-status={issueStatus ?? undefined}>
            {issueStatus ? copy.statuses[issueStatus] : copy.notEstablished}
          </dd>
          {data.validity.issue_evaluated_at ? (
            <p>
              <span className="text-muted">{copy.evaluationTime}: </span>
              <time dateTime={data.validity.issue_evaluated_at}>
                {formatDate(
                  data.validity.issue_evaluated_at,
                  locale,
                  evaluationTimeFormat,
                )}
              </time>
            </p>
          ) : null}
        </div>
        <div>
          <dt className="text-muted">{copy.currentStatus}</dt>
          <dd>
            <Badge
              kind={data.validity.current_review_required ? "warn" : "outline"}
              data-validity-status={currentStatus ?? undefined}
            >
              {currentStatus
                ? copy.statuses[currentStatus]
                : copy.notEstablished}
            </Badge>
          </dd>
          {data.validity.current_evaluated_at ? (
            <p>
              <span className="text-muted">{copy.evaluationTime}: </span>
              <time dateTime={data.validity.current_evaluated_at}>
                {formatDate(
                  data.validity.current_evaluated_at,
                  locale,
                  evaluationTimeFormat,
                )}
              </time>
            </p>
          ) : null}
        </div>
        <div>
          <dt className="text-muted">{copy.readiness}</dt>
          <dd data-candidate-readiness={readiness}>{readinessText}</dd>
        </div>
        <div>
          <dt className="text-muted">{copy.nextAction}</dt>
          <dd>{copy.actions[data.next_action]}</dd>
        </div>
      </dl>
      {findings.map(({ label, values }) =>
        values?.length ? (
          <section className="mt-3 text-sm" key={label}>
            <h3 className="font-semibold">{label}</h3>
            <ul className="list-disc ps-5">
              {values.map((value, index) => (
                <li key={`${index}:${value}`}>{value}</li>
              ))}
            </ul>
          </section>
        ) : null,
      )}
    </Card>
  );
}
