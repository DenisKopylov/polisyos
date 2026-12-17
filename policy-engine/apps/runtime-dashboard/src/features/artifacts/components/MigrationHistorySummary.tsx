import { Link } from "react-router-dom";

import type { components } from "@/api/types";
import { buildArtifactHref } from "@/features/artifacts/domain/searchParams";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { formatDate } from "@/shared/lib/utils";
import { Badge, Card } from "@polisyos/atlas-ui";

type MigrationHistory = NonNullable<
  components["schemas"]["ArtifactManifestView"]["migration_history"]
>;
type MigrationArtifactRef = MigrationHistory["source_ref"];

const PROFILE_SHA256 = /^sha256:[0-9a-f]{64}$/u;

function hasExactProfile(
  ref: MigrationArtifactRef | null | undefined,
): ref is MigrationArtifactRef {
  return Boolean(
    ref &&
    typeof ref.artifact_id === "string" &&
    ref.artifact_id.trim() &&
    typeof ref.kind === "string" &&
    ref.kind.trim() &&
    typeof ref.media_type === "string" &&
    ref.media_type.trim() &&
    typeof ref.manifest_profile_sha256 === "string" &&
    PROFILE_SHA256.test(ref.manifest_profile_sha256),
  );
}

function isDisplayableHistory(
  history: MigrationHistory | null | undefined,
): history is MigrationHistory {
  if (!history || typeof history !== "object") return false;
  const {
    current_authority,
    event_time,
    family,
    outcome,
    purpose,
    reason,
    record_time,
    rule_version,
    source_ref,
    source_version,
    target_ref,
    target_version,
  } = history;
  const eventTime = Date.parse(event_time);
  const recordTime = Date.parse(record_time);
  const converted = outcome === "converted";
  const recognizedOutcome =
    converted || outcome === "blocked" || outcome === "error";
  return Boolean(
    recognizedOutcome &&
    purpose === "migration_verification" &&
    current_authority === "not_established" &&
    [family, rule_version, source_version, target_version].every(
      (value) => typeof value === "string" && value.trim().length > 0,
    ) &&
    Number.isFinite(eventTime) &&
    Number.isFinite(recordTime) &&
    recordTime >= eventTime &&
    hasExactProfile(source_ref) &&
    (converted
      ? hasExactProfile(target_ref) && reason === null
      : target_ref === null &&
        typeof reason === "string" &&
        reason.trim().length > 0),
  );
}

function ArtifactReferenceText({
  label,
  artifactRef,
}: {
  label: string;
  artifactRef: MigrationArtifactRef;
}) {
  if (!hasExactProfile(artifactRef)) return null;
  return (
    <span
      aria-label={`${label}: ${artifactRef.artifact_id}, ${artifactRef.manifest_profile_sha256}`}
      className="font-mono text-xs [overflow-wrap:anywhere] select-all"
      data-testid="migration-source-reference"
    >
      {artifactRef.artifact_id} · {artifactRef.manifest_profile_sha256}
    </span>
  );
}

function ArtifactReferenceLink({
  label,
  artifactRef,
}: {
  label: string;
  artifactRef: MigrationArtifactRef;
}) {
  const profile = artifactRef.manifest_profile_sha256;
  if (!hasExactProfile(artifactRef)) return null;
  return (
    <Link
      to={buildArtifactHref(artifactRef.artifact_id, {
        artifactRef: {
          artifact_id: artifactRef.artifact_id,
          kind: artifactRef.kind,
          media_type: artifactRef.media_type,
          manifest_profile_sha256: profile,
        },
      })}
      aria-label={`${label}: ${artifactRef.artifact_id}, ${profile}`}
      className="font-mono text-xs [overflow-wrap:anywhere] underline"
    >
      {artifactRef.artifact_id} · {profile}
    </Link>
  );
}

function hasUnprofiledReference(
  history: MigrationHistory | null | undefined,
): boolean {
  if (!history || typeof history !== "object") return false;
  return [history.source_ref, history.target_ref].some((artifactRef) => {
    if (!artifactRef || typeof artifactRef !== "object") return false;
    const profile = artifactRef.manifest_profile_sha256;
    return typeof profile !== "string" || !PROFILE_SHA256.test(profile);
  });
}

export function MigrationHistorySummary({
  history,
}: {
  history: MigrationHistory | null | undefined;
}) {
  const { locale, t } = useI18n();
  if (!isDisplayableHistory(history)) {
    return (
      <Card>
        <section
          role="status"
          data-testid="migration-history-unavailable"
          aria-labelledby="migration-history-heading"
        >
          <h2
            id="migration-history-heading"
            className="mb-2 text-lg font-semibold"
          >
            {t("pages.artifacts.migrationHistory.title")}
          </h2>
          <p className="text-muted text-sm">
            {t("pages.artifacts.migrationHistory.unavailable")}
          </p>
          {hasUnprofiledReference(history) ? (
            <p className="text-muted text-sm">
              {t("pages.artifacts.migrationHistory.exactProfileUnavailable")}
            </p>
          ) : null}
        </section>
      </Card>
    );
  }

  const outcomeLabel = t(
    `pages.artifacts.migrationHistory.outcomes.${history.outcome}`,
  );
  const outcomeKind =
    history.outcome === "blocked"
      ? "warn"
      : history.outcome === "error"
        ? "fail"
        : "neutral";

  return (
    <Card>
      <section
        className="space-y-3"
        data-testid="migration-history"
        aria-labelledby="migration-history-heading"
      >
        <header className="flex flex-wrap items-center justify-between gap-2">
          <h2 id="migration-history-heading" className="text-lg font-semibold">
            {t("pages.artifacts.migrationHistory.title")}
          </h2>
          <Badge kind={outcomeKind} data-testid="migration-history-outcome">
            {outcomeLabel}
          </Badge>
        </header>
        <p className="text-muted text-sm" data-testid="migration-history-scope">
          {t("pages.artifacts.migrationHistory.historyOnlyNotice")}
        </p>
        <dl className="grid grid-cols-1 gap-3 text-sm md:grid-cols-2">
          <div>
            <dt className="text-muted">
              {t("pages.artifacts.migrationHistory.family")}
            </dt>
            <dd>{history.family}</dd>
          </div>
          <div>
            <dt className="text-muted">
              {t("pages.artifacts.migrationHistory.ruleVersion")}
            </dt>
            <dd>{history.rule_version}</dd>
          </div>
          <div>
            <dt className="text-muted">
              {t("pages.artifacts.migrationHistory.sourceVersion")}
            </dt>
            <dd>{history.source_version}</dd>
          </div>
          <div>
            <dt className="text-muted">
              {t("pages.artifacts.migrationHistory.targetVersion")}
            </dt>
            <dd>{history.target_version}</dd>
          </div>
          <div>
            <dt className="text-muted">
              {t("pages.artifacts.migrationHistory.purpose")}
            </dt>
            <dd>{t("pages.artifacts.migrationHistory.purposeValue")}</dd>
          </div>
          <div>
            <dt className="text-muted">
              {t("pages.artifacts.migrationHistory.currentAuthority")}
            </dt>
            <dd>{t("pages.artifacts.migrationHistory.notEstablished")}</dd>
          </div>
          <div>
            <dt className="text-muted">
              {t("pages.artifacts.migrationHistory.eventTime")}
            </dt>
            <dd>
              <time dateTime={history.event_time}>
                {formatDate(history.event_time, locale)}
              </time>
            </dd>
          </div>
          <div>
            <dt className="text-muted">
              {t("pages.artifacts.migrationHistory.recordTime")}
            </dt>
            <dd>
              <time dateTime={history.record_time}>
                {formatDate(history.record_time, locale)}
              </time>
            </dd>
          </div>
          <div>
            <dt className="text-muted">
              {t("pages.artifacts.migrationHistory.source")}
            </dt>
            <dd>
              <ArtifactReferenceText
                label={t("pages.artifacts.migrationHistory.source")}
                artifactRef={history.source_ref}
              />
            </dd>
          </div>
          {history.target_ref ? (
            <div>
              <dt className="text-muted">
                {t("pages.artifacts.migrationHistory.target")}
              </dt>
              <dd>
                <ArtifactReferenceLink
                  label={t("pages.artifacts.migrationHistory.target")}
                  artifactRef={history.target_ref}
                />
              </dd>
            </div>
          ) : null}
          {history.reason ? (
            <div className="md:col-span-2">
              <dt className="text-muted">
                {t("pages.artifacts.migrationHistory.reason")}
              </dt>
              <dd className="[overflow-wrap:anywhere]">{history.reason}</dd>
            </div>
          ) : null}
        </dl>
      </section>
    </Card>
  );
}
