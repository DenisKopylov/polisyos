import { useEffect, useRef, useState } from "react";
import { Link, useParams } from "react-router-dom";

import { RouteIconProvider } from "@/app/providers/RouteIconProvider";
import { AtlasBrand } from "@/shared/brand/AtlasBrand";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { exportCapturedResponseBytes } from "@/shared/ui/dataExport";
import {
  epochNonreceipt,
  TimeSemanticsLabel,
} from "@/shared/ui/temporal/TimeSemanticsLabel";
import { Badge, Button } from "@polisyos/atlas-ui";

import {
  fetchPublicDecisionVerification,
  fetchVerifiedPublicDocument,
  isAuthenticatedVerificationRecord,
  isGovernedPublicRecordVerification,
  publicDecisionVerificationUrl,
  joinPublicVerificationReasonCodes,
  type AuthenticatedGovernedPublicRecord,
  type LocalDataOnlyPublicationView,
  type PublicDecisionVerification,
} from "../api/publicDecisionVerification";

type VerificationResult = {
  recordId: string;
  read: number;
  response: PublicDecisionVerification | null;
};

function SignatureReview({
  observation,
}: {
  observation: NonNullable<
    AuthenticatedGovernedPublicRecord["signature_window"]
  >;
}) {
  const { t } = useI18n();
  return (
    <section
      className="border-line mt-6 rounded-lg border p-4"
      aria-labelledby="public-signature-review-title"
    >
      <h2 id="public-signature-review-title" className="text-lg font-semibold">
        {t("phase35.viewer.governed.signatureReview.title")}
      </h2>
      <p role="status" className="mt-2 text-sm">
        {t(
          `phase35.viewer.governed.signatureReview.states.${observation.status}`,
        )}
      </p>
      <dl className="mt-3 space-y-2 text-sm">
        <div>
          <dt>{t("trust.reviewDueLabel")}</dt>
          <dd>
            <time dateTime={observation.review_due_at}>
              {observation.review_due_at}
            </time>
          </dd>
        </div>
        <div>
          <dt>{t("phase35.viewer.governed.signatureReview.coverage")}</dt>
          <dd>
            {t(
              `phase35.viewer.governed.signatureReview.areas.${observation.observation_coverage}`,
            )}
          </dd>
        </div>
        <div>
          <dt>{t("phase35.viewer.governed.signatureReview.custody")}</dt>
          <dd>
            {t(
              `phase35.viewer.governed.signatureReview.dispositions.${observation.custody_disposition}`,
            )}
          </dd>
        </div>
        {observation.observed_at && (
          <div>
            <dt>{t("phase35.viewer.governed.signatureReview.observedAt")}</dt>
            <dd>
              <time dateTime={observation.observed_at}>
                {observation.observed_at}
              </time>
            </dd>
          </div>
        )}
      </dl>
    </section>
  );
}

function PublicDocumentDownload({
  recordId,
  digest,
}: {
  recordId: string;
  digest: string;
}) {
  const { t } = useI18n();
  const pending = useRef<AbortController | null>(null);
  const [status, setStatus] = useState<"ready" | "pending" | "error">("ready");
  useEffect(() => () => pending.current?.abort(), []);

  async function download() {
    if (pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setStatus("pending");
    try {
      const bytes = await fetchVerifiedPublicDocument(
        recordId,
        digest,
        controller.signal,
      );
      controller.signal.throwIfAborted();
      exportCapturedResponseBytes(
        "public-decision.json",
        bytes,
        "application/json",
      );
      setStatus("ready");
    } catch {
      if (!controller.signal.aborted) setStatus("error");
    } finally {
      pending.current = null;
    }
  }

  return (
    <div>
      <Button
        className="underline"
        variant="ghost"
        disabled={status === "pending"}
        onClick={() => void download()}
      >
        {t("phase35.viewer.governed.downloadDocument")}
      </Button>
      {status === "error" && (
        <p role="alert">{t("phase35.viewer.governed.downloadUnavailable")}</p>
      )}
    </div>
  );
}

function LocalDataOnlyScope({ view }: { view: LocalDataOnlyPublicationView }) {
  const { locale, t } = useI18n();
  const counts = new Intl.NumberFormat(locale);
  const { district, group, channel } = view.source.coordinates;

  return (
    <section
      className="border-line mt-6 rounded-lg border p-4"
      aria-labelledby="local-data-only-scope"
    >
      <h2 id="local-data-only-scope" className="text-lg font-semibold">
        {t("phase35.viewer.governed.localDataOnly.scope")}
      </h2>
      <dl className="mt-3 flex flex-wrap gap-x-6 gap-y-3 text-sm">
        <div>
          <dt>{t("phase35.viewer.governed.localDataOnly.audience")}</dt>
          <dd>{t("phase35.viewer.governed.localDataOnly.publicAudience")}</dd>
        </div>
        <div>
          <dt>{t("phase35.viewer.governed.localDataOnly.authority")}</dt>
          <dd>{t("phase35.viewer.governed.localDataOnly.emptyAuthority")}</dd>
        </div>
        <div>
          <dt>{t("phase35.viewer.governed.localDataOnly.validUntil")}</dt>
          <dd>
            <time dateTime={view.valid_until}>{view.valid_until}</time>
          </dd>
        </div>
        <div>
          <dt>{t("phase35.viewer.governed.localDataOnly.classification")}</dt>
          <dd>
            <code>{view.classification_rule}</code>
          </dd>
        </div>
      </dl>
      <h3 className="mt-4 font-semibold">
        {t("phase35.viewer.governed.localDataOnly.omittedFields")}
      </h3>
      <ul className="mt-2 list-disc space-y-1 pl-5 text-sm">
        {view.omitted_fields.map((field) => (
          <li key={field}>
            {t(`phase35.viewer.governed.localDataOnly.omissions.${field}`)}
          </li>
        ))}
      </ul>
      <h3
        id="local-data-only-source"
        className="mt-4 scroll-mt-24 font-semibold"
      >
        {t("phase35.viewer.governed.localDataOnly.source")}
      </h3>
      <dl
        className="mt-2 flex flex-wrap gap-x-6 gap-y-3 text-sm"
        data-testid="local-data-only-source"
      >
        <div>
          <dt>{t("phase35.viewer.governed.localDataOnly.district")}</dt>
          <dd>{district}</dd>
        </div>
        <div>
          <dt>{t("phase35.viewer.governed.localDataOnly.group")}</dt>
          <dd>{group}</dd>
        </div>
        <div>
          <dt>{t("phase35.viewer.governed.localDataOnly.channel")}</dt>
          <dd>{channel}</dd>
        </div>
        <div>
          <dt>{t("phase35.viewer.governed.localDataOnly.observedThrough")}</dt>
          <dd>
            <time dateTime={view.source.observed_through}>
              {view.source.observed_through}
            </time>
          </dd>
        </div>
        <div>
          <dt>{t("phase35.viewer.governed.localDataOnly.population")}</dt>
          <dd>{counts.format(view.source.population_cases)}</dd>
        </div>
        <div>
          <dt>{t("phase35.viewer.governed.localDataOnly.registered")}</dt>
          <dd>{counts.format(view.source.registered_cases)}</dd>
        </div>
        <div>
          <dt>{t("phase35.viewer.governed.localDataOnly.completed")}</dt>
          <dd>{counts.format(view.source.completed_cases)}</dd>
        </div>
      </dl>
      <h3 className="mt-4 font-semibold">
        {t("phase35.viewer.governed.localDataOnly.counterexampleTitle")}
      </h3>
      <p className="mt-2 max-w-3xl text-sm">
        {t("phase35.viewer.governed.localDataOnly.counterexampleBody")}
      </p>
      <code className="mt-2 block text-sm break-all">
        /api/v1/public-decisions/counterexamples
      </code>
    </section>
  );
}

function GovernedPublicRecordView({
  response,
  localView,
}: {
  response: AuthenticatedGovernedPublicRecord;
  localView: LocalDataOnlyPublicationView | undefined;
}) {
  const { t } = useI18n();
  const document = response.public_document;
  return (
    <section
      className="border-line bg-panel rounded-2xl border p-6"
      data-testid="governed-public-record"
    >
      <p className="eyebrow">{t("phase35.viewer.errorEyebrow")}</p>
      <h1 className="text-2xl font-semibold">
        {t(
          localView
            ? "phase35.viewer.governed.localDataOnly.title"
            : "phase35.viewer.governed.title",
        )}
      </h1>
      <p className="mt-2 max-w-3xl text-sm text-[var(--ink)]">
        {t(
          localView
            ? "phase35.viewer.governed.localDataOnly.caveat"
            : "phase35.viewer.governed.caveat",
        )}
      </p>
      <dl className="mt-4 space-y-2 text-sm">
        <div>
          <dt>{t("phase35.viewer.recordId")}</dt>
          <dd className="font-mono break-all">{response.record_id}</dd>
        </div>
        <div>
          <dt>{t("phase35.viewer.documentDigest")}</dt>
          <dd className="font-mono break-all">
            {response.public_document_digest}
          </dd>
        </div>
        <div data-testid="governed-record-issuer">
          <dt>{t("phase35.viewer.governed.issuer")}</dt>
          <dd>{response.issuer_id}</dd>
        </div>
        <div data-testid="governed-record-issued-at">
          <dt>{t("phase35.viewer.governed.issuedAt")}</dt>
          <dd>
            <time dateTime={response.issued_at}>{response.issued_at}</time>
          </dd>
        </div>
        <div>
          <dt>{t("phase35.viewer.governed.signature")}</dt>
          <dd>{t("phase35.viewer.governed.signatureValid")}</dd>
        </div>
        <div data-testid="governed-record-key-status">
          <dt>{t("phase35.viewer.governed.keyStatus")}</dt>
          <dd>
            {t(
              `phase35.viewer.governed.keyStates.${response.report_key_status}`,
            )}
          </dd>
        </div>
      </dl>
      {response.report_key_status === "revoked" && (
        <p className="mt-3 max-w-3xl text-sm" role="status">
          {t("phase35.viewer.governed.revokedCaveat")}
        </p>
      )}
      {response.signature_window && (
        <SignatureReview observation={response.signature_window} />
      )}
      <div className="mt-4 flex flex-wrap items-baseline gap-4 text-sm">
        <a
          className="underline"
          href={publicDecisionVerificationUrl(response.record_id)}
          referrerPolicy="no-referrer"
        >
          {t("phase35.viewer.governed.machineVerification")}
        </a>
        {localView && (
          <a className="underline" href="#local-data-only-source">
            {t("phase35.viewer.governed.localDataOnly.openSource")}
          </a>
        )}
        {response.report_key_status === "trusted" && (
          <PublicDocumentDownload
            recordId={response.record_id}
            digest={response.public_document_digest}
          />
        )}
      </div>
      {localView && <LocalDataOnlyScope view={localView} />}
      <h2 className="mt-6 text-lg font-semibold">
        {t("phase35.viewer.dimensionsTitle")}
      </h2>
      <dl className="mt-2 space-y-2 text-sm">
        {Object.entries(response.dimensions).map(([dimension, value]) => (
          <div
            key={dimension}
            className="flex flex-wrap justify-between gap-2"
            data-testid={`verification-dimension-${dimension}`}
          >
            <dt>
              {dimension === "issuer_issuance"
                ? t("phase35.viewer.governed.issuerIssuance")
                : t(`phase35.viewer.dimensions.${dimension}`)}
            </dt>
            <dd>
              {value === "established"
                ? t("phase35.viewer.governed.established")
                : t("trust.notEstablished")}
            </dd>
          </div>
        ))}
      </dl>
      <h2 className="mt-6 text-lg font-semibold">
        {t("phase35.viewer.governed.permittedUses")}
      </h2>
      <ul className="mt-2 list-disc space-y-1 pl-5 text-sm">
        {document.permitted_uses.map((use) => (
          <li key={use}>{t(`phase35.viewer.governed.uses.${use}`)}</li>
        ))}
      </ul>
      <h2 className="mt-6 text-lg font-semibold">
        {t("phase35.viewer.governed.deniedUses")}
      </h2>
      <ul className="mt-2 list-disc space-y-1 pl-5 text-sm">
        {document.denied_uses.map((use) => (
          <li key={use}>{t(`phase35.viewer.governed.uses.${use}`)}</li>
        ))}
      </ul>
      <h2 className="mt-6 text-lg font-semibold">
        {t("phase35.viewer.governed.limitations")}
      </h2>
      <ul className="mt-2 list-disc space-y-1 pl-5 text-sm">
        {document.limitations.map((limitation, index) => (
          <li key={index}>{limitation}</li>
        ))}
      </ul>
      <h2 className="mt-6 text-lg font-semibold">
        {t("phase35.viewer.governed.claims")}
      </h2>
      <div className="mt-3 space-y-3" data-testid="governed-public-claims">
        {document.ledger.current_claims.map((claim, index) => (
          <article
            className="border-line rounded-lg border p-4"
            key={index}
            data-testid={`governed-public-claim-${claim.claim_id}`}
          >
            <p className="break-words whitespace-pre-wrap">{claim.text}</p>
            <dl className="mt-3 flex flex-wrap gap-x-6 gap-y-2 text-sm">
              <div>
                <dt>{t("phase35.viewer.governed.supportStatus")}</dt>
                <dd>{claim.support_status}</dd>
              </div>
              <div>
                <dt>{t("phase35.viewer.governed.publicationStatus")}</dt>
                <dd>{claim.publishability}</dd>
              </div>
              <div>
                <dt>{t("phase35.viewer.governed.readiness")}</dt>
                <dd>{claim.readiness_level}</dd>
              </div>
            </dl>
          </article>
        ))}
      </div>
      <details className="border-line mt-6 rounded-lg border p-4">
        <summary className="cursor-pointer text-lg font-semibold">
          {t("phase35.viewer.governed.completeDocument")}
        </summary>
        <p className="mt-2 max-w-3xl text-sm text-[var(--ink)]">
          {t("phase35.viewer.governed.documentDescription")}
        </p>
        <pre
          className="mt-3 max-w-full font-mono text-xs break-words whitespace-pre-wrap"
          data-testid="governed-public-document"
        >
          {JSON.stringify(document, null, 2)}
        </pre>
        <h2 className="mt-6 text-lg font-semibold">
          {t("phase35.viewer.governed.issuanceRecord")}
        </h2>
        <pre className="mt-3 max-w-full font-mono text-xs break-words whitespace-pre-wrap">
          {JSON.stringify(response.promoted_record, null, 2)}
        </pre>
      </details>
    </section>
  );
}

export default function PublicDecisionViewerPage() {
  const { t } = useI18n();
  const { signedId = "" } = useParams<{ signedId: string }>();
  const [result, setResult] = useState<VerificationResult | null>(null);
  const [read, setRead] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    void fetchPublicDecisionVerification(signedId, controller.signal)
      .then((response) => {
        if (!controller.signal.aborted) {
          setResult({ recordId: signedId, read, response });
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setResult({ recordId: signedId, read, response: null });
        }
      });
    return () => controller.abort();
  }, [signedId, read]);

  // A prior route's retained response cannot authenticate the newly requested record.
  const current =
    result?.recordId === signedId && result.read === read ? result : null;
  const response = current?.response;
  const governed =
    response && isGovernedPublicRecordVerification(response) ? response : null;
  const report =
    response && !isGovernedPublicRecordVerification(response) ? response : null;
  const authenticated = report && isAuthenticatedVerificationRecord(report);
  const authenticatedGoverned =
    governed?.report_authentication === "verified" ? governed : null;
  const localView =
    authenticatedGoverned?.public_document.schema_version ===
    "polisyos.governed_public_document.v2"
      ? authenticatedGoverned.public_document.local_data_only
      : undefined;
  const statusLabel = !current
    ? t("common.loading")
    : authenticatedGoverned
      ? t(
          localView
            ? "phase35.viewer.governed.localDataOnly.recordAuthenticated"
            : "phase35.viewer.governed.recordAuthenticated",
        )
      : authenticated
        ? t("phase35.viewer.recordAuthenticated")
        : t("phase35.viewer.unavailable");

  return (
    <div className="min-h-screen bg-[var(--canvas)]">
      <RouteIconProvider surface="public" />
      <header className="border-line bg-panel/90 sticky top-0 z-20 border-b px-4 py-3 backdrop-blur print:static">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-3">
          <Link
            to="/welcome"
            className="flex items-center gap-2 font-sans text-lg font-extrabold tracking-tight text-[var(--ink)]"
          >
            <AtlasBrand alt="" className="shrink-0" size={24} variant="mark" />
            PolicyOS
          </Link>
          <div className="flex flex-wrap items-center gap-2">
            <Badge kind="neutral" className="text-[var(--ink)]">
              {statusLabel}
            </Badge>
            <Badge kind="neutral" className="text-[var(--ink)]">
              {t("phase35.viewer.readOnly")}
            </Badge>
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-7xl px-4 py-6">
        {signedId.startsWith("gpr_") && (
          <div className="mb-4">
            <Button
              variant="ghost"
              disabled={!current}
              onClick={() => setRead((count) => count + 1)}
            >
              {t("phase35.viewer.governed.signatureReview.refresh")}
            </Button>
          </div>
        )}
        {(authenticatedGoverned || authenticated) && (
          <section
            className="border-line bg-panel mb-4 rounded-2xl border p-4"
            data-testid="public-decision-time-semantics"
          >
            <h2 className="mb-2 text-sm font-semibold">
              {t("epochChrome.eyebrow")}
            </h2>
            <TimeSemanticsLabel epochSemantics={epochNonreceipt()} />
          </section>
        )}
        {!current ? (
          <p role="status">{t("common.loading")}</p>
        ) : authenticatedGoverned ? (
          <GovernedPublicRecordView
            response={authenticatedGoverned}
            localView={localView}
          />
        ) : authenticated ? (
          <section
            className="border-line bg-panel rounded-2xl border p-6"
            data-testid="public-verification-record"
          >
            <p className="eyebrow">{t("phase35.viewer.errorEyebrow")}</p>
            <h1 className="text-2xl font-semibold">
              {report.public_document?.title}
            </h1>
            <p className="text-muted-foreground mt-2 max-w-2xl text-sm">
              {t("phase35.viewer.candidateCaveat")}
            </p>
            <dl className="mt-4 space-y-2 text-sm">
              <div>
                <dt>{t("phase35.viewer.recordId")}</dt>
                <dd className="font-mono break-all">{report.record_id}</dd>
              </div>
              <div>
                <dt>{t("phase35.viewer.documentDigest")}</dt>
                <dd className="font-mono break-all">
                  {report.public_document_digest}
                </dd>
              </div>
            </dl>
            <h2 className="mt-6 text-lg font-semibold">
              {t("phase35.viewer.dimensionsTitle")}
            </h2>
            <dl className="mt-2 space-y-2 text-sm">
              {Object.keys(report.dimensions).map((dimension) => (
                <div
                  key={dimension}
                  className="flex flex-wrap justify-between gap-2"
                  data-testid={`verification-dimension-${dimension}`}
                >
                  <dt>{t(`phase35.viewer.dimensions.${dimension}`)}</dt>
                  <dd>{t("trust.notEstablished")}</dd>
                </div>
              ))}
            </dl>
          </section>
        ) : (
          <section
            className="border-line bg-panel rounded-2xl border p-6"
            data-testid="public-decision-unavailable"
          >
            <p className="eyebrow">{t("phase35.viewer.errorEyebrow")}</p>
            <h1 className="text-2xl font-semibold">
              {t("phase35.viewer.unavailableTitle")}
            </h1>
            <p className="text-muted-foreground mt-2 max-w-2xl text-sm">
              {t("phase35.viewer.unavailableBody")}
            </p>
            <p className="text-muted-foreground mt-2 text-sm" role="status">
              {t("phase35.viewer.errorBody", {
                reason: report
                  ? joinPublicVerificationReasonCodes(report.reason_codes)
                  : governed
                    ? "governed_record_verification_not_established"
                    : "verification_request_failed",
              })}
            </p>
            <div className="mt-4">
              <Button to="/welcome" variant="ghost">
                {t("phase35.viewer.back")}
              </Button>
            </div>
          </section>
        )}
      </main>
    </div>
  );
}
