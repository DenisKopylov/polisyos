import { Badge, Button, Card } from "@polisyos/atlas-ui";

import type { components } from "@/api/types";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { AuthoredText } from "@/shared/ui/authored-text";
import type { ProblemFramingSelectionPointer } from "../types";

type FramingReadback = components["schemas"]["ProblemFramingReadback"];
type FramingUnknown = components["schemas"]["FramingUnknown"];
type FramingAnswer = components["schemas"]["FramingAnswer-Input"];
type FramingFrame = components["schemas"]["ProblemFramingDraft-Output"];

export type ProblemFramingProps = {
  acceptedSelection: ProblemFramingSelectionPointer | null;
  canReplay: boolean;
  draftQuestion: string;
  error: string | null;
  isPending: boolean;
  previousReadback: FramingReadback | null;
  profileAvailable: boolean;
  readback: FramingReadback | null;
  selectedFrameId: string | null;
  status: string;
  declined: boolean;
  onAnswer: (
    unknownId: string,
    action: FramingAnswer["action"],
    optionId?: string,
  ) => void;
  onBeginRevision: () => void;
  onConfirmFrame: (frameId: string) => void;
  onLaunch: (selection: ProblemFramingSelectionPointer) => void;
  onResumeQuestion: (question: string) => void;
  onReplay: () => void;
  onSelectFrame: (frameId: string) => void;
};

function uniqueUnknowns(readback: FramingReadback): FramingUnknown[] {
  const unique = new Map<string, FramingUnknown>();
  for (const frame of readback.revision.submission.frames) {
    for (const unknown of frame.unknowns) {
      if (!unique.has(unknown.unknown_id)) {
        unique.set(unknown.unknown_id, unknown);
      }
    }
  }
  return [...unique.values()];
}

function answerFor(
  readback: FramingReadback,
  unknownId: string,
): components["schemas"]["FramingAnswerRecord-Output"] | undefined {
  return readback.revision.submission.case_context?.answers
    .slice()
    .reverse()
    .find((record) => record.answer.unknown_id === unknownId);
}

function hasRecordedChoice(
  readback: FramingReadback,
  unknownId: string,
  frameId: string,
): boolean {
  const frameScopeRef = readback.frame_scope_refs[frameId];
  return Boolean(
    frameScopeRef &&
    readback.revision.submission.case_context?.answers.some(
      ({ answer }) =>
        answer.action === "select" &&
        answer.unknown_id === unknownId &&
        answer.frame_id === frameId &&
        answer.frame_scope_ref === frameScopeRef &&
        answer.option_id === frameId,
    ),
  );
}

function formatTimeScope(
  frame: FramingFrame,
  t: (path: string) => string,
): string {
  const scope = frame.jurisdiction_time;
  return [
    scope.region,
    `${t("clerk.framing.policyTime")}: ${scope.policy_time}`,
    `${t("clerk.framing.dataTime")}: ${scope.data_time}`,
    `${t("clerk.framing.validTime")}: ${scope.valid_time}`,
    `${t("clerk.framing.asOf")}: ${scope.as_of}`,
  ].join(" · ");
}

function FrameCard({
  frame,
  selected,
  scopeRef,
  onSelect,
}: {
  frame: FramingFrame;
  selected: boolean;
  scopeRef: string | undefined;
  onSelect: () => void;
}) {
  const { t } = useI18n();

  return (
    <Card
      className={`border p-4 ${selected ? "border-[var(--teal)] bg-[var(--teal-soft)]" : "border-[var(--line)]"}`}
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1">
          <Badge kind="neutral">{t("clerk.framing.candidateFrame")}</Badge>
          <h4 className="mt-2 text-base font-semibold text-[var(--ink)]">
            {frame.problem_statement}
          </h4>
          <p className="mt-1 text-xs text-[var(--slate)]">
            {t("clerk.framing.domain")}: {frame.domain}
          </p>
        </div>
        <Button
          type="button"
          size="sm"
          variant={selected ? "primary" : "secondary"}
          aria-pressed={selected}
          onClick={onSelect}
        >
          {selected
            ? t("clerk.framing.selectedFrame")
            : t("clerk.framing.selectFrame")}
        </Button>
      </div>

      <div className="mt-4 grid gap-4">
        <div>
          <h5 className="text-xs font-semibold tracking-wide text-[var(--slate)] uppercase">
            {t("clerk.framing.sourceExcerpt")}
          </h5>
          <AuthoredText
            author="human"
            className="mt-1 text-sm leading-relaxed whitespace-pre-wrap"
          >
            {frame.source_excerpt}
          </AuthoredText>
        </div>

        <div>
          <h5 className="text-xs font-semibold tracking-wide text-[var(--slate)] uppercase">
            {t("clerk.framing.outcome")}
          </h5>
          <p className="mt-1 text-sm text-[var(--ink)]">
            {frame.outcome.target_variable} · {frame.outcome.metric_id} ·{" "}
            {frame.outcome.direction}
          </p>
          <p className="text-sm text-[var(--slate)]">
            {frame.outcome.estimand}
          </p>
          {frame.outcome.measurement_unit ? (
            <p className="text-xs text-[var(--slate)]">
              {t("clerk.framing.measurementUnit")}:{" "}
              {frame.outcome.measurement_unit}
            </p>
          ) : null}
        </div>

        {frame.objectives.length > 0 ? (
          <div>
            <h5 className="text-xs font-semibold tracking-wide text-[var(--slate)] uppercase">
              {t("clerk.framing.objectives")}
            </h5>
            <ul className="mt-1 list-disc space-y-1 pl-5 text-sm text-[var(--ink)]">
              {frame.objectives.map((objective) => (
                <li key={objective.objective_id}>
                  {objective.description} ({objective.direction})
                </li>
              ))}
            </ul>
          </div>
        ) : null}

        {frame.target_population.length > 0 ? (
          <div>
            <h5 className="text-xs font-semibold tracking-wide text-[var(--slate)] uppercase">
              {t("clerk.framing.population")}
            </h5>
            <ul className="mt-1 list-disc space-y-1 pl-5 text-sm text-[var(--ink)]">
              {frame.target_population.map((population) => (
                <li key={population.population_id}>
                  {population.name}: {population.eligibility}
                </li>
              ))}
            </ul>
          </div>
        ) : null}

        {frame.constraints.length > 0 ? (
          <div>
            <h5 className="text-xs font-semibold tracking-wide text-[var(--slate)] uppercase">
              {t("clerk.framing.constraints")}
            </h5>
            <ul className="mt-1 list-disc space-y-1 pl-5 text-sm text-[var(--ink)]">
              {frame.constraints.map((constraint) => (
                <li key={constraint.constraint_id}>
                  {constraint.description} ·{" "}
                  {constraint.hard
                    ? t("clerk.framing.hardConstraint")
                    : t("clerk.framing.softConstraint")}
                  {constraint.source_text ? ` · ${constraint.source_text}` : ""}
                </li>
              ))}
            </ul>
          </div>
        ) : null}

        <div>
          <h5 className="text-xs font-semibold tracking-wide text-[var(--slate)] uppercase">
            {t("clerk.framing.timeScope")}
          </h5>
          <p className="mt-1 text-sm text-[var(--ink)]">
            {formatTimeScope(frame, t)}
          </p>
        </div>

        {frame.evidence_needs.length > 0 ? (
          <div>
            <h5 className="text-xs font-semibold tracking-wide text-[var(--slate)] uppercase">
              {t("clerk.framing.evidenceNeeds")}
            </h5>
            <ul className="mt-1 list-disc space-y-1 pl-5 text-sm text-[var(--ink)]">
              {frame.evidence_needs.map((need) => (
                <li key={need.need_id}>
                  {need.question} · {need.status} ·{" "}
                  {t("clerk.framing.requiredFor")}: {need.required_for}
                </li>
              ))}
            </ul>
          </div>
        ) : null}

        {frame.evidence_leads.length > 0 ? (
          <div>
            <h5 className="text-xs font-semibold tracking-wide text-[var(--slate)] uppercase">
              {t("clerk.framing.evidenceLeads")}
            </h5>
            <ul className="mt-1 list-disc space-y-1 pl-5 text-sm text-[var(--slate)]">
              {frame.evidence_leads.map((lead, index) => (
                <li key={`${lead.kind}-${index}`}>
                  {lead.detail} · {lead.status}
                </li>
              ))}
            </ul>
          </div>
        ) : null}

        {scopeRef ? (
          <div>
            <h5 className="text-xs font-semibold tracking-wide text-[var(--slate)] uppercase">
              {t("clerk.framing.scopeRef")}
            </h5>
            <code className="mt-1 block text-xs break-all text-[var(--slate)]">
              {scopeRef}
            </code>
          </div>
        ) : null}
      </div>
    </Card>
  );
}

export function ProblemFraming({
  acceptedSelection,
  canReplay,
  declined,
  draftQuestion,
  error,
  isPending,
  onAnswer,
  onBeginRevision,
  onConfirmFrame,
  onLaunch,
  onResumeQuestion,
  onReplay,
  onSelectFrame,
  previousReadback,
  profileAvailable,
  readback,
  selectedFrameId,
  status,
}: ProblemFramingProps) {
  const { t } = useI18n();

  if (!readback) {
    if (!isPending && !error) return null;
    return (
      <Card
        className="mx-1 border border-[var(--line)] p-4"
        role="region"
        aria-labelledby="clerk-framing-title"
        aria-busy={isPending}
      >
        <h3
          id="clerk-framing-title"
          className="text-base font-semibold text-[var(--ink)]"
        >
          {t("clerk.framing.title")}
        </h3>
        {isPending ? (
          <p className="mt-2 text-sm text-[var(--slate)]" role="status">
            {t("clerk.framing.loading")}
          </p>
        ) : null}
        {error ? (
          <p className="mt-2 text-sm text-[var(--danger)]" role="alert">
            {error}
          </p>
        ) : null}
        {canReplay ? (
          <Button
            type="button"
            size="sm"
            variant="secondary"
            onClick={onReplay}
          >
            {t("clerk.framing.replayExact")}
          </Button>
        ) : null}
        <p className="mt-3 text-xs text-[var(--slate)]">
          {t("clerk.framing.noHiddenRetry")}
        </p>
      </Card>
    );
  }

  const context = readback.revision.submission.case_context;
  if (!context) {
    return (
      <Card className="mx-1 border border-[var(--danger)] p-4" role="alert">
        {t("clerk.framing.proposalMismatch")}
      </Card>
    );
  }
  const isGatewayCase =
    context.schema_version === "polisyos.problem_framing.case.v3" &&
    context.producer_kind === "gateway" &&
    context.billing_status === "unconfirmed";
  const candidateEvidenceRef = context.compiler_live_evidence_ref;
  const liveEvidenceRef =
    isGatewayCase &&
    candidateEvidenceRef &&
    candidateEvidenceRef.artifact_id.trim() &&
    candidateEvidenceRef.kind === "runtime.framing.compiler.evidence.v1" &&
    candidateEvidenceRef.media_type === "application/json" &&
    typeof candidateEvidenceRef.manifest_profile_sha256 === "string" &&
    /^sha256:[a-f0-9]{64}$/u.test(candidateEvidenceRef.manifest_profile_sha256)
      ? candidateEvidenceRef
      : null;
  const frames = readback.revision.submission.frames;
  const selectedFrame = frames.find(
    (frame) => frame.frame_id === selectedFrameId,
  );
  const userChoiceUnknowns = uniqueUnknowns(readback).filter(
    (unknown) =>
      unknown.resolution_kind === "user_choice" &&
      (!selectedFrameId ||
        !hasRecordedChoice(readback, unknown.unknown_id, selectedFrameId)),
  );
  const exactDraft =
    draftQuestion.trim() === readback.revision.submission.question;
  const selectedFrameHasPendingChoice = Boolean(
    selectedFrame?.unknowns.some(
      (unknown) =>
        unknown.resolution_kind === "user_choice" &&
        !hasRecordedChoice(
          readback,
          unknown.unknown_id,
          selectedFrame.frame_id,
        ),
    ),
  );
  const canConfirm = Boolean(
    selectedFrame &&
    exactDraft &&
    !declined &&
    !selectedFrameHasPendingChoice &&
    !isPending,
  );
  return (
    <Card
      className="mx-1 border border-[var(--line)] p-4"
      role="region"
      aria-labelledby="clerk-framing-title"
      aria-busy={isPending}
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3
            id="clerk-framing-title"
            className="text-base font-semibold text-[var(--ink)]"
          >
            {t("clerk.framing.title")}
          </h3>
          <p className="mt-1 max-w-3xl text-sm text-[var(--slate)]">
            {t(
              isGatewayCase
                ? "clerk.framing.gatewayCandidateNotice"
                : "clerk.framing.candidateNotice",
            )}
          </p>
        </div>
        <Badge kind="neutral">{t("clerk.framing.statusUnverified")}</Badge>
      </div>

      <div className="mt-4 grid gap-2 rounded-[var(--radius-card)] bg-[var(--surface)] p-3 text-xs text-[var(--slate)] sm:grid-cols-2">
        <p className="break-all">
          <strong>{t("clerk.framing.caseId")}:</strong> {context.case_id}
        </p>
        <p>
          <strong>{t("clerk.framing.revision")}:</strong>{" "}
          {readback.revision.revision_number} · {readback.revision.change}
        </p>
        <p className="break-all">
          <strong>{t("clerk.framing.compiler")}:</strong>{" "}
          {context.compiler_model}
        </p>
        <div>
          <p>
            <strong>
              {t(
                isGatewayCase
                  ? "clerk.framing.billingState"
                  : "clerk.framing.costUnknown",
              )}
              :
            </strong>{" "}
            {context.billing_status}
          </p>
          {isGatewayCase ? (
            <p className="mt-1">
              {t("clerk.framing.gatewayBillingUnconfirmed")}
            </p>
          ) : null}
        </div>
        {liveEvidenceRef ? (
          <p className="break-all sm:col-span-2">
            <strong>{t("clerk.framing.liveEvidenceRef")}:</strong>{" "}
            <code>
              {liveEvidenceRef.kind} · {liveEvidenceRef.media_type} ·{" "}
              {liveEvidenceRef.artifact_id} · manifest_profile_sha256={" "}
              {liveEvidenceRef.manifest_profile_sha256}
            </code>
          </p>
        ) : null}
      </div>

      <div className="mt-4">
        <h4 className="text-xs font-semibold tracking-wide text-[var(--slate)] uppercase">
          {t("clerk.framing.question")}
        </h4>
        <AuthoredText
          author="human"
          className="mt-1 text-sm leading-relaxed whitespace-pre-wrap text-[var(--ink)]"
        >
          {readback.revision.submission.question}
        </AuthoredText>
      </div>

      {context.targets.length > 0 ? (
        <section className="mt-4 rounded-[var(--radius-card)] border border-[var(--line)] p-3">
          <h4 className="text-sm font-semibold text-[var(--ink)]">
            {t("clerk.framing.candidateTargets")}
          </h4>
          <ul className="mt-2 grid gap-3">
            {context.targets.map((target, index) => (
              <li
                key={`${target.option_id}-${index}`}
                className="rounded-[var(--radius-card)] bg-[var(--surface)] p-3 text-sm text-[var(--ink)]"
              >
                <p className="font-semibold">
                  {target.option_id} · {target.direction} ·{" "}
                  {t("clerk.framing.baseRate")} {target.baseline_percent}% ·{" "}
                  {t("clerk.framing.targetRate")} {target.target_percent}%
                </p>
                <p className="mt-1 text-xs text-[var(--slate)]">
                  {t("clerk.framing.baselineExcerpt")}:{" "}
                  {target.baseline_excerpt}
                </p>
                <p className="mt-1 text-xs text-[var(--slate)]">
                  {t("clerk.framing.changeExcerpt")}: {target.change_excerpt}
                </p>
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      {previousReadback ? (
        <div className="mt-4 rounded-[var(--radius-card)] border border-[var(--line)] p-3">
          <h4 className="text-xs font-semibold tracking-wide text-[var(--slate)] uppercase">
            {t("clerk.framing.revisionChanges")}
          </h4>
          <p className="mt-1 text-xs text-[var(--slate)]">
            {t("clerk.framing.previousRevision")}:{" "}
            {previousReadback.revision.revision_number} ·{" "}
            {t("clerk.framing.currentRevision")}:{" "}
            {readback.revision.revision_number}
          </p>
          {previousReadback.revision.submission.question !==
          readback.revision.submission.question ? (
            <div className="mt-2 grid gap-2">
              <p className="text-xs font-semibold text-[var(--slate)]">
                {t("clerk.framing.questionChanged")}
              </p>
              <div>
                <p className="text-xs text-[var(--slate)]">
                  {t("clerk.framing.previousQuestion")}
                </p>
                <AuthoredText
                  author="human"
                  className="mt-1 text-sm whitespace-pre-wrap text-[var(--ink)]"
                >
                  {previousReadback.revision.submission.question}
                </AuthoredText>
              </div>
              <div>
                <p className="text-xs text-[var(--slate)]">
                  {t("clerk.framing.currentQuestion")}
                </p>
                <AuthoredText
                  author="human"
                  className="mt-1 text-sm whitespace-pre-wrap text-[var(--ink)]"
                >
                  {readback.revision.submission.question}
                </AuthoredText>
              </div>
            </div>
          ) : null}
          {previousReadback.revision.submission.frames.map((previousFrame) => {
            const currentFrame = frames.find(
              (frame) => frame.frame_id === previousFrame.frame_id,
            );
            if (
              currentFrame &&
              currentFrame.problem_statement ===
                previousFrame.problem_statement &&
              currentFrame.source_excerpt === previousFrame.source_excerpt
            ) {
              return null;
            }
            return (
              <div
                key={`revision-frame-${previousFrame.frame_id}`}
                className="mt-3 grid gap-2 border-t border-[var(--line)] pt-3"
              >
                <p className="text-xs font-semibold text-[var(--slate)]">
                  {previousFrame.frame_id}
                </p>
                <div>
                  <p className="text-xs text-[var(--slate)]">
                    {t("clerk.framing.previousInterpretation")}
                  </p>
                  <AuthoredText
                    author="drafter"
                    className="mt-1 text-sm text-[var(--ink)]"
                  >
                    {previousFrame.problem_statement}
                  </AuthoredText>
                </div>
                <div>
                  <p className="text-xs text-[var(--slate)]">
                    {t("clerk.framing.currentInterpretation")}
                  </p>
                  <AuthoredText
                    author="drafter"
                    className="mt-1 text-sm text-[var(--ink)]"
                  >
                    {currentFrame?.problem_statement ??
                      t("clerk.framing.frameRemoved")}
                  </AuthoredText>
                </div>
              </div>
            );
          })}
          {readback.revision.change === "changed_scope" ? (
            <p className="mt-2 text-sm text-[var(--ink)]">
              {t("clerk.framing.scopeChanged")}
            </p>
          ) : null}
        </div>
      ) : null}

      {frames.length > 0 ? (
        <div className="mt-4 grid gap-3">
          {frames.map((frame) => (
            <FrameCard
              key={frame.frame_id}
              frame={frame}
              selected={selectedFrameId === frame.frame_id}
              scopeRef={readback.frame_scope_refs[frame.frame_id]}
              onSelect={() => onSelectFrame(frame.frame_id)}
            />
          ))}
        </div>
      ) : (
        <p className="mt-4 text-sm text-[var(--danger)]" role="alert">
          {t("clerk.framing.noFrames")}
        </p>
      )}

      {uniqueUnknowns(readback).length > 0 ? (
        <div className="mt-4 rounded-[var(--radius-card)] border border-[var(--line)] p-3">
          <h4 className="text-sm font-semibold text-[var(--ink)]">
            {t("clerk.framing.unknowns")}
          </h4>
          <div className="mt-2 grid gap-3">
            {uniqueUnknowns(readback).map((unknown) => {
              const record = answerFor(readback, unknown.unknown_id);
              const resolvedForSelectedFrame = Boolean(
                selectedFrameId &&
                hasRecordedChoice(
                  readback,
                  unknown.unknown_id,
                  selectedFrameId,
                ),
              );
              if (unknown.resolution_kind === "unspecified") {
                return (
                  <div
                    key={unknown.unknown_id}
                    className="rounded-[var(--radius-card)] bg-[var(--surface)] p-3"
                  >
                    <p className="text-sm text-[var(--ink)]">
                      {unknown.question}
                    </p>
                    <p className="mt-1 text-xs text-[var(--slate)]">
                      {t("clerk.framing.unspecifiedUnknown")}
                    </p>
                    <p className="mt-1 text-xs text-[var(--slate)]">
                      {t("clerk.framing.nextWork")}: {unknown.next_work}
                    </p>
                  </div>
                );
              }

              if (unknown.resolution_kind === "external_fact") {
                return (
                  <div
                    key={unknown.unknown_id}
                    className="rounded-[var(--radius-card)] bg-[var(--surface)] p-3"
                  >
                    <p className="text-sm text-[var(--ink)]">
                      {unknown.question}
                    </p>
                    <p className="mt-1 text-xs text-[var(--slate)]">
                      {t("clerk.framing.externalFact")}
                    </p>
                    <p className="mt-1 text-xs text-[var(--slate)]">
                      {t("clerk.framing.nextWork")}: {unknown.next_work}
                    </p>
                  </div>
                );
              }

              return (
                <div
                  key={unknown.unknown_id}
                  className="rounded-[var(--radius-card)] bg-[var(--surface)] p-3"
                >
                  <p className="text-sm font-semibold text-[var(--ink)]">
                    {unknown.question}
                  </p>
                  {record ? (
                    <p className="mt-1 text-sm text-[var(--slate)]">
                      {t("clerk.framing.answerRecorded")}:{" "}
                      {record.answer.option_id ?? record.answer.action} ·{" "}
                      {record.answer.frame_id}
                    </p>
                  ) : null}
                  {!resolvedForSelectedFrame && !declined ? (
                    <div className="mt-2 grid gap-2">
                      {unknown.options.map((option) => (
                        <Button
                          key={option.option_id}
                          type="button"
                          size="sm"
                          className="h-auto min-h-[var(--control-height-sm)] w-full min-w-0 justify-start py-2 text-left break-words whitespace-normal"
                          variant="secondary"
                          disabled={isPending || !exactDraft}
                          onClick={() =>
                            onAnswer(
                              unknown.unknown_id,
                              "select",
                              option.option_id,
                            )
                          }
                        >
                          <span className="block space-y-1 text-left">
                            <span className="block font-semibold">
                              {option.label}
                            </span>
                            {option.action_effect ? (
                              <span className="block text-xs">
                                {option.action_effect}
                              </span>
                            ) : null}
                            {option.affected_group_effect ? (
                              <span className="block text-xs">
                                {t("clerk.framing.groupEffect")}:{" "}
                                {option.affected_group_effect}
                              </span>
                            ) : null}
                            {option.admissibility_effect ? (
                              <span className="block text-xs">
                                {t("clerk.framing.admissibilityEffect")}:{" "}
                                {option.admissibility_effect}
                              </span>
                            ) : null}
                            {option.cost_effect ? (
                              <span className="block text-xs">
                                {t("clerk.framing.costEffect")}:{" "}
                                {option.cost_effect}
                              </span>
                            ) : null}
                          </span>
                        </Button>
                      ))}
                      {unknown.allow_refusal ? (
                        <Button
                          type="button"
                          size="sm"
                          variant="ghost"
                          disabled={isPending || !exactDraft}
                          onClick={() =>
                            onAnswer(unknown.unknown_id, "decline")
                          }
                        >
                          {t("clerk.framing.declineChoice")}
                        </Button>
                      ) : null}
                    </div>
                  ) : null}
                </div>
              );
            })}
          </div>
        </div>
      ) : null}

      {declined ? (
        <p className="mt-4 text-sm text-[var(--slate)]" role="status">
          {t("clerk.framing.declined")}
        </p>
      ) : null}

      {error ? (
        <p className="mt-4 text-sm text-[var(--danger)]" role="alert">
          {error}
        </p>
      ) : null}
      {canReplay ? (
        <Button
          type="button"
          size="sm"
          variant="secondary"
          disabled={isPending}
          onClick={onReplay}
        >
          {t("clerk.framing.replayExact")}
        </Button>
      ) : null}

      {!exactDraft ? (
        <p className="mt-4 text-sm text-[var(--danger)]" role="alert">
          {t("clerk.framing.draftChanged")}
        </p>
      ) : null}

      <div className="mt-4 flex flex-wrap items-center gap-2">
        {!exactDraft ? (
          <Button
            type="button"
            size="sm"
            variant="secondary"
            disabled={isPending}
            onClick={() =>
              onResumeQuestion(readback.revision.submission.question)
            }
          >
            {t("clerk.framing.restoreExactQuestion")}
          </Button>
        ) : null}
        {canConfirm && !acceptedSelection ? (
          <Button
            type="button"
            size="sm"
            variant="secondary"
            disabled={isPending}
            onClick={() => onConfirmFrame(selectedFrame!.frame_id)}
          >
            {t("clerk.framing.confirmFrame")}
          </Button>
        ) : null}
        {acceptedSelection && exactDraft && !declined ? (
          <Button
            type="button"
            size="md"
            variant="primary"
            disabled={isPending || !profileAvailable}
            onClick={() => onLaunch(acceptedSelection)}
          >
            {t("clerk.framing.launch")}
          </Button>
        ) : null}
        {acceptedSelection && !declined && !profileAvailable ? (
          <p className="text-sm text-[var(--slate)]">
            {t("clerk.modelProfileRequired")}
          </p>
        ) : null}
        <Button
          type="button"
          size="sm"
          variant="ghost"
          disabled={isPending}
          onClick={onBeginRevision}
        >
          {t("clerk.framing.editQuestion")}
        </Button>
      </div>

      <p className="mt-4 text-xs text-[var(--slate)]">
        {t("clerk.framing.noHiddenRetry")}
      </p>
      {status === "loading" ? (
        <p className="mt-2 text-xs text-[var(--slate)]" role="status">
          {t("clerk.framing.loading")}
        </p>
      ) : null}
      {userChoiceUnknowns.length > 0 && !acceptedSelection && !declined ? (
        <p className="mt-2 text-xs text-[var(--slate)]">
          {t("clerk.framing.answerBeforeLaunch")}
        </p>
      ) : null}
    </Card>
  );
}
