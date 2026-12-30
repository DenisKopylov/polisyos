import { useEffect, useRef, useState } from "react";

import { useFeatureFlags } from "@/app/providers/FeatureFlagProvider";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { JanusGlyph } from "@/shared/brand/JanusGlyph";
import { Button } from "@polisyos/atlas-ui";
import { hasProducerFinishedAt, useChatStore } from "../state/useChatStore";
import { useClerkNlRun } from "../hooks/useClerkNlRun";
import { useClerkProblemFraming } from "../hooks/useClerkProblemFraming";
import { useConversationContext } from "../hooks/useConversationContext";
import type { FramingSelectionPointer } from "../state/useChatStore";
import { ChatInput } from "./ChatInput";
import { ChatMessage } from "./ChatMessage";
import { ClerkProblemFraming } from "./ClerkProblemFraming";
import { ClerkFollowUpBar } from "./ClerkFollowUpBar";
import { ClerkContextCandidate } from "./ClerkContextCandidate";
import { ExportConversation } from "./ExportConversation";
import { ConversationHistorySearch } from "./ConversationHistorySearch";
import { ControlPreAdmissionRecoveryNotice } from "@/features/runs";

export function ChatContainer() {
  const { locale, t } = useI18n();
  const { flags } = useFeatureFlags();
  const { messages, streamInterruption } = useChatStore();
  const {
    profiles,
    profilesLoading,
    selectedProfile,
    setSelectedProfileId,
    submit,
    stopTracking,
    isLoading,
    recovery,
  } = useClerkNlRun();
  const framing = useClerkProblemFraming();
  const [draftQuestion, setDraftQuestion] = useState("");
  const [domainHint, setDomainHint] = useState("");
  const [reviewFraming, setReviewFraming] = useState(false);
  const restoredScopeRef = useRef<string | null>(null);
  const ctx = useConversationContext();
  const messagesEndRef = useRef<HTMLDivElement>(null);
  const [showHistory, setShowHistory] = useState(false);
  const atlasEnabled = flags.enableAtlasV2;

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [framing.status, messages.length, isLoading, streamInterruption]);

  useEffect(() => {
    if (!framing.restoreScope) {
      restoredScopeRef.current = null;
      return;
    }
    if (restoredScopeRef.current === framing.restoreScope) return;
    restoredScopeRef.current = framing.restoreScope;
    const lastUserIndex = messages.reduce(
      (lastIndex, message, index) =>
        message.role === "user" ? index : lastIndex,
      -1,
    );
    const pointer = [...messages]
      .map((message, index) => ({ index, pointer: message.framingSelection }))
      .reverse()
      .find(({ index, pointer: savedPointer }) =>
        savedPointer ? index >= lastUserIndex : false,
      )?.pointer;
    void framing.restore(pointer);
  }, [framing.restoreScope, framing.restore, messages]);

  const handleSuggestionSelect = (question: string) => {
    framing.clear();
    setReviewFraming(false);
    setDraftQuestion("");
    void submit(question);
  };

  const handleInputSubmit = (
    question: string,
    nextDomainHint: string | undefined,
    shouldReviewFraming: boolean,
  ) => {
    if (shouldReviewFraming) {
      void framing.propose(question, nextDomainHint);
      return;
    }
    framing.clear();
    setReviewFraming(false);
    setDraftQuestion("");
    void submit(question, nextDomainHint);
  };

  const handleDraftQuestionChange = (question: string) => {
    setDraftQuestion(question);
    framing.invalidateDraft(question);
  };

  const handleReviewFramingChange = (enabled: boolean) => {
    setReviewFraming(enabled);
    if (!enabled) framing.clear();
  };

  const handleDomainHintChange = (nextDomainHint: string) => {
    setDomainHint(nextDomainHint);
    if (nextDomainHint.trim()) framing.clear();
  };

  const handleBeginRevision = () => {
    const question = framing.beginRevision();
    if (question === null) return;
    setReviewFraming(true);
    setDraftQuestion(question);
  };

  const handleFramedLaunch = async (selection: FramingSelectionPointer) => {
    if (!framing.question) return;
    const accepted = await submit(
      framing.question,
      domainHint || undefined,
      selection,
    );
    if (accepted) {
      setDraftQuestion("");
      setReviewFraming(false);
      framing.clear();
    }
  };

  // Build follow-up actions from context
  const followUpActions = ctx.contextualSuggestions.slice(0, 3).map((s) => ({
    label: s.length > 40 ? s.slice(0, 40) + "..." : s,
    value: s,
  }));
  const latestResponse = [...messages]
    .reverse()
    .find((message) => message.role === "system");
  const responseAllowsFollowUps =
    !latestResponse?.runId ||
    hasProducerFinishedAt(latestResponse.runFinishedAt);

  return (
    <div className="panel flex flex-1 flex-col overflow-hidden rounded-[var(--radius-panel)]">
      {/* Top bar: history + export */}
      <div className="flex items-center justify-between border-b border-[var(--line)] px-4 py-3">
        <div className="flex items-center gap-3">
          {atlasEnabled ? (
            <div className="flex items-center gap-3">
              <JanusGlyph decorative size={32} variant="mark" />
              <div className="grid gap-1">
                <p className="eyebrow">{t("shell.header.shellLite")}</p>
                <p className="text-sm font-semibold text-[var(--ink)]">
                  {t("clerk.newAnalysis")}
                </p>
              </div>
            </div>
          ) : null}
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => setShowHistory(!showHistory)}
          >
            {t("clerk.history")}
          </Button>
        </div>
        <ExportConversation />
      </div>

      {/* History panel (slides in) */}
      {showHistory && (
        <div className="border-b border-[var(--line)] bg-[var(--panel)] px-5 py-4">
          <ConversationHistorySearch onClose={() => setShowHistory(false)} />
        </div>
      )}

      {/* Messages */}
      <div
        className="flex flex-1 flex-col gap-4 overflow-y-auto px-5 py-6"
        role="log"
        aria-live="polite"
      >
        <ClerkContextCandidate />
        {messages.length === 0 && (
          <div className="flex flex-1 flex-col items-center justify-center gap-3 text-center">
            {atlasEnabled ? (
              <JanusGlyph decorative size={32} variant="mark" />
            ) : null}
            <h2 className="text-xl font-bold text-[var(--ink)]">
              {t("clerk.welcomeTitle")}
            </h2>
            <p className="max-w-[480px] text-sm leading-relaxed text-[var(--slate)]">
              {t("clerk.welcomeSubtitle")}
            </p>
          </div>
        )}
        {messages.map((msg, i) => (
          <ChatMessage
            key={msg.id}
            message={msg}
            isStreaming={
              isLoading &&
              !streamInterruption &&
              msg.role === "system" &&
              i === messages.length - 1
            }
            onSuggestionSelect={isLoading ? undefined : handleSuggestionSelect}
          />
        ))}
        <ClerkProblemFraming
          acceptedSelection={framing.acceptedSelection}
          canReplay={framing.canReplay}
          declined={framing.declined}
          draftQuestion={draftQuestion}
          error={framing.error}
          isPending={framing.isPending || isLoading}
          previousReadback={framing.previousReadback}
          profileAvailable={Boolean(selectedProfile)}
          readback={framing.readback}
          selectedFrameId={framing.selectedFrameId}
          status={framing.status}
          onAnswer={framing.answer}
          onBeginRevision={handleBeginRevision}
          onConfirmFrame={framing.confirmFrame}
          onLaunch={(selection) => void handleFramedLaunch(selection)}
          onResumeQuestion={(question) => {
            setDraftQuestion(question);
            setReviewFraming(true);
          }}
          onReplay={() => void framing.replayExact()}
          onSelectFrame={framing.selectFrame}
        />
        <div ref={messagesEndRef} />
      </div>

      <ControlPreAdmissionRecoveryNotice
        data={recovery.data ?? null}
        error={recovery.error}
      />

      {streamInterruption && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--line)] px-5 py-2">
          <div role="status" className="text-sm text-[var(--ink)]">
            <p>
              {streamInterruption === "disconnected"
                ? t("collaboration.toolbar.disconnected")
                : locale === "uk"
                  ? "Очікуємо на оновлення стану аналізу."
                  : "Waiting for a run update."}
            </p>
            <p className="text-xs text-[var(--slate)]">
              {locale === "uk"
                ? "Аналіз може тривати після припинення відстеження."
                : "The run may continue after you stop tracking it."}
            </p>
          </div>
          <Button
            type="button"
            variant="secondary"
            size="sm"
            onClick={stopTracking}
          >
            {locale === "uk" ? "Припинити відстеження" : "Stop tracking"}
          </Button>
        </div>
      )}

      {!isLoading &&
        responseAllowsFollowUps &&
        messages.length > 0 &&
        followUpActions.length > 0 && (
          <ClerkFollowUpBar
            actions={followUpActions}
            onAction={handleSuggestionSelect}
          />
        )}

      <ChatInput
        draftQuestion={draftQuestion}
        domainHint={domainHint}
        framingPending={framing.isPending}
        reviewFraming={reviewFraming}
        onDraftQuestionChange={handleDraftQuestionChange}
        onDomainHintChange={handleDomainHintChange}
        onReviewFramingChange={handleReviewFramingChange}
        onProfileChange={setSelectedProfileId}
        onSubmit={handleInputSubmit}
        profiles={profiles}
        profilesLoading={profilesLoading}
        selectedProfile={selectedProfile}
        streamInterrupted={Boolean(streamInterruption)}
        disabled={isLoading}
      />
    </div>
  );
}
