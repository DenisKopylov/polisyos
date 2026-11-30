import { useRunAuthorityValues } from "@/api/hooks/useRunAuthorityValues";
import { useI18n } from "@/shared/i18n/LocaleProvider";

export function ScientificDepthPanel({ runId }: { runId: string }) {
  const { t } = useI18n();
  const { values, stressScenarios, sensitivityDiagnostics } =
    useRunAuthorityValues(runId, "scientific");

  return (
    <section data-testid="scientific-depth-panel">
      <div aria-label={t("runStress.authorityValues")} role="group">
        <p>{t("common.unavailable")}</p>
        <ul data-testid="authority-refusal-list">
          {values.map((value) => (
            <li
              data-owner-surface={value.ownerSurface}
              data-refusal-code={value.refusalCode}
              data-state={value.state}
              data-testid="authority-refusal"
              data-value-id={value.valueId}
              key={value.valueId}
            >
              {value.detail}
            </li>
          ))}
        </ul>
      </div>

      {sensitivityDiagnostics.map((diagnostic) => (
        <section
          aria-label={t("runSensitivity.title")}
          className="border-line mt-4 space-y-4 rounded-lg border p-4"
          data-authority-purpose={diagnostic.authority_purpose}
          data-testid="run-sensitivity-diagnostic"
          key={diagnostic.result_ref.artifact_id}
        >
          <h3 className="font-semibold">{t("runSensitivity.title")}</h3>
          <p className="text-muted text-sm">
            {t("runSensitivity.candidateOnly")}
          </p>
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
            <dt>{t("runSensitivity.eValue")}</dt>
            <dd data-testid="run-sensitivity-e-value">{diagnostic.e_value}</dd>
            <dt>{t("runSensitivity.riskRatio")}</dt>
            <dd data-testid="run-sensitivity-risk-ratio">
              {diagnostic.risk_ratio}
            </dd>
            <dt>{t("runSensitivity.method")}</dt>
            <dd>
              <code className="break-all">{diagnostic.method_fqn}</code>
            </dd>
          </dl>
          <details className="text-sm">
            <summary>{t("runSensitivity.source")}</summary>
            <dl className="mt-2 space-y-1">
              <dt>{t("runSensitivity.result")}</dt>
              <dd className="grid gap-1 break-all">
                <code>{diagnostic.result_ref.artifact_id}</code>
                <code>{diagnostic.result_ref.manifest_profile_sha256}</code>
              </dd>
            </dl>
          </details>
        </section>
      ))}

      {stressScenarios.map((stress) => (
        <section
          aria-label={t("runStress.title")}
          className="border-line mt-4 space-y-4 rounded-lg border p-4"
          data-score-profile={stress.score_profile}
          data-testid="stress-scenario-diagnostics"
          key={stress.report_ref.artifact_id}
        >
          <h3 className="font-semibold">{t("runStress.title")}</h3>
          <p className="text-muted text-sm">{stress.score_reason}</p>
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
            <dt>{t("runStress.passFraction")}</dt>
            <dd data-testid="stress-scenario-pass-fraction">
              {stress.robustness_score}
            </dd>
            <dt>{t("runStress.passedCount")}</dt>
            <dd>{stress.passed_count}</dd>
            <dt>{t("runStress.evaluatedCount")}</dt>
            <dd>{stress.total_scenarios_evaluated}</dd>
            <dt>{t("runStress.metric")}</dt>
            <dd>{stress.scenario_evidence.metric_id}</dd>
            <dt>{t("runStress.direction")}</dt>
            <dd>{stress.scenario_evidence.direction}</dd>
            <dt>{t("runStress.threshold")}</dt>
            <dd
              className="flex items-baseline gap-1"
              data-testid="stress-scenario-threshold"
            >
              <span>{stress.scenario_evidence.threshold}</span>
              <span className="uppercase">{stress.scenario_evidence.unit}</span>
            </dd>
            <dt>{t("runStress.strategy")}</dt>
            <dd>{stress.scenario_evidence.strategy}</dd>
            <dt>{t("runStress.iterationLimit")}</dt>
            <dd>{stress.scenario_evidence.max_iterations}</dd>
            <dt>{t("runStress.stopOnFirstVulnerability")}</dt>
            <dd>{t("common.no")}</dd>
            {stress.seeds.map((seed) => (
              <div className="contents" key={seed}>
                <dt>{t("runStress.seed")}</dt>
                <dd>{seed}</dd>
              </div>
            ))}
            {stress.tailPercentiles.map((percentile) => (
              <div className="contents" key={percentile}>
                <dt>{t("runStress.tailPercentile")}</dt>
                <dd>{percentile}</dd>
              </div>
            ))}
          </dl>

          <div className="overflow-x-auto">
            <table className="w-full text-left text-sm">
              <caption className="text-left font-semibold">
                {t("runStress.parameterRanges")}
              </caption>
              <thead>
                <tr>
                  <th scope="col">{t("runStress.parameter")}</th>
                  <th scope="col">{t("runStress.unit")}</th>
                  <th scope="col">{t("runStress.lowerBound")}</th>
                  <th scope="col">{t("runStress.upperBound")}</th>
                </tr>
              </thead>
              <tbody>
                {stress.scenario_evidence.parameter_specs.map((parameter) => (
                  <tr key={parameter.name}>
                    <th scope="row">{parameter.name}</th>
                    <td>{parameter.unit}</td>
                    <td>{parameter.lower_bound}</td>
                    <td>{parameter.upper_bound}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <div className="overflow-x-auto">
            <table className="w-full text-left text-sm">
              <caption className="text-left font-semibold">
                {t("runStress.results")}
              </caption>
              <thead>
                <tr>
                  <th scope="col">{t("runStress.scenario")}</th>
                  {stress.scenario_evidence.parameter_specs.map((parameter) => (
                    <th scope="col" key={parameter.name}>
                      {parameter.name}
                    </th>
                  ))}
                  <th scope="col">{t("common.output")}</th>
                  <th scope="col">{t("runStress.status")}</th>
                  <th scope="col">{t("runStress.warning")}</th>
                </tr>
              </thead>
              <tbody>
                {stress.scenario_evidence.cases.map((scenario) => (
                  <tr
                    data-scenario-id={scenario.scenario_id}
                    data-source-artifact={scenario.source_ref.artifact_id}
                    data-source-profile={
                      scenario.source_ref.manifest_profile_sha256
                    }
                    data-testid="stress-scenario-row"
                    key={scenario.occurrence_index}
                  >
                    <th scope="row">{scenario.scenario_id}</th>
                    {stress.scenario_evidence.parameter_specs.map(
                      (parameter) => (
                        <td key={parameter.name}>
                          {scenario.parameter_values[parameter.name]}
                        </td>
                      ),
                    )}
                    <td>
                      <span className="inline-flex items-baseline gap-1">
                        <span>{scenario.objective_value}</span>
                        <span className="uppercase">
                          {stress.scenario_evidence.unit}
                        </span>
                      </span>
                    </td>
                    <td>{scenario.status}</td>
                    <td>
                      <p className="font-mono">{scenario.warning_code}</p>
                      <p>{scenario.warning_reason}</p>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <details className="text-sm">
            <summary>{t("runStress.source")}</summary>
            <dl className="mt-2 space-y-1">
              <dt>{t("runStress.ruleSpecification")}</dt>
              <dd>
                <code className="break-all">
                  {stress.scenario_evidence.rule_spec}
                </code>
              </dd>
              <dt>{t("runStress.report")}</dt>
              <dd className="grid gap-1 break-all">
                <code>{stress.report_ref.artifact_id}</code>
                <code>{stress.report_ref.manifest_profile_sha256}</code>
              </dd>
            </dl>
          </details>
        </section>
      ))}
    </section>
  );
}
