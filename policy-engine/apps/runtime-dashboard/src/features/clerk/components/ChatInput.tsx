import { type KeyboardEvent, type SyntheticEvent, useRef } from "react";

import { Button } from "@polisyos/atlas-ui";
import type { ModelProfileInfo } from "@/api/hooks/useLlmProfiles";
import { modelProfileRecipientEndpoint } from "@/features/composer";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { formatCurrency } from "@/shared/lib/utils";
import { CLERK_DEFAULT_DOMAIN_HINTS } from "../domain/clerkDefaults";

type ChatInputProps = {
  draftQuestion: string;
  domainHint: string;
  framingPending: boolean;
  reviewFraming: boolean;
  onDraftQuestionChange: (question: string) => void;
  onDomainHintChange: (domainHint: string) => void;
  onReviewFramingChange: (enabled: boolean) => void;
  onProfileChange: (profileId: string | null) => void;
  onSubmit: (
    question: string,
    domainHint: string | undefined,
    reviewFraming: boolean,
  ) => void;
  profiles: readonly ModelProfileInfo[];
  profilesLoading: boolean;
  selectedProfile: ModelProfileInfo | null;
  streamInterrupted?: boolean;
  disabled?: boolean;
};

export function ChatInput({
  draftQuestion,
  domainHint,
  framingPending,
  reviewFraming,
  onDraftQuestionChange,
  onDomainHintChange,
  onReviewFramingChange,
  onProfileChange,
  onSubmit,
  profiles,
  profilesLoading,
  selectedProfile,
  streamInterrupted,
  disabled,
}: ChatInputProps) {
  const { t } = useI18n();
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  const submitQuestion = () => {
    const trimmed = draftQuestion.trim();
    const customDomainUnsupported = reviewFraming && Boolean(domainHint.trim());
    if (
      !trimmed ||
      disabled ||
      framingPending ||
      (!reviewFraming && !selectedProfile) ||
      customDomainUnsupported
    ) {
      return;
    }
    onSubmit(trimmed, domainHint || undefined, reviewFraming);
    textareaRef.current?.focus();
  };

  const handleSubmit = (event: SyntheticEvent<HTMLFormElement>) => {
    event.preventDefault();
    submitQuestion();
  };

  const handleKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      submitQuestion();
    }
  };

  return (
    <form
      onSubmit={handleSubmit}
      className="flex flex-col gap-3 rounded-b-[var(--radius-panel)] border-t border-[var(--line)] bg-[var(--panel)] px-5 py-4"
    >
      <textarea
        ref={textareaRef}
        value={draftQuestion}
        onChange={(e) => onDraftQuestionChange(e.target.value)}
        onKeyDown={handleKeyDown}
        placeholder={t("clerk.chatPlaceholder")}
        disabled={disabled}
        rows={3}
        className="w-full resize-none rounded-[var(--radius-card)] border border-[var(--line)] bg-[var(--surface)] px-4 py-3 text-[16px] leading-relaxed text-[var(--ink)] transition-[border-color,box-shadow] duration-[var(--motion-fast)] placeholder:text-[var(--slate)] focus:border-[var(--teal)] focus:ring-2 focus:ring-[var(--focus-ring)] focus:outline-none"
      />
      <div className="rounded-[var(--radius-card)] border border-[var(--line)] bg-[var(--surface)] p-3">
        <label
          htmlFor="clerk-model-profile"
          className="mb-1 block text-xs font-semibold text-[var(--slate)]"
        >
          {t("clerk.modelProfileLabel")}
        </label>
        <select
          id="clerk-model-profile"
          value={selectedProfile?.profile_id ?? ""}
          onChange={(event) => onProfileChange(event.target.value || null)}
          disabled={disabled || profilesLoading}
          className="w-full rounded-[var(--radius-pill)] border border-[var(--line)] bg-[var(--surface)] px-3 py-2 text-sm text-[var(--ink)] focus:border-[var(--teal)] focus:outline-none"
        >
          <option value="">
            {profilesLoading
              ? t("clerk.modelProfilesLoading")
              : t("clerk.modelProfilePlaceholder")}
          </option>
          {profiles
            .filter(
              (profile) =>
                profile.enabled &&
                modelProfileRecipientEndpoint(profile) !== null,
            )
            .map((profile) => (
              <option key={profile.profile_id} value={profile.profile_id}>
                {profile.profile_id} · {profile.provider} · {profile.model_id}
              </option>
            ))}
        </select>
        {selectedProfile ? (
          <div className="mt-2 space-y-1 text-xs text-[var(--slate)]">
            <p className="break-all">
              {t("pages.composer.profileRecipient", {
                endpoint:
                  modelProfileRecipientEndpoint(selectedProfile) ??
                  t("pages.composer.profileRecipientUnavailable"),
              })}
            </p>
            <p>{t("pages.composer.modelOutputCandidate")}</p>
            <div className="flex flex-wrap gap-2">
              <span>
                {selectedProfile.input_cost_per_mtoken_usd != null
                  ? t("pages.composer.inputCostPerMillion", {
                      cost: formatCurrency(
                        selectedProfile.input_cost_per_mtoken_usd,
                      ),
                    })
                  : t("pages.composer.inputCostUnknown")}
              </span>
              <span>
                {selectedProfile.output_cost_per_mtoken_usd != null
                  ? t("pages.composer.outputCostPerMillion", {
                      cost: formatCurrency(
                        selectedProfile.output_cost_per_mtoken_usd,
                      ),
                    })
                  : t("pages.composer.outputCostUnknown")}
              </span>
            </div>
            <p>{t("pages.composer.totalCostCapNotEnforced")}</p>
          </div>
        ) : (
          <p className="mt-2 text-xs text-[var(--slate)]">
            {reviewFraming
              ? t("clerk.framing.profileOptionalForPreview")
              : t("clerk.modelProfileRequired")}
          </p>
        )}
      </div>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-3">
          <select
            aria-label={t("clerk.chatDomainHint")}
            value={domainHint}
            onChange={(e) => onDomainHintChange(e.target.value)}
            disabled={disabled}
            className="rounded-[var(--radius-pill)] border border-[var(--line)] bg-[var(--surface)] px-3 py-2 text-xs font-semibold text-[var(--slate)] focus:border-[var(--teal)] focus:outline-none"
          >
            <option value="">{t("clerk.chatDomainAuto")}</option>
            {CLERK_DEFAULT_DOMAIN_HINTS.map((hint) => (
              <option key={hint} value={hint}>
                {hint.charAt(0).toUpperCase() + hint.slice(1).replace("_", " ")}
              </option>
            ))}
          </select>
          <label className="flex items-center gap-2 text-xs font-semibold text-[var(--ink)]">
            <input
              type="checkbox"
              checked={reviewFraming}
              onChange={(event) => onReviewFramingChange(event.target.checked)}
              disabled={disabled}
              className="size-4 accent-[var(--teal)]"
            />
            {t("clerk.framing.optIn")}
          </label>
        </div>
        <Button
          type="submit"
          variant="primary"
          size="md"
          disabled={
            disabled ||
            framingPending ||
            !draftQuestion.trim() ||
            (reviewFraming ? Boolean(domainHint.trim()) : !selectedProfile)
          }
        >
          {disabled && !streamInterrupted
            ? t("clerk.chatStreaming")
            : reviewFraming
              ? t("clerk.framing.request")
              : t("clerk.chatSubmit")}
        </Button>
      </div>
      {reviewFraming ? (
        <div className="space-y-1 text-xs text-[var(--slate)]">
          <p>{t("clerk.framing.localPreview")}</p>
          {domainHint.trim() ? (
            <p className="text-[var(--danger)]" role="status">
              {t("clerk.framing.domainNotInProtocol")}
            </p>
          ) : null}
        </div>
      ) : null}
    </form>
  );
}
