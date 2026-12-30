import { useEffect, useId, useRef, useState, type SubmitEvent } from "react";
import {
  Badge,
  Button,
  Card,
  Checkbox,
  Input,
  Select,
  Textarea,
} from "@polisyos/atlas-ui";

import { runtimeApiClient } from "@/api/client";
import type { components } from "@/api/types";
import { captureAuthSessionGuard } from "@/app/auth/authSession";
import { useAuthz } from "@/app/authz/AuthzProvider";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { readExplicitInstant } from "@/shared/lib/domain/temporal";

type SearchRequest = components["schemas"]["OpenSourceSearchRequest"];
type SearchResponse = components["schemas"]["OpenSourceSearchResponse"];
type Variant = components["schemas"]["OpenSourceSearchVariant"];

const defaultFamilies = [
  "academic",
  "web",
  "catalog",
  "legal",
] as const satisfies readonly Variant["families"][number][];
const families = [
  ...defaultFamilies,
  "media",
  "social",
] as const satisfies readonly Variant["families"][number][];
const formulations = [
  "primary",
  "synonym",
  "translation",
  "counterevidence",
] as const satisfies readonly NonNullable<Variant["formulation"]>[];
const prefix = "pages.evidence.sourceSearch";

function useSearchLabels() {
  const { t } = useI18n();
  return (key: string, values?: Parameters<typeof t>[1]) =>
    t(`${prefix}.${key}`, values);
}

function familySelectors(name: string, form: FormData) {
  const selected = form.getAll(name);
  return families.filter((family) => selected.includes(family));
}

function formValue(form: FormData, name: string) {
  const value = form.get(name);
  return typeof value === "string" ? value.trim() : "";
}

function safeSourceUrl(value: string | null | undefined) {
  if (!value) return null;
  try {
    const url = new URL(value);
    return (url.protocol === "https:" || url.protocol === "http:") &&
      !url.username &&
      !url.password
      ? url.href
      : null;
  } catch {
    return null;
  }
}

function FamilyFields({ name }: { name: string }) {
  const t = useSearchLabels();
  return (
    <fieldset className="flex flex-wrap gap-x-4 gap-y-2">
      <legend className="mb-2 text-sm font-medium">{t("families")}</legend>
      {families.map((family) => (
        <label key={family} className="flex items-center gap-2 text-sm">
          <Checkbox
            name={name}
            value={family}
            defaultChecked={defaultFamilies.some(
              (defaultFamily) => defaultFamily === family,
            )}
          />
          {t(`family.${family}`)}
        </label>
      ))}
    </fieldset>
  );
}

function SourceSearchReport({ result }: { result: SearchResponse }) {
  const t = useSearchLabels();
  const { t: translate } = useI18n();
  const { report, artifact_ref: artifact } = result;
  const unknown = translate("common.unknown");
  const reportObservedAt = readExplicitInstant(report.observed_at);
  return (
    <div className="space-y-3">
      <p role="status" className="font-medium">
        {t(`coverage.${report.coverage}`, { count: report.attempts.length })}
      </p>
      <ul className="space-y-3">
        {report.attempts.map((attempt, index) => {
          const observedAt = readExplicitInstant(attempt.observed_at);
          return (
            <li
              key={index}
              className="border-line space-y-2 rounded-md border p-3"
            >
              <p className="text-muted text-xs">
                {t("attemptObservedAt")}:{" "}
                <time
                  aria-label={`${t("attemptObservedAt")}: ${observedAt ?? unknown}`}
                  dateTime={observedAt ?? undefined}
                >
                  {observedAt ?? unknown}
                </time>
              </p>
              <div className="flex flex-wrap gap-2">
                <Badge kind="outline">{t(`role.${attempt.role}`)}</Badge>
                <Badge kind="neutral">{t(`state.${attempt.state}`)}</Badge>
              </div>
              <p className="text-muted text-sm">
                {[
                  attempt.route,
                  attempt.locale,
                  attempt.formulation
                    ? t(`formulation.${attempt.formulation}`)
                    : null,
                  attempt.jurisdiction,
                  attempt.date_start
                    ? `${t("dateStart")}: ${attempt.date_start}`
                    : null,
                  attempt.date_end
                    ? `${t("dateEnd")}: ${attempt.date_end}`
                    : null,
                ]
                  .filter(Boolean)
                  .join(" · ")}
              </p>
              {attempt.released_query && (
                <p className="text-sm break-words">{attempt.released_query}</p>
              )}
              <p className="text-muted text-sm">
                {attempt.returned_count == null
                  ? t("countUnobserved")
                  : t("countObserved", {
                      count: attempt.returned_count,
                      limit: attempt.search_limit,
                    })}
                {" · "}
                {attempt.reason}
              </p>
              {!!attempt.candidates?.length && (
                <ul className="space-y-2">
                  {attempt.candidates.map((candidate) => {
                    const href = safeSourceUrl(candidate.url);
                    return (
                      <li key={candidate.source_id} className="break-words">
                        {href ? (
                          <a
                            href={href}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="text-accent underline"
                          >
                            {candidate.title}
                          </a>
                        ) : (
                          <span>{candidate.title}</span>
                        )}
                        <p className="text-muted text-xs">
                          {[
                            candidate.edition_id,
                            candidate.citation,
                            candidate.observed_date
                              ? `${t("sourceDate")}: ${candidate.observed_date}`
                              : null,
                            candidate.reason,
                          ]
                            .filter(Boolean)
                            .join(" · ")}
                        </p>
                      </li>
                    );
                  })}
                </ul>
              )}
            </li>
          );
        })}
      </ul>
      <details className="text-muted text-xs break-all">
        <summary>{t("report")}</summary>
        <p>
          {t("reportObservedAt")}:{" "}
          <time
            aria-label={`${t("reportObservedAt")}: ${reportObservedAt ?? unknown}`}
            dateTime={reportObservedAt ?? undefined}
          >
            {reportObservedAt ?? unknown}
          </time>
        </p>
        <p>{report.schema_version}</p>
        <p>{artifact.artifact_id}</p>
        {artifact.manifest_profile_sha256 && (
          <p>{artifact.manifest_profile_sha256}</p>
        )}
      </details>
    </div>
  );
}

function SourceSearchForm() {
  const t = useSearchLabels();
  const { locale } = useI18n();
  const titleId = useId();
  const nextVariant = useRef(0);
  const activeRequest = useRef<AbortController | null>(null);
  const [variantIds, setVariantIds] = useState<number[]>([]);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<SearchResponse | null>(null);
  useEffect(() => () => activeRequest.current?.abort(), []);

  async function submit(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault();
    if (activeRequest.current) return;
    const form = new FormData(event.currentTarget);
    const selectedFamilies = familySelectors("family", form);
    const language = formValue(form, "locale");
    const variants = variantIds.map(
      (id): Variant => ({
        query: formValue(form, `query-${id}`),
        locale: formValue(form, `locale-${id}`),
        formulation:
          formulations.find(
            (kind) => kind === formValue(form, `formulation-${id}`),
          ) ?? "primary",
        families: familySelectors(`family-${id}`, form),
      }),
    );
    const scope = formValue(form, "jurisdiction").toUpperCase();
    const start = formValue(form, "start");
    const end = formValue(form, "end");
    const question = formValue(form, "question");
    const added = formValue(form, "sourceIds")
      .split(",")
      .map((value) => value.trim())
      .filter(Boolean);
    const missing = formValue(form, "missingVariables")
      .split(",")
      .map((value) => value.trim())
      .filter(Boolean);
    const routes = variants.flatMap(
      ({ locale, query, formulation, families }) =>
        families.map((family) =>
          JSON.stringify([query, locale, formulation, family]),
        ),
    );
    setResult(null);
    setError(null);
    if (
      !question ||
      (!variants.length && !selectedFamilies.length) ||
      variants.some((variant) => !variant.query || !variant.families.length) ||
      routes.length > 16 ||
      new Set(routes).size !== routes.length ||
      (start && end && end < start) ||
      added.length > 8 ||
      missing.length > 12 ||
      [...added, ...missing].some(
        (id) => !/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(id),
      ) ||
      new Set(added).size !== added.length
    ) {
      setError("invalidRequest");
      return;
    }
    const body: SearchRequest = {
      question,
      locale: language,
      families: selectedFamilies.length
        ? selectedFamilies
        : [...defaultFamilies],
      variants,
      jurisdiction: scope || null,
      date_start: start || null,
      date_end: end || null,
      added_source_ids: added,
      missing_variables: missing,
    };
    const controller = new AbortController();
    const requireCurrentSession = captureAuthSessionGuard();
    activeRequest.current = controller;
    setPending(true);
    try {
      const { data, response } = await runtimeApiClient.POST(
        "/api/v1/evidence/source-search",
        {
          body,
          cache: "no-store",
          signal: controller.signal,
        },
      );
      requireCurrentSession();
      if (controller.signal.aborted) return;
      if (response.ok && data) setResult(data);
      else setError(response.status === 404 ? "unavailable" : "requestError");
    } catch {
      if (!controller.signal.aborted) setError("requestError");
    } finally {
      activeRequest.current = null;
      if (!controller.signal.aborted) setPending(false);
    }
  }

  return (
    <Card className="space-y-4 p-4">
      <section aria-labelledby={titleId} className="space-y-4">
        <h2 id={titleId} className="text-lg font-semibold">
          {t("title")}
        </h2>
        <form onSubmit={submit} className="space-y-4">
          <label className="grid gap-1 text-sm">
            {t("question")}
            <Textarea name="question" maxLength={4000} rows={2} required />
          </label>
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <label className="grid gap-1 text-sm">
              {t("language")}
              <Input
                name="locale"
                defaultValue={locale}
                pattern="[a-z]{2,3}(-[A-Z]{2})?"
                required
              />
            </label>
            <label className="grid gap-1 text-sm">
              {t("jurisdiction")}
              <Input name="jurisdiction" maxLength={2} pattern="[A-Za-z]{2}" />
            </label>
            <label className="grid gap-1 text-sm">
              {t("dateStart")}
              <Input name="start" type="date" />
            </label>
            <label className="grid gap-1 text-sm">
              {t("dateEnd")}
              <Input name="end" type="date" />
            </label>
          </div>
          {variantIds.length === 0 && <FamilyFields name="family" />}
          <details className="border-line rounded-md border p-3">
            <summary className="cursor-pointer font-medium">
              {t("options")}
            </summary>
            <div className="mt-3 space-y-3">
              <p className="text-muted text-sm">{t("scopeNote")}</p>
              <label className="grid gap-1 text-sm">
                {t("missingVariables")}
                <Input name="missingVariables" maxLength={1550} />
              </label>
              <label className="grid gap-1 text-sm">
                {t("sourceIds")}
                <Input name="sourceIds" maxLength={1030} />
              </label>
              {variantIds.map((id, index) => (
                <fieldset
                  key={id}
                  className="border-line space-y-3 rounded-md border p-3"
                >
                  <legend className="px-1 text-sm font-medium">
                    {t("variant", { number: index + 1 })}
                  </legend>
                  <label className="grid gap-1 text-sm">
                    {t("query")}
                    <Input name={`query-${id}`} maxLength={240} required />
                  </label>
                  <div className="grid gap-3 sm:grid-cols-2">
                    <label className="grid gap-1 text-sm">
                      {t("language")}
                      <Input
                        name={`locale-${id}`}
                        defaultValue={locale}
                        pattern="[a-z]{2,3}(-[A-Z]{2})?"
                        required
                      />
                    </label>
                    <label className="grid gap-1 text-sm">
                      {t("formulation.label")}
                      <Select name={`formulation-${id}`}>
                        {formulations.map((kind) => (
                          <option key={kind} value={kind}>
                            {t(`formulation.${kind}`)}
                          </option>
                        ))}
                      </Select>
                    </label>
                  </div>
                  <FamilyFields name={`family-${id}`} />
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    onClick={() =>
                      setVariantIds((ids) =>
                        ids.filter((value) => value !== id),
                      )
                    }
                  >
                    {t("removeVariant")}
                  </Button>
                </fieldset>
              ))}
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={variantIds.length >= 8}
                onClick={() => {
                  const id = nextVariant.current++;
                  setVariantIds((ids) => [...ids, id]);
                }}
              >
                {t("addVariant")}
              </Button>
            </div>
          </details>
          <Button type="submit" disabled={pending}>
            {t(pending ? "pending" : "search")}
          </Button>
        </form>
        {error && (
          <p role="alert" className="text-danger text-sm">
            {t(error)}
          </p>
        )}
        {result && <SourceSearchReport result={result} />}
      </section>
    </Card>
  );
}

export function OpenSourceSearchPanel() {
  const { can, sessionGeneration, status, user } = useAuthz();
  if (status !== "ready" || !user || !can("evidence.discover")) return null;
  return (
    <SourceSearchForm
      key={JSON.stringify([sessionGeneration, user.tenant_id, user.user_id])}
    />
  );
}
