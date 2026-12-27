import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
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
import { z } from "zod";

import { useArtifactContent } from "@/api/hooks/useArtifactContent";
import { useLaunchNlRun } from "@/api/hooks/useLaunchNlRun";
import { useLaunchRun } from "@/api/hooks/useLaunchRun";
import type { ModelProfileInfo } from "@/api/hooks/useLlmProfiles";
import { useRunDetails } from "@/api/hooks/useRunDetails";
import { readAuthSessionGeneration } from "@/app/auth/authSession";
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
import {
  ControlPreAdmissionRecoveryNotice,
  type ProgramChoice,
} from "@/features/runs";
import {
  bindProblemFramingSelection,
  ProblemFraming,
  sameProblemFramingSelectionPointer,
  useProblemFraming,
  type ProblemFramingProps,
  type ProblemFramingSelectionPointer,
} from "@/features/problemFraming";
import {
  buildNaturalLanguageLaunchRequest,
  buildWorkflowLaunchRequest,
  hasInvalidLimitedRunBudget,
  hasDesignWorkspaceSelection,
  hasInvalidDesignSearchInput,
  modelProfileRecipientEndpoint,
  resolveLaunchProfiles,
  naturalLanguageLaunchSchema,
  DESIGN_SEARCH_INPUT_ERROR,
  DESIGN_SEARCH_INPUT_PARAMETER,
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
  mergeComposerDraftValues,
  reconcileComposerDraftValues,
  saveComposerDraftChanges,
  type ComposerDraftLoadResult,
  type ComposerDraftMode,
  type ComposerDraftRecord,
  type ComposerDraftSaveResult,
  type ComposerDraftValues,
} from "../state/composerDraftRepository";
import { useComposerDraftStore } from "../state/useComposerDraftStore";
import { useMeasuredReplay } from "../state/useMeasuredReplay";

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

function includeChangedNaturalLanguageBrief(
  dirtyFields: unknown,
  changed: boolean,
): Record<string, unknown> {
  const fields: Record<string, unknown> =
    typeof dirtyFields === "object" &&
    dirtyFields !== null &&
    !Array.isArray(dirtyFields)
      ? (dirtyFields as Record<string, unknown>)
      : {};
  return changed ? { ...fields, nlRequest: true } : fields;
}

const EMPTY_EXPECTED_OUTPUT = {
  description: "",
  kind: "",
};

const EMPTY_GOVERNANCE_CONSTRAINT = {
  rule: "",
  scope: "",
  severity: "warning",
};

const NL_PREDICTIVE_INPUTS = [
  {
    name: "valueDataProfileArtifactId",
    label: "pages.composer.predictiveInputs.valueProfile",
    testId: "composer-nl-value-profile-id",
    placeholder: "pages.composer.predictiveInputs.artifactId",
  },
  {
    name: "valueDataProfileSha256",
    label: "pages.composer.predictiveInputs.valueProfileProfile",
    testId: "composer-nl-value-profile-digest",
    placeholder: "pages.composer.placeholders.manifestProfile",
  },
  {
    name: "valueDataUnitId",
    label: "pages.composer.predictiveInputs.unit",
    testId: "composer-nl-value-unit",
    placeholder: "pages.composer.predictiveInputs.unitPlaceholder",
  },
  {
    name: "modelSpecArtifactId",
    label: "pages.composer.predictiveInputs.modelSpec",
    testId: "composer-nl-model-spec-id",
    placeholder: "pages.composer.predictiveInputs.artifactId",
  },
  {
    name: "modelSpecProfileSha256",
    label: "pages.composer.predictiveInputs.modelSpecProfile",
    testId: "composer-nl-model-spec-digest",
    placeholder: "pages.composer.placeholders.manifestProfile",
  },
  {
    name: "policySpecArtifactId",
    label: "pages.composer.predictiveInputs.policySpec",
    testId: "composer-nl-policy-spec-id",
    placeholder: "pages.composer.predictiveInputs.artifactId",
  },
  {
    name: "policySpecProfileSha256",
    label: "pages.composer.predictiveInputs.policySpecProfile",
    testId: "composer-nl-policy-spec-digest",
    placeholder: "pages.composer.placeholders.manifestProfile",
  },
  {
    name: "calibrationRuleArtifactId",
    label: "pages.composer.predictiveInputs.calibrationRule",
    testId: "composer-nl-rule-id",
    placeholder: "pages.composer.predictiveInputs.artifactId",
  },
  {
    name: "calibrationRuleProfileSha256",
    label: "pages.composer.predictiveInputs.calibrationRuleProfile",
    testId: "composer-nl-rule-digest",
    placeholder: "pages.composer.placeholders.manifestProfile",
  },
] as const;

const NL_PREDICTIVE_VALIDATION_FIELDS: (keyof NaturalLanguageLaunchFormInputValues)[] =
  [
    "nlDataSourceRef",
    "nlDataSourceProfileSha256",
    ...NL_PREDICTIVE_INPUTS.map(({ name }) => name),
  ];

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
  const endpoint = modelProfileRecipientEndpoint(profile);

  return (
    <button
      type="button"
      onClick={onToggle}
      disabled={!profile.enabled || endpoint === null}
      data-testid={`llm-profile-${profile.profile_id}`}
      aria-pressed={selected}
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
          <p className="text-muted mt-1 font-mono text-[10px]">
            {profile.profile_id}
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
      <p className="text-muted mt-2 text-xs break-all">
        {endpoint
          ? t("pages.composer.profileRecipient", { endpoint })
          : t("pages.composer.profileRecipientUnavailable")}
      </p>
      <p className="text-muted mt-2 text-sm">{profile.description}</p>
      <Badge kind="neutral" className="mt-2">
        {t("pages.composer.modelOutputCandidate")}
      </Badge>
      <div className="text-muted mt-3 flex flex-wrap gap-2 text-xs">
        <span className="border-line rounded-full border px-2 py-1">
          {profile.input_cost_per_mtoken_usd != null
            ? t("pages.composer.inputCostPerMillion", {
                cost: formatCurrency(profile.input_cost_per_mtoken_usd),
              })
            : t("pages.composer.inputCostUnknown")}
        </span>
        <span className="border-line rounded-full border px-2 py-1">
          {profile.output_cost_per_mtoken_usd != null
            ? t("pages.composer.outputCostPerMillion", {
                cost: formatCurrency(profile.output_cost_per_mtoken_usd),
              })
            : t("pages.composer.outputCostUnknown")}
        </span>
      </div>
      <p className="text-muted mt-2 text-xs">
        {t("pages.composer.totalCostCapNotEnforced")}
      </p>
    </button>
  );
}

function FieldError({ id, message }: { id?: string; message?: string }) {
  return message ? (
    <p id={id} className="text-danger mt-2 text-xs">
      {message}
    </p>
  ) : null;
}

function fieldErrorAttributes(id: string, invalid: boolean) {
  return {
    "aria-invalid": invalid || undefined,
    "aria-describedby": invalid ? id : undefined,
  };
}

function ComposerValidationSummary<FieldName extends string>({
  fields,
  onSelectField,
}: {
  fields: readonly (readonly [
    name: FieldName,
    label: string,
    invalid: boolean,
  ])[];
  onSelectField: (name: FieldName) => void;
}) {
  const { t } = useI18n();
  const titleId = useId();
  const invalidFields = fields.filter(([, , invalid]) => invalid);

  if (invalidFields.length === 0) return null;

  return (
    <section
      aria-labelledby={titleId}
      className="rounded-2xl border border-current/20 p-4 text-sm"
    >
      <h3 id={titleId} className="font-semibold">
        {t("pages.composer.invalidFields")}
      </h3>
      <ul className="mt-2 grid gap-1 sm:grid-cols-2">
        {invalidFields.map(([name, label]) => (
          <li key={name}>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="max-w-full text-start whitespace-normal"
              onClick={() => onSelectField(name)}
            >
              {label}
            </Button>
          </li>
        ))}
      </ul>
    </section>
  );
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
  s2InputErrorId,
  s2InputErrorIndex,
  s2InputIndex,
  policySearchObjectFieldLabel,
  policySearchObjectPlaceholder,
  valuePlaceholder,
}: {
  fields: Array<{ id: string } & ParamFormValue>;
  keyPlaceholder: string;
  onRemove: (index: number) => void;
  register: UseFormRegister<WorkflowLaunchFormInputValues>;
  removeLabel: string;
  s2InputErrorId: string;
  s2InputErrorIndex: number;
  s2InputIndex: number;
  policySearchObjectFieldLabel: string;
  policySearchObjectPlaceholder: string;
  valuePlaceholder: string;
}) {
  return (
    <div className="space-y-3">
      {fields.map((field, index) => {
        const keyInputId = `workflow-custom-param-key-${index}`;
        const valueInputId = `workflow-custom-param-value-${index}`;
        const isPolicySearchObject = index === s2InputIndex;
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
                {isPolicySearchObject
                  ? policySearchObjectFieldLabel
                  : valuePlaceholder}
              </Label>
              <Input
                id={valueInputId}
                {...register(`customParams.${index}.value`)}
                aria-label={
                  isPolicySearchObject
                    ? policySearchObjectFieldLabel
                    : `${valuePlaceholder} ${index + 1}`
                }
                {...fieldErrorAttributes(
                  s2InputErrorId,
                  index === s2InputErrorIndex,
                )}
                placeholder={
                  isPolicySearchObject
                    ? policySearchObjectPlaceholder
                    : valuePlaceholder
                }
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

const historicalProviderQualityLedgerSchema = z
  .object({
    schema_version: z.literal("policyos.provider_model_quality_ledger.v1"),
    entries: z.array(
      z
        .object({
          evidence_key: z.string().min(1),
          provider: z.string().min(1),
          model_id: z.string().min(1),
          model_fingerprint: z.string().min(1),
          metrics: z
            .object({
              sample_count: z.number().int().nonnegative(),
              selected_variant_quality_avg: z
                .number()
                .min(0)
                .max(1)
                .nullable()
                .optional(),
              latency_ms_avg: z.number().nonnegative().nullable().optional(),
            })
            .loose(),
        })
        .loose(),
    ),
  })
  .loose();

function parseHistoricalProviderQualityLedger(value: unknown) {
  const parsed = historicalProviderQualityLedgerSchema.safeParse(value);
  return parsed.success ? parsed.data : undefined;
}

function HistoricalProviderQualityAdvisory({
  fromRunId,
  selectedProfile,
}: {
  fromRunId: string | null;
  selectedProfile: ModelProfileInfo | undefined;
}) {
  const { t } = useI18n();
  const sourceRunQuery = useRunDetails(fromRunId ?? undefined);
  const sourceRun = sourceRunQuery.data?.run;
  const exactSourceRun =
    fromRunId !== null &&
    sourceRun?.source_kind === "core_run" &&
    sourceRun.run_id === fromRunId &&
    sourceRun.status === "completed" &&
    typeof sourceRun.finished_at === "string" &&
    sourceRun.finished_at.trim().length > 0;
  const ledgerRefs = exactSourceRun
    ? (sourceRun.root_artifacts ?? []).filter(
        (ref) =>
          ref.kind === "runtime.provider_model_quality_ledger" &&
          ref.media_type === "application/json" &&
          Boolean(ref.manifest_profile_sha256),
      )
    : [];
  const ledgerRef = ledgerRefs.length === 1 ? ledgerRefs[0] : undefined;
  const ledgerQuery = useArtifactContent(ledgerRef, {
    enabled: Boolean(ledgerRef),
    maxBytes: 32 * 1024,
  });
  const artifact = ledgerQuery.data?.artifact;
  const ledger =
    artifact?.kind === "runtime.provider_model_quality_ledger" &&
    artifact.mode === "json" &&
    !artifact.truncated
      ? parseHistoricalProviderQualityLedger(artifact.preview)
      : undefined;
  const matchingRows =
    ledger && selectedProfile
      ? ledger.entries.filter(
          (entry) =>
            entry.provider === selectedProfile.provider &&
            entry.model_id === selectedProfile.model_id,
        )
      : [];

  if (!fromRunId) return null;

  let readbackMessage: string | null = null;
  if (sourceRunQuery.isLoading && !sourceRun) {
    readbackMessage = "pages.composer.historicalQualityLoading";
  } else if (!exactSourceRun) {
    readbackMessage = "pages.composer.historicalQualityUnavailable";
  } else if (ledgerRefs.length > 1) {
    readbackMessage = "pages.composer.historicalQualityAmbiguous";
  } else if (!ledgerRef) {
    readbackMessage = "pages.composer.historicalQualityNoLedger";
  } else if (ledgerQuery.isLoading) {
    readbackMessage = "pages.composer.historicalQualityLoading";
  } else if (ledgerQuery.isError || !ledger) {
    readbackMessage = "pages.composer.historicalQualityReadbackIncomplete";
  } else if (!selectedProfile) {
    readbackMessage = "pages.composer.historicalQualitySelectProfile";
  } else if (matchingRows.length === 0) {
    readbackMessage = "pages.composer.historicalQualityNoMatchingModel";
  }

  return (
    <section
      aria-label={t("pages.composer.historicalQualityTitle")}
      className="rounded-[18px] border border-[rgba(23,25,29,0.08)] bg-white/58 p-4"
      data-testid="composer-historical-quality-advisory"
      data-status="not_established"
    >
      <div className="flex items-start justify-between gap-3">
        <h4 className="text-sm font-semibold">
          {t("pages.composer.historicalQualityTitle")}
        </h4>
        <Badge kind="warn">
          {t("pages.composer.historicalQualityNotEstablished")}
        </Badge>
      </div>
      <p className="text-muted mt-2 text-xs">
        {t("pages.composer.historicalQualitySourceRun")} {fromRunId}
      </p>
      {readbackMessage ? (
        <p
          className="text-muted mt-3 text-sm"
          data-testid="historical-quality-readback-state"
        >
          {t(readbackMessage)}
        </p>
      ) : (
        <ul className="mt-3 space-y-2" data-testid="historical-quality-rows">
          {matchingRows.map((entry) => (
            <li
              className="rounded-xl border border-[rgba(23,25,29,0.06)] bg-white/70 px-3 py-2 text-xs"
              key={entry.evidence_key}
            >
              <p className="font-semibold">
                {entry.provider} / {entry.model_id}
              </p>
              <p className="text-muted mt-1">
                {t("pages.composer.historicalQualitySamples")}:{" "}
                {formatNumber(entry.metrics.sample_count)}
              </p>
              <p className="text-muted mt-1">
                {t("pages.composer.historicalQualityScore")}:{" "}
                {entry.metrics.selected_variant_quality_avg == null
                  ? t("pages.composer.historicalQualityUnknown")
                  : formatNumber(
                      entry.metrics.selected_variant_quality_avg * 100,
                    ) + "%"}
              </p>
              <p className="text-muted mt-1">
                {t("pages.composer.historicalQualityLatency")}:{" "}
                {entry.metrics.latency_ms_avg == null
                  ? t("pages.composer.historicalQualityUnknown")
                  : formatNumber(entry.metrics.latency_ms_avg) + " ms"}
              </p>
            </li>
          ))}
        </ul>
      )}
      <p className="text-muted mt-3 text-xs leading-5">
        {t("pages.composer.historicalQualityLimit")}
      </p>
    </section>
  );
}

function ModelSelectionRail({
  comparisonAvailable,
  comparing,
  onToggleComparison,
  fromRunId,
  selectedProfile,
  selectProfileById,
  formError,
  inputRef,
  llmModelInput,
  llmProfiles,
  llmProfilesError,
  llmProfilesLoading,
  onModelInputChange,
  selectedProfileIds,
  selectedProfiles,
  toggleModel,
}: {
  fromRunId: string | null;
  selectedProfile: ModelProfileInfo | undefined;
  selectProfileById: () => void;
  formError?: string;
  inputRef: RefObject<HTMLInputElement | null>;
  llmModelInput: string;
  llmProfiles: ModelProfileInfo[];
  llmProfilesError: unknown;
  llmProfilesLoading: boolean;
  onModelInputChange: (value: string) => void;
  selectedProfileIds: string[];
  selectedProfiles: ModelProfileInfo[];
  toggleModel: (modelId: string) => void;
  comparisonAvailable: boolean;
  comparing: boolean;
  onToggleComparison: () => void;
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
          {formatNumber(selectedProfileIds.length)}
        </Badge>
      </div>
      <div className="flex gap-2">
        <Input
          type="text"
          ref={inputRef}
          value={llmModelInput}
          onChange={(event) => onModelInputChange(event.target.value)}
          aria-label={t("pages.composer.modelComparison")}
          {...fieldErrorAttributes(
            "nl-selected-models-error",
            Boolean(formError),
          )}
          placeholder={t("pages.composer.profileIdPlaceholder")}
          className="border-white/10 bg-white/10 text-white placeholder:text-white/40"
        />
        <Button type="button" onClick={selectProfileById} variant="ghost">
          {t("pages.composer.selectProfile")}
        </Button>
      </div>
      {comparisonAvailable ? (
        <label className="flex items-center gap-2 text-sm">
          <Checkbox
            checked={comparing}
            onChange={onToggleComparison}
            data-testid="composer-compare-profiles"
          />
          {t("pages.composer.compareRecipients")}
        </label>
      ) : null}
      {comparing || selectedProfileIds.length > 1 ? (
        <div role="status" className="space-y-2 text-sm">
          <p>
            {t(
              comparing
                ? "pages.composer.comparisonNotice"
                : "pages.composer.comparisonNeedsConfirmation",
            )}
          </p>
          <ol className="list-decimal space-y-1 pl-5">
            {selectedProfiles.map((profile) => (
              <li key={profile.profile_id} className="break-all">
                {profile.profile_id} · {modelProfileRecipientEndpoint(profile)}
              </li>
            ))}
          </ol>
        </div>
      ) : null}
      <FieldError id="nl-selected-models-error" message={formError} />
      {llmProfilesLoading ? (
        <PanelSkeleton rows={3} className="border-0 bg-transparent p-0" />
      ) : null}
      {llmProfilesError ? (
        <ApiErrorAlert
          title={t("pages.composer.modelProfilesLoadError")}
          error={llmProfilesError}
        />
      ) : null}
      {!llmProfilesLoading && !llmProfilesError && llmProfiles.length === 0 ? (
        <p className="text-muted text-sm">
          {t("pages.composer.noModelProfiles")}
        </p>
      ) : null}
      {!llmProfilesLoading && !llmProfilesError ? (
        <div className="space-y-2">
          {llmProfiles.map((profile) => (
            <ModelProfileCard
              key={profile.profile_id}
              profile={profile}
              selected={selectedProfileIds.includes(profile.profile_id)}
              onToggle={() => toggleModel(profile.profile_id)}
            />
          ))}
        </div>
      ) : null}
      {selectedProfileIds.length <= 1 ? (
        <HistoricalProviderQualityAdvisory
          fromRunId={fromRunId}
          selectedProfile={selectedProfile}
        />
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

type DraftConflict = Extract<ComposerDraftSaveResult, { status: "conflict" }>;
type DraftFieldsConflict = Extract<DraftConflict, { reason: "fields" }>;
type DraftChoice = "local" | "stored";

function resolveDraftChoices(
  conflict: DraftFieldsConflict,
  choices: readonly DraftChoice[],
): ComposerDraftValues | null {
  const values = structuredClone(conflict.values);
  for (const [index, { path, local }] of conflict.conflicts.entries()) {
    if (choices[index] !== "local") {
      continue;
    }
    const key = path.at(-1);
    let container: unknown = values;
    for (const segment of path.slice(0, -1)) {
      container =
        container &&
        typeof container === "object" &&
        Object.hasOwn(container, segment)
          ? (container as Record<string | number, unknown>)[segment]
          : undefined;
    }
    if (
      key === undefined ||
      !container ||
      typeof container !== "object" ||
      !Object.hasOwn(container, key)
    ) {
      return null;
    }
    (container as Record<string | number, unknown>)[key] =
      structuredClone(local);
  }
  return values;
}

function DraftConflictNotice({
  conflict,
  disabled,
  onApply,
  onDismiss,
}: {
  conflict: DraftConflict;
  disabled: boolean;
  onApply: (choices: readonly DraftChoice[]) => void;
  onDismiss: () => void;
}) {
  const { t } = useI18n();
  const id = useId();
  const heading = useRef<HTMLHeadingElement>(null);
  const [selection, setSelection] = useState<{
    conflict: DraftConflict;
    choices: (DraftChoice | undefined)[];
  } | null>(null);
  useLayoutEffect(() => {
    heading.current?.focus();
  }, [conflict]);
  const choices = selection?.conflict === conflict ? selection.choices : [];
  const fieldLabels: Record<string, string> = {
    nlRequest: t("pages.composer.nlBrief"),
    executionIntent: t("pages.composer.operatorBrief"),
    domainHint: t("pages.composer.domainHint"),
    valueDataUnitId: t("pages.composer.predictiveInputs.unit"),
  };
  const displayValue = (value: unknown) =>
    typeof value === "boolean"
      ? t(value ? "common.yes" : "common.no")
      : (typeof value === "string" ? value : JSON.stringify(value)) ||
        t("pages.composer.draftConflictEmpty");

  return (
    <section
      aria-labelledby={id}
      className="space-y-3 rounded-2xl border border-current/20 p-4"
      data-testid="composer-draft-conflict"
    >
      <h3 id={id} ref={heading} tabIndex={-1} className="text-sm font-semibold">
        {t(
          conflict.reason === "fields"
            ? "pages.composer.draftConflictTitle"
            : "pages.composer.draftRemovedTitle",
        )}
      </h3>
      {conflict.reason === "fields" ? (
        <>
          <p className="text-muted text-sm">
            {t("pages.composer.draftConflictBody")}
          </p>
          {conflict.conflicts.map(({ path, local, stored }, index) => {
            const field = path.join(".");
            return (
              <fieldset
                key={field}
                disabled={disabled}
                className="grid gap-2 text-sm"
                data-testid={`composer-draft-conflict-field-${field}`}
              >
                <legend className="font-medium">
                  {fieldLabels[field] ?? field}
                </legend>
                {(
                  [
                    ["local", t("pages.composer.draftConflictLocal"), local],
                    ["stored", t("pages.composer.draftConflictStored"), stored],
                  ] as const
                ).map(([choice, label, value]) => (
                  <label
                    key={choice}
                    className="flex items-start gap-2"
                    htmlFor={`${id}-${index}-${choice}`}
                  >
                    <Radio
                      id={`${id}-${index}-${choice}`}
                      name={`${id}-${index}`}
                      checked={choices[index] === choice}
                      onChange={() => {
                        const next = [...choices];
                        next[index] = choice;
                        setSelection({ conflict, choices: next });
                      }}
                    />
                    <span>
                      <span className="font-medium">{label}</span>
                      <span className="block [overflow-wrap:anywhere] whitespace-pre-wrap">
                        {displayValue(value)}
                      </span>
                    </span>
                  </label>
                ))}
              </fieldset>
            );
          })}
        </>
      ) : (
        <p className="text-muted text-sm">
          {t("pages.composer.draftRemovedBody")}
        </p>
      )}
      <div className="flex flex-wrap gap-2">
        <Button
          type="button"
          variant="secondary"
          disabled={
            disabled ||
            (conflict.reason === "fields" &&
              conflict.conflicts.some((_, index) => !choices[index]))
          }
          onClick={() =>
            onApply(
              choices.filter(
                (choice): choice is DraftChoice => choice !== undefined,
              ),
            )
          }
        >
          {t(
            conflict.reason === "fields"
              ? "pages.composer.draftConflictApply"
              : "pages.composer.draftRestoreLocal",
          )}
        </Button>
        <Button
          type="button"
          variant="ghost"
          disabled={disabled}
          onClick={onDismiss}
        >
          {t("pages.composer.draftDiscardLocal")}
        </Button>
      </div>
    </section>
  );
}

function DraftNotice({
  activeDraft,
  conflict,
  conflictPending,
  onApply,
  onDiscard,
  onDismiss,
  saveFailed,
}: {
  activeDraft: ComposerDraftRecord | null;
  conflict: DraftConflict | null;
  conflictPending: boolean;
  onApply: (choices: readonly DraftChoice[]) => void;
  onDiscard: () => void;
  onDismiss: () => void;
  saveFailed: boolean;
}) {
  const { locale, t } = useI18n();

  return (
    <>
      {saveFailed && (
        <p role="status" className="text-sm font-semibold">
          {t(
            conflict
              ? "pages.composer.draftConflictSaveFailed"
              : "pages.composer.draftSaveFailed",
          )}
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
            {!conflict && (
              <Button type="button" onClick={onDiscard} variant="ghost">
                {t("pages.composer.discardDraft")}
              </Button>
            )}
          </div>
        </div>
      )}
      {conflict && (
        <DraftConflictNotice
          conflict={conflict}
          disabled={conflictPending}
          onApply={onApply}
          onDismiss={onDismiss}
        />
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
  const { clearDraft, upsertDraft } = useComposerDraftStore();
  const [activeDraft, setActiveDraft] = useState<ComposerDraftRecord | null>(
    null,
  );
  const [conflict, setConflict] = useState<DraftConflict | null>(null);
  const [saveStatus, setSaveStatus] = useState<
    "scheduled" | "pending" | "saved" | "failed" | null
  >(null);
  const owner = useRef<{
    scope: AuthorityLocalScope;
    key: string;
    apply: (choices: readonly DraftChoice[]) => void;
    discard: (reset: boolean) => void;
    dismiss: () => void;
    setProblemFramingSelection: (
      selection: ProblemFramingSelectionPointer | null,
    ) => void;
  } | null>(null);
  const problemFramingSelectionRef =
    useRef<ProblemFramingSelectionPointer | null>(null);
  const { dirtyFields, isDirty } = useFormState({ control: form.control });
  // Subscribe to the per-field mask used when restoring a late draft.
  void dirtyFields;

  useLayoutEffect(() => {
    setActiveDraft(null);
    setConflict(null);
    setSaveStatus(null);
    problemFramingSelectionRef.current = null;
    clearDraft(draftKey);
    form.reset(defaults);
    if (!scope) {
      return;
    }
    const boundScope = scope;
    let active = true;
    let baseline: ComposerDraftLoadResult | null = null;
    let loading: Promise<ComposerDraftLoadResult> | null = null;
    let loadingValues = defaults;
    let briefChangedDuringHydration = false;
    let timer: number | null = null;
    let revision = 0;
    let lastRequested = 0;
    let problemFramingSelectionDirty = false;
    let pendingConflict: DraftConflict | null = null;
    let inFlight: {
      baseline: ComposerDraftLoadResult;
      revision: number;
      values: ComposerDraftValues;
      result: Promise<ComposerDraftSaveResult>;
    } | null = null;

    function valuesFrom(result: ComposerDraftLoadResult) {
      return (
        result.status === "found" ? result.draft.values : defaults
      ) as TFieldValues;
    }

    function write(base: ComposerDraftLoadResult, values: ComposerDraftValues) {
      return saveComposerDraftChanges(
        boundScope,
        base,
        {
          fromRunId,
          key: draftKey,
          mode,
          updatedAt: Date.now(),
          values,
          problemFramingSelection: problemFramingSelectionRef.current,
        },
        defaults,
      );
    }

    function publish(
      result: ComposerDraftLoadResult,
      syncProblemFramingSelection = false,
    ) {
      baseline = result;
      const draft = result.status === "found" ? result.draft : null;
      if (draft) {
        upsertDraft(draft);
      } else {
        clearDraft(draftKey);
      }
      if (syncProblemFramingSelection && !problemFramingSelectionDirty) {
        problemFramingSelectionRef.current =
          draft?.problemFramingSelection ?? null;
      }
      setActiveDraft(draft);
    }

    function stopTimer() {
      if (timer !== null) {
        window.clearTimeout(timer);
        timer = null;
      }
    }

    function showConflict(next: DraftConflict) {
      stopTimer();
      pendingConflict = next;
      publish(next.current);
      setConflict(next);
      setSaveStatus(null);
    }

    function schedule() {
      stopTimer();
      setSaveStatus("scheduled");
      timer = window.setTimeout(() => {
        timer = null;
        persist();
      }, 400);
    }

    function hydrate(
      result: Promise<ComposerDraftLoadResult>,
      startingValues: TFieldValues,
    ) {
      briefChangedDuringHydration = false;
      baseline = null;
      loading = result;
      loadingValues = startingValues;
      void result.then((observed) => {
        if (!active || loading !== result) {
          return;
        }
        publish(observed, true);
        if (observed.status === "unavailable") {
          return;
        }
        if (problemFramingSelectionDirty) schedule();
        const baseValues =
          observed.status === "found" ? valuesFrom(observed) : startingValues;
        const dirtyFields = includeChangedNaturalLanguageBrief(
          form.formState.dirtyFields,
          mode === "nl" && briefChangedDuringHydration,
        );
        const merged = mergeComposerDraftValues(
          baseValues,
          startingValues,
          form.getValues(),
          dirtyFields,
        );
        form.reset(baseValues);
        if (merged.patches.length > 0) {
          form.reset(merged.values as TFieldValues, {
            keepDefaultValues: true,
          });
          revision += 1;
          schedule();
        }
      });
    }

    function persist(chosen?: ComposerDraftValues) {
      if (
        !baseline ||
        baseline.status === "unavailable" ||
        inFlight ||
        (pendingConflict && !chosen)
      ) {
        return;
      }
      stopTimer();
      const values = structuredClone(chosen ?? form.getValues());
      const request = {
        baseline,
        revision,
        values,
        result: write(baseline, values),
      };
      inFlight = request;
      lastRequested = revision;
      setSaveStatus("pending");
      void request.result.then((result) => {
        if (!active || inFlight !== request) {
          return;
        }
        inFlight = null;
        const newerEdits = request.revision !== revision;
        if (result.status === "unavailable") {
          if (newerEdits) {
            schedule();
          } else {
            setSaveStatus("failed");
          }
          return;
        }
        if (
          result.status === "conflict" &&
          (result.reason === "removed" || !newerEdits)
        ) {
          showConflict(result);
          return;
        }

        const storedValues = valuesFrom(result.current);
        const next = newerEdits
          ? reconcileComposerDraftValues(
              result.status === "conflict"
                ? valuesFrom(request.baseline)
                : request.values,
              form.getValues(),
              storedValues,
            )
          : null;
        if (next?.conflicts.length && result.current.status === "found") {
          showConflict({
            status: "conflict",
            reason: "fields",
            current: result.current,
            conflicts: next.conflicts,
            values: next.values,
          });
          return;
        }

        if (!newerEdits) {
          problemFramingSelectionRef.current =
            result.current.status === "found"
              ? (result.current.draft.problemFramingSelection ?? null)
              : null;
          problemFramingSelectionDirty = false;
        }
        pendingConflict = null;
        setConflict(null);
        publish(result.current);
        form.reset(storedValues);
        if (next) {
          form.reset(next.values as TFieldValues, { keepDefaultValues: true });
          schedule();
        } else {
          setSaveStatus(result.current.status === "found" ? "saved" : null);
        }
      });
    }

    function dismiss() {
      stopTimer();
      inFlight = null;
      pendingConflict = null;
      revision = 0;
      lastRequested = 0;
      clearDraft(draftKey);
      problemFramingSelectionRef.current = null;
      problemFramingSelectionDirty = false;
      setActiveDraft(null);
      setConflict(null);
      setSaveStatus(null);
      form.reset(defaults);
      hydrate(loadComposerDraftResult(boundScope, draftKey), defaults);
    }

    owner.current = {
      scope: boundScope,
      key: draftKey,
      apply(choices) {
        if (!pendingConflict || inFlight) {
          return;
        }
        const values =
          pendingConflict.reason === "fields"
            ? resolveDraftChoices(pendingConflict, choices)
            : form.getValues();
        if (values) {
          persist(values);
        } else {
          setSaveStatus("failed");
        }
      },
      discard(reset) {
        if (pendingConflict) {
          dismiss();
          return;
        }
        stopTimer();
        inFlight = null;
        revision = 0;
        lastRequested = 0;
        clearDraft(draftKey);
        problemFramingSelectionRef.current = null;
        problemFramingSelectionDirty = false;
        setActiveDraft(null);
        setSaveStatus(null);
        const startingValues = reset
          ? defaults
          : structuredClone(form.getValues());
        form.reset(startingValues);
        hydrate(
          Promise.resolve(deleteComposerDraft(boundScope, draftKey)).then(() =>
            loadComposerDraftResult(boundScope, draftKey),
          ),
          startingValues,
        );
      },
      dismiss,
      setProblemFramingSelection(selection) {
        const current = problemFramingSelectionRef.current;
        const unchanged =
          current === null
            ? selection === null
            : selection !== null &&
              sameProblemFramingSelectionPointer(current, selection);
        if (!active || unchanged || pendingConflict) return;
        problemFramingSelectionRef.current = selection;
        problemFramingSelectionDirty = true;
        revision += 1;
        schedule();
      },
    };

    hydrate(loadComposerDraftResult(boundScope, draftKey), defaults);
    const subscription = form.watch((_values, { name, type }) => {
      if (!name || pendingConflict) {
        return;
      }
      if (!form.getFieldState(name).isDirty && type !== "change") {
        return;
      }
      if (!baseline) {
        if (loading && mode === "nl" && name === "nlRequest") {
          briefChangedDuringHydration = true;
        }
        return;
      }
      if (baseline.status === "unavailable") {
        return;
      }
      revision += 1;
      schedule();
    });

    return () => {
      active = false;
      owner.current = null;
      subscription.unsubscribe();
      const pending = revision > lastRequested;
      stopTimer();
      if (pendingConflict || baseline?.status === "unavailable") {
        return;
      }
      const values = structuredClone(form.getValues());
      if (baseline && pending && inFlight) {
        const prior = inFlight;
        void prior.result.then((result) => {
          if (result.status !== "saved" && result.status !== "unchanged") {
            return;
          }
          const merged = reconcileComposerDraftValues(
            prior.values,
            values,
            valuesFrom(result.current),
          );
          if (merged.conflicts.length === 0) {
            void write(result.current, merged.values);
          }
        });
      } else if (baseline && pending) {
        void write(baseline, values);
      } else if (!baseline && loading) {
        const dirty = includeChangedNaturalLanguageBrief(
          form.formState.dirtyFields,
          mode === "nl" && briefChangedDuringHydration,
        );
        if (Object.keys(dirty).length === 0) {
          return;
        }
        void loading.then((observed) => {
          if (observed.status === "unavailable") {
            return;
          }
          const baseValues =
            observed.status === "found" ? valuesFrom(observed) : loadingValues;
          const merged = mergeComposerDraftValues(
            baseValues,
            loadingValues,
            values,
            dirty,
          );
          if (merged.patches.length > 0) {
            void write(observed, merged.values);
          }
        });
      }
    };
  }, [
    clearDraft,
    defaults,
    draftKey,
    form,
    fromRunId,
    mode,
    scope,
    upsertDraft,
  ]);

  const currentOwner = () => {
    const current = owner.current;
    return current?.scope === scope && current?.key === draftKey
      ? current
      : null;
  };

  return {
    activeDraft,
    conflict,
    conflictPending: conflict !== null && saveStatus === "pending",
    isSavingDraft: saveStatus === "pending" && conflict === null,
    applyDraftChoices: (choices: readonly DraftChoice[]) =>
      currentOwner()?.apply(choices),
    dismissDraftConflict: () => currentOwner()?.dismiss(),
    discardDraft: () => currentOwner()?.discard(false),
    setProblemFramingSelection: (
      selection: ProblemFramingSelectionPointer | null,
    ) => currentOwner()?.setProblemFramingSelection(selection),
    hasUnsavedEdits:
      conflict !== null ||
      saveStatus === "scheduled" ||
      saveStatus === "pending" ||
      saveStatus === "failed" ||
      (saveStatus === null && isDirty),
    resetForm: () => currentOwner()?.discard(true),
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
    [
      authz.sessionGeneration,
      authz.status,
      authz.user?.tenant_id,
      authz.user?.user_id,
    ],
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
  const retainedRun = useRunDetails(fromRunId ?? undefined, {
    includeRetainedFabricInputScope: true,
  });
  const retainedScope = retainedRun.data?.run.retained_fabric_input_scope;
  const workflowDraftKey = useMemo(
    () => buildComposerDraftKey("workflow", fromRunId),
    [fromRunId],
  );
  const {
    activeDraft,
    applyDraftChoices,
    conflict,
    conflictPending,
    discardDraft,
    dismissDraftConflict,
    hasUnsavedEdits,
    isSavingDraft,
    resetForm,
    saveFailed,
  } = useComposerDraftPersistence({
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
  const workflowParamValues = useWatch({
    control: form.control,
    name: "customParams",
  });
  const s2InputInvalid = hasInvalidDesignSearchInput(workflowParamValues);
  const s2InputErrorId = useId();
  const s2InputIndex = workflowParamValues
    .map(({ key }) => key.trim())
    .lastIndexOf(DESIGN_SEARCH_INPUT_PARAMETER);
  const s2InputErrorIndex = s2InputInvalid ? s2InputIndex : -1;
  const dataSourceType = useWatch({
    control: form.control,
    name: "dataSourceType",
  });
  const dataSourceSupportsProfile =
    dataSourceType === "view" ||
    dataSourceType === "bindings" ||
    hasDesignWorkspaceSelection(workflowParamValues);
  const { errors } = form.formState;
  const dataSourceProfileError = errors.dataSourceProfileSha256?.message;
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
                {isSavingDraft
                  ? t("pages.composer.draftSaving")
                  : hasUnsavedEdits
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
          conflict={conflict}
          conflictPending={conflictPending}
          onApply={applyDraftChoices}
          onDiscard={discardDraft}
          onDismiss={dismissDraftConflict}
          saveFailed={saveFailed}
        />

        <form className="space-y-5" inert={conflict !== null} onSubmit={submit}>
          <ComposerValidationSummary
            fields={[
              [
                "dataSourceRef",
                t("pages.composer.dataSourceBinding"),
                Boolean(errors.dataSourceRef),
              ],
              [
                "dataSourceProfileSha256",
                t("pages.composer.dataSource.profileSha256"),
                dataSourceSupportsProfile && Boolean(dataSourceProfileError),
              ],
              [
                "trinityRef",
                t("pages.composer.trinityBundleRef"),
                Boolean(errors.trinityRef),
              ],
              [
                "policySpecRef",
                t("pages.composer.policySpecRef"),
                Boolean(errors.policySpecRef),
              ],
              [
                "modelSpecRef",
                t("pages.composer.modelSpecRef"),
                Boolean(errors.modelSpecRef),
              ],
            ]}
            onSelectField={form.setFocus}
          />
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
                {retainedScope ? (
                  <section
                    aria-label={t(
                      "pages.composer.dataSource.retainedScopeTitle",
                    )}
                    className="mt-3 rounded-2xl border border-[rgba(23,25,29,0.08)] p-3"
                  >
                    <h4 className="text-sm font-semibold">
                      {t("pages.composer.dataSource.retainedScopeTitle")}
                    </h4>
                    <p className="text-muted mt-1 text-xs">
                      {t("pages.composer.dataSource.retainedScopeHistorical")}
                    </p>
                    {retainedScope.projection.observations.map(
                      (observation) => (
                        <dl
                          key={observation.binding_id}
                          className="mt-3 text-xs"
                        >
                          <dt className="text-muted">
                            {t("pages.composer.dataSource.retainedScopeGroup")}
                          </dt>
                          <dd className="break-words">
                            {observation.scope.population_ref}
                          </dd>
                          <dt className="text-muted mt-1">
                            {t("pages.composer.dataSource.retainedScopePeriod")}
                          </dt>
                          <dd>
                            {observation.scope.period_start} –{" "}
                            {observation.scope.period_end}
                          </dd>
                          <dt className="text-muted mt-1">
                            {t("pages.composer.dataSource.retainedScopeUnit")}
                          </dt>
                          <dd className="break-words">{observation.unit_id}</dd>
                        </dl>
                      ),
                    )}
                    <Button
                      type="button"
                      variant="secondary"
                      size="sm"
                      className="mt-3"
                      onClick={() => {
                        if (
                          authz.sessionGeneration !==
                            readAuthSessionGeneration() ||
                          !authz.can("runs.review")
                        ) {
                          return;
                        }
                        const ref = retainedScope.projection.input_bindings_ref;
                        const write = {
                          shouldDirty: true,
                          shouldValidate: true,
                        };
                        form.setValue("dataSourceType", "bindings", write);
                        form.setValue("dataSourceRef", ref.artifact_id, write);
                        form.setValue(
                          "dataSourceProfileSha256",
                          ref.manifest_profile_sha256,
                          write,
                        );
                      }}
                    >
                      {t("pages.composer.dataSource.retainedScopeUse")}
                    </Button>
                  </section>
                ) : null}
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
                        if (dataSourceType !== value) {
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
                  {...fieldErrorAttributes(
                    "workflow-data-source-ref-error",
                    Boolean(errors.dataSourceRef),
                  )}
                  placeholder={t("pages.composer.placeholders.sha256")}
                  className="atlas-input--mono mt-1"
                />
                <FieldError
                  id="workflow-data-source-ref-error"
                  message={workflowFieldError(errors.dataSourceRef?.message)}
                />
                {dataSourceSupportsProfile ? (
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
                      {...fieldErrorAttributes(
                        "workflow-data-source-profile-error",
                        Boolean(dataSourceProfileError),
                      )}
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
                      id="workflow-data-source-profile-error"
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
                  {...fieldErrorAttributes(
                    "workflow-trinity-ref-error",
                    Boolean(errors.trinityRef),
                  )}
                  placeholder={t("pages.composer.placeholders.trinity")}
                  className="atlas-input--mono mt-3"
                />
                <FieldError
                  id="workflow-trinity-ref-error"
                  message={workflowFieldError(errors.trinityRef?.message)}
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
                  {...fieldErrorAttributes(
                    "workflow-policy-spec-ref-error",
                    Boolean(errors.policySpecRef),
                  )}
                  placeholder={t("pages.composer.placeholders.policySpec")}
                  className="atlas-input--mono mt-3"
                />
                <FieldError
                  id="workflow-policy-spec-ref-error"
                  message={workflowFieldError(errors.policySpecRef?.message)}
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
                  {...fieldErrorAttributes(
                    "workflow-model-spec-ref-error",
                    Boolean(errors.modelSpecRef),
                  )}
                  placeholder={t("pages.composer.placeholders.modelSpec")}
                  className="atlas-input--mono mt-3"
                />
                <FieldError
                  id="workflow-model-spec-ref-error"
                  message={workflowFieldError(errors.modelSpecRef?.message)}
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
                    s2InputErrorId={s2InputErrorId}
                    s2InputErrorIndex={s2InputErrorIndex}
                    s2InputIndex={s2InputIndex}
                    policySearchObjectFieldLabel={t(
                      "pages.composer.policySearchObjectField",
                    )}
                    policySearchObjectPlaceholder={t(
                      "pages.composer.policySearchObjectPlaceholder",
                    )}
                    valuePlaceholder={t("pages.composer.paramValue")}
                  />
                  {s2InputInvalid ? (
                    <p
                      id={s2InputErrorId}
                      className="text-danger mt-2 text-xs"
                      role="alert"
                    >
                      {t(DESIGN_SEARCH_INPUT_ERROR)}
                    </p>
                  ) : null}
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
    [
      authz.sessionGeneration,
      authz.status,
      authz.user?.tenant_id,
      authz.user?.user_id,
    ],
  );
  const navigate = useNavigate();
  // Locale changes update labels, not the persisted form's initial content.
  // Keeping this owner stable prevents the draft effect from resetting an
  // in-progress form when the translation function changes identity.
  const [defaults] = useState(() => buildNaturalLanguageDefaults(t));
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
  const {
    activeDraft,
    applyDraftChoices,
    conflict,
    conflictPending,
    discardDraft,
    dismissDraftConflict,
    hasUnsavedEdits,
    isSavingDraft,
    resetForm,
    saveFailed,
    setProblemFramingSelection,
  } = useComposerDraftPersistence({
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
  const selectedProfileIds =
    useWatch({
      control: form.control,
      name: "selectedLlmModels",
    }) ?? [];
  const nlRequest = useWatch({
    control: form.control,
    name: "nlRequest",
  });
  const acceptProblemFramingSelection = useCallback(
    (selection: ProblemFramingSelectionPointer) => {
      setProblemFramingSelection(selection);
    },
    [setProblemFramingSelection],
  );
  const framingResetKey = [
    nlDraftKey,
    scope?.tenantId ?? "unknown-tenant",
    scope?.userId ?? "unknown-user",
  ].join("|");
  const problemFraming = useProblemFraming({
    onSelectionAccepted: acceptProblemFramingSelection,
    resetKey: framingResetKey,
  });
  const savedProblemFramingSelection =
    activeDraft?.mode === "nl"
      ? (activeDraft.problemFramingSelection ?? null)
      : null;
  const replaySnapshot = useWatch({
    control: form.control,
    name: "nlDataSourceRef",
  });
  const replayProfile = useWatch({
    control: form.control,
    name: "nlDataSourceProfileSha256",
  });
  const hasOtherFraming = Boolean(
    problemFraming.readback ||
    problemFraming.isPending ||
    savedProblemFramingSelection,
  );
  const measured = useMeasuredReplay(
    fromRunId,
    {
      nlRequest: nlRequest ?? "",
      nlDataSourceRef: replaySnapshot ?? "",
      nlDataSourceProfileSha256: replayProfile ?? "",
    },
    hasOtherFraming,
  );
  const applyMeasured = () => {
    const saved = measured.choose();
    if (!saved) return;
    const options = { shouldDirty: true, shouldValidate: true };
    form.setValue("nlRequest", saved.framing.question, options);
    form.setValue("nlDataSourceRef", saved.snapshotId, options);
    form.setValue("nlDataSourceProfileSha256", saved.snapshotProfile, options);
  };
  const savedProblemFramingQuestion =
    activeDraft?.mode === "nl" && "nlRequest" in activeDraft.values
      ? activeDraft.values.nlRequest.trim()
      : null;
  const restoreProblemFramingKey = savedProblemFramingSelection
    ? JSON.stringify([
        framingResetKey,
        locale,
        savedProblemFramingSelection.caseId,
        savedProblemFramingSelection.revisionRef.artifact_id,
        savedProblemFramingSelection.revisionRef.manifest_profile_sha256,
        savedProblemFramingSelection.frameId,
        savedProblemFramingSelection.frameScopeRef,
      ])
    : null;
  const attemptedProblemFramingRestoreRef = useRef<string | null>(null);
  useEffect(() => {
    if (!savedProblemFramingSelection || !restoreProblemFramingKey) {
      attemptedProblemFramingRestoreRef.current = null;
      return;
    }
    if (
      problemFraming.acceptedSelection &&
      sameProblemFramingSelectionPointer(
        problemFraming.acceptedSelection,
        savedProblemFramingSelection,
      )
    ) {
      attemptedProblemFramingRestoreRef.current = restoreProblemFramingKey;
      return;
    }
    if (
      attemptedProblemFramingRestoreRef.current === restoreProblemFramingKey
    ) {
      return;
    }
    attemptedProblemFramingRestoreRef.current = restoreProblemFramingKey;
    void problemFraming.restore(savedProblemFramingSelection);
  }, [
    problemFraming.acceptedSelection,
    problemFraming.restore,
    restoreProblemFramingKey,
    savedProblemFramingSelection,
  ]);
  useEffect(() => {
    const currentQuestion = (nlRequest ?? "").trim();
    const referenceQuestion =
      problemFraming.question ?? savedProblemFramingQuestion;
    if (
      currentQuestion === referenceQuestion ||
      (referenceQuestion === null && !problemFraming.readback)
    ) {
      return;
    }
    if (savedProblemFramingSelection) {
      setProblemFramingSelection(null);
    }
    if (problemFraming.readback) {
      problemFraming.invalidateDraft(currentQuestion);
    }
  }, [
    nlRequest,
    problemFraming.invalidateDraft,
    problemFraming.question,
    problemFraming.readback,
    savedProblemFramingQuestion,
    savedProblemFramingSelection,
    setProblemFramingSelection,
  ]);
  const budgetScope = form.watch("runBudgetScope");
  const budgetInvalid = hasInvalidLimitedRunBudget(
    budgetScope,
    form.watch("runBudgetUsd"),
  );
  const experimentSelected = form.watch("boundedCandidateExperiment") ?? false;
  const experimentReady =
    budgetScope === "metered_paid_producers_and_bounded_candidate" &&
    !budgetInvalid;
  const { errors } = form.formState;
  const predictiveDetails = useRef<HTMLDetailsElement>(null);
  const modelInput = useRef<HTMLInputElement>(null);
  const snapshotIdError = errors.nlDataSourceRef?.message;
  const snapshotProfileError = errors.nlDataSourceProfileSha256?.message;
  const predictiveBundleInvalid = NL_PREDICTIVE_INPUTS.some(({ name }) =>
    Boolean(errors[name]),
  );
  const [llmModelInput, setLlmModelInput] = useState("");
  // A restored draft can retain recipients, never permission to compare them.
  const [compareProfiles, setCompareProfiles] = useState(false);
  const comparing = multimodelEnabled && compareProfiles;
  const selectedProfiles = useMemo(
    () => resolveLaunchProfiles(selectedProfileIds, llmProfiles, true) ?? [],
    [llmProfiles, selectedProfileIds],
  );
  const selectedProfile = selectedProfiles[0];
  const profileSelectionReady =
    !llmProfilesLoading &&
    !llmProfilesError &&
    selectedProfiles.length > 0 &&
    (comparing || selectedProfiles.length === 1);

  function focusInvalidField(name: keyof NaturalLanguageLaunchFormInputValues) {
    if (name === "selectedLlmModels") {
      modelInput.current?.focus();
      return;
    }
    if (
      NL_PREDICTIVE_INPUTS.some((field) => field.name === name) &&
      predictiveDetails.current
    ) {
      predictiveDetails.current.open = true;
    }
    form.setFocus(name);
  }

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

  function setSelection(next: string[]) {
    form.setValue("selectedLlmModels", next, {
      shouldDirty: true,
      shouldValidate: true,
    });
    form.clearErrors("selectedLlmModels");
  }

  function selectRecipient(profileId: string): boolean {
    const next =
      comparing && !selectedProfileIds.includes(profileId)
        ? [...selectedProfileIds, profileId]
        : comparing
          ? selectedProfileIds
          : [profileId];
    if (!resolveLaunchProfiles(next, llmProfiles, comparing)) {
      form.setError("selectedLlmModels", {
        type: "validate",
        message: comparing
          ? "pages.composer.comparisonInvalid"
          : "pages.composer.profileSelectionUnavailable",
      });
      return false;
    }
    setSelection(next);
    return true;
  }

  function toggleModel(profileId: string) {
    if (selectedProfileIds.includes(profileId)) {
      setSelection(selectedProfileIds.filter((id) => id !== profileId));
    } else {
      selectRecipient(profileId);
    }
  }

  function selectProfileById() {
    if (selectRecipient(llmModelInput.trim())) setLlmModelInput("");
  }

  const launchNaturalLanguage = (
    values: NaturalLanguageLaunchFormValues,
    requestedSelection?: ProblemFramingSelectionPointer,
    programChoice?: ProgramChoice,
  ) => {
    const recovered = launchNlMutation.recovery.data;
    if (
      programChoice &&
      (!launchRecoveryScope ||
        authz.sessionGeneration !== readAuthSessionGeneration() ||
        authz.decision.kind !== "verified" ||
        !authz.can("runs.launch") ||
        launchNlMutation.recovery.error ||
        (recovered?.attempt ?? recovered?.retryParent)?.job_id !==
          programChoice.parent_job_id ||
        conflict ||
        measured.requested ||
        launchNlMutation.isPending)
    )
      return;
    let body: ReturnType<typeof buildNaturalLanguageLaunchRequest>;
    try {
      body = buildNaturalLanguageLaunchRequest(values, {
        compareProfiles: comparing,
        locale,
        llmProfiles,
        preflightEnabled,
        autoMaterializationEnabled,
        maxParallelConstraint,
        maxIterationsConstraint,
      });
    } catch {
      form.setError("selectedLlmModels", {
        type: "validate",
        message: "pages.composer.profileSelectionUnavailable",
      });
      return;
    }
    const selection =
      requestedSelection ?? problemFraming.acceptedSelection ?? undefined;
    if (
      requestedSelection &&
      (!problemFraming.acceptedSelection ||
        !sameProblemFramingSelectionPointer(
          problemFraming.acceptedSelection,
          requestedSelection,
        ))
    ) {
      return;
    }
    const launchSelection =
      selection && problemFraming.question === values.nlRequest.trim()
        ? selection
        : undefined;
    const repeat = measured.selectedFor(values);
    if (measured.requested && (!repeat || selection)) return;
    const frame = repeat?.framing ?? launchSelection;
    const framed = frame ? bindProblemFramingSelection(body, frame) : body;
    const launchBody = programChoice
      ? {
          ...framed,
          context: { ...framed.context, program_review_choice: programChoice },
        }
      : repeat
        ? {
            ...framed,
            context: {
              ...framed.context,
              policy_capacity_candidate: {
                mode: "reopen_measured_v1",
                run_id: repeat.runId,
                handoff_ref: repeat.handoff,
              },
            },
          }
        : framed;
    launchNlMutation.mutate(launchBody, {
      onSuccess: (data) => {
        discardDraft();
        onLaunchCreated(data.run_id, data.status);
        navigate(
          `/runs/${data.run_id}/overview`,
          data.status === "accepted"
            ? {
                state: {
                  acceptedNlRun: {
                    jobId: data.job_id,
                    runId: data.run_id,
                    attemptId: data.pre_admission_attempt_id,
                  },
                },
              }
            : undefined,
        );
      },
    });
  };

  const submit = form.handleSubmit((values) => {
    launchNaturalLanguage(values);
  });

  const launchWithProblemFraming = (
    selection: ProblemFramingSelectionPointer,
  ) => {
    const acceptedSelection = problemFraming.acceptedSelection;
    if (
      !acceptedSelection ||
      !sameProblemFramingSelectionPointer(acceptedSelection, selection)
    ) {
      return;
    }
    void form.handleSubmit((values) => {
      launchNaturalLanguage(values, selection);
    })();
  };

  const answerProblemFraming: ProblemFramingProps["onAnswer"] = (
    unknownId,
    action,
    optionId,
  ) => {
    if (action !== "select") {
      setProblemFramingSelection(null);
    }
    void problemFraming.answer(unknownId, action, optionId);
  };

  const beginProblemFramingRevision = () => {
    setProblemFramingSelection(null);
    problemFraming.beginRevision();
  };

  const selectProblemFramingFrame = (frameId: string) => {
    if (frameId !== problemFraming.selectedFrameId) {
      setProblemFramingSelection(null);
    }
    problemFraming.selectFrame(frameId);
  };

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
                {isSavingDraft
                  ? t("pages.composer.draftSaving")
                  : hasUnsavedEdits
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
          conflict={conflict}
          conflictPending={conflictPending}
          onApply={applyDraftChoices}
          onDiscard={discardDraft}
          onDismiss={dismissDraftConflict}
          saveFailed={saveFailed}
        />
        <ControlPreAdmissionRecoveryNotice
          data={launchNlMutation.recovery.data ?? null}
          error={launchNlMutation.recovery.error}
          choiceDisabled={
            Boolean(conflict) ||
            launchNlMutation.isPending ||
            !form.formState.isValid ||
            !profileSelectionReady ||
            (experimentSelected && !experimentReady)
          }
          onChooseProgram={
            measured.requested
              ? undefined
              : (choice) => {
                  void form.handleSubmit((values) =>
                    launchNaturalLanguage(values, undefined, choice),
                  )();
                }
          }
        />
        {typeof launchNlMutation.error === "object" &&
        launchNlMutation.error !== null &&
        "code" in launchNlMutation.error &&
        launchNlMutation.error.code ===
          "control_program_choice_parent_mismatch" ? (
          <p role="alert">{t("common.admissionRecovery.program.mismatch")}</p>
        ) : null}

        <form
          className="space-y-5"
          data-testid="composer-nl-form"
          inert={conflict !== null}
          onSubmit={submit}
        >
          {measured.requested && (
            <section
              className="grid gap-3"
              aria-label={t("pages.composer.measuredReplay.title")}
            >
              <h3 className="font-semibold">
                {t("pages.composer.measuredReplay.title")}
              </h3>
              <p className="text-sm" role="status">
                {measured.loading
                  ? t("pages.composer.measuredReplay.loading")
                  : !measured.source || hasOtherFraming
                    ? t("pages.composer.measuredReplay.unavailable")
                    : measured.active
                      ? t("pages.composer.measuredReplay.selected")
                      : t("pages.composer.measuredReplay.review")}
              </p>
              {measured.source && !hasOtherFraming && (
                <>
                  <p className="text-sm break-words">
                    {measured.source.framing.question}
                  </p>
                  <p className="text-muted text-sm">
                    {t("pages.composer.measuredReplay.limit")}
                  </p>
                  {!measured.active && (
                    <div>
                      <Button
                        type="button"
                        size="sm"
                        variant="secondary"
                        data-testid="apply-measured-replay"
                        onClick={applyMeasured}
                      >
                        {t("pages.composer.measuredReplay.use")}
                      </Button>
                    </div>
                  )}
                </>
              )}
              <div>
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  onClick={() => navigate("/compose?mode=nl")}
                >
                  {t("pages.composer.measuredReplay.leave")}
                </Button>
              </div>
            </section>
          )}
          <ComposerValidationSummary
            fields={[
              [
                "nlRequest",
                t("pages.composer.nlBrief"),
                Boolean(errors.nlRequest),
              ],
              [
                "nlDataSourceRef",
                t("pages.composer.dataSourceBinding"),
                Boolean(errors.nlDataSourceRef),
              ],
              [
                "nlDataSourceProfileSha256",
                t("pages.composer.dataSource.profileSha256"),
                Boolean(errors.nlDataSourceProfileSha256),
              ],
              ...NL_PREDICTIVE_INPUTS.map(
                ({ name, label }) =>
                  [name, t(label), Boolean(errors[name])] as const,
              ),
              [
                "maxIterations",
                t("pages.composer.maxIterations"),
                Boolean(errors.maxIterations),
              ],
              [
                "maxParallelModels",
                t("pages.composer.maxParallelModels"),
                multimodelEnabled && Boolean(errors.maxParallelModels),
              ],
              ["runBudgetUsd", t("pages.composer.runBudgetUsd"), budgetInvalid],
              [
                "boundedCandidateExperiment",
                t("pages.composer.candidateExperiment.label"),
                experimentSelected && !experimentReady,
              ],
              [
                "selectedLlmModels",
                t("pages.composer.modelComparison"),
                Boolean(errors.selectedLlmModels),
              ],
            ]}
            onSelectField={focusInvalidField}
          />
          <AtlasFormSection
            eyebrow={t("pages.composer.steps.workflow")}
            glyph="counterfactual"
            title={t("pages.composer.nlBrief")}
            description={t("pages.composer.stepBodies.workflow")}
            tone="accent"
          >
            <div className="bg-surface rounded-[22px] border border-[rgba(23,25,29,0.06)] p-4">
              <Label htmlFor="composer-nl-brief" className="eyebrow">
                {t("pages.composer.nlBrief")}
              </Label>
              <Textarea
                id="composer-nl-brief"
                {...form.register("nlRequest")}
                data-testid="composer-nl-brief"
                {...fieldErrorAttributes(
                  "nl-brief-error",
                  Boolean(errors.nlRequest),
                )}
                rows={5}
                maxLength={10_000}
                placeholder={t("pages.composer.nlBriefPlaceholder")}
                className="mt-3"
              />
              <div className="text-muted mt-2 flex items-center justify-between gap-3 text-xs">
                <FieldError
                  id="nl-brief-error"
                  message={errors.nlRequest?.message}
                />
                <span>{(nlRequest ?? "").length}/10000</span>
              </div>
              <div className="mt-3 grid gap-3">
                <Button
                  type="button"
                  size="sm"
                  variant="secondary"
                  disabled={
                    problemFraming.isPending || !(nlRequest ?? "").trim()
                  }
                  onClick={() => void problemFraming.propose(nlRequest ?? "")}
                >
                  {t("clerk.framing.optIn")}
                </Button>
                {savedProblemFramingSelection &&
                problemFraming.status === "error" ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="secondary"
                    disabled={problemFraming.isPending}
                    onClick={() =>
                      void problemFraming.restore(savedProblemFramingSelection)
                    }
                  >
                    {t("clerk.framing.restoreExactQuestion")}
                  </Button>
                ) : null}
                <ProblemFraming
                  acceptedSelection={problemFraming.acceptedSelection}
                  canReplay={problemFraming.canReplay}
                  declined={problemFraming.declined}
                  draftQuestion={nlRequest ?? ""}
                  error={problemFraming.error}
                  isPending={problemFraming.isPending}
                  onAnswer={answerProblemFraming}
                  onBeginRevision={beginProblemFramingRevision}
                  onConfirmFrame={problemFraming.confirmFrame}
                  onLaunch={launchWithProblemFraming}
                  onResumeQuestion={(question) => {
                    if (question.trim() !== (nlRequest ?? "").trim()) {
                      setProblemFramingSelection(null);
                    }
                    form.setValue("nlRequest", question, {
                      shouldDirty: true,
                      shouldValidate: true,
                    });
                  }}
                  onReplay={() => void problemFraming.replayExact()}
                  onSelectFrame={selectProblemFramingFrame}
                  previousReadback={problemFraming.previousReadback}
                  profileAvailable={profileSelectionReady}
                  readback={problemFraming.readback}
                  selectedFrameId={problemFraming.selectedFrameId}
                  status={problemFraming.status}
                />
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
                  {...form.register("nlDataSourceRef", {
                    deps: NL_PREDICTIVE_VALIDATION_FIELDS,
                  })}
                  data-testid="composer-nl-data-snapshot"
                  {...fieldErrorAttributes(
                    "nl-snapshot-id-error",
                    Boolean(errors.nlDataSourceRef),
                  )}
                  placeholder={t("pages.composer.placeholders.dataSnapshot")}
                  className="atlas-input--mono mt-1"
                />
                <FieldError
                  id="nl-snapshot-id-error"
                  message={snapshotIdError ? t(snapshotIdError) : undefined}
                />
                <Label
                  htmlFor="composer-nl-snapshot-profile"
                  className="text-muted mt-4 block text-xs"
                >
                  {t("pages.composer.dataSource.profileSha256")}
                </Label>
                <Input
                  id="composer-nl-snapshot-profile"
                  {...form.register("nlDataSourceProfileSha256", {
                    deps: NL_PREDICTIVE_VALIDATION_FIELDS,
                  })}
                  data-testid="composer-nl-snapshot-profile"
                  {...fieldErrorAttributes(
                    "nl-snapshot-profile-error",
                    Boolean(errors.nlDataSourceProfileSha256),
                  )}
                  placeholder={t("pages.composer.placeholders.manifestProfile")}
                  className="atlas-input--mono mt-1"
                />
                <FieldError
                  id="nl-snapshot-profile-error"
                  message={
                    snapshotProfileError ? t(snapshotProfileError) : undefined
                  }
                />
                {predictiveBundleInvalid ? (
                  <FieldError
                    id="nl-predictive-validation-error"
                    message={t(
                      "pages.composer.predictiveInputs.bundleIncomplete",
                    )}
                  />
                ) : null}
                <details
                  ref={predictiveDetails}
                  className="border-subtle mt-4 rounded-xl border p-3"
                >
                  <summary className="cursor-pointer text-sm font-semibold">
                    {t("pages.composer.predictiveInputs.title")}
                  </summary>
                  <p className="text-muted mt-2 text-xs">
                    {t("pages.composer.predictiveInputs.description")}
                  </p>
                  <div className="mt-3 grid gap-3 md:grid-cols-2">
                    {NL_PREDICTIVE_INPUTS.map(
                      ({ name, label, testId, placeholder }) => (
                        <label key={name} className="space-y-1 text-xs">
                          <span>{t(label)}</span>
                          <Input
                            {...form.register(name, {
                              deps: NL_PREDICTIVE_VALIDATION_FIELDS,
                            })}
                            data-testid={testId}
                            className={
                              name === "valueDataUnitId"
                                ? undefined
                                : "atlas-input--mono"
                            }
                            placeholder={t(placeholder)}
                            {...fieldErrorAttributes(
                              "nl-predictive-validation-error",
                              Boolean(errors[name]),
                            )}
                          />
                        </label>
                      ),
                    )}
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
                  {...fieldErrorAttributes(
                    "nl-max-iterations-error",
                    Boolean(errors.maxIterations),
                  )}
                />
                <FieldError
                  id="nl-max-iterations-error"
                  message={errors.maxIterations?.message}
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
                  {...fieldErrorAttributes(
                    "nl-max-parallel-models-error",
                    Boolean(errors.maxParallelModels),
                  )}
                />
                <FieldError
                  id="nl-max-parallel-models-error"
                  message={errors.maxParallelModels?.message}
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
                  (measured.requested && !measured.active) ||
                  !form.formState.isValid ||
                  !profileSelectionReady ||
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
          comparisonAvailable={multimodelEnabled}
          comparing={comparing}
          onToggleComparison={() => {
            if (comparing && selectedProfileIds.length > 1) setSelection([]);
            setCompareProfiles(!comparing);
          }}
          fromRunId={fromRunId}
          selectedProfile={selectedProfile}
          selectProfileById={selectProfileById}
          formError={errors.selectedLlmModels?.message}
          inputRef={modelInput}
          llmModelInput={llmModelInput}
          llmProfiles={llmProfiles}
          llmProfilesError={llmProfilesError}
          llmProfilesLoading={llmProfilesLoading}
          onModelInputChange={setLlmModelInput}
          selectedProfileIds={selectedProfileIds}
          selectedProfiles={selectedProfiles}
          toggleModel={toggleModel}
        />
        <RecentLaunchesSection recentLaunches={recentLaunches} />
      </AtlasRail>
    </section>
  );
}
