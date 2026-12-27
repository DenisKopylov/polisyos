import { useCallback, useEffect, useRef, useState } from "react";

import { runtimeApiClient } from "@/api/client";
import { createRuntimeApiError } from "@/api/http";
import type { components } from "@/api/types";
import { useAuthz } from "@/app/authz/AuthzProvider";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import type { ProblemFramingSelectionPointer } from "../types";

type FramingReadback = components["schemas"]["ProblemFramingReadback"];
type FramingDraft = components["schemas"]["ProblemFramingDraft-Output"];
type FramingArtifactRef = components["schemas"]["ArtifactRef-Output"] & {
  manifest_profile_sha256: string;
};
type FramingAnswer = components["schemas"]["FramingAnswer-Input"];
type FramingProposalRequest = components["schemas"]["FramingProposalRequest"];
type FramingCaseContext = NonNullable<
  FramingReadback["revision"]["submission"]["case_context"]
>;

const LIVE_CASE_VERSION = "polisyos.problem_framing.case.v3";
const LIVE_EVIDENCE_KIND = "runtime.framing.compiler.evidence.v1";

type PendingReplay =
  | {
      kind: "proposal";
      body: FramingProposalRequest;
      key: string;
      previousReadback: FramingReadback | null;
    }
  | {
      kind: "answer";
      body: FramingAnswer;
      key: string;
      previousReadback: FramingReadback | null;
    };

type EditBase = {
  caseId: string;
  previousRevisionRef: FramingArtifactRef;
  readback: FramingReadback;
};

type FramingState = {
  accepted: boolean;
  canReplay: boolean;
  declined: boolean;
  editBase: EditBase | null;
  error: string | null;
  previousReadback: FramingReadback | null;
  readback: FramingReadback | null;
  selectedFrameId: string | null;
  status:
    | "idle"
    | "loading"
    | "proposing"
    | "answering"
    | "ready"
    | "declined"
    | "error";
};

const PROPOSAL_PATH = "/api/v1/control/runs/nl/framing/proposal";
const ANSWER_PATH = "/api/v1/control/runs/nl/framing/answer";
const READ_PATH = "/api/v1/control/runs/nl/framing/{revision_id}";

function emptyState(): FramingState {
  return {
    accepted: false,
    canReplay: false,
    declined: false,
    editBase: null,
    error: null,
    previousReadback: null,
    readback: null,
    selectedFrameId: null,
    status: "idle",
  };
}

function isExactHash(value: string): boolean {
  return /^sha256:[a-f0-9]{64}$/u.test(value);
}

function isExactArtifactRef(
  ref: components["schemas"]["ArtifactRef-Output"],
): ref is FramingArtifactRef {
  return Boolean(
    ref.artifact_id &&
    ref.kind &&
    ref.media_type &&
    typeof ref.manifest_profile_sha256 === "string" &&
    isExactHash(ref.manifest_profile_sha256),
  );
}

function isExactLiveEvidenceRef(
  ref: components["schemas"]["ArtifactRef-Output"] | null | undefined,
): ref is FramingArtifactRef {
  return Boolean(
    ref &&
    ref.artifact_id.trim() &&
    ref.kind === LIVE_EVIDENCE_KIND &&
    ref.media_type === "application/json" &&
    typeof ref.manifest_profile_sha256 === "string" &&
    isExactHash(ref.manifest_profile_sha256),
  );
}

function isSupportedCaseContext(
  context: FramingCaseContext | null | undefined,
): context is FramingCaseContext {
  if (!context || context.status !== "candidate_unverified") return false;
  const liveEvidenceRef = context.compiler_live_evidence_ref;
  if (context.schema_version === LIVE_CASE_VERSION) {
    return (
      context.producer_kind === "gateway" &&
      context.billing_status === "unconfirmed" &&
      isExactLiveEvidenceRef(liveEvidenceRef)
    );
  }
  return (
    (context.schema_version === "polisyos.problem_framing.case.v1" ||
      context.schema_version === "polisyos.problem_framing.case.v2") &&
    context.producer_kind === "local_simulation" &&
    context.billing_status === "unrun" &&
    liveEvidenceRef == null
  );
}

function toInputRef(
  ref: FramingArtifactRef,
): components["schemas"]["ArtifactRef-Input"] {
  return {
    artifact_id: ref.artifact_id,
    kind: ref.kind,
    manifest_profile_sha256: ref.manifest_profile_sha256,
    media_type: ref.media_type,
  };
}

function pointerFor(
  readback: FramingReadback,
  frameId: string,
): ProblemFramingSelectionPointer | null {
  const caseId = readback.revision.submission.case_context?.case_id;
  const frameScopeRef = readback.frame_scope_refs[frameId];
  if (
    !caseId ||
    !frameScopeRef ||
    !isExactHash(frameScopeRef) ||
    !isExactArtifactRef(readback.revision_ref)
  ) {
    return null;
  }
  return {
    caseId,
    revisionRef: {
      artifact_id: readback.revision_ref.artifact_id,
      kind: readback.revision_ref.kind,
      manifest_profile_sha256: readback.revision_ref.manifest_profile_sha256,
      media_type: readback.revision_ref.media_type,
    },
    frameId,
    frameScopeRef,
  };
}

function hasRecordedChoice(
  answers: readonly components["schemas"]["FramingAnswerRecord-Output"][],
  unknownId: string,
  frameId: string,
  frameScopeRef: string,
): boolean {
  return answers.some(
    ({ answer }) =>
      answer.action === "select" &&
      answer.unknown_id === unknownId &&
      answer.frame_id === frameId &&
      answer.frame_scope_ref === frameScopeRef &&
      answer.option_id === frameId,
  );
}

function samePointer(
  left: ProblemFramingSelectionPointer,
  right: ProblemFramingSelectionPointer,
): boolean {
  return (
    left.caseId === right.caseId &&
    left.frameId === right.frameId &&
    left.frameScopeRef === right.frameScopeRef &&
    left.revisionRef.artifact_id === right.revisionRef.artifact_id &&
    left.revisionRef.kind === right.revisionRef.kind &&
    left.revisionRef.media_type === right.revisionRef.media_type &&
    left.revisionRef.manifest_profile_sha256 ===
      right.revisionRef.manifest_profile_sha256
  );
}

function sameArtifactRef(
  left: components["schemas"]["ArtifactRef-Output"],
  right:
    | components["schemas"]["ArtifactRef-Input"]
    | ProblemFramingSelectionPointer["revisionRef"],
): boolean {
  return (
    left.artifact_id === right.artifact_id &&
    left.kind === right.kind &&
    left.media_type === right.media_type &&
    (left.manifest_profile_sha256 ?? null) ===
      (right.manifest_profile_sha256 ?? null)
  );
}

function sameOptionalArtifactRef(
  left: components["schemas"]["ArtifactRef-Output"] | null | undefined,
  right: components["schemas"]["ArtifactRef-Input"],
): boolean {
  return Boolean(left && sameArtifactRef(left, right));
}

function sameNullableArtifactRef(
  left: components["schemas"]["ArtifactRef-Output"] | null | undefined,
  right: components["schemas"]["ArtifactRef-Output"] | null | undefined,
): boolean {
  if (left == null || right == null) return left == null && right == null;
  return sameArtifactRef(left, right);
}

function sameCaseProducerBinding(
  left: FramingCaseContext | null | undefined,
  right: FramingCaseContext | null | undefined,
): boolean {
  return (
    isSupportedCaseContext(left) &&
    isSupportedCaseContext(right) &&
    left.schema_version === right.schema_version &&
    left.producer_kind === right.producer_kind &&
    left.billing_status === right.billing_status &&
    sameNullableArtifactRef(
      left.compiler_live_evidence_ref,
      right.compiler_live_evidence_ref,
    )
  );
}

function sameRef(
  left: components["schemas"]["ArtifactRef-Output"],
  right: ProblemFramingSelectionPointer["revisionRef"],
): boolean {
  return sameArtifactRef(left, right);
}

function newOpaqueId(): string {
  if (typeof globalThis.crypto?.randomUUID !== "function") {
    throw new Error("A secure browser request identifier is unavailable.");
  }
  return globalThis.crypto.randomUUID();
}

export type MeasuredFramingActor = Readonly<{
  tenant_id: string;
  cell_id: string;
  user_id: string;
}>;

export type MeasuredFramingSelection = Readonly<{
  question: string;
  frameId: string;
  frameScopeRef: string;
  revisionRef: FramingArtifactRef;
}>;

function hasCompleteMeasuredCapacityProfile(frame: FramingDraft): boolean {
  const profile = frame.capacity_profile;
  const inputPorts = profile?.input_ports_ref;
  const observedInputs = profile?.observed_inputs;
  if (
    !profile ||
    !isExactHash(profile.model_artifact_id) ||
    typeof profile.world_scope !== "string" ||
    !profile.world_scope.trim() ||
    typeof profile.known_at !== "string" ||
    !Number.isFinite(Date.parse(profile.known_at)) ||
    typeof profile.protected_minimum !== "string" ||
    !Number.isFinite(Number(profile.protected_minimum)) ||
    !Array.isArray(profile.outcome_path) ||
    profile.outcome_path.length === 0 ||
    !profile.evidence ||
    typeof profile.evidence !== "object" ||
    Array.isArray(profile.evidence) ||
    Object.values(profile.evidence).some(
      (value) => !Number.isFinite(Number(value)),
    ) ||
    !inputPorts ||
    !isExactArtifactRef(inputPorts) ||
    inputPorts.kind !== "ir.model_input_port_declaration" ||
    inputPorts.media_type !== "application/json" ||
    !observedInputs
  ) {
    return false;
  }
  if (typeof observedInputs !== "object" || Array.isArray(observedInputs)) {
    return false;
  }
  const entries = Object.entries(observedInputs);
  return (
    entries.length > 0 &&
    entries.every(
      ([name, ref]) =>
        name.trim().length > 0 &&
        isExactArtifactRef(ref) &&
        ref.kind === "catalog.scoped_measurement_occurrence" &&
        ref.media_type === "application/json",
    )
  );
}

export async function loadMeasuredFraming(
  revisionRef: components["schemas"]["ArtifactRef-Output"],
  frameScopeRef: string,
  actor: MeasuredFramingActor,
  signal: AbortSignal,
): Promise<MeasuredFramingSelection> {
  if (
    !isExactArtifactRef(revisionRef) ||
    revisionRef.kind !== "runtime.quality.problem_framing_revision" ||
    revisionRef.media_type !== "application/json" ||
    !frameScopeRef.trim() ||
    !isExactHash(frameScopeRef) ||
    !actor.tenant_id.trim() ||
    !actor.cell_id.trim() ||
    !actor.user_id.trim()
  ) {
    throw new Error("Measured framing selection is incomplete.");
  }

  const { data, error, response } = await runtimeApiClient.GET(READ_PATH, {
    cache: "no-store",
    signal,
    params: {
      path: { revision_id: revisionRef.artifact_id },
      query: {
        manifest_profile_sha256: revisionRef.manifest_profile_sha256,
      },
    },
  });
  if (error || !response.ok || !data) {
    throw createRuntimeApiError(
      response,
      error,
      "Measured framing source could not be loaded",
    );
  }

  const frames = data.revision.submission.frames;
  const frameIds = frames.map((frame) => frame.frame_id);
  const declaredScopeIds = Object.keys(data.frame_scope_refs);
  const matchingFrames = frames.filter(
    (frame) => data.frame_scope_refs[frame.frame_id] === frameScopeRef,
  );
  const caseContext = data.revision.submission.case_context;
  if (
    !isExactArtifactRef(data.revision_ref) ||
    data.revision_ref.kind !== "runtime.quality.problem_framing_revision" ||
    data.revision_ref.media_type !== "application/json" ||
    !sameRef(data.revision_ref, revisionRef) ||
    data.revision.tenant_id !== actor.tenant_id ||
    data.revision.cell_id !== actor.cell_id ||
    data.revision.actor_subject !== actor.user_id ||
    !data.revision.submission.question.trim() ||
    frameIds.some((frameId) => !frameId.trim()) ||
    new Set(frameIds).size !== frameIds.length ||
    declaredScopeIds.length !== frameIds.length ||
    declaredScopeIds.some((frameId) => !frameIds.includes(frameId)) ||
    Object.values(data.frame_scope_refs).some(
      (scopeRef) => !isExactHash(scopeRef),
    ) ||
    matchingFrames.length !== 1 ||
    (caseContext != null &&
      (!isSupportedCaseContext(caseContext) ||
        caseContext.answers.some(
          (record) => record.actor_subject !== actor.user_id,
        )))
  ) {
    throw new Error("Measured framing source changed or is ambiguous.");
  }

  const [frame] = matchingFrames;
  if (
    !frame ||
    !hasCompleteMeasuredCapacityProfile(frame) ||
    frame.unknowns.some(
      (unknown) =>
        unknown.resolution_kind === "user_choice" &&
        !hasRecordedChoice(
          caseContext?.answers ?? [],
          unknown.unknown_id,
          frame.frame_id,
          frameScopeRef,
        ),
    )
  ) {
    throw new Error("Measured framing source is incomplete or unresolved.");
  }

  return {
    question: data.revision.submission.question,
    frameId: frame.frame_id,
    frameScopeRef,
    revisionRef: {
      artifact_id: data.revision_ref.artifact_id,
      kind: data.revision_ref.kind,
      manifest_profile_sha256: data.revision_ref.manifest_profile_sha256,
      media_type: data.revision_ref.media_type,
    },
  };
}

export type ProblemFramingSelectionAcceptedHandler = (
  pointer: ProblemFramingSelectionPointer,
  readback: FramingReadback,
) => void;

export type UseProblemFramingOptions = Readonly<{
  onSelectionAccepted?: ProblemFramingSelectionAcceptedHandler;
  resetKey?: number | string;
}>;

export function useProblemFraming({
  onSelectionAccepted,
  resetKey = "",
}: UseProblemFramingOptions = {}) {
  const { locale, t } = useI18n();
  const authz = useAuthz();
  const actorKey =
    authz.status === "ready" && authz.user
      ? [authz.user.tenant_id, authz.user.cell_id, authz.user.user_id]
      : null;
  const environmentKey = JSON.stringify([actorKey, locale, resetKey]);
  const environmentKeyRef = useRef(environmentKey);
  environmentKeyRef.current = environmentKey;
  const [state, setState] = useState<FramingState>(emptyState);
  const sequenceRef = useRef(0);
  const controllerRef = useRef<AbortController | null>(null);
  const replayIntentRef = useRef<PendingReplay | null>(null);

  const cancelCurrent = useCallback(() => {
    sequenceRef.current += 1;
    controllerRef.current?.abort();
    controllerRef.current = null;
    replayIntentRef.current = null;
  }, []);

  useEffect(() => {
    cancelCurrent();
    setState(emptyState());
  }, [cancelCurrent, environmentKey]);

  useEffect(() => () => cancelCurrent(), [cancelCurrent]);

  const isCurrent = useCallback(
    (
      sequence: number,
      controller: AbortController,
      requestEnvironment: string,
    ) =>
      sequenceRef.current === sequence &&
      !controller.signal.aborted &&
      environmentKeyRef.current === requestEnvironment,
    [],
  );

  const restore = useCallback(
    async (pointer: ProblemFramingSelectionPointer | null | undefined) => {
      if (!pointer) return;
      const actor = authz.status === "ready" ? authz.user : null;
      if (!actor) {
        setState({
          ...emptyState(),
          error: t("clerk.framing.unavailable"),
          status: "error",
        });
        return;
      }
      cancelCurrent();
      const controller = new AbortController();
      const sequence = ++sequenceRef.current;
      const requestEnvironment = environmentKeyRef.current;
      controllerRef.current = controller;
      setState({ ...emptyState(), status: "loading" });
      try {
        const { data, error, response } = await runtimeApiClient.GET(
          READ_PATH,
          {
            cache: "no-store",
            signal: controller.signal,
            params: {
              path: { revision_id: pointer.revisionRef.artifact_id },
              query: {
                manifest_profile_sha256:
                  pointer.revisionRef.manifest_profile_sha256,
              },
            },
          },
        );
        if (!isCurrent(sequence, controller, requestEnvironment)) return;
        if (error || !response.ok || !data) {
          throw createRuntimeApiError(
            response,
            error,
            "Saved framing candidate could not be loaded",
          );
        }
        const caseContext = data.revision.submission.case_context;
        if (
          data.revision.actor_subject !== actor.user_id ||
          data.revision.tenant_id !== actor.tenant_id ||
          data.revision.cell_id !== actor.cell_id ||
          !sameRef(data.revision_ref, pointer.revisionRef) ||
          caseContext?.case_id !== pointer.caseId ||
          !isSupportedCaseContext(caseContext) ||
          caseContext.answers.some(
            (record) => record.actor_subject !== actor.user_id,
          ) ||
          !isExactHash(pointer.frameScopeRef) ||
          data.frame_scope_refs[pointer.frameId] !== pointer.frameScopeRef ||
          !data.revision.submission.frames.some(
            (frame) => frame.frame_id === pointer.frameId,
          )
        ) {
          throw new Error(t("clerk.framing.savedReferenceMismatch"));
        }
        setState({
          ...emptyState(),
          readback: data,
          selectedFrameId: pointer.frameId,
          status: "ready",
        });
      } catch (error) {
        if (!isCurrent(sequence, controller, requestEnvironment)) return;
        setState({
          ...emptyState(),
          error:
            error instanceof Error
              ? error.message
              : t("clerk.framing.unavailable"),
          status: "error",
        });
      } finally {
        if (isCurrent(sequence, controller, requestEnvironment)) {
          controllerRef.current = null;
        }
      }
    },
    [authz, cancelCurrent, isCurrent, t],
  );

  const invalidateDraft = useCallback(
    (nextQuestion: string) => {
      const currentReadback = state.readback;
      if (nextQuestion === currentReadback?.revision.original_question) return;
      if (
        nextQuestion === state.editBase?.readback.revision.original_question
      ) {
        cancelCurrent();
        setState({
          ...emptyState(),
          readback: state.editBase.readback,
          status: "ready",
        });
        return;
      }

      const caseId = currentReadback?.revision.submission.case_context?.case_id;
      const editBase =
        currentReadback &&
        caseId &&
        isExactArtifactRef(currentReadback.revision_ref)
          ? {
              caseId,
              previousRevisionRef: currentReadback.revision_ref,
              readback: currentReadback,
            }
          : null;
      cancelCurrent();
      setState((current) => ({
        ...emptyState(),
        editBase: editBase ?? current.editBase,
        previousReadback: currentReadback ?? current.previousReadback,
      }));
    },
    [cancelCurrent, state.editBase, state.readback],
  );

  const beginRevision = useCallback((): string | null => {
    const readback = state.readback;
    if (!readback || !isExactArtifactRef(readback.revision_ref)) return null;
    const caseId = readback.revision.submission.case_context?.case_id;
    if (!caseId) return null;
    cancelCurrent();
    setState({
      ...emptyState(),
      editBase: {
        caseId,
        previousRevisionRef: readback.revision_ref,
        readback,
      },
      previousReadback: readback,
    });
    return readback.revision.original_question;
  }, [cancelCurrent, state.readback]);

  const propose = useCallback(
    async (question: string, domainHint?: string) => {
      const exactQuestion = question.trim();
      if (domainHint?.trim()) {
        cancelCurrent();
        setState({
          ...emptyState(),
          error: t("clerk.framing.domainNotInProtocol"),
          status: "error",
        });
        return;
      }
      if (!exactQuestion) return;
      if (authz.status !== "ready" || !authz.user) {
        setState({
          ...emptyState(),
          error: t("clerk.framing.unavailable"),
          status: "error",
        });
        return;
      }
      const actor = authz.user;

      const pendingReplay = replayIntentRef.current;
      const replay =
        pendingReplay?.kind === "proposal" &&
        pendingReplay.body.question === exactQuestion &&
        pendingReplay.body.language === locale
          ? pendingReplay
          : null;
      const editBase = replay ? null : state.editBase;
      const previousReadback =
        replay?.previousReadback ?? editBase?.readback ?? null;
      let caseId: string;
      let requestKey: string;
      try {
        caseId = replay?.body.case_id ?? editBase?.caseId ?? newOpaqueId();
        requestKey = replay?.key ?? newOpaqueId();
      } catch (error) {
        setState({
          ...emptyState(),
          error:
            error instanceof Error
              ? error.message
              : t("clerk.framing.unavailable"),
          status: "error",
        });
        return;
      }

      controllerRef.current?.abort();
      const controller = new AbortController();
      const sequence = ++sequenceRef.current;
      const requestEnvironment = environmentKeyRef.current;
      controllerRef.current = controller;
      const body: FramingProposalRequest = replay?.body ?? {
        case_id: caseId,
        language: locale,
        question: exactQuestion,
        ...(editBase
          ? {
              previous_revision_ref: toInputRef(editBase.previousRevisionRef),
            }
          : {}),
      };
      const intent: PendingReplay = {
        kind: "proposal",
        body,
        key: requestKey,
        previousReadback,
      };
      replayIntentRef.current = intent;
      setState({
        ...emptyState(),
        editBase,
        previousReadback,
        status: "proposing",
      });

      let responseReceived = false;
      try {
        const { data, error, response } = await runtimeApiClient.POST(
          PROPOSAL_PATH,
          {
            body,
            cache: "no-store",
            signal: controller.signal,
            params: { header: { "Idempotency-Key": requestKey } },
          },
        );
        responseReceived = true;
        replayIntentRef.current = null;
        if (!isCurrent(sequence, controller, requestEnvironment)) return;
        if (error || !response.ok || !data) {
          throw createRuntimeApiError(
            response,
            error,
            "Framing proposal could not be created",
          );
        }
        const caseContext = data.revision.submission.case_context;
        if (
          data.revision.submission.question !== exactQuestion ||
          data.revision.submission.language !== locale ||
          data.revision.original_question !==
            (previousReadback?.revision.original_question ?? exactQuestion) ||
          data.revision.original_language !==
            (previousReadback?.revision.original_language ?? locale) ||
          data.revision.actor_subject !== actor.user_id ||
          data.revision.tenant_id !== actor.tenant_id ||
          data.revision.cell_id !== actor.cell_id ||
          (body.previous_revision_ref
            ? !sameOptionalArtifactRef(
                data.revision.submission.previous_revision_ref,
                body.previous_revision_ref,
              )
            : Boolean(data.revision.submission.previous_revision_ref)) ||
          caseContext?.case_id !== caseId ||
          !isSupportedCaseContext(caseContext) ||
          !isExactArtifactRef(data.revision_ref)
        ) {
          throw new Error(t("clerk.framing.proposalMismatch"));
        }
        setState({
          ...emptyState(),
          previousReadback,
          readback: data,
          status: "ready",
        });
      } catch (error) {
        if (!isCurrent(sequence, controller, requestEnvironment)) return;
        const canReplay = !responseReceived && !controller.signal.aborted;
        replayIntentRef.current = canReplay ? intent : null;
        setState({
          ...emptyState(),
          canReplay,
          previousReadback,
          error:
            error instanceof Error
              ? error.message
              : t("clerk.framing.unavailable"),
          status: "error",
        });
      } finally {
        if (isCurrent(sequence, controller, requestEnvironment)) {
          controllerRef.current = null;
        }
      }
    },
    [authz, cancelCurrent, isCurrent, locale, state.editBase, t],
  );

  const answer = useCallback(
    async (
      unknownId: string,
      action: FramingAnswer["action"],
      optionId?: string,
    ) => {
      const readback = state.readback;
      const context = readback?.revision.submission.case_context;
      if (
        !readback ||
        !context ||
        !isExactArtifactRef(readback.revision_ref) ||
        authz.status !== "ready" ||
        !authz.user
      ) {
        return;
      }
      const actor = authz.user;

      const question = readback.revision.submission.frames
        .flatMap((frame) => frame.unknowns)
        .find((unknown) => unknown.unknown_id === unknownId);
      if (!question || question.resolution_kind !== "user_choice") return;

      const pendingReplay = replayIntentRef.current;
      const replay =
        pendingReplay?.kind === "answer" &&
        pendingReplay.body.case_id === context.case_id &&
        pendingReplay.body.unknown_id === unknownId &&
        pendingReplay.body.action === action &&
        (pendingReplay.body.option_id ?? undefined) === optionId &&
        pendingReplay.body.previous_revision_ref.artifact_id ===
          readback.revision_ref.artifact_id &&
        pendingReplay.body.previous_revision_ref.manifest_profile_sha256 ===
          readback.revision_ref.manifest_profile_sha256
          ? pendingReplay
          : null;
      const frameId =
        replay?.body.frame_id ??
        (action === "select"
          ? (optionId ?? "")
          : (state.selectedFrameId ??
            readback.revision.submission.frames[0]?.frame_id ??
            ""));
      const frameScopeRef =
        replay?.body.frame_scope_ref ?? readback.frame_scope_refs[frameId];
      if (
        !frameId ||
        !frameScopeRef ||
        !isExactHash(frameScopeRef) ||
        (action === "select" &&
          (!optionId ||
            !question.options.some((option) => option.option_id === optionId) ||
            optionId !== frameId)) ||
        (action === "decline" && !question.allow_refusal)
      ) {
        setState((current) => ({
          ...current,
          error: t("clerk.framing.answerScopeUnavailable"),
          status: "error",
        }));
        return;
      }

      let requestKey: string;
      try {
        requestKey = replay?.key ?? newOpaqueId();
      } catch (error) {
        setState((current) => ({
          ...current,
          error:
            error instanceof Error
              ? error.message
              : t("clerk.framing.unavailable"),
          status: "error",
        }));
        return;
      }

      controllerRef.current?.abort();
      const controller = new AbortController();
      const sequence = ++sequenceRef.current;
      const requestEnvironment = environmentKeyRef.current;
      controllerRef.current = controller;
      const body: FramingAnswer = replay?.body ?? {
        action,
        case_id: context.case_id,
        frame_id: frameId,
        frame_scope_ref: frameScopeRef,
        previous_revision_ref: toInputRef(readback.revision_ref),
        unknown_id: unknownId,
        ...(action === "select" ? { option_id: optionId } : {}),
      };
      const intent: PendingReplay = {
        kind: "answer",
        body,
        key: requestKey,
        previousReadback: state.previousReadback,
      };
      replayIntentRef.current = intent;
      setState((current) => ({
        ...current,
        canReplay: false,
        error: null,
        status: "answering",
      }));

      let responseReceived = false;
      try {
        const { data, error, response } = await runtimeApiClient.POST(
          ANSWER_PATH,
          {
            body,
            cache: "no-store",
            signal: controller.signal,
            params: { header: { "Idempotency-Key": requestKey } },
          },
        );
        responseReceived = true;
        replayIntentRef.current = null;
        if (!isCurrent(sequence, controller, requestEnvironment)) return;
        if (error || !response.ok || !data) {
          throw createRuntimeApiError(
            response,
            error,
            "Framing answer could not be recorded",
          );
        }
        const answeredCase = data.revision.submission.case_context;
        const exactAnswerRecorded = answeredCase?.answers.some((record) => {
          const recorded = record.answer;
          return (
            record.actor_subject === actor.user_id &&
            recorded.action === body.action &&
            recorded.case_id === body.case_id &&
            recorded.frame_id === body.frame_id &&
            recorded.frame_scope_ref === body.frame_scope_ref &&
            (recorded.option_id ?? undefined) ===
              (body.option_id ?? undefined) &&
            recorded.unknown_id === body.unknown_id &&
            sameArtifactRef(
              recorded.previous_revision_ref,
              body.previous_revision_ref,
            )
          );
        });
        if (
          !isExactArtifactRef(data.revision_ref) ||
          data.revision.actor_subject !== actor.user_id ||
          data.revision.tenant_id !== actor.tenant_id ||
          data.revision.cell_id !== actor.cell_id ||
          data.revision.original_question !==
            readback.revision.original_question ||
          data.revision.original_language !==
            readback.revision.original_language ||
          data.revision.submission.question !==
            readback.revision.submission.question ||
          data.revision.submission.language !==
            readback.revision.submission.language ||
          answeredCase?.case_id !== context.case_id ||
          !sameCaseProducerBinding(context, answeredCase) ||
          !exactAnswerRecorded ||
          !sameOptionalArtifactRef(
            data.revision.submission.previous_revision_ref,
            body.previous_revision_ref,
          ) ||
          data.frame_scope_refs[frameId] !== frameScopeRef ||
          !data.revision.submission.frames.some(
            (frame) => frame.frame_id === frameId,
          )
        ) {
          throw new Error(t("clerk.framing.answerMismatch"));
        }
        if (action === "decline") {
          setState({
            accepted: false,
            canReplay: false,
            declined: true,
            editBase: null,
            error: null,
            previousReadback: state.previousReadback,
            readback: data,
            selectedFrameId: null,
            status: "declined",
          });
          return;
        }

        const selectedFrame = data.revision.submission.frames.find(
          (frame) => frame.frame_id === frameId,
        );
        const unresolved = selectedFrame?.unknowns.some(
          (unknown) =>
            unknown.resolution_kind === "user_choice" &&
            !hasRecordedChoice(
              answeredCase.answers,
              unknown.unknown_id,
              frameId,
              frameScopeRef,
            ),
        );
        const accepted = !unresolved;
        setState({
          accepted,
          canReplay: false,
          declined: false,
          editBase: null,
          error: null,
          previousReadback: state.previousReadback,
          readback: data,
          selectedFrameId: frameId,
          status: "ready",
        });
        if (accepted) {
          const pointer = pointerFor(data, frameId);
          if (pointer) onSelectionAccepted?.(pointer, data);
        }
      } catch (error) {
        if (!isCurrent(sequence, controller, requestEnvironment)) return;
        const canReplay = !responseReceived && !controller.signal.aborted;
        replayIntentRef.current = canReplay ? intent : null;
        setState((current) => ({
          ...current,
          canReplay,
          error:
            error instanceof Error
              ? error.message
              : t("clerk.framing.unavailable"),
          status: "error",
        }));
      } finally {
        if (isCurrent(sequence, controller, requestEnvironment)) {
          controllerRef.current = null;
        }
      }
    },
    [
      authz,
      isCurrent,
      onSelectionAccepted,
      state.readback,
      state.previousReadback,
      state.selectedFrameId,
      t,
    ],
  );

  const replayExact = useCallback(async () => {
    const replay = replayIntentRef.current;
    if (!replay) return;
    if (replay.kind === "proposal") {
      await propose(replay.body.question);
      return;
    }
    await answer(
      replay.body.unknown_id,
      replay.body.action,
      replay.body.option_id ?? undefined,
    );
  }, [answer, propose]);

  const selectFrame = useCallback((frameId: string) => {
    setState((current) => ({
      ...current,
      accepted: false,
      declined: false,
      error: null,
      selectedFrameId: frameId,
      status: "ready",
    }));
  }, []);

  const confirmFrame = useCallback(
    (frameId: string) => {
      const readback = state.readback;
      if (!readback) return;
      const selectedFrame = readback.revision.submission.frames.find(
        (frame) => frame.frame_id === frameId,
      );
      if (!selectedFrame) return;
      const caseContext = readback.revision.submission.case_context;
      const frameScopeRef = readback.frame_scope_refs[frameId];
      if (
        selectedFrame.unknowns.some(
          (unknown) =>
            unknown.resolution_kind === "user_choice" &&
            !hasRecordedChoice(
              caseContext?.answers ?? [],
              unknown.unknown_id,
              frameId,
              frameScopeRef ?? "",
            ),
        )
      ) {
        return;
      }
      const pointer = pointerFor(readback, frameId);
      if (!pointer) {
        setState((current) => ({
          ...current,
          error: t("clerk.framing.answerScopeUnavailable"),
          status: "error",
        }));
        return;
      }
      setState((current) => ({
        ...current,
        accepted: true,
        declined: false,
        error: null,
        selectedFrameId: frameId,
        status: "ready",
      }));
      onSelectionAccepted?.(pointer, readback);
    },
    [onSelectionAccepted, state.readback, t],
  );

  const clear = useCallback(() => {
    cancelCurrent();
    setState(emptyState());
  }, [cancelCurrent]);

  const readback = state.readback;
  const acceptedSelection =
    state.accepted && readback && state.selectedFrameId
      ? pointerFor(readback, state.selectedFrameId)
      : null;

  return {
    acceptedSelection,
    answer,
    beginRevision,
    canReplay: state.canReplay,
    clear,
    confirmFrame,
    declined: state.declined,
    error: state.error,
    invalidateDraft,
    isPending:
      state.status === "loading" ||
      state.status === "proposing" ||
      state.status === "answering",
    previousReadback: state.previousReadback,
    propose,
    question: readback?.revision.submission.question ?? null,
    replayExact,
    readback,
    restore,
    restoreScope: actorKey ? environmentKey : null,
    selectFrame,
    selectedFrameId: state.selectedFrameId,
    status: state.status,
  };
}
