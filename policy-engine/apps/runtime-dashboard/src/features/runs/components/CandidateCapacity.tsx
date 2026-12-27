import type {
  CandidateCapacityCase,
  CapacityTrajectory,
} from "@/features/runs/api/useRunPaper";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { formatNumber } from "@/shared/i18n/formatters/number";
import { AuthoredText } from "@/shared/ui/authored-text";

const limitLabels: Record<string, string> = {
  conditional_model_capacity:
    "pages.runs.report.paper.capacity.limitCodes.conditional_model_capacity",
  snapshot_derivation_not_established:
    "pages.runs.report.paper.capacity.limitCodes.snapshot_derivation_not_established",
  no_completion_forecast:
    "pages.runs.report.paper.capacity.limitCodes.no_completion_forecast",
  no_causal_effect:
    "pages.runs.report.paper.capacity.limitCodes.no_causal_effect",
  no_implementation_cost:
    "pages.runs.report.paper.capacity.limitCodes.no_implementation_cost",
  no_decision_or_publication_authority:
    "pages.runs.report.paper.capacity.limitCodes.no_decision_or_publication_authority",
};

const measurementBasisDescriptions: Record<
  CandidateCapacityCase["measurement_basis"]["mode"],
  string
> = {
  assumptions_only:
    "pages.runs.report.paper.capacity.measurementBasis.assumptionsOnly",
  author_assignment:
    "pages.runs.report.paper.capacity.measurementBasis.authorAssignment",
  declared_inputs_matched:
    "pages.runs.report.paper.capacity.measurementBasis.declaredInputsMatched",
};

function CapacityAlternative({
  outcomePath,
  protectedMinimum,
  selected,
  trajectory,
}: {
  outcomePath: CandidateCapacityCase["comparison"]["outcome_path"];
  protectedMinimum: number;
  selected: boolean;
  trajectory: CapacityTrajectory;
}) {
  const { locale, t } = useI18n();
  const number = (value: number) =>
    formatNumber(value, { maximumSignificantDigits: 17 }, locale);
  const [, finalProtectedValue] = [...trajectory.values].pop() ?? [];

  return (
    <section
      className="space-y-2"
      data-capacity-candidate={trajectory.candidate_id}
    >
      <h3 className="font-semibold">
        {t(
          selected
            ? "pages.runs.report.paper.capacity.selected"
            : "pages.runs.report.paper.capacity.alternative",
        )}
      </h3>
      <dl className="grid gap-2 sm:grid-cols-2">
        {Object.entries(trajectory.do).map(([variable, value]) => (
          <div key={variable}>
            <dt className="text-sm break-all">{variable}</dt>
            <dd className="font-mono text-sm">{number(value)}</dd>
          </div>
        ))}
      </dl>
      <div className="overflow-x-auto">
        <table className="w-full text-left text-sm">
          <thead>
            <tr>
              <th scope="col">
                {t("pages.runs.report.paper.capacity.period")}
              </th>
              <th scope="col">
                {t("pages.runs.report.paper.capacity.overall")}
              </th>
              <th scope="col">
                {t("pages.runs.report.paper.capacity.protected")}
              </th>
            </tr>
          </thead>
          <tbody>
            {outcomePath.map((point, index) => {
              const values = trajectory.values[index];
              return (
                <tr key={point.period}>
                  <th scope="row">{number(point.period)}</th>
                  <td>
                    <span className="break-all">{point.overall}</span>{" "}
                    <span className="font-mono">{number(values[0])}</span>
                  </td>
                  <td>
                    <span className="break-all">{point.protected}</span>{" "}
                    <span className="font-mono">{number(values[1])}</span>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {finalProtectedValue !== undefined ? (
        <p data-capacity-minimum-met={finalProtectedValue >= protectedMinimum}>
          {t(
            finalProtectedValue >= protectedMinimum
              ? "pages.runs.report.paper.capacity.minimumMet"
              : "pages.runs.report.paper.capacity.minimumMissed",
          )}
        </p>
      ) : null}
    </section>
  );
}

/** Display the candidate-only capacity projection and its measurement basis. */
export function CandidateCapacity({
  caseRecord,
}: {
  caseRecord: CandidateCapacityCase;
}) {
  const { locale, t } = useI18n();
  const comparison = caseRecord.comparison;
  const measurementBasis = caseRecord.measurement_basis;
  const number = (value: number) =>
    formatNumber(value, { maximumSignificantDigits: 17 }, locale);

  return (
    <section
      className="space-y-4"
      data-case-availability="candidate_capacity"
      data-run-paper-case="candidate_capacity"
      data-testid="candidate-capacity"
    >
      <header className="space-y-1">
        <h2 className="text-xl font-semibold">
          {t("pages.runs.report.paper.capacity.title")}
        </h2>
        <p>{t("pages.runs.report.paper.capacity.candidateOnly")}</p>
        <p>{t("pages.runs.report.paper.capacity.assumptions")}</p>
        <p>{t("pages.runs.report.paper.capacity.modelUnits")}</p>
      </header>
      <dl className="grid gap-2 sm:grid-cols-2">
        <div>
          <dt>{t("pages.runs.report.paper.capacity.worldScope")}</dt>
          <dd className="font-mono text-sm break-all">
            {comparison.world_scope}
          </dd>
        </div>
        <div>
          <dt>{t("pages.runs.report.paper.capacity.knownAt")}</dt>
          <dd className="font-mono text-sm">{comparison.known_at}</dd>
        </div>
        <div>
          <dt>{t("pages.runs.report.paper.capacity.minimum")}</dt>
          <dd className="font-mono text-sm">
            {formatNumber(
              comparison.protected_minimum,
              { maximumSignificantDigits: 17 },
              locale,
            )}
          </dd>
        </div>
        <div>
          <dt>{t("pages.runs.report.paper.capacity.revision")}</dt>
          <dd className="font-mono text-sm break-all">
            {caseRecord.framing_revision_ref.artifact_id}
          </dd>
        </div>
        <div>
          <dt>{t("pages.runs.report.paper.capacity.revisionProfile")}</dt>
          <dd className="font-mono text-sm break-all">
            {caseRecord.framing_revision_ref.manifest_profile_sha256}
          </dd>
        </div>
        <div>
          <dt>{t("pages.runs.report.paper.capacity.frameScope")}</dt>
          <dd className="font-mono text-sm break-all">
            {caseRecord.frame_scope_ref}
          </dd>
        </div>
        <div>
          <dt>{t("pages.runs.report.paper.capacity.source")}</dt>
          <dd className="font-mono text-sm break-all">
            {caseRecord.data_snapshot_ref.artifact_id}
          </dd>
        </div>
        <div>
          <dt>{t("pages.runs.report.paper.capacity.sourceProfile")}</dt>
          <dd className="font-mono text-sm break-all">
            {caseRecord.data_snapshot_ref.manifest_profile_sha256}
          </dd>
        </div>
      </dl>
      <section
        aria-labelledby="capacity-measurement-basis-heading"
        className="space-y-2"
        data-testid="capacity-measurement-basis"
      >
        <h3 className="font-semibold" id="capacity-measurement-basis-heading">
          {t("pages.runs.report.paper.capacity.measurementBasis.title")}
        </h3>
        <AuthoredText author={null} className="text-sm">
          {t(measurementBasisDescriptions[measurementBasis.mode])}
        </AuthoredText>
        <dl className="grid gap-2 sm:grid-cols-2">
          <div>
            <dt>
              {t(
                "pages.runs.report.paper.capacity.measurementBasis.replayedInputs",
              )}
            </dt>
            <dd className="font-mono text-sm">
              {number(measurementBasis.measured_input_count)}
            </dd>
          </div>
          <div>
            <dt>
              {t(
                "pages.runs.report.paper.capacity.measurementBasis.assumedInputs",
              )}
            </dt>
            <dd className="font-mono text-sm">
              {number(measurementBasis.assumed_input_count)}
            </dd>
          </div>
          <div>
            <dt>
              {t(
                "pages.runs.report.paper.capacity.measurementBasis.equationDerivation",
              )}
            </dt>
            <dd>
              {t(
                "pages.runs.report.paper.capacity.measurementBasis.notEstablished",
              )}
            </dd>
          </div>
          <div>
            <dt>
              {t(
                "pages.runs.report.paper.capacity.measurementBasis.sourceCurrentness",
              )}
            </dt>
            <dd>
              {t(
                "pages.runs.report.paper.capacity.measurementBasis.notEstablished",
              )}
            </dd>
          </div>
        </dl>
      </section>
      <CapacityAlternative
        outcomePath={comparison.outcome_path}
        protectedMinimum={comparison.protected_minimum}
        selected
        trajectory={comparison.selected}
      />
      {comparison.alternatives.map((alternative) => (
        <CapacityAlternative
          key={alternative.candidate_id}
          outcomePath={comparison.outcome_path}
          protectedMinimum={comparison.protected_minimum}
          selected={false}
          trajectory={alternative}
        />
      ))}
      <section>
        <h3 className="font-semibold">
          {t("pages.runs.report.paper.capacity.limits")}
        </h3>
        <ul className="list-disc space-y-1 pl-5">
          {comparison.limits.map((limit) => (
            <li key={limit}>
              {Object.hasOwn(limitLabels, limit)
                ? t(limitLabels[limit])
                : limit}
            </li>
          ))}
        </ul>
      </section>
      <p>{t("pages.runs.report.paper.capacity.nextStep")}</p>
    </section>
  );
}
