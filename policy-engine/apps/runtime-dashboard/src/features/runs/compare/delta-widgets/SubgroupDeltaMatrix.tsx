import { useI18n } from "@/shared/i18n/LocaleProvider";

// The comparison contract does not identify this breakdown. Neither a
// metric name nor its ranking score establishes its economic meaning.
export function SubgroupDeltaMatrix() {
  const { t } = useI18n();
  const title = t("pages.runs.policyDiff.subgroupTitle");
  return (
    <section
      aria-label={title}
      className="panel space-y-3 rounded-[var(--radius-panel)] p-4"
    >
      <h3 className="eyebrow">{title}</h3>
      <p className="text-muted text-sm">
        {t("pages.runs.policyDiff.subgroupSubtitle")}
      </p>
    </section>
  );
}
