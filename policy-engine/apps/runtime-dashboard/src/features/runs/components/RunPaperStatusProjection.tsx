import type { RunPaperStatusProjection as Projection } from "@/features/runs/domain/runPaperStatusProjection";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import {
  epochNonreceipt,
  TimeSemanticsLabel,
} from "@/shared/ui/temporal/TimeSemanticsLabel";

function displayFact(value: Projection["facts"][number]): string {
  if (value.shape === "object") return "object fields: " + String(value.value);
  if (value.shape === "array") return "array length: " + String(value.value);
  return JSON.stringify(value.value);
}

/** Show packet status facets and their exact source-reference fields. */
export function RunPaperStatusProjectionView({
  projection,
}: {
  projection: Projection;
}) {
  const { t } = useI18n();
  return (
    <section
      aria-labelledby="run-paper-status-projection-title"
      className="space-y-3"
      data-run-paper-status-projection="true"
      data-run-paper-projection-hash={projection.projectionHash}
      data-testid="run-paper-status-projection"
    >
      <header className="space-y-1">
        <h2
          className="text-xl font-semibold"
          id="run-paper-status-projection-title"
        >
          {t("pages.runs.report.paper.statusProjection")}
        </h2>
        <p className="text-muted text-sm">
          {t("pages.runs.report.paper.statusProjectionBoundary")}
        </p>
        <TimeSemanticsLabel
          className="mt-2"
          epochSemantics={epochNonreceipt()}
        />
      </header>
      <dl className="grid gap-2 font-mono text-xs sm:grid-cols-2">
        <div data-run-paper-status-identity="run_id">
          <dt>{t("pages.runs.report.paper.fields.run")}</dt>
          <dd className="break-all">{projection.runId}</dd>
        </div>
        <div data-run-paper-status-identity="packet_schema_version">
          <dt>{t("pages.runs.report.paper.fields.packetSchema")}</dt>
          <dd className="break-all">{projection.packetSchemaVersion}</dd>
        </div>
        <div data-run-paper-status-identity="projection_hash">
          <dt>{t("pages.runs.report.paper.fields.projectionHash")}</dt>
          <dd className="break-all">{projection.projectionHash}</dd>
        </div>
        <div data-run-paper-status-identity="projection_rule_version">
          <dt>{t("pages.runs.report.paper.fields.projectionRule")}</dt>
          <dd className="break-all">{projection.projectionRuleVersion}</dd>
        </div>
        <div data-run-paper-status-identity="intended_audiences">
          <dt>{t("pages.runs.report.paper.fields.intendedAudiences")}</dt>
          <dd>{projection.intendedAudiences.join(", ")}</dd>
        </div>
      </dl>
      <dl className="space-y-1 font-mono text-xs">
        {projection.facts.map((fact) => (
          <div
            className="grid gap-1 py-1 sm:grid-cols-[minmax(12rem,1fr)_2fr]"
            data-run-paper-status-fact="true"
            data-testid="run-paper-status-fact"
            data-run-paper-status-path={fact.path}
            data-run-paper-status-value={JSON.stringify(fact)}
            key={fact.path || "/"}
          >
            <dt className="break-all">{fact.path || "/"}</dt>
            <dd className="break-all">{displayFact(fact)}</dd>
          </div>
        ))}
      </dl>
    </section>
  );
}
