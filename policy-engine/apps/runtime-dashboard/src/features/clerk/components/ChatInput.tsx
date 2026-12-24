import {
  type KeyboardEvent,
  type SyntheticEvent,
  useRef,
  useState,
} from "react";

import { Button } from "@polisyos/atlas-ui";
import type { ModelProfileInfo } from "@/api/hooks/useLlmProfiles";
import { modelProfileRecipientEndpoint } from "@/features/composer";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { formatCurrency } from "@/shared/lib/utils";
import { CLERK_DEFAULT_DOMAIN_HINTS } from "../domain/clerkDefaults";

type ChatInputProps = {
  onProfileChange: (profileId: string | null) => void;
  onSubmit: (question: string, domainHint?: string) => void;
  profiles: readonly ModelProfileInfo[];
  profilesLoading: boolean;
  selectedProfile: ModelProfileInfo | null;
  disabled?: boolean;
};

export function ChatInput({
  onProfileChange,
  onSubmit,
  profiles,
  profilesLoading,
  selectedProfile,
  disabled,
}: ChatInputProps) {
  const { t } = useI18n();
  const [value, setValue] = useState("");
  const [domainHint, setDomainHint] = useState("");
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  const submitQuestion = () => {
    const trimmed = value.trim();
    if (!trimmed || disabled || !selectedProfile) {
      return;
    }
    onSubmit(trimmed, domainHint || undefined);
    setValue("");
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
        value={value}
        onChange={(e) => setValue(e.target.value)}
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
            {t("clerk.modelProfileRequired")}
          </p>
        )}
      </div>
      <div className="flex items-center justify-between gap-3">
        <select
          value={domainHint}
          onChange={(e) => setDomainHint(e.target.value)}
          className="rounded-[var(--radius-pill)] border border-[var(--line)] bg-[var(--surface)] px-3 py-2 text-xs font-semibold text-[var(--slate)] focus:border-[var(--teal)] focus:outline-none"
        >
          <option value="">{t("clerk.chatDomainAuto")}</option>
          {CLERK_DEFAULT_DOMAIN_HINTS.map((hint) => (
            <option key={hint} value={hint}>
              {hint.charAt(0).toUpperCase() + hint.slice(1).replace("_", " ")}
            </option>
          ))}
        </select>
        <Button
          type="submit"
          variant="primary"
          size="md"
          disabled={disabled || !value.trim() || !selectedProfile}
        >
          {disabled ? t("clerk.chatStreaming") : t("clerk.chatSubmit")}
        </Button>
      </div>
    </form>
  );
}
