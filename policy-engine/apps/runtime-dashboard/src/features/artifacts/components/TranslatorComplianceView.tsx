import { Badge, Card } from "@polisyos/atlas-ui";

import { useI18n } from "@/shared/i18n/LocaleProvider";
import { AuthoredText } from "@/shared/ui/authored-text";

type TranslatorComplianceViewProps = { payload: unknown };
type RecordValue = Record<string, unknown>;

const TEXT_FIELDS = [
  "title",
  "audience",
  "executive_summary",
  "readiness_level",
  "surfaced_assumptions",
  "uncertainty_highlights",
  "subgroup_harms",
  "hard_constraint_notes",
  "tradeoffs",
  "risks",
  "recommended_actions",
] as const;

type TextField = (typeof TEXT_FIELDS)[number];
type BriefEntry = {
  field: TextField;
  itemIndex: number | null;
  text: string;
};

type ParsedFinding = {
  code: string;
  message: string;
  severity: string;
  candidateFields: TextField[];
  candidateItemIndex: number | null;
  metadata: RecordValue;
};

type ParsedReport = {
  raw: RecordValue;
  reports: Array<[string, unknown]>;
  outcome: "candidate" | "blocked";
  brief: RecordValue;
  entries: BriefEntry[];
  sections: Array<{
    field: TextField;
    itemIndex: number | null;
    disposition: "candidate" | "conflicted";
    findingCodes: string[];
    text: string;
  }>;
  bases: RecordValue[];
  findings: ParsedFinding[];
  sourceRefs: Array<[string, RecordValue]>;
};

const isRecord = (value: unknown): value is RecordValue =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const isString = (value: unknown): value is string => typeof value === "string";
// Canonical JSON omits optional null fields. Never default the report's
// authority, disposition, ownership or outcome.
const isNullableString = (value: unknown): value is string | null | undefined =>
  value === undefined || value === null || isString(value);
const isStringArray = (value: unknown): value is string[] =>
  Array.isArray(value) && value.every(isString);
const isTextField = (value: unknown): value is TextField =>
  isString(value) && TEXT_FIELDS.some((field) => field === value);

function collectBriefEntries(brief: RecordValue): BriefEntry[] | null {
  const scalarFields = [
    "title",
    "audience",
    "executive_summary",
    "readiness_level",
  ] as const;
  if (!scalarFields.every((field) => isString(brief[field]))) return null;
  const listFields = [
    "surfaced_assumptions",
    "uncertainty_highlights",
    "subgroup_harms",
    "hard_constraint_notes",
  ] as const;
  if (!listFields.every((field) => isStringArray(brief[field]))) return null;
  if (!Array.isArray(brief.tradeoffs) || !brief.tradeoffs.every(isRecord)) {
    return null;
  }
  if (!Array.isArray(brief.risks) || !brief.risks.every(isRecord)) return null;
  if (
    !Array.isArray(brief.recommended_actions) ||
    !brief.recommended_actions.every(isRecord)
  ) {
    return null;
  }

  const entries: BriefEntry[] = [];
  for (const field of scalarFields) {
    const text = brief[field];
    if (isString(text) && text.trim())
      entries.push({ field, itemIndex: null, text });
  }
  for (const field of listFields) {
    const values = brief[field];
    if (!isStringArray(values)) return null;
    values.forEach((text, itemIndex) => {
      if (text.trim()) entries.push({ field, itemIndex, text });
    });
  }

  for (const [itemIndex, row] of brief.tradeoffs.entries()) {
    if (!isString(row.axis) || !isString(row.rationale)) return null;
    entries.push({
      field: "tradeoffs",
      itemIndex,
      text: row.axis + ". " + row.rationale,
    });
  }
  for (const [itemIndex, row] of brief.risks.entries()) {
    if (!isString(row.title) || !isString(row.description)) return null;
    if (!isStringArray(row.impacted_groups)) return null;
    entries.push({
      field: "risks",
      itemIndex,
      text:
        row.title +
        ". " +
        row.description +
        ". " +
        row.impacted_groups.join(" "),
    });
  }
  for (const [itemIndex, row] of brief.recommended_actions.entries()) {
    if (!isString(row.title) || !isString(row.description)) return null;
    entries.push({
      field: "recommended_actions",
      itemIndex,
      text: row.title + ". " + row.description,
    });
  }
  return entries;
}

function parseReport(payload: unknown): ParsedReport | null {
  if (!isRecord(payload)) return null;
  if (
    payload.schema_version !== "1.0" ||
    payload.authority_purpose !== "translator_compliance_diagnostic_only" ||
    payload.promotion_effect !== "none" ||
    payload.publication_status !== "not_published" ||
    (payload.outcome !== "candidate" && payload.outcome !== "blocked") ||
    typeof payload.compliance_passed !== "boolean" ||
    payload.compliance_passed !== (payload.outcome === "candidate") ||
    !isString(payload.run_id) ||
    !isString(payload.candidate_id) ||
    !isString(payload.candidate_hash) ||
    !payload.candidate_hash ||
    !isString(payload.candidate_audience) ||
    !isRecord(payload.candidate_brief) ||
    !Array.isArray(payload.claim_basis) ||
    !payload.claim_basis.every(isRecord) ||
    !Array.isArray(payload.findings) ||
    !payload.findings.every(isRecord) ||
    !Array.isArray(payload.candidate_sections) ||
    !isRecord(payload.source_refs)
  ) {
    return null;
  }

  const reports: ParsedReport["reports"] = [];
  const candidate = payload.candidate;
  const constraints = payload.constraint_report;
  const groups = payload.subgroup_report;
  const uncertainty = payload.uncertainty_report;
  const frontier = payload.frontier_report ?? null;
  if (
    !isRecord(candidate) ||
    candidate.candidate_id !== payload.candidate_id ||
    !Array.isArray(candidate.fallback_variants) ||
    !candidate.fallback_variants.every(isRecord) ||
    !isRecord(constraints) ||
    constraints.candidate_id !== payload.candidate_id ||
    !Array.isArray(constraints.constraints) ||
    !constraints.constraints.every(isRecord) ||
    !isRecord(groups) ||
    groups.candidate_id !== payload.candidate_id ||
    !Array.isArray(groups.harmed_subgroups) ||
    !groups.harmed_subgroups.every(isRecord) ||
    !Array.isArray(groups.benefiting_subgroups) ||
    !groups.benefiting_subgroups.every(isRecord) ||
    !isRecord(uncertainty) ||
    uncertainty.candidate_id !== payload.candidate_id ||
    !isRecord(uncertainty.uncertainties)
  )
    return null;

  let candidates: RecordValue[] | null = null;
  let feasible: RecordValue[] | null = null;
  if (frontier !== null) {
    if (!isRecord(frontier)) return null;
    const optionRows = (entries: unknown) => {
      if (!Array.isArray(entries) || !entries.every(isRecord)) return null;
      if (
        !entries.every(
          (row) =>
            isString(row.candidate_hash) &&
            isNullableString(row.candidate_id) &&
            isRecord(row.primary_objectives) &&
            isRecord(row.constraint_statuses) &&
            isNullableString(row.readiness_level),
        )
      )
        return null;
      return entries.map((row) => ({
        candidate_id: row.candidate_id ?? row.candidate_hash,
        primary_objectives: row.primary_objectives,
        constraint_statuses: row.constraint_statuses,
        readiness_level: row.readiness_level ?? null,
      }));
    };
    candidates = optionRows(frontier.candidate_frontier);
    feasible = optionRows(frontier.global_frontier);
    if (candidates === null || feasible === null) return null;
  }

  reports.push(
    ["variant", candidate.candidate_id],
    [
      "fallbackVariants",
      candidate.fallback_variants.map((row) => row.variant_id),
    ],
    ["frontier", candidates],
    ["feasibleFrontier", feasible],
    ["constraints", constraints.constraints],
    ["harmed", groups.harmed_subgroups],
    ["benefiting", groups.benefiting_subgroups],
    ["uncertainties", uncertainty.uncertainties],
  );

  const brief = payload.candidate_brief;
  if (
    brief.audience !== payload.candidate_audience ||
    !isRecord(brief.metadata)
  ) {
    return null;
  }
  const entries = collectBriefEntries(brief);
  if (!entries) return null;

  const rawFindings = payload.findings;
  for (const finding of rawFindings) {
    if (
      !isString(finding.code) ||
      !isString(finding.message) ||
      !isString(finding.severity) ||
      !isStringArray(finding.candidate_fields) ||
      !finding.candidate_fields.every(isTextField) ||
      (finding.candidate_item_index !== undefined &&
        finding.candidate_item_index !== null &&
        (!Number.isInteger(finding.candidate_item_index) ||
          (finding.candidate_item_index as number) < 0)) ||
      !isRecord(finding.metadata)
    ) {
      return null;
    }
  }

  if (payload.compliance_passed !== (rawFindings.length === 0)) return null;

  const entryByKey = new Map(
    entries.map((entry) => [
      entry.field + ":" + String(entry.itemIndex),
      entry,
    ]),
  );
  const seenSections = new Set<string>();
  const sections: ParsedReport["sections"] = [];
  for (const section of payload.candidate_sections) {
    if (!isRecord(section) || !isTextField(section.field)) return null;
    const itemIndex = section.item_index ?? null;
    if (itemIndex !== null && typeof itemIndex !== "number") return null;
    if (
      typeof itemIndex === "number" &&
      (!Number.isInteger(itemIndex) || itemIndex < 0)
    ) {
      return null;
    }
    if (
      section.disposition !== "candidate" &&
      section.disposition !== "conflicted"
    ) {
      return null;
    }
    if (
      !isStringArray(section.finding_codes) ||
      !isNullableString(section.candidate_text)
    ) {
      return null;
    }
    const key = section.field + ":" + String(itemIndex);
    const entry = entryByKey.get(key);
    if (!entry || seenSections.has(key)) return null;
    seenSections.add(key);

    const expectedCodes = new Set(
      rawFindings
        .filter(
          (finding) =>
            Array.isArray(finding.candidate_fields) &&
            finding.candidate_fields.includes(section.field) &&
            (finding.candidate_item_index ?? null) === itemIndex,
        )
        .map((finding) => finding.code),
    );
    if (
      section.finding_codes.length !== expectedCodes.size ||
      new Set(section.finding_codes).size !== expectedCodes.size ||
      !section.finding_codes.every((code) => expectedCodes.has(code))
    )
      return null;
    if (section.disposition === "conflicted") {
      if (
        section.finding_codes.length === 0 ||
        section.candidate_text !== entry.text
      ) {
        return null;
      }
    } else if (
      section.finding_codes.length !== 0 ||
      (section.candidate_text ?? null) !== null
    ) {
      return null;
    }
    sections.push({
      field: section.field,
      itemIndex,
      disposition: section.disposition,
      findingCodes: section.finding_codes,
      text: entry.text,
    });
  }
  if (seenSections.size !== entries.length) return null;

  for (const basis of payload.claim_basis) {
    if (
      ![
        "objective",
        "constraint",
        "subgroup_impact",
        "uncertainty",
        "assumption",
        "human_review",
      ].includes(String(basis.kind)) ||
      !isString(basis.source_field) ||
      !isString(basis.source_schema_version) ||
      !isNullableString(basis.source) ||
      !isString(basis.subject) ||
      !isNullableString(basis.direction) ||
      !isNullableString(basis.status) ||
      !(
        basis.observed_value === undefined ||
        basis.observed_value === null ||
        isString(basis.observed_value) ||
        typeof basis.observed_value === "boolean" ||
        (typeof basis.observed_value === "number" &&
          Number.isFinite(basis.observed_value))
      ) ||
      !(
        basis.threshold === undefined ||
        basis.threshold === null ||
        typeof basis.threshold === "number"
      ) ||
      !isNullableString(basis.group) ||
      !isNullableString(basis.unit) ||
      !isNullableString(basis.time_scope) ||
      !isNullableString(basis.modality) ||
      !isStringArray(basis.unresolved_dimensions) ||
      !isString(basis.limitation)
    ) {
      return null;
    }
  }

  const findings: ParsedFinding[] = rawFindings.map((finding) => ({
    code: finding.code as string,
    message: finding.message as string,
    severity: finding.severity as string,
    candidateFields: finding.candidate_fields as TextField[],
    candidateItemIndex: (finding.candidate_item_index ?? null) as number | null,
    metadata: finding.metadata as RecordValue,
  }));

  const sourceRefs: Array<[string, RecordValue]> = [];
  for (const [role, reference] of Object.entries(payload.source_refs)) {
    if (
      !isString(role) ||
      !isRecord(reference) ||
      !isString(reference.artifact_id) ||
      !isString(reference.kind) ||
      !isString(reference.media_type) ||
      !(
        reference.manifest_profile_sha256 === undefined ||
        isNullableString(reference.manifest_profile_sha256)
      )
    ) {
      return null;
    }
    sourceRefs.push([role, reference]);
  }

  return {
    raw: payload,
    reports,
    outcome: payload.outcome,
    brief,
    entries,
    sections,
    bases: payload.claim_basis,
    findings,
    sourceRefs,
  };
}

function showValue(
  value: unknown,
  notReported: string,
  noneReported?: string,
): string {
  if (value === null || value === undefined) return notReported;
  if (typeof value === "string") return value;
  if (typeof value === "boolean" || typeof value === "number") {
    return String(value);
  }
  if (Array.isArray(value)) {
    return value.length ? value.join(", ") : (noneReported ?? "[]");
  }
  return JSON.stringify(value);
}

function fieldTranslationKey(field: TextField): string {
  return "pages.artifacts.translationCheck.fields." + field;
}

const CONSTRAINT_STATUS_KEYS = {
  feasible: "feasible",
  near_binding: "near_binding",
  violated: "violated",
  not_assessed: "not_assessed",
} as const;

export default function TranslatorComplianceView({
  payload,
}: TranslatorComplianceViewProps) {
  const { t } = useI18n();
  const report = parseReport(payload);
  const basePath = "pages.artifacts.translationCheck";

  if (!report) {
    return (
      <Card className="space-y-2" data-testid="translator-compliance-invalid">
        <h3 className="text-base font-semibold">{t(basePath + ".title")}</h3>
        <p className="text-muted text-sm">{t(basePath + ".invalidSummary")}</p>
      </Card>
    );
  }

  const raw = report.raw;
  const constraintStatus = (status: unknown) => {
    const knownKey =
      typeof status === "string" &&
      Object.hasOwn(CONSTRAINT_STATUS_KEYS, status)
        ? CONSTRAINT_STATUS_KEYS[status as keyof typeof CONSTRAINT_STATUS_KEYS]
        : null;
    const key =
      status === null || status === undefined || status === ""
        ? "unknown"
        : (knownKey ?? "unrecognized");
    return (
      <span data-constraint-status={key}>
        {t(basePath + ".constraintStatus." + key)}
        {typeof status === "string" && status ? (
          <>
            {" "}
            <code>{status}</code>
          </>
        ) : null}
      </span>
    );
  };
  const basisFields = [
    ["kind", "kind"],
    ["source_field", "sourceField"],
    ["source_schema_version", "sourceSchemaVersion"],
    ["source", "source"],
    ["subject", "subject"],
    ["direction", "direction"],
    ["status", "status"],
    ["observed_value", "observedValue"],
    ["threshold", "threshold"],
    ["group", "group"],
    ["unit", "unit"],
    ["time_scope", "timeScope"],
    ["modality", "modality"],
    ["unresolved_dimensions", "unresolvedDimensions"],
    ["limitation", "limitation"],
  ] as const;

  return (
    <Card
      className="space-y-5"
      data-outcome={report.outcome}
      data-testid="translator-compliance-view"
    >
      <header className="space-y-2">
        <div className="flex flex-wrap items-center gap-2">
          <h3 className="text-base font-semibold">{t(basePath + ".title")}</h3>
          <Badge kind="warn">{t(basePath + ".candidateOnly")}</Badge>
          {report.outcome === "blocked" ? (
            <Badge kind="fail">{t(basePath + ".blocked")}</Badge>
          ) : null}
        </div>
        <p className="text-muted text-sm">{t(basePath + ".scopeNotice")}</p>
        <p className="text-sm">{t(basePath + ".basisDisclaimer")}</p>
      </header>

      <section aria-label={t(basePath + ".metadata")} className="space-y-2">
        <h4 className="font-medium">{t(basePath + ".metadata")}</h4>
        <dl className="grid gap-2 text-sm sm:grid-cols-2">
          {(
            [
              ["runId", raw.run_id],
              ["candidateId", raw.candidate_id],
              ["candidateHash", raw.candidate_hash],
              ["audience", raw.candidate_audience],
              ["reportedStatus", String(raw.compliance_passed)],
              ["authorityPurpose", raw.authority_purpose],
              ["promotionEffect", raw.promotion_effect],
              ["publicationStatus", raw.publication_status],
            ] as const
          ).map(([label, value]) => (
            <div key={label}>
              <dt className="text-muted">{t(basePath + "." + label)}</dt>
              <dd className="break-words">
                {showValue(value, t(basePath + ".notReported"))}
              </dd>
            </div>
          ))}
        </dl>
      </section>

      <section
        className="space-y-3"
        data-testid="translator-structured-reports"
      >
        <h4 className="font-medium">{t(basePath + ".structuredReports")}</h4>
        <dl className="grid gap-2">
          {report.reports.map(([key, value]) => (
            <div key={key} className="grid gap-1 sm:grid-cols-[1fr_2fr]">
              <dt className="text-muted">{t(basePath + "." + key)}</dt>
              <dd className="break-words">
                {Array.isArray(value) && value.length ? (
                  <ul>
                    {value.map((row, index) => (
                      <li key={index}>
                        {key === "constraints" && isRecord(row) ? (
                          <div className="space-y-1">
                            {constraintStatus(row.status)}
                            <code className="block break-words">
                              {showValue(row, t(basePath + ".notReported"))}
                            </code>
                          </div>
                        ) : (
                          showValue(row, t(basePath + ".notReported"))
                        )}
                      </li>
                    ))}
                  </ul>
                ) : (
                  showValue(
                    value,
                    t(basePath + ".notReported"),
                    t(basePath + ".noneReported"),
                  )
                )}
              </dd>
            </div>
          ))}
        </dl>
      </section>

      <section
        className="space-y-3"
        data-testid="translator-candidate-sections"
      >
        <h4 className="font-medium">{t(basePath + ".sections")}</h4>
        {report.sections.length === 0 ? (
          <p className="text-muted text-sm">{t(basePath + ".noSections")}</p>
        ) : (
          <ol className="space-y-3">
            {report.sections.map((section, index) => {
              const withheld = section.disposition === "conflicted";
              const messages = report.findings
                .filter(
                  (finding) =>
                    section.findingCodes.includes(finding.code) &&
                    finding.candidateFields.includes(section.field) &&
                    finding.candidateItemIndex === section.itemIndex,
                )
                .map((finding) => finding.message);
              return (
                <li
                  className="border-line rounded-lg border p-3"
                  data-disposition={withheld ? "withheld" : "candidate"}
                  data-testid={"translator-section-" + String(index)}
                  key={section.field + ":" + String(section.itemIndex)}
                >
                  <div className="flex flex-wrap items-center gap-2 text-sm">
                    <span className="font-medium">
                      {t(fieldTranslationKey(section.field))}
                    </span>
                    {section.itemIndex !== null ? (
                      <span className="text-muted">
                        {t(basePath + ".item")}: {section.itemIndex}
                      </span>
                    ) : null}
                    <Badge kind={withheld ? "fail" : "warn"}>
                      {t(
                        basePath + (withheld ? ".withheld" : ".candidateText"),
                      )}
                    </Badge>
                  </div>
                  {withheld ? (
                    <aside
                      className="border-line mt-3 space-y-2 rounded-md border p-3"
                      role="note"
                    >
                      <p className="font-medium">
                        {t(basePath + ".withheldText")}
                      </p>
                      <AuthoredText
                        as="blockquote"
                        author={null}
                        className="text-sm"
                        data-testid="withheld-candidate-text"
                      >
                        {section.text}
                      </AuthoredText>
                      <div>
                        <p className="text-muted text-sm">
                          {t(basePath + ".conflictReason")}
                        </p>
                        <ul className="list-disc pl-5 text-sm">
                          {messages.map((message, reasonIndex) => (
                            <li
                              key={
                                section.findingCodes[reasonIndex] +
                                ":" +
                                String(reasonIndex)
                              }
                            >
                              {message}
                            </li>
                          ))}
                        </ul>
                      </div>
                    </aside>
                  ) : (
                    <AuthoredText
                      as="p"
                      author={null}
                      className="mt-2 text-sm"
                      data-testid="candidate-text"
                    >
                      {section.text}
                    </AuthoredText>
                  )}
                </li>
              );
            })}
          </ol>
        )}
      </section>

      <section className="space-y-3" data-testid="translator-claim-basis">
        <h4 className="font-medium">{t(basePath + ".claimBasis")}</h4>
        {report.bases.length === 0 ? (
          <p className="text-muted text-sm">{t(basePath + ".noBasis")}</p>
        ) : (
          <ol className="space-y-3">
            {report.bases.map((basis, index) => (
              <li className="border-line rounded-lg border p-3" key={index}>
                <dl className="grid gap-2 text-sm sm:grid-cols-2">
                  {basisFields.map(([field, label]) => (
                    <div key={field}>
                      <dt className="text-muted">
                        {t(basePath + "." + label)}
                      </dt>
                      <dd className="break-words">
                        {basis.kind === "constraint" && field === "status"
                          ? constraintStatus(basis.status)
                          : showValue(
                              basis[field],
                              t(basePath + ".notReported"),
                              t(basePath + ".noneReported"),
                            )}
                      </dd>
                    </div>
                  ))}
                </dl>
              </li>
            ))}
          </ol>
        )}
      </section>

      <section className="space-y-3" data-testid="translator-findings">
        <h4 className="font-medium">{t(basePath + ".findings")}</h4>
        {report.findings.length === 0 ? (
          <p className="text-muted text-sm">{t(basePath + ".noFindings")}</p>
        ) : (
          <ol className="space-y-3">
            {report.findings.map((finding, index) => (
              <li className="border-line rounded-lg border p-3" key={index}>
                <dl className="grid gap-2 text-sm sm:grid-cols-2">
                  <div>
                    <dt className="text-muted">{t(basePath + ".code")}</dt>
                    <dd className="break-words">
                      {showValue(finding.code, "")}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-muted">{t(basePath + ".severity")}</dt>
                    <dd className="break-words">
                      {showValue(finding.severity, "")}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-muted">
                      {t(basePath + ".affectedFields")}
                    </dt>
                    <dd className="break-words">
                      {finding.candidateFields
                        .map((field) => t(fieldTranslationKey(field)))
                        .join(", ")}
                      {finding.candidateItemIndex === null
                        ? ""
                        : " · " +
                          t(basePath + ".item") +
                          ": " +
                          String(finding.candidateItemIndex)}
                    </dd>
                  </div>
                  <div className="sm:col-span-2">
                    <dt className="text-muted">
                      {t(basePath + ".conflictReason")}
                    </dt>
                    <dd className="break-words whitespace-pre-wrap">
                      {showValue(finding.message, "")}
                    </dd>
                  </div>
                </dl>
                <details className="mt-2">
                  <summary className="cursor-pointer text-sm">
                    {t(basePath + ".findingMetadata")}
                  </summary>
                  <pre className="mt-2 overflow-auto text-xs break-words whitespace-pre-wrap">
                    {JSON.stringify(finding.metadata, null, 2)}
                  </pre>
                </details>
              </li>
            ))}
          </ol>
        )}
      </section>

      <section className="space-y-3" data-testid="translator-source-refs">
        <h4 className="font-medium">{t(basePath + ".sourceRefs")}</h4>
        {report.sourceRefs.length === 0 ? (
          <p className="text-muted text-sm">{t(basePath + ".noSourceRefs")}</p>
        ) : (
          <ul className="space-y-3">
            {report.sourceRefs.map(([role, reference]) => (
              <li className="border-line rounded-lg border p-3" key={role}>
                <h5 className="font-medium">{role}</h5>
                <dl className="mt-2 grid gap-2 text-sm sm:grid-cols-2">
                  {(
                    [
                      ["referenceId", reference.artifact_id],
                      ["referenceKind", reference.kind],
                      ["referenceMediaType", reference.media_type],
                      ["referenceProfile", reference.manifest_profile_sha256],
                    ] as const
                  ).map(([label, value]) => (
                    <div key={label}>
                      <dt className="text-muted">
                        {t(basePath + "." + label)}
                      </dt>
                      <dd className="break-words">
                        {showValue(value, t(basePath + ".notReported"))}
                      </dd>
                    </div>
                  ))}
                </dl>
              </li>
            ))}
          </ul>
        )}
      </section>
    </Card>
  );
}
