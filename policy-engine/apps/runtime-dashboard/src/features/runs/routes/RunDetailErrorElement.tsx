import {
  Navigate,
  isRouteErrorResponse,
  matchPath,
  useLocation,
  useRouteError,
} from "react-router-dom";

import {
  governedQueryOptions,
  useGovernedQuery,
} from "@/api/governedQueryPolicy";
import { isRuntimeApiRequestError } from "@/api/http";
import { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import { useFeatureFlags } from "@/app/providers/FeatureFlagProvider";
import { RouteErrorElement } from "@/app/routes/RouteErrorElement";
import {
  readPolicyRevisionBranch,
  type PolicyRevisionDocument,
  type PolicyRevisionLocator,
} from "@/features/runs/api/policyRevision";
import { PolicyRevisionEditor } from "@/features/runs/components/PolicyRevisionEditor";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { Card } from "@polisyos/atlas-ui";
import { asRecord } from "@/shared/lib/parsing";
import {
  LaunchedNlRun,
  launchedAttemptId,
  launchedJobId,
} from "./LaunchedNlRun";

const DIGEST = /^sha256:[0-9a-f]{64}$/;
const RUN_ID = /^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,159}$/;

function exactOverviewRun(pathname: string) {
  const match = matchPath(
    { path: "/runs/:runId/overview", end: true },
    pathname,
  );
  const runId = match?.params.runId;
  return runId && RUN_ID.test(runId) ? runId : null;
}

function exactSelection(pathname: string, search: string) {
  const runId = exactOverviewRun(pathname);
  const query = new URLSearchParams(search);
  const keys = [...query.keys()];
  const artifact = query.getAll("policyBranch");
  const profile = query.getAll("policyBranchProfile");
  if (
    !runId ||
    keys.length !== 2 ||
    artifact.length !== 1 ||
    profile.length !== 1 ||
    !DIGEST.test(artifact[0]) ||
    !DIGEST.test(profile[0])
  )
    return null;
  return {
    runId,
    locator: { artifact_id: artifact[0], manifest_profile_sha256: profile[0] },
  };
}

function sameTarget(
  before: PolicyRevisionDocument,
  after: PolicyRevisionDocument,
) {
  return (
    before.schema_version === after.schema_version &&
    before.run_id === after.run_id &&
    before.base_edition === after.base_edition &&
    before.base.artifact_id === after.base.artifact_id &&
    before.base.manifest_profile_sha256 ===
      after.base.manifest_profile_sha256 &&
    before.variant_id === after.variant_id &&
    before.stage === after.stage &&
    before.district === after.district &&
    before.group === after.group &&
    before.channel === after.channel
  );
}

const labels = {
  en: {
    before: "Original edition",
    after: "Saved candidate",
    author: "Saved by",
    exact: "Exact selected documents",
  },
  uk: {
    before: "Початкова редакція",
    after: "Збережений варіант",
    author: "Автор збереження",
    exact: "Точні вибрані документи",
  },
} as const;

function ProtectedBranchRead({
  runId,
  locator,
}: {
  runId: string;
  locator: PolicyRevisionLocator;
}) {
  const authz = useMaybeAuthz();
  const { flags } = useFeatureFlags();
  const { locale, t } = useI18n();
  const generation = authz?.sessionGeneration ?? null;
  const scope = authz?.user;
  const enabled =
    flags.enableRunsWorkspace &&
    authz?.decision.kind === "verified" &&
    authz.decision.can("runs.view") &&
    generation !== null &&
    Boolean(scope?.tenant_id && scope.cell_id && scope.user_id);
  const query = useGovernedQuery(
    governedQueryOptions(
      {
        queryKey: [
          "runtime",
          "run",
          runId,
          "protected-policy-branch",
          locator.artifact_id,
          locator.manifest_profile_sha256,
          generation,
          scope?.tenant_id,
          scope?.cell_id,
          scope?.user_id,
        ],
        queryFn: () => readPolicyRevisionBranch(runId, locator),
        enabled,
        retry: false,
      },
      { kind: "never_cache_authority" },
    ),
  );
  if (
    !enabled ||
    query.isError ||
    query.isPaused ||
    (query.data && !sameTarget(query.data.before, query.data.after))
  ) {
    return (
      <Card role="alert">
        <p>{t("policyRevision.branchUnavailable")}</p>
      </Card>
    );
  }
  if (!query.data) return <p role="status">{t("common.loading")}</p>;
  const branch = query.data;
  const copy = labels[locale];
  return (
    <Card
      role="region"
      aria-label={t("policyRevision.heading")}
      className="space-y-3"
      data-testid="protected-policy-branch"
    >
      <h1>{t("policyRevision.heading")}</h1>
      <p>{t("policyRevision.branchSaved")}</p>
      <p>
        {t("policyRevision.localBase")} {branch.before.base_edition}
      </p>
      <p>
        {copy.author}: {branch.author}
      </p>
      <p>
        {branch.resolved_editions.length
          ? `${t("policyRevision.branchResolved")} ${branch.resolved_editions.join(", ")}`
          : !branch.keep_decisions?.length &&
            t("policyRevision.branchUnresolved")}
      </p>
      {branch.keep_decisions?.map((decision) => (
        <p key={decision.decision.artifact_id}>
          {t("policyRevision.keepDecision", {
            edition: decision.edition,
            actor: decision.selected_by,
          })}{" "}
          · <time dateTime={decision.selected_at}>{decision.selected_at}</time>
        </p>
      ))}
      {[
        { label: copy.before, document: branch.before },
        { label: copy.after, document: branch.after },
      ].map(({ label, document }) => (
        <section
          key={label}
          aria-label={label}
          className="border-line rounded-lg border p-3"
        >
          <h2>{label}</h2>
          <p>
            {t("policyRevision.title")}: {document.title}
          </p>
          <p>
            {t("policyRevision.maximumWait")}: {document.maximum_wait_days}
          </p>
          <p>
            {t("policyRevision.scope")}:{" "}
            {[
              document.stage,
              document.district,
              document.group,
              document.channel,
            ]
              .filter(Boolean)
              .join(" · ")}
          </p>
          <details>
            <summary>{copy.exact}</summary>
            <pre className="overflow-auto text-xs">
              {JSON.stringify(document, null, 2)}
            </pre>
          </details>
        </section>
      ))}
    </Card>
  );
}

/** A denied broad run may still expose its independently authorized exact candidate. */
export function RunDetailErrorElement() {
  const error = useRouteError();
  const { t } = useI18n();
  const location = useLocation();
  const { flags } = useFeatureFlags();
  const status = isRouteErrorResponse(error)
    ? error.status
    : isRuntimeApiRequestError(error)
      ? error.status
      : null;
  const selected = exactSelection(location.pathname, location.search);
  if (status === 403 && selected) {
    return <ProtectedBranchRead {...selected} />;
  }
  if (status === 403 && flags.enableRunsWorkspace) {
    const runId = exactOverviewRun(location.pathname);
    const query = new URLSearchParams(location.search);
    // The detail and tab loaders both run before the inspector mounts.
    // Retry their normal ownership check once after a confirmed completion.
    if (
      runId &&
      !location.search &&
      !location.hash &&
      isRuntimeApiRequestError(error) &&
      error.code === "authorization_binding_run_unresolved" &&
      asRecord(location.state)?.retriedNlAlias !== runId
    ) {
      return (
        <LaunchedNlRun
          runId={runId}
          jobId={launchedJobId(location.state, runId)}
          attemptId={launchedAttemptId(location.state, runId)}
          waiting={
            <Card role="status" data-testid="nl-launch-waiting">
              <h2>{t("pages.runs.detailTitle", { runId })}</h2>
              <p>{t("pages.runs.initializingBody")}</p>
            </Card>
          }
          completed={
            <Navigate
              replace
              to={location.pathname}
              state={{ retriedNlAlias: runId }}
            />
          }
        >
          <RouteErrorElement />
        </LaunchedNlRun>
      );
    }
    const edition = query.get("policyRevision");
    if (
      runId &&
      [...query.keys()].length === 1 &&
      edition &&
      /^\d+$/.test(edition) &&
      Number.isSafeInteger(Number(edition)) &&
      Number(edition) >= 1
    ) {
      return <PolicyRevisionEditor runId={runId} readOnly />;
    }
  }
  return <RouteErrorElement />;
}
