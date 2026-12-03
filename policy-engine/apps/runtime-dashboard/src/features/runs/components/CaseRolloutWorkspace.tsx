import { useId, useState } from "react";
import { Link } from "react-router-dom";

import { Button, Card } from "@polisyos/atlas-ui";

import { captureAuthSessionGuard } from "@/app/auth/authSession";
import { buildArtifactHref } from "@/features/artifacts/domain/searchParams";
import {
  type RunDesignWorkspace as Workspace,
  useRunDesignWorkspace,
} from "@/features/runs/api/useRunDesignWorkspace";
import type { RunPaperPacket } from "@/features/runs/api/useRunPaper";
import { rolloutChoice } from "@/features/runs/domain/rolloutChoice";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import {
  coreArtifactRefSchema,
  evidenceArtifactRefKey,
  sameCoreArtifactRefView,
} from "@/shared/lib/domain/evidence";

type Alternative = Workspace["alternatives"][number];
type Claim = NonNullable<Workspace["comparison_claim"]>;
type ChoiceScope = { cellId: string; tenantId: string; userId: string };

const messages = "pages.runs.designWorkspace";

function useWorkspaceMessages() {
  const { t } = useI18n();
  return (message: string) => t(`${messages}.${message}`);
}

function ClaimBasis({
  claim,
  kind,
}: {
  claim: Claim;
  kind: "comparison" | "counterexample";
}) {
  const text = useWorkspaceMessages();
  return (
    <section className="my-3 space-y-1">
      <h3 className="font-medium">{text(kind)}</h3>
      <p>{claim.text}</p>
      <p>{text(`claimStatus.${claim.support_status}`)}</p>
      {claim.blocked_reasons.map((reason) => (
        <p key={reason}>{reason}</p>
      ))}
      <p className="text-xs break-all">{claim.claim_id}</p>
      {claim.counterevidence_refs.map((ref) => (
        <p className="text-xs break-all" key={evidenceArtifactRefKey(ref)}>
          {text("counterevidence")} {ref.artifact_id}
        </p>
      ))}
    </section>
  );
}

function AlternativeBasis({ alternative }: { alternative: Alternative }) {
  const text = useWorkspaceMessages();
  return (
    <div className="space-y-2">
      <h3 className="font-medium">{text("limits")}</h3>
      <ul className="list-disc space-y-1 pl-5">
        {[
          ...new Set([
            ...alternative.limitations,
            ...alternative.study_reasons,
          ]),
        ].map((reason) => (
          <li key={reason}>{reason}</li>
        ))}
      </ul>
      <dl className="space-y-1">
        <dt className="font-medium">{text("stop")}</dt>
        <dd>{alternative.stop_condition}</dd>
        <dt className="font-medium">{text("nextSignal")}</dt>
        <dd>{alternative.next_signal}</dd>
      </dl>
    </div>
  );
}

function WorkspaceOptions({
  projection,
  scope,
  runId,
}: {
  projection: Workspace;
  scope: ChoiceScope;
  runId: string;
}) {
  const titleId = useId();
  const selectorId = useId();
  const saveHintId = useId();
  const text = useWorkspaceMessages();
  const rollout = projection.rollout_ref;
  const run = projection.run_manifest_ref;
  const manifest = run ? evidenceArtifactRefKey(run) : null;
  const comparison = rollout ? evidenceArtifactRefKey(rollout) : null;
  const slot = JSON.stringify([scope.cellId, runId]);
  const [requireCurrentSession] = useState(() => captureAuthSessionGuard());
  const [initial] = useState(() => {
    const stored = rolloutChoice.read({ fallback: null, scope, slot });
    return stored &&
      stored.comparison === comparison &&
      stored.manifest === manifest &&
      projection.alternatives.some(
        (option) =>
          option.strategy_id === stored.strategy &&
          option.route_status !== "infeasible",
      )
      ? stored.strategy
      : "";
  });
  const [strategy, setStrategy] = useState(initial);
  const [saved, setSaved] = useState(initial);
  const [failed, setFailed] = useState(false);
  const chosen = projection.alternatives.find(
    (option) => option.strategy_id === strategy,
  );
  const canSave = Boolean(
    chosen && chosen.route_status !== "infeasible" && strategy !== saved,
  );
  let saveHint = "saveChoose";
  if (failed) saveHint = "saveFailed";
  else if (saved && saved === strategy) saveHint = "saved";
  else if (canSave) saveHint = "saveAvailable";
  const linkableLedger = coreArtifactRefSchema.safeParse(
    projection.claim_ledger_ref,
  );

  function save() {
    if (!canSave || !manifest || !comparison) return;
    try {
      requireCurrentSession();
      const written = rolloutChoice.write({
        scope,
        slot,
        value: { comparison, manifest, strategy },
      });
      setFailed(!written);
      if (written) setSaved(strategy);
    } catch {
      setFailed(true);
    }
  }

  return (
    <Card
      aria-labelledby={titleId}
      className="space-y-4 p-4"
      data-testid="case-rollout-workspace"
    >
      <h2 id={titleId} className="text-xl font-semibold">
        {text("title")}
      </h2>
      <p>{text(`bundle.${projection.status}`)}</p>
      {projection.missing_inputs.length > 0 && (
        <ul className="list-disc pl-5">
          {projection.missing_inputs.map((input) => (
            <li key={input}>{text(`missing.${input}`)}</li>
          ))}
        </ul>
      )}
      <p>
        {[
          projection.scope.district,
          projection.scope.group,
          projection.scope.channel,
        ].join(" · ")}
      </p>
      {projection.alternatives.length > 0 && (
        <>
          <p>
            {text("outcome")} {projection.outcome_id} ({projection.outcome_unit}
            )
          </p>
          <ul className="grid gap-3 md:grid-cols-2">
            {projection.alternatives.map((option) => (
              <li
                className="space-y-1 rounded border p-3"
                key={option.strategy_id}
              >
                <h3 className="font-semibold">
                  {text(`strategy.${option.strategy_id}`)}
                </h3>
                <p>{text(`feasibility.${option.route_status}`)}</p>
                <p>{text(`study.${option.study_status}`)}</p>
                <p>
                  {text("projectedChange")} {option.assumed_incremental_effect}
                </p>
                <p>
                  {text("delivered")} {option.delivered_people}
                </p>
                <p>
                  {text("cost")} {option.cost_with_delay_minor} (
                  {projection.currency})
                </p>
                <details>
                  <summary className="cursor-pointer">
                    {text("readBasis")}
                  </summary>
                  <AlternativeBasis alternative={option} />
                </details>
              </li>
            ))}
          </ul>
          {projection.candidate_strategy_id && (
            <p>
              {text("candidate")}{" "}
              {text(`strategy.${projection.candidate_strategy_id}`)}
            </p>
          )}
        </>
      )}
      {projection.comparison_claim && (
        <ClaimBasis claim={projection.comparison_claim} kind="comparison" />
      )}
      {projection.counterexample_claim && (
        <ClaimBasis
          claim={projection.counterexample_claim}
          kind="counterexample"
        />
      )}
      {projection.counterexample_candidate_strategy_id && (
        <p>
          {text("counterexampleCandidate")}{" "}
          {text(`strategy.${projection.counterexample_candidate_strategy_id}`)}
        </p>
      )}
      {rollout && (
        <div className="space-y-2">
          <label className="block font-medium" htmlFor={selectorId}>
            {text("choice")}
          </label>
          <select
            className="max-w-full rounded border bg-transparent p-2"
            id={selectorId}
            value={strategy}
            onChange={(event) => {
              setStrategy(event.target.value);
              setFailed(false);
            }}
          >
            <option value="">{text("choose")}</option>
            {projection.alternatives.map((option) => (
              <option
                disabled={option.route_status === "infeasible"}
                key={option.strategy_id}
                value={option.strategy_id}
              >
                {text(`strategy.${option.strategy_id}`)} ·{" "}
                {text(`feasibility.${option.route_status}`)}
              </option>
            ))}
          </select>
          <div>
            <Button
              aria-describedby={saveHintId}
              type="button"
              disabled={!canSave}
              onClick={save}
            >
              {text("save")}
            </Button>
          </div>
          <p aria-live="polite" id={saveHintId}>
            {text(saveHint)}
          </p>
        </div>
      )}
      <p>{text("releaseHeld")}</p>
      <details>
        <summary className="cursor-pointer">{text("references")}</summary>
        <dl className="text-sm break-all">
          <dt>{text("owner")}</dt>
          <dd>
            {projection.owner} · {projection.rule_version} ·{" "}
            {projection.missing_input_policy}
          </dd>
          {run && (
            <>
              <dt>{text("run")}</dt>
              <dd>
                {run.artifact_id} · {run.manifest_profile_sha256}
              </dd>
            </>
          )}
          {projection.incumbent_ref && (
            <>
              <dt>{text("incumbent")}</dt>
              <dd>
                {projection.incumbent_ref.artifact_id} ·{" "}
                {projection.incumbent_ref.manifest_profile_sha256}
              </dd>
            </>
          )}
          {projection.capacity_ref && (
            <>
              <dt>{text("capacity")}</dt>
              <dd>
                {projection.capacity_ref.artifact_id} ·{" "}
                {projection.capacity_ref.manifest_profile_sha256}
              </dd>
            </>
          )}
          {rollout && (
            <>
              <dt>{text("rollout")}</dt>
              <dd>
                {rollout.artifact_id} · {rollout.manifest_profile_sha256}
              </dd>
            </>
          )}
          {linkableLedger.success && (
            <>
              <dt>{text("claimLedger")}</dt>
              <dd>
                <Link
                  className="underline"
                  to={buildArtifactHref(linkableLedger.data.artifact_id, {
                    artifactRef: linkableLedger.data,
                  })}
                >
                  {linkableLedger.data.artifact_id}
                </Link>
              </dd>
            </>
          )}
        </dl>
      </details>
    </Card>
  );
}

export function CaseRolloutWorkspace({
  manifestRef,
  runId,
}: {
  manifestRef: RunPaperPacket["source"]["manifest_ref"];
  runId: string;
}) {
  const {
    projection: designWorkspace,
    scope,
    loading,
    error,
    retry,
  } = useRunDesignWorkspace(runId);
  const { t } = useI18n();
  if (loading) {
    return (
      <Card className="p-4" data-testid="case-rollout-pending" role="status">
        {t(`${messages}.title`)} · {t("common.loading")}
      </Card>
    );
  }
  if (error && error !== "not_found") {
    return (
      <Card className="space-y-2 p-4">
        <p role="status">
          {error === "auth" || error === "forbidden"
            ? t("pages.cycleBoard.accessDeniedBody")
            : t(`${messages}.missing.rollout`)}
        </p>
        {retry && (
          <Button onClick={retry} type="button" variant="secondary">
            {t("common.retry")}
          </Button>
        )}
      </Card>
    );
  }
  if (!designWorkspace || !scope?.cellId) {
    return null;
  }
  if (!sameCoreArtifactRefView(manifestRef, designWorkspace.run_manifest_ref)) {
    return (
      <Card className="p-4" role="status">
        {t(`${messages}.missing.rollout`)}
      </Card>
    );
  }
  const edition = designWorkspace.rollout_ref;
  const identity = [
    scope.tenantId,
    scope.cellId,
    scope.userId,
    evidenceArtifactRefKey(manifestRef),
    edition && evidenceArtifactRefKey(edition),
  ];
  return (
    <WorkspaceOptions
      key={JSON.stringify(identity)}
      projection={designWorkspace}
      runId={runId}
      scope={{ ...scope, cellId: scope.cellId }}
    />
  );
}
