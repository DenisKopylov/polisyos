import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { zodResolver } from "@hookform/resolvers/zod";
import {
  useFieldArray,
  useForm,
  useFormState,
  useWatch,
  type UseFormRegister,
  type UseFormReturn,
} from "react-hook-form";
import { useNavigate } from "react-router-dom";
import type { RunLaunchResponse } from "@polisyos/runtime-api-client";

import { useLaunchNlRun } from "@/api/hooks/useLaunchNlRun";
import { useLaunchRun } from "@/api/hooks/useLaunchRun";
import type { ModelProfileInfo } from "@/api/hooks/useLlmProfiles";
import { useAuthz } from "@/app/authz/AuthzProvider";
import type { AuthorityLocalScope } from "@/app/offline/authorityLocalState";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import {
  cn,
  formatCurrency,
  formatDate,
  formatNumber,
} from "@/shared/lib/utils";
import { PrefetchLink } from "@/app/routes/PrefetchLink";
import { Glyph } from "@/shared/brand/Glyph";
import type { GlyphName } from "@/shared/brand/glyph-vocabulary";
import {
  Badge,
  Button,
  Checkbox,
  Input,
  Label,
  PanelSkeleton,
  Radio,
  Select,
  Textarea,
} from "@polisyos/atlas-ui";
import { ApiErrorAlert } from "@/shared/ui";
import { ControlPreAdmissionRecoveryNotice } from "@/features/runs";
import {
  buildNaturalLanguageLaunchRequest,
  buildWorkflowLaunchRequest,
  hasInvalidLimitedRunBudget,
  naturalLanguageLaunchSchema,
  type NaturalLanguageLaunchFormInputValues,
  type NaturalLanguageLaunchFormValues,
  type ParamFormValue,
  type WorkflowLaunchFormInputValues,
  type WorkflowLaunchFormValues,
  workflowLaunchSchema,
} from "../domain/forms";
import { launchStatusTone } from "../domain/launchPresentation";
import {
  buildComposerDraftKey,
  deleteComposerDraft,
  loadComposerDraftResult,
  mergeAndSaveComposerDraft,
  mergeComposerDraftValues,
  saveComposerDraft,
  type ComposerDraftMode,
  type ComposerDraftRecord,
  type ComposerDraftValues,
} from "../state/composerDraftRepository";
import { useComposerDraftStore } from "../state/useComposerDraftStore";

type RecentLaunch = {
  runId: string;
  status: RunLaunchResponse["status"];
};

type SectionSharedProps = {
  autoMaterializationEnabled: boolean;
  fromRunId: string | null;
  onLaunchCreated: (runId: string, status: RunLaunchResponse["status"]) => void;
  preflightEnabled: boolean;
  recentLaunches: RecentLaunch[];
};

type NaturalLanguageComposerSectionProps = SectionSharedProps & {
  llmProfiles: ModelProfileInfo[];
  llmProfilesError: unknown;
  llmProfilesLoading: boolean;
  maxIterationsConstraint: number;
  maxParallelConstraint: number;
  multimodelEnabled: boolean;
};

const EMPTY_EXPECTED_OUTPUT = {
  description: "",
  kind: "",
};

const EMPTY_GOVERNANCE_CONSTRAINT = {
  rule: "",
  scope: "",
  severity: "warning",
};

function providerBadge(provider: string) {
  const normalized = provider.toLowerCase();
  if (normalized === "openai") return "bg-green-500/10 text-green-700";
  if (normalized === "anthropic") return "bg-amber-500/10 text-amber-700";
  if (normalized === "google") return "bg-sky-500/10 text-sky-700";
  if (normalized === "gonka") return "bg-orange-500/10 text-orange-700";
  return "bg-text/10 text-text";
}

function AtlasFormSection({
  children,
  description,
  eyebrow,
  glyph,
  title,
  tone = "default",
  trailing,
}: {
  children: ReactNode;
  description?: string;
  eyebrow: string;
  glyph: GlyphName;
  title: string;
  tone?: "accent" | "default";
  trailing?: ReactNode;
}) {
  return (
    <section
      className={cn(
        "rounded-[28px] border p-5 shadow-[inset_0_1px_0_rgba(255,255,255,0.55)] md:p-6",
        tone === "accent"
          ? "border-[rgba(28,139,130,0.14)] bg-[linear-gradient(145deg,rgba(28,139,130,0.12),rgba(181,139,43,0.07)),rgba(255,255,255,0.76)]"
          : "border-[rgba(23,25,29,0.08)] bg-white/70",
      )}
    >
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="max-w-3xl space-y-3">
          <div className="flex items-center gap-3">
            <span className="grid size-10 place-items-center rounded-full bg-[rgba(23,25,29,0.06)]">
              <Glyph decorative name={glyph} size={16} />
            </span>
            <div>
              <p className="eyebrow">{eyebrow}</p>
              <h3 className="text-xl font-semibold tracking-[-0.03em]">
                {title}
              </h3>
            </div>
          </div>
          {description ? (
            <p className="text-muted text-sm leading-6">{description}</p>
          ) : null}
        </div>
        {trailing}
      </div>
      <div className="mt-5 space-y-4">{children}</div>
    </section>
  );
}

function AtlasMetricTile({
  hint,
  label,
  value,
}: {
  hint?: string;
  label: string;
  value: string;
}) {
  return (
    <div className="rounded-[22px] border border-[rgba(23,25,29,0.07)] bg-white/64 p-4 shadow-[inset_0_1px_0_rgba(255,255,255,0.55)]">
      <span className="text-muted block text-xs tracking-[0.12em] uppercase">
        {label}
      </span>
      <strong className="mt-2 block text-2xl font-semibold tracking-[-0.04em]">
        {value}
      </strong>
      {hint ? (
        <p className="text-muted mt-2 text-sm leading-6">{hint}</p>
      ) : null}
    </div>
  );
}

function AtlasRail({ children }: { children: ReactNode }) {
  return (
    <aside className="xl:sticky xl:top-6">
      <div className="space-y-5 rounded-[30px] bg-[linear-gradient(180deg,rgba(38,49,58,0.98),rgba(20,22,26,0.96))] p-5 text-[#f5f0e6] shadow-[0_26px_40px_rgba(23,25,29,0.18)] md:p-6">
        {children}
      </div>
    </aside>
  );
}

function AtlasRailSection({
  children,
  eyebrow,
  title,
}: {
  children: ReactNode;
  eyebrow: string;
  title: string;
}) {
  return (
    <section className="space-y-3 border-t border-white/10 pt-5 first:border-t-0 first:pt-0">
      <div>
        <p className="font-mono text-[11px] tracking-[0.12em] text-white/52 uppercase">
          {eyebrow}
        </p>
        <h4 className="mt-2 text-lg font-semibold tracking-[-0.03em] text-[#fff8ef]">
          {title}
        </h4>
      </div>
      {children}
    </section>
  );
}

function buildWorkflowDefaults(
  t: ReturnType<typeof useI18n>["t"],
  fromRunId: string | null,
): WorkflowLaunchFormValues {
  return {
    dataSourceType: "snapshot",
    dataSourceRef: "",
    dataSourceProfileSha256: "",
    trinityRef: "",
    policySpecRef: "",
    modelSpecRef: "",
    executionIntent: fromRunId
      ? t("pages.composer.replanIntent", { runId: fromRunId })
      : "",
    checkpointPolicy: "strict",
    expectedOutputs: [
      {
        kind: "decision_packet",
        description: t("pages.composer.defaults.decisionPacketDescription"),
      },
      {
        kind: "governance_summary",
        description: t("pages.composer.defaults.governanceSummaryDescription"),
      },
    ],
    governanceConstraints: [
      {
        scope: "legal",
        rule: t("pages.composer.defaults.legalConstraintRule"),
        severity: "blocker",
      },
      {
        scope: "budget",
        rule: t("pages.composer.defaults.budgetConstraintRule"),
        severity: "warning",
      },
    ],
    customParams: [],
  };
}

function buildNaturalLanguageDefaults(
  t: ReturnType<typeof useI18n>["t"],
): NaturalLanguageLaunchFormValues {
  return {
    nlRequest: "",
    executionIntent: "",
    domainHint: "custom",
    selectedLlmModels: [],
    maxParallelModels: 2,
    runBudgetUsd: "",
    runBudgetScope: "",
    boundedCandidateExperiment: false,
    perModelBudgetUsd: "",
    maxIterations: 3,
    checkpointPolicy: "strict",
    nlDataSourceRef: "",
    nlDataSourceProfileSha256: "",
    valueDataProfileArtifactId: "",
    valueDataProfileSha256: "",
    valueDataUnitId: "",
    modelSpecArtifactId: "",
    modelSpecProfileSha256: "",
    policySpecArtifactId: "",
    policySpecProfileSha256: "",
    calibrationRuleArtifactId: "",
    calibrationRuleProfileSha256: "",
    expectedOutputs: [
      {
        kind: "decision_packet",
        description: t("pages.composer.defaults.decisionPacketDescription"),
      },
      {
        kind: "governance_summary",
        description: t("pages.composer.defaults.governanceSummaryDescription"),
      },
    ],
    governanceConstraints: [
      {
        scope: "legal",
        rule: t("pages.composer.defaults.legalConstraintRule"),
        severity: "blocker",
      },
      {
        scope: "budget",
        rule: t("pages.composer.defaults.budgetConstraintRule"),
        severity: "warning",
      },
    ],
  };
}

function LaunchReceipt({ runId, status }: RecentLaunch) {
  return (
    <div className="rounded-[18px] border border-white/10 bg-white/5 p-3 text-sm">
      <div className="flex items-center justify-between gap-2">
        <PrefetchLink
          to={`/runs/${runId}/overview`}
          prefetch="intent"
          className="font-mono text-xs text-white/88 hover:text-white hover:underline"
        >
          {runId}
        </PrefetchLink>
        <Badge
          kind={launchStatusTone(status)}
          className="px-2 py-1 text-[10px]"
        >
          {status}
        </Badge>
      </div>
    </div>
  );
}

function ModelProfileCard({
  profile,
  selected,
  onToggle,
}: {
  onToggle: () => void;
  profile: ModelProfileInfo;
  selected: boolean;
}) {
  const { t } = useI18n();

  return (
    <button
      type="button"
      onClick={onToggle}
      data-testid={`llm-profile-${profile.model_id}`}
      className={cn(
        "w-full rounded-[22px] border p-4 text-left transition-colors",
        selected
          ? "border-[rgba(28,139,130,0.35)] bg-[linear-gradient(180deg,rgba(28,139,130,0.16),rgba(255,255,255,0.78))]"
          : "border-[rgba(23,25,29,0.07)] bg-white/68 hover:border-[rgba(28,139,130,0.22)]",
      )}
    >
      <div className="flex items-start justify-between gap-2">
        <div>
          <p className="font-semibold">{profile.display_name}</p>
          <p className="text-muted mt-1 font-mono text-[11px]">
            {profile.model_id}
          </p>
        </div>
        <span
          className={cn(
            "rounded-full px-2 py-1 text-[10px] font-semibold",
            providerBadge(profile.provider),
          )}
        >
          {profile.provider}
        </span>
      </div>
      <p className="text-muted mt-2 text-sm">{profile.description}</p>
      <div className="text-muted mt-3 flex flex-wrap gap-2 text-xs">
        {profile.input_cost_per_mtoken_usd != null ? (
          <span className="border-line rounded-full border px-2 py-1">
            {t("pages.composer.inputCostPerMillion", {
              cost: formatCurrency(profile.input_cost_per_mtoken_usd),
            })}
          </span>
        ) : null}
        {profile.output_cost_per_mtoken_usd != null ? (
          <span className="border-line rounded-full border px-2 py-1">
            {t("pages.composer.outputCostPerMillion", {
              cost: formatCurrency(profile.output_cost_per_mtoken_usd),
            })}
          </span>
        ) : null}
      </div>
    </button>
  );
}

function FieldError({ message }: { message?: string }) {
  return message ? <p className="text-danger mt-2 text-xs">{message}</p> : null;
}

function ArrayActions({ onAdd, label }: { label: string; onAdd: () => void }) {
  return (
    <Button type="button" onClick={onAdd} size="sm" variant="ghost">
      {label}
    </Button>
  );
}

function AtlasRadioCard({
  checked,
  id,
  label,
  meta,
  name,
  onChange,
  value,
}: {
  checked: boolean;
  id: string;
  label: string;
  meta?: string;
  name?: string;
  onChange: () => void;
  value: string;
}) {
  return (
    <Label
      htmlFor={id}
      className="atlas-choice-card"
      data-selected={checked ? "true" : "false"}
    >
      <Radio
        id={id}
        name={name}
        value={value}
        checked={checked}
        onChange={onChange}
      />
      <span className="atlas-choice-card__body">
        <span className="atlas-choice-card__title">{label}</span>
        {meta ? <span className="atlas-choice-card__meta">{meta}</span> : null}
      </span>
    </Label>
  );
}

function WorkflowParamList({
  fields,
  keyPlaceholder,
  onRemove,
  register,
  removeLabel,
  valuePlaceholder,
}: {
  fields: Array<{ id: string } & ParamFormValue>;
  keyPlaceholder: string;
  onRemove: (index: number) => void;
  register: UseFormRegister<WorkflowLaunchFormInputValues>;
  removeLabel: string;
  valuePlaceholder: string;
}) {
  return (
    <div className="space-y-3">
      {fields.map((field, index) => {
        const keyInputId = `workflow-custom-param-key-${index}`;
        const valueInputId = `workflow-custom-param-value-${index}`;
        return (
          <div
            key={field.id}
            className="grid gap-3 rounded-[22px] border border-[rgba(23,25,29,0.06)] bg-white/58 p-4 md:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto]"
          >
            <div>
              <Label htmlFor={keyInputId} className="text-muted text-xs">
                {keyPlaceholder}
              </Label>
              <Input
                id={keyInputId}
                {...register(`customParams.${index}.key`)}
                aria-label={`${keyPlaceholder} ${index + 1}`}
                placeholder={keyPlaceholder}
                className="mt-1"
              />
            </div>
            <div>
              <Label htmlFor={valueInputId} className="text-muted text-xs">
                {valuePlaceholder}
              </Label>
              <Input
                id={valueInputId}
                {...register(`customParams.${index}.value`)}
                aria-label={`${valuePlaceholder} ${index + 1}`}
                placeholder={valuePlaceholder}
                className="mt-1"
              />
            </div>
            <div className="flex items-end">
              <Button
                type="button"
                onClick={() => onRemove(index)}
                variant="ghost"
              >
                {removeLabel}
              </Button>
            </div>
          </div>
        );
      })}
    </div>
  );
}

function ExpectedOutputsEditor<TFieldValues extends ComposerDraftValues>({
  addLabel,
  description,
  baseId,
  descriptionPlaceholder,
  eyebrow,
  fields,
  kindPlaceholder,
  labelText,
  onAppend,
  onRemove,
  register,
  removeLabel,
}: {
  addLabel: string;
  description: string;
  baseId: string;
  descriptionPlaceholder: string;
  eyebrow: string;
  fields: Array<{ id: string }>;
  kindPlaceholder: string;
  labelText: string;
  onAppend: () => void;
  onRemove: (index: number) => void;
  register: UseFormRegister<TFieldValues>;
  removeLabel: string;
}) {
  return (
    <AtlasFormSection
      eyebrow={eyebrow}
      glyph="evidence"
      title={labelText}
      description={description}
      trailing={
        <div className="flex items-center gap-2">
          <Badge kind="neutral" className="px-2 py-1 text-[10px]">
            {formatNumber(fields.length)}
          </Badge>
          <ArrayActions onAdd={onAppend} label={addLabel} />
        </div>
      }
    >
      <div className="space-y-3">
        {fields.map((field, index) => {
          const kindId = `${baseId}-kind-${index}`;
          const descriptionId = `${baseId}-description-${index}`;
          return (
            <div
              key={field.id}
              className="grid gap-3 rounded-[22px] border border-[rgba(23,25,29,0.06)] bg-white/58 p-4 md:grid-cols-[220px_minmax(0,1fr)_auto]"
            >
              <div>
                <Label htmlFor={kindId} className="text-muted text-xs">
                  {kindPlaceholder}
                </Label>
                <Input
                  id={kindId}
                  {...register(`expectedOutputs.${index}.kind` as never)}
                  placeholder={kindPlaceholder}
                  className="mt-1"
                />
              </div>
              <div>
                <Label htmlFor={descriptionId} className="text-muted text-xs">
                  {descriptionPlaceholder}
                </Label>
                <Textarea
                  id={descriptionId}
                  {...register(`expectedOutputs.${index}.description` as never)}
                  rows={2}
                  placeholder={descriptionPlaceholder}
                  className="mt-1"
                />
              </div>
              <div className="flex items-end">
                <Button
                  type="button"
                  onClick={() => onRemove(index)}
                  variant="ghost"
                  aria-label={`${removeLabel} ${labelText} ${index + 1}`}
                >
                  {removeLabel}
                </Button>
              </div>
            </div>
          );
        })}
      </div>
    </AtlasFormSection>
  );
}

function GovernanceConstraintsEditor<TFieldValues extends ComposerDraftValues>({
  addLabel,
  description,
  baseId,
  eyebrow,
  fields,
  labelFn,
  labelText,
  onAppend,
  onRemove,
  register,
  removeLabel,
  rulePlaceholder,
  severityLabel,
  scopePlaceholder,
}: {
  addLabel: string;
  description: string;
  baseId: string;
  eyebrow: string;
  fields: Array<{ id: string }>;
  labelFn: ReturnType<typeof useI18n>["label"];
  labelText: string;
  onAppend: () => void;
  onRemove: (index: number) => void;
  register: UseFormRegister<TFieldValues>;
  removeLabel: string;
  rulePlaceholder: string;
  severityLabel: string;
  scopePlaceholder: string;
}) {
  return (
    <AtlasFormSection
      eyebrow={eyebrow}
      glyph="governance-pass"
      title={labelText}
      description={description}
      trailing={
        <div className="flex items-center gap-2">
          <Badge kind="neutral" className="px-2 py-1 text-[10px]">
            {formatNumber(fields.length)}
          </Badge>
          <ArrayActions onAdd={onAppend} label={addLabel} />
        </div>
      }
    >
      <div className="space-y-3">
        {fields.map((field, index) => {
          const scopeId = `${baseId}-scope-${index}`;
          const ruleId = `${baseId}-rule-${index}`;
          const severityId = `${baseId}-severity-${index}`;
          return (
            <div
              key={field.id}
              className="grid gap-6 rounded-[22px] border border-[rgba(23,25,29,0.06)] bg-white/58 p-4 md:grid-cols-[160px_minmax(0,1fr)_160px_auto]"
            >
              <div>
                <Label htmlFor={scopeId} className="text-muted text-xs">
                  {scopePlaceholder}
                </Label>
                <Input
                  id={scopeId}
                  {...register(`governanceConstraints.${index}.scope` as never)}
                  placeholder={scopePlaceholder}
                  className="mt-1"
                />
              </div>
              <div>
                <Label htmlFor={ruleId} className="text-muted text-xs">
                  {rulePlaceholder}
                </Label>
                <Input
                  id={ruleId}
                  {...register(`governanceConstraints.${index}.rule` as never)}
                  placeholder={rulePlaceholder}
                  className="mt-1"
                />
              </div>
              <div>
                <Label htmlFor={severityId} className="text-muted text-xs">
                  {severityLabel}
                </Label>
                <Select
                  id={severityId}
                  {...register(
                    `governanceConstraints.${index}.severity` as never,
                  )}
                  className="mt-1"
                >
                  <option value="info">
                    {labelFn("governanceSeverity", "info", "info")}
                  </option>
                  <option value="warning">
                    {labelFn("governanceSeverity", "warning", "warning")}
                  </option>
                  <option value="blocker">
                    {labelFn("governanceSeverity", "blocker", "blocker")}
                  </option>
                </Select>
              </div>
              <div className="flex items-end">
                <Button
                  type="button"
                  onClick={() => onRemove(index)}
                  variant="ghost"
                  aria-label={`${removeLabel} ${labelText} ${index + 1}`}
                >
                  {removeLabel}
                </Button>
              </div>
            </div>
          );
        })}
      </div>
    </AtlasFormSection>
  );
}

function RecentLaunchesSection({
  recentLaunches,
}: {
  recentLaunches: RecentLaunch[];
}) {
  const { t } = useI18n();

  return (
    <AtlasRailSection
      eyebrow={t("pages.composer.steps.launch")}
      title={t("pages.composer.recentLaunches")}
    >
      <div className="space-y-2">
        {recentLaunches.map((launch) => (
          <LaunchReceipt key={launch.runId} {...launch} />
        ))}
        {recentLaunches.length === 0 ? (
          <p className="text-sm text-white/72">
            {t("pages.composer.noLaunchReceipts")}
          </p>
        ) : null}
      </div>
    </AtlasRailSection>
  );
}

function SummaryCards({
  constraintCount,
  expectedOutputsCount,
  preflightEnabled,
}: {
  constraintCount: number;
  expectedOutputsCount: number;
  preflightEnabled: boolean;
}) {
  const { t } = useI18n();

  return (
    <AtlasRailSection
      eyebrow={t("pages.composer.summaryTitle")}
      title={t("pages.composer.summaryHeading")}
    >
      <div className="grid gap-3">
        <div className="rounded-[20px] border border-white/10 bg-white/5 p-4">
          <span className="block font-mono text-[11px] tracking-[0.12em] text-white/52 uppercase">
            {t("pages.composer.plan")}
          </span>
          <strong className="mt-2 block text-lg font-semibold text-[#fff8ef]">
            {preflightEnabled
              ? t("pages.composer.preflightRequired")
              : t("pages.composer.preflightOptional")}
          </strong>
        </div>
        <div className="rounded-[20px] border border-white/10 bg-white/5 p-4">
          <span className="block font-mono text-[11px] tracking-[0.12em] text-white/52 uppercase">
            {t("pages.composer.expectedOutputs")}
          </span>
          <strong className="mt-2 block text-lg font-semibold text-[#fff8ef]">
            {formatNumber(expectedOutputsCount)}
          </strong>
        </div>
        <div className="rounded-[20px] border border-white/10 bg-white/5 p-4">
          <span className="block font-mono text-[11px] tracking-[0.12em] text-white/52 uppercase">
            {t("pages.composer.governanceConstraints")}
          </span>
          <strong className="mt-2 block text-lg font-semibold text-[#fff8ef]">
            {formatNumber(constraintCount)}
          </strong>
        </div>
      </div>
    </AtlasRailSection>
  );
}

function ModelSelectionRail({
  addCustomModel,
  formError,
  llmModelInput,
  llmProfiles,
  llmProfilesError,
  llmProfilesLoading,
  onModelInputChange,
  selectedLlmModels,
  selectedProfiles,
  toggleModel,
}: {
  addCustomModel: () => void;
  formError?: string;
  llmModelInput: string;
  llmProfiles: ModelProfileInfo[];
  llmProfilesError: unknown;
  llmProfilesLoading: boolean;
  onModelInputChange: (value: string) => void;
  selectedLlmModels: string[];
  selectedProfiles: ModelProfileInfo[];
  toggleModel: (modelId: string) => void;
}) {
  const { t } = useI18n();

  return (
    <AtlasRailSection
      eyebrow={t("pages.composer.selectedProfileSummary")}
      title={t("pages.composer.modelComparison")}
    >
      <div className="flex items-center justify-between gap-3">
        <span className="text-sm text-white/72">
          {t("pages.composer.selectedProfiles", {
            selected: formatNumber(selectedProfiles.length),
            available: formatNumber(llmProfiles.length),
          })}
        </span>
        <Badge kind="neutral" className="bg-white/10 text-white/70">
          {formatNumber(selectedLlmModels.length)}
        </Badge>
      </div>
      <div className="flex gap-2">
        <Input
          type="text"
          value={llmModelInput}
          onChange={(event) => onModelInputChange(event.target.value)}
          aria-label={t("pages.composer.modelComparison")}
          placeholder={t("pages.composer.modelPlaceholder")}
          className="border-white/10 bg-white/10 text-white placeholder:text-white/40"
        />
        <Button type="button" onClick={addCustomModel} variant="ghost">
          {t("pages.composer.addModel")}
        </Button>
      </div>
      {formError ? <p className="text-danger text-xs">{formError}</p> : null}
      {llmProfilesLoading ? (
        <PanelSkeleton rows={3} className="border-0 bg-transparent p-0" />
      ) : null}
      {llmProfilesError ? (
        <ApiErrorAlert
          title={t("pages.composer.modelProfilesLoadError")}
          error={llmProfilesError}
        />
      ) : null}
      {!llmProfilesLoading && !llmProfilesError ? (
        <div className="space-y-2">
          {llmProfiles.slice(0, 4).map((profile) => (
            <ModelProfileCard
              key={profile.profile_id}
              profile={profile}
              selected={selectedLlmModels.includes(profile.model_id)}
              onToggle={() => toggleModel(profile.model_id)}
            />
          ))}
        </div>
      ) : null}
    </AtlasRailSection>
  );
}

function ComposerSectionHeader({
  actions,
  eyebrow,
  subtitle,
  title,
}: {
  actions: ReactNode;
  eyebrow: string;
  subtitle: string;
  title: string;
}) {
  return (
    <div className="flex flex-wrap items-start justify-between gap-4">
      <div className="max-w-3xl">
        <p className="eyebrow">{eyebrow}</p>
        <h2 className="mt-2 text-[clamp(1.8rem,3vw,2.6rem)] leading-[0.98] font-extrabold tracking-[-0.05em]">
          {title}
        </h2>
        <p className="topbar-subtitle mt-3">{subtitle}</p>
      </div>
      <div className="topbar-actions">{actions}</div>
    </div>
  );
}

function ComposerActionRow({
  action,
  help,
}: {
  action: ReactNode;
  help: string;
}) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-3 rounded-[24px] border border-[rgba(23,25,29,0.08)] bg-white/70 px-5 py-4 shadow-[inset_0_1px_0_rgba(255,255,255,0.55)]">
      <p className="text-muted text-sm leading-6">{help}</p>
      {action}
    </div>
  );
}

function DraftNotice({
  activeDraft,
  onDiscard,
  saveFailed,
}: {
  activeDraft: ComposerDraftRecord | null;
  onDiscard: () => void;
  saveFailed: boolean;
}) {
  const { locale, t } = useI18n();

  return (
    <>
      {saveFailed && (
        <p role="status" className="text-sm font-semibold">
          {t("pages.composer.draftSaveFailed")}
        </p>
      )}
      {activeDraft && (
        <div className="rounded-[24px] border border-[rgba(181,139,43,0.26)] bg-[linear-gradient(180deg,rgba(181,139,43,0.12),rgba(255,255,255,0.76))] p-4 shadow-[inset_0_1px_0_rgba(255,255,255,0.55)]">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div>
              <p className="text-sm font-semibold">
                {t("pages.composer.restoredDraftTitle")}
              </p>
              <p className="text-muted mt-1 text-sm">
                {t("pages.composer.restoredDraftBody", {
                  updatedAt: formatDate(activeDraft.updatedAt, locale),
                })}
              </p>
            </div>
            <Button type="button" onClick={onDiscard} variant="ghost">
              {t("pages.composer.discardDraft")}
            </Button>
          </div>
        </div>
      )}
    </>
  );
}

function useComposerDraftPersistence<
  TFieldValues extends ComposerDraftValues,
  TContext,
  TTransformedValues extends ComposerDraftValues = TFieldValues,
>({
  defaults,
  draftKey,
  form,
  fromRunId,
  mode,
  scope,
}: {
  defaults: TFieldValues;
  draftKey: string;
  form: UseFormReturn<TFieldValues, TContext, TTransformedValues>;
  fromRunId: string | null;
  mode: ComposerDraftMode;
  scope: AuthorityLocalScope | null;
}) {
  const { clearDraft, drafts, hydrateDraft, upsertDraft } =
    useComposerDraftStore();
  const hydratedRef = useRef(false);
  const latestValuesRef = useRef<TFieldValues>(defaults);
  const saveTimerRef = useRef<number | null>(null);
  const pendingSaveRef = useRef(false);
  const persistenceDisabledRef = useRef(false);
  const loadUnavailableRef = useRef(false);
  const scopeGenerationRef = useRef(0);
  const editRevisionRef = useRef(0);
  const savedEditRevisionRef = useRef<number | null>(null);
  const [hydratedScopeKey, setHydratedScopeKey] = useState<string | null>(null);
  const [saveStatus, setSaveStatus] = useState<
    "pending" | "saved" | "failed" | null
  >(null);
  const { dirtyFields, isDirty } = useFormState({ control: form.control });
  // React Hook Form tracks per-field preservation only while this is subscribed.
  void dirtyFields;
  const dirtyRef = useRef(false);
  const [restoredDraft, setRestoredDraft] =
    useState<ComposerDraftRecord | null>(null);

  useEffect(() => {
    dirtyRef.current = isDirty;
  }, [isDirty]);

  const scopeKey = scope
    ? JSON.stringify([scope.tenantId, scope.userId])
    : null;

  const persistLatest = useCallback(() => {
    if (!scope) {
      clearDraft(draftKey);
      setRestoredDraft(null);
      setSaveStatus(null);
      return;
    }
    const draft: ComposerDraftRecord = {
      fromRunId,
      key: draftKey,
      mode,
      updatedAt: Date.now(),
      values: structuredClone(latestValuesRef.current),
    };
    const generation = scopeGenerationRef.current;
    const editRevision = editRevisionRef.current;
    void saveComposerDraft(scope, draft).then((saved) => {
      if (generation !== scopeGenerationRef.current) {
        return;
      }
      if (saved) {
        savedEditRevisionRef.current = editRevision;
        upsertDraft(draft);
      }
      if (editRevision === editRevisionRef.current) {
        setSaveStatus(saved ? "saved" : "failed");
      }
    });
  }, [clearDraft, draftKey, fromRunId, mode, scope, upsertDraft]);

  const schedulePersist = useCallback(() => {
    if (loadUnavailableRef.current) {
      return;
    }
    persistenceDisabledRef.current = false;
    pendingSaveRef.current = true;
    editRevisionRef.current += 1;
    setSaveStatus("pending");
    if (saveTimerRef.current !== null) {
      window.clearTimeout(saveTimerRef.current);
    }
    saveTimerRef.current = window.setTimeout(() => {
      saveTimerRef.current = null;
      pendingSaveRef.current = false;
      persistLatest();
    }, 400);
  }, [persistLatest]);

  useLayoutEffect(() => {
    let cancelled = false;
    const generation = scopeGenerationRef.current + 1;
    scopeGenerationRef.current = generation;
    const retireOwner = () => {
      const dirtyFieldsSnapshot = form.formState.dirtyFields;
      const hasDirtyValues = Object.keys(dirtyFieldsSnapshot).length > 0;
      const shouldFlush =
        !persistenceDisabledRef.current &&
        !loadUnavailableRef.current &&
        (pendingSaveRef.current ||
          (hydratedRef.current &&
            dirtyRef.current &&
            savedEditRevisionRef.current !== editRevisionRef.current) ||
          (!hydratedRef.current && hasDirtyValues));
      if (saveTimerRef.current !== null) {
        window.clearTimeout(saveTimerRef.current);
        saveTimerRef.current = null;
      }
      pendingSaveRef.current = false;
      if (shouldFlush && scope) {
        if (!hydratedRef.current) {
          if (hasDirtyValues) {
            void mergeAndSaveComposerDraft(
              scope,
              {
                fromRunId,
                key: draftKey,
                mode,
                updatedAt: Date.now(),
                values: defaults,
              },
              form.getValues() as ComposerDraftValues,
              dirtyFieldsSnapshot,
            );
          }
        } else {
          latestValuesRef.current = form.getValues();
          persistLatest();
        }
      }
      cancelled = true;
      scopeGenerationRef.current += 1;
    };
    hydratedRef.current = false;
    persistenceDisabledRef.current = false;
    loadUnavailableRef.current = false;
    latestValuesRef.current = defaults;
    dirtyRef.current = false;
    editRevisionRef.current = 0;
    savedEditRevisionRef.current = null;
    clearDraft(draftKey);
    setRestoredDraft(null);
    setSaveStatus(null);
    form.reset(defaults);
    setHydratedScopeKey(scopeKey);

    if (!scope) {
      hydratedRef.current = true;
      return retireOwner;
    }

    void loadComposerDraftResult(scope, draftKey).then((result) => {
      if (cancelled || generation !== scopeGenerationRef.current) {
        return;
      }
      if (result.status === "unavailable") {
        loadUnavailableRef.current = true;
        hydratedRef.current = true;
        setRestoredDraft(null);
        return;
      }
      const draft = result.status === "found" ? result.draft : null;
      hydrateDraft(draft ?? null);
      const baseValues =
        (draft?.values as TFieldValues | undefined) ?? defaults;
      const merge = mergeComposerDraftValues(
        baseValues,
        defaults as ComposerDraftValues,
        form.getValues() as ComposerDraftValues,
        form.formState.dirtyFields,
      );
      form.reset(baseValues);
      if (merge.patches.length > 0) {
        form.reset(merge.values as TFieldValues, { keepDefaultValues: true });
      }
      hydratedRef.current = true;
      latestValuesRef.current = form.getValues();
      if (merge.patches.length > 0) {
        dirtyRef.current = true;
        schedulePersist();
      } else {
        dirtyRef.current = false;
      }
      setRestoredDraft(draft ?? null);
    });

    return retireOwner;
  }, [
    clearDraft,
    defaults,
    draftKey,
    form,
    hydrateDraft,
    fromRunId,
    mode,
    persistLatest,
    schedulePersist,
    scope,
    scopeKey,
  ]);

  useEffect(() => {
    const subscription = form.watch((values, { name, type }) => {
      latestValuesRef.current = values as TFieldValues;
      if (!hydratedRef.current || !name) {
        return;
      }
      const fieldIsDirty = form.getFieldState(name).isDirty;
      if (!fieldIsDirty && type !== "change") {
        return;
      }
      dirtyRef.current = true;
      schedulePersist();
    });

    return () => {
      subscription.unsubscribe();
    };
  }, [form, schedulePersist]);

  const discardDraft = useCallback(() => {
    scopeGenerationRef.current += 1;
    setHydratedScopeKey(scopeKey);
    hydratedRef.current = true;
    pendingSaveRef.current = false;
    persistenceDisabledRef.current = true;
    loadUnavailableRef.current = false;
    dirtyRef.current = false;
    editRevisionRef.current = 0;
    savedEditRevisionRef.current = null;
    if (saveTimerRef.current !== null) {
      window.clearTimeout(saveTimerRef.current);
      saveTimerRef.current = null;
    }
    clearDraft(draftKey);
    if (scope) {
      void deleteComposerDraft(scope, draftKey);
    }
    setRestoredDraft(null);
    setSaveStatus(null);
  }, [clearDraft, draftKey, scope, scopeKey]);

  const resetForm = useCallback(() => {
    discardDraft();
    latestValuesRef.current = defaults;
    dirtyRef.current = false;
    form.reset(defaults);
  }, [defaults, discardDraft, form]);

  return {
    activeDraft:
      scopeKey !== null && hydratedScopeKey === scopeKey
        ? (drafts[draftKey] ?? restoredDraft ?? null)
        : null,
    discardDraft,
    hasUnsavedEdits:
      saveStatus === "pending" ||
      saveStatus === "failed" ||
      (saveStatus === null && isDirty),
    resetForm,
    saveFailed: saveStatus === "failed",
  };
}

export function WorkflowComposerSection({
  autoMaterializationEnabled,
  fromRunId,
  onLaunchCreated,
  preflightEnabled,
  recentLaunches,
}: SectionSharedProps) {
  const { locale, label, t } = useI18n();
  const authz = useAuthz();
  const scope = useMemo<AuthorityLocalScope | null>(
    () =>
      authz.status === "ready" && authz.user?.tenant_id && authz.user.user_id
        ? { tenantId: authz.user.tenant_id, userId: authz.user.user_id }
        : null,
    [authz.status, authz.user?.tenant_id, authz.user?.user_id],
  );
  const navigate = useNavigate();
  const defaults = useMemo(
    () => buildWorkflowDefaults(t, fromRunId),
    [fromRunId, t],
  );
  const form = useForm<
    WorkflowLaunchFormInputValues,
    unknown,
    WorkflowLaunchFormValues
  >({
    defaultValues: defaults,
    mode: "onChange",
    resolver: zodResolver(workflowLaunchSchema),
  });
  const launchRunMutation = useLaunchRun();
  const workflowDraftKey = useMemo(
    () => buildComposerDraftKey("workflow", fromRunId),
    [fromRunId],
  );
  const { activeDraft, discardDraft, hasUnsavedEdits, resetForm, saveFailed } =
    useComposerDraftPersistence({
      defaults,
      draftKey: workflowDraftKey,
      form,
      fromRunId,
      mode: "workflow",
      scope,
    });
  const workflowOutputs = useFieldArray({
    control: form.control,
    name: "expectedOutputs",
  });
  const workflowConstraints = useFieldArray({
    control: form.control,
    name: "governanceConstraints",
  });
  const workflowParams = useFieldArray({
    control: form.control,
    name: "customParams",
  });
  const dataSourceType = useWatch({
    control: form.control,
    name: "dataSourceType",
  });
  const dataSourceProfileError =
    form.formState.errors.dataSourceProfileSha256?.message;
  const workflowFieldError = (message: string | undefined) =>
    message === "pages.composer.artifactIdInvalid"
      ? t("pages.composer.artifactIdInvalid")
      : message;
  const workflowCheckpointPolicy = useWatch({
    control: form.control,
    name: "checkpointPolicy",
  });

  const removeOutput = useCallback(
    (index: number) => {
      if (workflowOutputs.fields.length === 1) {
        form.setValue("expectedOutputs.0", EMPTY_EXPECTED_OUTPUT, {
          shouldDirty: true,
          shouldValidate: true,
        });
        return;
      }
      workflowOutputs.remove(index);
    },
    [form, workflowOutputs],
  );

  const removeConstraint = useCallback(
    (index: number) => {
      if (workflowConstraints.fields.length === 1) {
        form.setValue("governanceConstraints.0", EMPTY_GOVERNANCE_CONSTRAINT, {
          shouldDirty: true,
          shouldValidate: true,
        });
        return;
      }
      workflowConstraints.remove(index);
    },
    [form, workflowConstraints],
  );

  const submit = form.handleSubmit((values) => {
    const body = buildWorkflowLaunchRequest(values, {
      locale,
      preflightEnabled,
      autoMaterializationEnabled,
    });
    launchRunMutation.mutate(body, {
      onSuccess: (data) => {
        discardDraft();
        onLaunchCreated(data.run_id, data.status);
        navigate(`/runs/${data.run_id}/overview`);
      },
    });
  });

  return (
    <section className="grid gap-5 xl:grid-cols-[minmax(0,1.55fr)_360px]">
      <div className="space-y-5">
        <ComposerSectionHeader
          eyebrow={t("pages.composer.workflow")}
          title={t("pages.composer.workflowHeading")}
          subtitle={t("pages.composer.subtitle")}
          actions={
            <>
              <Badge kind={hasUnsavedEdits ? "warn" : "ok"}>
                {hasUnsavedEdits
                  ? t("pages.composer.unsavedChanges")
                  : t(
                      activeDraft
                        ? "pages.composer.draftSaved"
                        : "pages.composer.savedState",
                    )}
              </Badge>
              <Button type="button" onClick={resetForm} variant="ghost">
                {t("pages.composer.reset")}
              </Button>
            </>
          }
        />

        <DraftNotice
          activeDraft={activeDraft}
          onDiscard={discardDraft}
          saveFailed={saveFailed}
        />

        <form className="space-y-5" onSubmit={submit}>
          <AtlasFormSection
            eyebrow={t("pages.composer.steps.workflow")}
            glyph="intervention"
            title={t("pages.composer.operatorBrief")}
            description={t("pages.composer.stepBodies.workflow")}
            tone="accent"
          >
            <div className="grid gap-5 lg:grid-cols-2">
              <div className="rounded-[22px] border border-[rgba(23,25,29,0.06)] bg-white/58 p-4">
                <Label htmlFor="workflow-operator-brief" className="eyebrow">
                  {t("pages.composer.operatorBrief")}
                </Label>
                <Textarea
                  id="workflow-operator-brief"
                  {...form.register("executionIntent")}
                  data-testid="composer-operator-brief"
                  rows={4}
                  placeholder={t("pages.composer.operatorBriefPlaceholder")}
                  className="mt-3"
                />
              </div>
              <div className="rounded-[22px] border border-[rgba(23,25,29,0.06)] bg-white/58 p-4">
                <p className="eyebrow">
                  {t("pages.composer.dataSourceBinding")}
                </p>
                <div className="mt-3 space-y-2">
                  {(
                    [
                      ["snapshot", t("pages.composer.dataSource.snapshot")],
                      ["bindings", t("pages.composer.dataSource.bindings")],
                      ["view", t("pages.composer.dataSource.view")],
                    ] as const
                  ).map(([value, itemLabel]) => (
                    <AtlasRadioCard
                      key={value}
                      id={`workflow-data-source-${value}`}
                      name="workflow-data-source"
                      value={value}
                      label={itemLabel}
                      checked={dataSourceType === value}
                      onChange={() => {
                        form.setValue("dataSourceType", value, {
                          shouldDirty: true,
                          shouldValidate: true,
                        });
                        if (value !== "view") {
                          form.setValue("dataSourceProfileSha256", "", {
                            shouldDirty: true,
                            shouldValidate: true,
                          });
                        }
                      }}
                    />
                  ))}
                </div>
                <Label
                  htmlFor="workflow-data-source-ref"
                  className="text-muted mt-4 block text-xs"
                >
                  {t("pages.composer.dataSourceBinding")}
                </Label>
                <Input
                  id="workflow-data-source-ref"
                  {...form.register("dataSourceRef")}
                  placeholder={t("pages.composer.placeholders.sha256")}
                  className="atlas-input--mono mt-1"
                />
                <FieldError
                  message={workflowFieldError(
                    form.formState.errors.dataSourceRef?.message,
                  )}
                />
                {dataSourceType === "view" ? (
                  <div className="mt-4">
                    <Label
                      htmlFor="workflow-data-source-profile"
                      className="text-muted block text-xs"
                    >
                      {t("pages.composer.dataSource.profileSha256")}
                    </Label>
                    <Input
                      id="workflow-data-source-profile"
                      {...form.register("dataSourceProfileSha256")}
                      data-testid="composer-data-source-profile"
                      placeholder={t(
                        "pages.composer.placeholders.manifestProfile",
                      )}
                      className="atlas-input--mono mt-1"
                    />
                    <p className="text-muted mt-2 text-xs">
                      {t("pages.composer.dataSource.profileSelectorLegacy")}
                    </p>
                    <FieldError
                      message={
                        dataSourceProfileError
                          ? t(dataSourceProfileError)
                          : undefined
                      }
                    />
                  </div>
                ) : null}
              </div>
            </div>
          </AtlasFormSection>

          <AtlasFormSection
            eyebrow={t("pages.composer.steps.evidence")}
            glyph="evidence"
            title={t("pages.composer.plan")}
            description={t("pages.composer.stepBodies.evidence")}
          >
            <div className="grid gap-3 md:grid-cols-3">
              <AtlasMetricTile
                label={t("pages.composer.checkpointPolicy")}
                value={
                  workflowCheckpointPolicy === "lenient"
                    ? t("pages.composer.checkpointOptions.lenient")
                    : workflowCheckpointPolicy === "disabled"
                      ? t("pages.composer.checkpointOptions.disabled")
                      : t("pages.composer.checkpointOptions.strict")
                }
              />
              <AtlasMetricTile
                label={t("pages.composer.expectedOutputs")}
                value={formatNumber(workflowOutputs.fields.length)}
              />
              <AtlasMetricTile
                label={t("pages.composer.governanceConstraints")}
                value={formatNumber(workflowConstraints.fields.length)}
              />
            </div>
            <div className="grid gap-3 lg:grid-cols-3">
              <div className="rounded-[22px] border border-[rgba(23,25,29,0.06)] bg-white/58 p-4">
                <Label
                  htmlFor="workflow-trinity-ref"
                  className="text-sm font-semibold"
                >
                  {t("pages.composer.trinityBundleRef")}
                </Label>
                <Input
                  id="workflow-trinity-ref"
                  {...form.register("trinityRef")}
                  placeholder={t("pages.composer.placeholders.trinity")}
                  className="atlas-input--mono mt-3"
                />
                <FieldError
                  message={workflowFieldError(
                    form.formState.errors.trinityRef?.message,
                  )}
                />
              </div>
              <div className="rounded-[22px] border border-[rgba(23,25,29,0.06)] bg-white/58 p-4">
                <Label
                  htmlFor="workflow-policy-spec-ref"
                  className="text-sm font-semibold"
                >
                  {t("pages.composer.policySpecRef")}
                </Label>
                <Input
                  id="workflow-policy-spec-ref"
                  {...form.register("policySpecRef")}
                  placeholder={t("pages.composer.placeholders.policySpec")}
                  className="atlas-input--mono mt-3"
                />
                <FieldError
                  message={workflowFieldError(
                    form.formState.errors.policySpecRef?.message,
                  )}
                />
              </div>
              <div className="rounded-[22px] border border-[rgba(23,25,29,0.06)] bg-white/58 p-4">
                <Label
                  htmlFor="workflow-model-spec-ref"
                  className="text-sm font-semibold"
                >
                  {t("pages.composer.modelSpecRef")}
                </Label>
                <Input
                  id="workflow-model-spec-ref"
                  {...form.register("modelSpecRef")}
                  placeholder={t("pages.composer.placeholders.modelSpec")}
                  className="atlas-input--mono mt-3"
                />
                <FieldError
                  message={workflowFieldError(
                    form.formState.errors.modelSpecRef?.message,
                  )}
                />
              </div>
            </div>
          </AtlasFormSection>

          <AtlasFormSection
            eyebrow={t("pages.composer.steps.guardrails")}
            glyph="governance-pass"
            title={t("pages.composer.checkpointPolicy")}
            description={t("pages.composer.stepBodies.guardrails")}
          >
            <div className="grid gap-3 md:grid-cols-[minmax(0,240px)_minmax(0,1fr)]">
              <div className="rounded-[22px] border border-[rgba(23,25,29,0.06)] bg-white/58 p-4">
                <Label
                  htmlFor="workflow-checkpoint-policy"
                  className="text-sm font-semibold"
                >
                  {t("pages.composer.checkpointPolicy")}
                </Label>
                <Select
                  id="workflow-checkpoint-policy"
                  {...form.register("checkpointPolicy")}
                  className="mt-3"
                >
                  <option value="strict">
                    {t("pages.composer.checkpointOptions.strict")}
                  </option>
                  <option value="lenient">
                    {t("pages.composer.checkpointOptions.lenient")}
                  </option>
                  <option value="disabled">
                    {t("pages.composer.checkpointOptions.disabled")}
                  </option>
                </Select>
              </div>
              <div className="rounded-[22px] border border-[rgba(23,25,29,0.06)] bg-white/58 p-4">
                <div className="flex items-center justify-between gap-3">
                  <span className="text-sm font-semibold">
                    {t("pages.composer.customParams")}
                  </span>
                  <ArrayActions
                    onAdd={() => workflowParams.append({ key: "", value: "" })}
                    label={t("pages.composer.addParam")}
                  />
                </div>
                <div className="mt-4">
                  <WorkflowParamList
                    fields={
                      workflowParams.fields as Array<
                        { id: string } & ParamFormValue
                      >
                    }
                    register={form.register}
                    onRemove={workflowParams.remove}
                    removeLabel={t("common.remove")}
                    keyPlaceholder={t("pages.composer.paramKey")}
                    valuePlaceholder={t("pages.composer.paramValue")}
                  />
                </div>
              </div>
            </div>
          </AtlasFormSection>

          <ExpectedOutputsEditor
            addLabel={t("pages.composer.addOutput")}
            baseId="workflow-output"
            description={t("pages.composer.stepBodies.evidence")}
            descriptionPlaceholder={t(
              "pages.composer.expectedOutputDescriptionPlaceholder",
            )}
            eyebrow={t("pages.composer.steps.evidence")}
            fields={workflowOutputs.fields}
            kindPlaceholder={t("pages.composer.expectedOutputKindPlaceholder")}
            labelText={t("pages.composer.expectedOutputs")}
            onAppend={() => workflowOutputs.append(EMPTY_EXPECTED_OUTPUT)}
            onRemove={removeOutput}
            register={form.register}
            removeLabel={t("common.remove")}
          />

          <GovernanceConstraintsEditor
            addLabel={t("pages.composer.addConstraint")}
            baseId="workflow-constraint"
            description={t("pages.composer.stepBodies.guardrails")}
            eyebrow={t("pages.composer.steps.guardrails")}
            fields={workflowConstraints.fields}
            labelFn={label}
            labelText={t("pages.composer.governanceConstraints")}
            onAppend={() =>
              workflowConstraints.append(EMPTY_GOVERNANCE_CONSTRAINT)
            }
            onRemove={removeConstraint}
            register={form.register}
            removeLabel={t("common.remove")}
            rulePlaceholder={t("pages.composer.constraintRulePlaceholder")}
            severityLabel={t("pages.composer.severity")}
            scopePlaceholder={t("pages.composer.constraintScopePlaceholder")}
          />

          {launchRunMutation.error ? (
            <ApiErrorAlert error={launchRunMutation.error} />
          ) : null}
          <ComposerActionRow
            help={t("pages.composer.workflowHelp")}
            action={
              <Button
                type="submit"
                data-testid="composer-launch-workflow"
                disabled={
                  launchRunMutation.isPending || !form.formState.isValid
                }
                variant="primary"
              >
                {launchRunMutation.isPending
                  ? t("pages.composer.launchingWorkflow")
                  : t("pages.composer.launchWorkflow")}
              </Button>
            }
          />
        </form>
      </div>

      <AtlasRail>
        <SummaryCards
          constraintCount={workflowConstraints.fields.length}
          expectedOutputsCount={workflowOutputs.fields.length}
          preflightEnabled={preflightEnabled}
        />
        <RecentLaunchesSection recentLaunches={recentLaunches} />
      </AtlasRail>
    </section>
  );
}

export function NaturalLanguageComposerSection({
  autoMaterializationEnabled,
  fromRunId,
  llmProfiles,
  llmProfilesError,
  llmProfilesLoading,
  maxIterationsConstraint,
  maxParallelConstraint,
  multimodelEnabled,
  onLaunchCreated,
  preflightEnabled,
  recentLaunches,
}: NaturalLanguageComposerSectionProps) {
  const { locale, label, t } = useI18n();
  const authz = useAuthz();
  const scope = useMemo<AuthorityLocalScope | null>(
    () =>
      authz.status === "ready" && authz.user?.tenant_id && authz.user.user_id
        ? { tenantId: authz.user.tenant_id, userId: authz.user.user_id }
        : null,
    [authz.status, authz.user?.tenant_id, authz.user?.user_id],
  );
  const navigate = useNavigate();
  const defaults = useMemo(() => buildNaturalLanguageDefaults(t), [t]);
  const form = useForm<
    NaturalLanguageLaunchFormInputValues,
    unknown,
    NaturalLanguageLaunchFormValues
  >({
    defaultValues: defaults,
    mode: "onChange",
    resolver: zodResolver(naturalLanguageLaunchSchema),
  });
  const launchRecoveryScope =
    authz.status === "ready" &&
    authz.user?.tenant_id &&
    authz.user.cell_id &&
    authz.user.user_id
      ? {
          tenantId: authz.user.tenant_id,
          cellId: authz.user.cell_id,
          userId: authz.user.user_id,
        }
      : null;
  const launchNlMutation = useLaunchNlRun(launchRecoveryScope);
  const nlDraftKey = useMemo(
    () => buildComposerDraftKey("nl", fromRunId),
    [fromRunId],
  );
  const { activeDraft, discardDraft, hasUnsavedEdits, resetForm, saveFailed } =
    useComposerDraftPersistence({
      defaults,
      draftKey: nlDraftKey,
      form,
      fromRunId,
      mode: "nl",
      scope,
    });
  const nlOutputs = useFieldArray({
    control: form.control,
    name: "expectedOutputs",
  });
  const nlConstraints = useFieldArray({
    control: form.control,
    name: "governanceConstraints",
  });
  const selectedLlmModels =
    useWatch({
      control: form.control,
      name: "selectedLlmModels",
    }) ?? [];
  const nlRequest = useWatch({
    control: form.control,
    name: "nlRequest",
  });
  const budgetScope = form.watch("runBudgetScope");
  const budgetInvalid = hasInvalidLimitedRunBudget(
    budgetScope,
    form.watch("runBudgetUsd"),
  );
  const experimentSelected = form.watch("boundedCandidateExperiment") ?? false;
  const experimentReady =
    budgetScope === "metered_paid_producers_and_bounded_candidate" &&
    !budgetInvalid;
  const [llmModelInput, setLlmModelInput] = useState("");
  const selectedProfiles = useMemo(
    () =>
      llmProfiles.filter((profile) =>
        selectedLlmModels.includes(profile.model_id),
      ),
    [llmProfiles, selectedLlmModels],
  );

  const removeOutput = useCallback(
    (index: number) => {
      if (nlOutputs.fields.length === 1) {
        form.setValue("expectedOutputs.0", EMPTY_EXPECTED_OUTPUT, {
          shouldDirty: true,
          shouldValidate: true,
        });
        return;
      }
      nlOutputs.remove(index);
    },
    [form, nlOutputs],
  );

  const removeConstraint = useCallback(
    (index: number) => {
      if (nlConstraints.fields.length === 1) {
        form.setValue("governanceConstraints.0", EMPTY_GOVERNANCE_CONSTRAINT, {
          shouldDirty: true,
          shouldValidate: true,
        });
        return;
      }
      nlConstraints.remove(index);
    },
    [form, nlConstraints],
  );

  function toggleModel(modelId: string) {
    const next = selectedLlmModels.includes(modelId)
      ? selectedLlmModels.filter((value) => value !== modelId)
      : [...selectedLlmModels, modelId];
    form.setValue("selectedLlmModels", next, {
      shouldDirty: true,
      shouldValidate: true,
    });
  }

  function addCustomModel() {
    const normalized = llmModelInput.trim();
    if (!normalized || selectedLlmModels.includes(normalized)) {
      setLlmModelInput("");
      return;
    }
    form.setValue("selectedLlmModels", [...selectedLlmModels, normalized], {
      shouldDirty: true,
      shouldValidate: true,
    });
    setLlmModelInput("");
  }

  const submit = form.handleSubmit((values) => {
    const body = buildNaturalLanguageLaunchRequest(values, {
      locale,
      preflightEnabled,
      autoMaterializationEnabled,
      maxParallelConstraint,
      maxIterationsConstraint,
    });
    launchNlMutation.mutate(body, {
      onSuccess: (data) => {
        discardDraft();
        onLaunchCreated(data.run_id, data.status);
        navigate(`/runs/${data.run_id}/overview`);
      },
    });
  });

  return (
    <section className="grid gap-5 xl:grid-cols-[minmax(0,1.55fr)_360px]">
      <div className="space-y-5">
        <ComposerSectionHeader
          eyebrow={t("pages.composer.naturalLanguage")}
          title={t("pages.composer.nlHeading")}
          subtitle={t("pages.composer.subtitle")}
          actions={
            <>
              <Badge kind={hasUnsavedEdits ? "warn" : "ok"}>
                {hasUnsavedEdits
                  ? t("pages.composer.unsavedChanges")
                  : t(
                      activeDraft
                        ? "pages.composer.draftSaved"
                        : "pages.composer.savedState",
                    )}
              </Badge>
              <Button type="button" onClick={resetForm} variant="ghost">
                {t("pages.composer.reset")}
              </Button>
            </>
          }
        />

        <DraftNotice
          activeDraft={activeDraft}
          onDiscard={discardDraft}
          saveFailed={saveFailed}
        />
        <ControlPreAdmissionRecoveryNotice
          data={launchNlMutation.recovery.data ?? null}
          error={launchNlMutation.recovery.error}
        />

        <form className="space-y-5" onSubmit={submit}>
          <AtlasFormSection
            eyebrow={t("pages.composer.steps.workflow")}
            glyph="counterfactual"
            title={t("pages.composer.nlBrief")}
            description={t("pages.composer.stepBodies.workflow")}
            tone="accent"
          >
            <div className="rounded-[22px] border border-[rgba(23,25,29,0.06)] bg-white/58 p-4">
              <Label htmlFor="composer-nl-brief" className="eyebrow">
                {t("pages.composer.nlBrief")}
              </Label>
              <Textarea
                id="composer-nl-brief"
                {...form.register("nlRequest")}
                data-testid="composer-nl-brief"
                rows={5}
                maxLength={10_000}
                placeholder={t("pages.composer.nlBriefPlaceholder")}
                className="mt-3"
              />
              <div className="text-muted mt-2 flex items-center justify-between gap-3 text-xs">
                <FieldError
                  message={form.formState.errors.nlRequest?.message}
                />
                <span>{(nlRequest ?? "").length}/10000</span>
              </div>
            </div>
          </AtlasFormSection>

          <AtlasFormSection
            eyebrow={t("pages.composer.steps.evidence")}
            glyph="evidence"
            title={t("pages.composer.operatorBrief")}
            description={t("pages.composer.stepBodies.evidence")}
          >
            <div className="grid gap-5 lg:grid-cols-2">
              <div className="rounded-[22px] border border-[rgba(23,25,29,0.06)] bg-white/58 p-4">
                <Label htmlFor="nl-operator-brief" className="eyebrow">
                  {t("pages.composer.operatorBrief")}
                </Label>
                <Textarea
                  id="nl-operator-brief"
                  {...form.register("executionIntent")}
                  rows={4}
                  placeholder={t("pages.composer.operatorBriefPlaceholder")}
                  className="mt-3"
                />
              </div>
              <div className="rounded-[22px] border border-[rgba(23,25,29,0.06)] bg-white/58 p-4">
                <Label
                  htmlFor="nl-domain-hint"
                  className="text-sm font-semibold"
                >
                  {t("pages.composer.domainHint")}
                </Label>
                <Select
                  id="nl-domain-hint"
                  {...form.register("domainHint")}
                  className="mt-3"
                >
                  <option value="custom">
                    {t("pages.composer.domainOptions.custom")}
                  </option>
                  <option value="labor">
                    {t("pages.composer.domainOptions.labor")}
                  </option>
                  <option value="trade">
                    {t("pages.composer.domainOptions.trade")}
                  </option>
                  <option value="energy">
                    {t("pages.composer.domainOptions.energy")}
                  </option>
                  <option value="public_finance">
                    {t("pages.composer.domainOptions.public_finance")}
                  </option>
                </Select>
                <Label
                  htmlFor="composer-nl-data-snapshot"
                  className="text-muted mt-4 block text-xs"
                >
                  {t("pages.composer.dataSourceBinding")}
                </Label>
                <Input
                  id="composer-nl-data-snapshot"
                  {...form.register("nlDataSourceRef")}
                  data-testid="composer-nl-data-snapshot"
                  placeholder={t("pages.composer.placeholders.dataSnapshot")}
                  className="atlas-input--mono mt-1"
                />
                <details className="border-subtle mt-4 rounded-xl border p-3">
                  <summary className="cursor-pointer text-sm font-semibold">
                    {t("pages.composer.predictiveInputs.title")}
                  </summary>
                  <p className="text-muted mt-2 text-xs">
                    {t("pages.composer.predictiveInputs.description")}
                  </p>
                  <div className="mt-3 grid gap-3 md:grid-cols-2">
                    <label className="space-y-1 text-xs">
                      <span>
                        {t("pages.composer.predictiveInputs.snapshotProfile")}
                      </span>
                      <Input
                        {...form.register("nlDataSourceProfileSha256")}
                        data-testid="composer-nl-snapshot-profile"
                        className="atlas-input--mono"
                        placeholder={t(
                          "pages.composer.placeholders.manifestProfile",
                        )}
                      />
                    </label>
                    <label className="space-y-1 text-xs">
                      <span>
                        {t("pages.composer.predictiveInputs.valueProfile")}
                      </span>
                      <Input
                        {...form.register("valueDataProfileArtifactId")}
                        data-testid="composer-nl-value-profile-id"
                        className="atlas-input--mono"
                        placeholder={t(
                          "pages.composer.predictiveInputs.artifactId",
                        )}
                      />
                    </label>
                    <label className="space-y-1 text-xs">
                      <span>
                        {t(
                          "pages.composer.predictiveInputs.valueProfileProfile",
                        )}
                      </span>
                      <Input
                        {...form.register("valueDataProfileSha256")}
                        data-testid="composer-nl-value-profile-digest"
                        className="atlas-input--mono"
                        placeholder={t(
                          "pages.composer.placeholders.manifestProfile",
                        )}
                      />
                    </label>
                    <label className="space-y-1 text-xs">
                      <span>{t("pages.composer.predictiveInputs.unit")}</span>
                      <Input
                        {...form.register("valueDataUnitId")}
                        data-testid="composer-nl-value-unit"
                        placeholder={t(
                          "pages.composer.predictiveInputs.unitPlaceholder",
                        )}
                      />
                    </label>
                    <label className="space-y-1 text-xs">
                      <span>
                        {t("pages.composer.predictiveInputs.modelSpec")}
                      </span>
                      <Input
                        {...form.register("modelSpecArtifactId")}
                        data-testid="composer-nl-model-spec-id"
                        className="atlas-input--mono"
                        placeholder={t(
                          "pages.composer.predictiveInputs.artifactId",
                        )}
                      />
                    </label>
                    <label className="space-y-1 text-xs">
                      <span>
                        {t("pages.composer.predictiveInputs.modelSpecProfile")}
                      </span>
                      <Input
                        {...form.register("modelSpecProfileSha256")}
                        data-testid="composer-nl-model-spec-digest"
                        className="atlas-input--mono"
                        placeholder={t(
                          "pages.composer.placeholders.manifestProfile",
                        )}
                      />
                    </label>
                    <label className="space-y-1 text-xs">
                      <span>
                        {t("pages.composer.predictiveInputs.policySpec")}
                      </span>
                      <Input
                        {...form.register("policySpecArtifactId")}
                        data-testid="composer-nl-policy-spec-id"
                        className="atlas-input--mono"
                        placeholder={t(
                          "pages.composer.predictiveInputs.artifactId",
                        )}
                      />
                    </label>
                    <label className="space-y-1 text-xs">
                      <span>
                        {t("pages.composer.predictiveInputs.policySpecProfile")}
                      </span>
                      <Input
                        {...form.register("policySpecProfileSha256")}
                        data-testid="composer-nl-policy-spec-digest"
                        className="atlas-input--mono"
                        placeholder={t(
                          "pages.composer.placeholders.manifestProfile",
                        )}
                      />
                    </label>
                    <label className="space-y-1 text-xs">
                      <span>
                        {t("pages.composer.predictiveInputs.calibrationRule")}
                      </span>
                      <Input
                        {...form.register("calibrationRuleArtifactId")}
                        data-testid="composer-nl-rule-id"
                        className="atlas-input--mono"
                        placeholder={t(
                          "pages.composer.predictiveInputs.artifactId",
                        )}
                      />
                    </label>
                    <label className="space-y-1 text-xs">
                      <span>
                        {t(
                          "pages.composer.predictiveInputs.calibrationRuleProfile",
                        )}
                      </span>
                      <Input
                        {...form.register("calibrationRuleProfileSha256")}
                        data-testid="composer-nl-rule-digest"
                        className="atlas-input--mono"
                        placeholder={t(
                          "pages.composer.placeholders.manifestProfile",
                        )}
                      />
                    </label>
                  </div>
                </details>
              </div>
            </div>
          </AtlasFormSection>

          <AtlasFormSection
            eyebrow={t("pages.composer.steps.nl")}
            glyph="transport"
            title={t("pages.composer.orchestration")}
            description={t("pages.composer.stepBodies.nl")}
          >
            <div className="grid gap-3 md:grid-cols-4">
              <div className="rounded-[22px] border border-[rgba(23,25,29,0.06)] bg-white/58 p-4">
                <Label
                  htmlFor="nl-max-iterations"
                  className="text-sm font-semibold"
                >
                  {t("pages.composer.maxIterations")}
                </Label>
                <Input
                  id="nl-max-iterations"
                  type="number"
                  min={1}
                  max={maxIterationsConstraint}
                  {...form.register("maxIterations", { valueAsNumber: true })}
                  className="mt-3"
                />
              </div>
              <div className="rounded-[22px] border border-[rgba(23,25,29,0.06)] bg-white/58 p-4">
                <Label
                  htmlFor="nl-max-parallel-models"
                  className="text-sm font-semibold"
                >
                  {t("pages.composer.maxParallelModels")}
                </Label>
                <Input
                  id="nl-max-parallel-models"
                  type="number"
                  min={1}
                  max={maxParallelConstraint}
                  disabled={!multimodelEnabled}
                  {...form.register("maxParallelModels", {
                    valueAsNumber: true,
                  })}
                  className="mt-3"
                />
              </div>
              <div className="rounded-[22px] border border-[rgba(23,25,29,0.06)] bg-white/58 p-4">
                <Label
                  htmlFor="nl-run-budget"
                  className="text-sm font-semibold"
                >
                  {t("pages.composer.runBudgetUsd")}
                </Label>
                <Input
                  id="nl-run-budget"
                  {...form.register("runBudgetUsd")}
                  type="number"
                  min={0}
                  step="0.01"
                  className="mt-3"
                  aria-invalid={budgetInvalid}
                  aria-describedby={
                    budgetInvalid ? "nl-run-budget-error" : undefined
                  }
                />
                {budgetInvalid ? (
                  <p
                    id="nl-run-budget-error"
                    className="text-danger mt-2 text-xs"
                    role="alert"
                  >
                    {t("pages.composer.runBudgetScope.limitedBudgetRequired")}
                  </p>
                ) : null}
              </div>
              <div className="rounded-[22px] border border-[rgba(23,25,29,0.06)] bg-white/58 p-4">
                <Label
                  htmlFor="nl-per-model-budget"
                  className="text-sm font-semibold"
                >
                  {t("pages.composer.perModelBudgetUsd")}
                </Label>
                <Input
                  id="nl-per-model-budget"
                  {...form.register("perModelBudgetUsd")}
                  type="number"
                  min={0}
                  step="0.01"
                  className="mt-3"
                />
              </div>
            </div>
            <div className="rounded-[22px] border border-[rgba(23,25,29,0.06)] bg-white/58 p-4">
              <Label
                htmlFor="nl-run-budget-scope"
                className="text-sm font-semibold"
              >
                {t("pages.composer.runBudgetScope.label")}
              </Label>
              <Select
                id="nl-run-budget-scope"
                {...form.register("runBudgetScope")}
                className="mt-3"
                aria-describedby="nl-run-budget-scope-description"
              >
                <option value="">
                  {t("pages.composer.runBudgetScope.unspecified")}
                </option>
                <option value="hard_total_usd">
                  {t("pages.composer.runBudgetScope.hard")}
                </option>
                <option value="metered_paid_producers_and_bounded_candidate">
                  {t("pages.composer.runBudgetScope.limited")}
                </option>
              </Select>
              <p
                id="nl-run-budget-scope-description"
                className="text-muted mt-2 text-sm"
              >
                {t(
                  budgetScope === "metered_paid_producers_and_bounded_candidate"
                    ? "pages.composer.runBudgetScope.limitedDescription"
                    : budgetScope === "hard_total_usd"
                      ? "pages.composer.runBudgetScope.hardDescription"
                      : "pages.composer.runBudgetScope.unspecifiedDescription",
                )}
              </p>
            </div>
            <div className="rounded-[22px] border border-[rgba(23,25,29,0.06)] bg-white/58 p-4">
              <label
                htmlFor="nl-candidate-experiment"
                className="flex items-start gap-2 text-sm font-semibold"
              >
                <Checkbox
                  id="nl-candidate-experiment"
                  {...form.register("boundedCandidateExperiment")}
                  disabled={!experimentReady && !experimentSelected}
                  aria-invalid={experimentSelected && !experimentReady}
                  aria-describedby="nl-candidate-experiment-description nl-candidate-experiment-requirements"
                />
                {t("pages.composer.candidateExperiment.label")}
              </label>
              <p
                id="nl-candidate-experiment-description"
                className="text-muted mt-2 text-sm"
              >
                {t("pages.composer.candidateExperiment.description")}
              </p>
              <p
                id="nl-candidate-experiment-requirements"
                className={
                  experimentSelected && !experimentReady
                    ? "text-danger mt-2 text-xs"
                    : "text-muted mt-2 text-xs"
                }
              >
                {t("pages.composer.candidateExperiment.requirements")}
              </p>
            </div>
            <div className="grid gap-3 md:grid-cols-3">
              <AtlasMetricTile
                label={t("pages.composer.expectedOutputs")}
                value={formatNumber(nlOutputs.fields.length)}
              />
              <AtlasMetricTile
                label={t("pages.composer.governanceConstraints")}
                value={formatNumber(nlConstraints.fields.length)}
              />
              <AtlasMetricTile
                label={t("pages.composer.maxParallelModels")}
                value={
                  multimodelEnabled
                    ? formatNumber(form.watch("maxParallelModels") ?? 1)
                    : t("common.disabled")
                }
              />
            </div>
          </AtlasFormSection>

          <ExpectedOutputsEditor
            addLabel={t("pages.composer.addOutput")}
            baseId="nl-output"
            description={t("pages.composer.stepBodies.evidence")}
            descriptionPlaceholder={t(
              "pages.composer.expectedOutputDescriptionPlaceholder",
            )}
            eyebrow={t("pages.composer.steps.evidence")}
            fields={nlOutputs.fields}
            kindPlaceholder={t("pages.composer.expectedOutputKindPlaceholder")}
            labelText={t("pages.composer.expectedOutputs")}
            onAppend={() => nlOutputs.append(EMPTY_EXPECTED_OUTPUT)}
            onRemove={removeOutput}
            register={form.register}
            removeLabel={t("common.remove")}
          />

          <GovernanceConstraintsEditor
            addLabel={t("pages.composer.addConstraint")}
            baseId="nl-constraint"
            description={t("pages.composer.stepBodies.guardrails")}
            eyebrow={t("pages.composer.steps.guardrails")}
            fields={nlConstraints.fields}
            labelFn={label}
            labelText={t("pages.composer.governanceConstraints")}
            onAppend={() => nlConstraints.append(EMPTY_GOVERNANCE_CONSTRAINT)}
            onRemove={removeConstraint}
            register={form.register}
            removeLabel={t("common.remove")}
            rulePlaceholder={t("pages.composer.constraintRulePlaceholder")}
            severityLabel={t("pages.composer.severity")}
            scopePlaceholder={t("pages.composer.constraintScopePlaceholder")}
          />

          {launchNlMutation.error ? (
            <ApiErrorAlert error={launchNlMutation.error} />
          ) : null}
          <ComposerActionRow
            help={t("pages.composer.nlHelp")}
            action={
              <Button
                type="submit"
                data-testid="composer-launch-nl"
                disabled={
                  launchNlMutation.isPending ||
                  !form.formState.isValid ||
                  (experimentSelected && !experimentReady)
                }
                variant="primary"
              >
                {launchNlMutation.isPending
                  ? t("pages.composer.launchingNaturalLanguage")
                  : t("pages.composer.launchNaturalLanguage")}
              </Button>
            }
          />
        </form>
      </div>

      <AtlasRail>
        <SummaryCards
          constraintCount={nlConstraints.fields.length}
          expectedOutputsCount={nlOutputs.fields.length}
          preflightEnabled={preflightEnabled}
        />
        <ModelSelectionRail
          addCustomModel={addCustomModel}
          formError={form.formState.errors.selectedLlmModels?.message}
          llmModelInput={llmModelInput}
          llmProfiles={llmProfiles}
          llmProfilesError={llmProfilesError}
          llmProfilesLoading={llmProfilesLoading}
          onModelInputChange={setLlmModelInput}
          selectedLlmModels={selectedLlmModels}
          selectedProfiles={selectedProfiles}
          toggleModel={toggleModel}
        />
        <RecentLaunchesSection recentLaunches={recentLaunches} />
      </AtlasRail>
    </section>
  );
}
