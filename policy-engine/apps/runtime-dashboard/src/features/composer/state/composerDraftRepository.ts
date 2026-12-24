import { z } from "zod";

import {
  createAuthorityLocalStateEnvelopeFamily,
  type AuthorityLocalScope,
} from "@/app/offline/authorityLocalState";
import {
  deleteComposerDraftRecord,
  loadComposerDraftRecord,
  loadComposerDraftRecordsForScope,
  saveComposerDraftRecord,
  updateComposerDraftRecord,
  type ComposerDraftStorageDecision,
} from "@/app/offline/composerDraftDb";
import type { ProblemFramingSelectionPointer } from "@/features/problemFraming";
import {
  naturalLanguageLaunchSchema,
  workflowLaunchDraftSchema,
  type NaturalLanguageLaunchFormInputValues,
  type NaturalLanguageLaunchFormValues,
  type WorkflowLaunchFormInputValues,
} from "@/features/composer/domain/forms";

export type ComposerDraftMode = "nl" | "workflow";
export type ComposerDraftValues =
  | NaturalLanguageLaunchFormInputValues
  | NaturalLanguageLaunchFormValues
  | WorkflowLaunchFormInputValues;
export type ComposerDraftRecord = {
  fromRunId: string | null;
  key: string;
  mode: ComposerDraftMode;
  updatedAt: number;
  values: ComposerDraftValues;
  problemFramingSelection?: ProblemFramingSelectionPointer | null;
};

type StoredComposerDraft = Readonly<{ envelope: unknown; key: string }>;
type ComposerDraftBaseline =
  | { status: "found"; draft: ComposerDraftRecord }
  | { status: "missing" };
export type ComposerDraftLoadResult =
  | ComposerDraftBaseline
  | { status: "unavailable" };
export type ComposerDraftListResult =
  | { status: "available"; drafts: readonly ComposerDraftRecord[] }
  | { status: "unavailable" };
type ComposerDraftFieldConflict = Readonly<{
  path: readonly (string | number)[];
  local: unknown;
  stored: unknown;
}>;
export type ComposerDraftSaveResult =
  | {
      status: "saved";
      current: Extract<ComposerDraftBaseline, { status: "found" }>;
    }
  | { status: "unchanged"; current: ComposerDraftBaseline }
  | {
      status: "conflict";
      reason: "fields";
      current: Extract<ComposerDraftBaseline, { status: "found" }>;
      conflicts: readonly ComposerDraftFieldConflict[];
      values: ComposerDraftValues;
    }
  | { status: "conflict"; reason: "removed"; current: { status: "missing" } }
  | { status: "unavailable" };
export type ComposerDraftValuePatch = Readonly<{
  path: string;
  value: unknown;
}>;
export type ComposerDraftValueMerge = Readonly<{
  patches: readonly ComposerDraftValuePatch[];
  values: ComposerDraftValues;
}>;

export type ComposerDraftDatabasePort = Readonly<{
  delete: (key: string) => Promise<void>;
  get: (key: string) => Promise<unknown>;
  listByPrefix?: (prefix: string) => Promise<readonly unknown[]>;
  put: (record: StoredComposerDraft) => Promise<void>;
  update?: <Result>(
    key: string,
    decide: (stored: unknown) => ComposerDraftStorageDecision<Result>,
  ) => Promise<Result>;
}>;

const COMPOSER_DRAFT_TTL_MS = 24 * 60 * 60 * 1_000;
const COMPOSER_DRAFT_FAMILY = "composer-draft" as const;

const workflowDraftValuesSchema = workflowLaunchDraftSchema;
const naturalLanguageDraftValuesSchema = z
  .object(naturalLanguageLaunchSchema.shape)
  .safeExtend({
    nlRequest: z.string(),
    selectedLlmModels: z.array(
      naturalLanguageLaunchSchema.shape.selectedLlmModels.element,
    ),
  })
  .strict();
const problemFramingSelectionSchema = z
  .object({
    caseId: z.string().min(1),
    frameId: z.string().min(1),
    frameScopeRef: z.string().regex(/^sha256:[0-9a-f]{64}$/u),
    revisionRef: z
      .object({
        artifact_id: z.string().min(1),
        kind: z.string().min(1),
        manifest_profile_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/u),
        media_type: z.string().min(1),
      })
      .strict(),
  })
  .strict();
const workflowDraftSchema = z
  .object({
    fromRunId: z.string().min(1).nullable(),
    key: z.string().min(1),
    mode: z.literal("workflow"),
    problemFramingSelection: problemFramingSelectionSchema
      .nullable()
      .optional(),
    updatedAt: z.number().int().nonnegative(),
    values: workflowDraftValuesSchema,
  })
  .strict();
const naturalLanguageDraftSchema = z
  .object({
    fromRunId: z.string().min(1).nullable(),
    key: z.string().min(1),
    mode: z.literal("nl"),
    problemFramingSelection: problemFramingSelectionSchema
      .nullable()
      .optional(),
    updatedAt: z.number().int().nonnegative(),
    values: naturalLanguageDraftValuesSchema,
  })
  .strict();
const composerDraftSchema = z.discriminatedUnion("mode", [
  workflowDraftSchema,
  naturalLanguageDraftSchema,
]);
const storedComposerDraftSchema = z
  .object({ envelope: z.unknown(), key: z.string().min(1) })
  .strict();

function parseComposerDraft(value: unknown): ComposerDraftRecord | null {
  const parsed = composerDraftSchema.safeParse(value);
  if (!parsed.success) {
    return null;
  }
  const draft = parsed.data as ComposerDraftRecord;
  return draft.key === buildComposerDraftKey(draft.mode, draft.fromRunId)
    ? draft
    : null;
}

function sameDraftSlot(left: ComposerDraftRecord, right: ComposerDraftRecord) {
  return (
    left.key === right.key &&
    left.mode === right.mode &&
    left.fromRunId === right.fromRunId
  );
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function cloneDraftValue<Value>(value: Value): Value {
  if (Array.isArray(value)) {
    return value.map((item) => cloneDraftValue(item)) as Value;
  }
  if (isRecord(value)) {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [key, cloneDraftValue(item)]),
    ) as Value;
  }
  return value;
}

function valuesEqual(left: unknown, right: unknown): boolean {
  if (Object.is(left, right)) {
    return true;
  }
  if (Array.isArray(left) && Array.isArray(right)) {
    return (
      left.length === right.length &&
      left.every((value, index) => valuesEqual(value, right[index]))
    );
  }
  if (isRecord(left) && isRecord(right)) {
    const leftKeys = Object.keys(left).sort();
    const rightKeys = Object.keys(right).sort();
    return (
      leftKeys.length === rightKeys.length &&
      leftKeys.every(
        (key, index) =>
          key === rightKeys[index] && valuesEqual(left[key], right[key]),
      )
    );
  }
  return false;
}

function uniqueKindIndexes(
  values: readonly unknown[],
): Map<string, number> | null {
  const indexes = new Map<string, number>();
  for (const [index, value] of values.entries()) {
    if (!isRecord(value) || typeof value.kind !== "string") {
      return null;
    }
    if (indexes.has(value.kind)) {
      return null;
    }
    indexes.set(value.kind, index);
  }
  return indexes;
}

function byOutputKind(rows: readonly unknown[]) {
  const indexes = uniqueKindIndexes(rows);
  if (!indexes || indexes.has("")) {
    return null;
  }
  return new Map(Array.from(indexes, ([kind, index]) => [kind, rows[index]]));
}

function mergeDraftOutputRows(
  base: readonly unknown[],
  local: readonly unknown[],
  stored: readonly unknown[],
  path: readonly (string | number)[],
  conflicts: ComposerDraftFieldConflict[],
): unknown[] | null {
  const baseRows = byOutputKind(base);
  const localRows = byOutputKind(local);
  const storedRows = byOutputKind(stored);
  if (!baseRows || !localRows || !storedRows) {
    return null;
  }
  const baseOrder = [...baseRows.keys()];
  if (
    baseRows.size !== localRows.size ||
    baseRows.size !== storedRows.size ||
    baseOrder.some((kind) => !localRows.has(kind) || !storedRows.has(kind))
  ) {
    return null;
  }

  const localOrder = [...localRows.keys()];
  const storedOrder = [...storedRows.keys()];
  const order = valuesEqual(localOrder, baseOrder)
    ? storedOrder
    : valuesEqual(storedOrder, baseOrder) ||
        valuesEqual(localOrder, storedOrder)
      ? localOrder
      : null;
  return (
    order?.map((kind, index) =>
      mergeConcurrentDraftValue(
        baseRows.get(kind),
        localRows.get(kind),
        storedRows.get(kind),
        [...path, index],
        conflicts,
      ),
    ) ?? null
  );
}

function mergeConcurrentDraftValue(
  base: unknown,
  local: unknown,
  stored: unknown,
  path: readonly (string | number)[],
  conflicts: ComposerDraftFieldConflict[],
): unknown {
  if (valuesEqual(local, base)) {
    return cloneDraftValue(stored);
  }
  if (valuesEqual(stored, base) || valuesEqual(local, stored)) {
    return cloneDraftValue(local);
  }
  if (isRecord(base) && isRecord(local) && isRecord(stored)) {
    const keys = [
      ...new Set([
        ...Object.keys(base),
        ...Object.keys(local),
        ...Object.keys(stored),
      ]),
    ].sort();
    return Object.fromEntries(
      keys.map((key) => [
        key,
        mergeConcurrentDraftValue(
          base[key],
          local[key],
          stored[key],
          [...path, key],
          conflicts,
        ),
      ]),
    );
  }
  if (
    path.length === 1 &&
    path[0] === "expectedOutputs" &&
    Array.isArray(base) &&
    Array.isArray(local) &&
    Array.isArray(stored)
  ) {
    const rows = mergeDraftOutputRows(base, local, stored, path, conflicts);
    if (rows) {
      return rows;
    }
  }

  conflicts.push({
    path,
    local: cloneDraftValue(local),
    stored: cloneDraftValue(stored),
  });
  return cloneDraftValue(stored);
}

/** Rebase editable values over an observed draft while retaining disputed paths. */
export function reconcileComposerDraftValues(
  base: ComposerDraftValues,
  local: ComposerDraftValues,
  stored: ComposerDraftValues,
): {
  values: ComposerDraftValues;
  conflicts: readonly ComposerDraftFieldConflict[];
} {
  const conflicts: ComposerDraftFieldConflict[] = [];
  const values = mergeConcurrentDraftValue(base, local, stored, [], conflicts);
  return { values: values as ComposerDraftValues, conflicts };
}

function isScalarArray(values: readonly unknown[]): boolean {
  return values.every((value) => value === null || typeof value !== "object");
}

function mergeDirtyDraftValue(
  base: unknown,
  defaults: unknown,
  current: unknown,
  dirtyMask: unknown,
  path: string,
): { patches: ComposerDraftValuePatch[]; value: unknown } {
  if (!hasDirtyMask(dirtyMask)) {
    return { patches: [], value: cloneDraftValue(base) };
  }
  if (
    Array.isArray(base) ||
    Array.isArray(defaults) ||
    Array.isArray(current)
  ) {
    if (
      !Array.isArray(base) ||
      !Array.isArray(defaults) ||
      !Array.isArray(current)
    ) {
      return { patches: [], value: cloneDraftValue(base) };
    }
    if (
      isScalarArray(base) &&
      isScalarArray(defaults) &&
      isScalarArray(current)
    ) {
      return {
        patches: path ? [{ path, value: cloneDraftValue(current) }] : [],
        value: cloneDraftValue(current),
      };
    }
    if (valuesEqual(base, defaults)) {
      return {
        patches: path ? [{ path, value: cloneDraftValue(current) }] : [],
        value: cloneDraftValue(current),
      };
    }
    if (
      dirtyMask === true ||
      base.length !== defaults.length ||
      current.length !== defaults.length
    ) {
      return { patches: [], value: cloneDraftValue(base) };
    }
    const baseKindIndexes = uniqueKindIndexes(base);
    const defaultKindIndexes = uniqueKindIndexes(defaults);
    const currentKindIndexes = uniqueKindIndexes(current);
    const kindsMatch =
      baseKindIndexes !== null &&
      defaultKindIndexes !== null &&
      currentKindIndexes !== null &&
      baseKindIndexes.size === defaultKindIndexes.size &&
      defaultKindIndexes.size === currentKindIndexes.size &&
      Array.from(baseKindIndexes.keys()).every(
        (kind) => defaultKindIndexes.has(kind) && currentKindIndexes.has(kind),
      );
    if (!kindsMatch && !valuesEqual(base, defaults)) {
      return { patches: [], value: cloneDraftValue(base) };
    }
    const mask = Array.isArray(dirtyMask) ? dirtyMask : [];
    const patches: ComposerDraftValuePatch[] = [];
    const value = base.map((baseValue, baseIndex) => {
      const kind = baseKindIndexes
        ? Array.from(baseKindIndexes.keys())[baseIndex]
        : null;
      const defaultIndex =
        kind !== null && kindsMatch ? defaultKindIndexes?.get(kind) : baseIndex;
      const currentIndex =
        kind !== null && kindsMatch ? currentKindIndexes?.get(kind) : baseIndex;
      if (defaultIndex === undefined || currentIndex === undefined) {
        return cloneDraftValue(baseValue);
      }
      const merged = mergeDirtyDraftValue(
        baseValue,
        defaults[defaultIndex],
        current[currentIndex],
        mask[currentIndex],
        path ? `${path}.${baseIndex}` : String(baseIndex),
      );
      patches.push(...merged.patches);
      return merged.value;
    });
    return { patches, value };
  }
  if (dirtyMask === true) {
    const value = cloneDraftValue(current);
    return {
      patches: path ? [{ path, value: cloneDraftValue(value) }] : [],
      value,
    };
  }
  if (isRecord(dirtyMask)) {
    const merged = isRecord(base) ? cloneDraftValue(base) : {};
    const defaultRecord = isRecord(defaults) ? defaults : {};
    const currentRecord = isRecord(current) ? current : {};
    const patches: ComposerDraftValuePatch[] = [];
    for (const [key, mask] of Object.entries(dirtyMask)) {
      const child = mergeDirtyDraftValue(
        merged[key],
        defaultRecord[key],
        currentRecord[key],
        mask,
        path ? `${path}.${key}` : key,
      );
      merged[key] = child.value;
      patches.push(...child.patches);
    }
    return { patches, value: merged };
  }
  return { patches: [], value: cloneDraftValue(base) };
}

function hasDirtyMask(mask: unknown): boolean {
  if (mask === true) {
    return true;
  }
  if (Array.isArray(mask)) {
    return mask.some(hasDirtyMask);
  }
  return isRecord(mask) && Object.values(mask).some(hasDirtyMask);
}

export function mergeComposerDraftValues(
  base: ComposerDraftValues,
  defaults: ComposerDraftValues,
  current: ComposerDraftValues,
  dirtyFields: unknown,
): ComposerDraftValueMerge {
  const result = mergeDirtyDraftValue(base, defaults, current, dirtyFields, "");
  return {
    patches: result.patches,
    values: result.value as ComposerDraftValues,
  };
}

function composerDraftCodec() {
  return {
    decode(value: unknown): ComposerDraftRecord | null {
      return parseComposerDraft(value);
    },
    encode(value: ComposerDraftRecord): unknown {
      return parseComposerDraft(value);
    },
  };
}

/** Builds the logical composer draft slot used inside the scoped physical key. */
export function buildComposerDraftKey(
  mode: ComposerDraftMode,
  fromRunId: string | null,
) {
  return `${mode}:${fromRunId ?? "new"}`;
}

/**
 * Creates the async IndexedDB adapter for the canonical local-state envelope.
 * The database port owns I/O only; the shared owner owns scope, keys, TTL,
 * clock, version, and codec validation.
 */
export function createComposerDraftRepository(config?: {
  clock?: () => Date;
  database?: ComposerDraftDatabasePort;
}) {
  const database: ComposerDraftDatabasePort = config?.database ?? {
    delete: deleteComposerDraftRecord,
    get: loadComposerDraftRecord,
    listByPrefix: loadComposerDraftRecordsForScope,
    put: saveComposerDraftRecord,
    update: updateComposerDraftRecord,
  };
  const clock = config?.clock ?? (() => new Date());
  const owner = createAuthorityLocalStateEnvelopeFamily({
    clock,
    codec: composerDraftCodec(),
    family: COMPOSER_DRAFT_FAMILY,
    ttlMs: COMPOSER_DRAFT_TTL_MS,
    version: 1,
  });
  const operationTails = new Map<string, Promise<void>>();
  const observedDrafts = new WeakMap<
    ComposerDraftBaseline,
    Readonly<{ physicalKey: string; stored: unknown }>
  >();

  function sequenceDatabaseOperation<T>(
    physicalKey: string,
    operation: () => Promise<T>,
  ): Promise<T> {
    const prior = operationTails.get(physicalKey) ?? Promise.resolve();
    const result = prior.catch(() => undefined).then(operation);
    const settled = result.then(
      () => undefined,
      () => undefined,
    );
    operationTails.set(physicalKey, settled);
    void settled.then(() => {
      if (operationTails.get(physicalKey) === settled) {
        operationTails.delete(physicalKey);
      }
    });
    return result;
  }

  function decodeStoredDraft(
    stored: unknown,
    physicalKey: string,
    scope: AuthorityLocalScope,
    slot: string,
  ): ComposerDraftLoadResult {
    if (stored === undefined) {
      return { status: "missing" };
    }
    const record = storedComposerDraftSchema.safeParse(stored);
    if (!record.success || record.data.key !== physicalKey) {
      return { status: "unavailable" };
    }
    try {
      const draft = owner.decode({
        envelope: record.data.envelope,
        fallback: null,
        scope,
        slot,
      });
      return draft?.key === slot
        ? { status: "found", draft }
        : { status: "unavailable" };
    } catch {
      return { status: "unavailable" };
    }
  }

  function rememberDraft<Observed extends ComposerDraftLoadResult>(
    observed: Observed,
    physicalKey: string,
    stored: unknown,
  ): Observed {
    if (observed.status !== "unavailable") {
      observedDrafts.set(observed, {
        physicalKey,
        stored: cloneDraftValue(stored),
      });
    }
    return observed;
  }

  async function readStoredDraft(
    physicalKey: string,
    scope: AuthorityLocalScope,
    slot: string,
  ): Promise<ComposerDraftLoadResult> {
    try {
      const stored = await database.get(physicalKey);
      return rememberDraft(
        decodeStoredDraft(stored, physicalKey, scope, slot),
        physicalKey,
        stored,
      );
    } catch {
      return { status: "unavailable" };
    }
  }

  async function loadResult(
    scope: AuthorityLocalScope | null | undefined,
    key: string,
  ): Promise<ComposerDraftLoadResult> {
    const physicalKey = owner.key({ scope, slot: key });
    if (!physicalKey || !scope) {
      return { status: "unavailable" };
    }
    return sequenceDatabaseOperation(physicalKey, () =>
      readStoredDraft(physicalKey, scope, key),
    );
  }

  async function load(
    scope: AuthorityLocalScope | null | undefined,
    key: string,
  ): Promise<ComposerDraftRecord | null> {
    const result = await loadResult(scope, key);
    return result.status === "found" ? result.draft : null;
  }

  async function list(
    scope: AuthorityLocalScope | null | undefined,
  ): Promise<ComposerDraftListResult> {
    const prefix = owner.keyPrefix({ scope });
    const listByPrefix = database.listByPrefix;
    if (!prefix || !scope || !listByPrefix) {
      return { status: "unavailable" };
    }

    try {
      const records = await listByPrefix(prefix);
      const drafts: ComposerDraftRecord[] = [];
      for (const candidate of records) {
        const stored = storedComposerDraftSchema.safeParse(candidate);
        if (!stored.success || !stored.data.key.startsWith(prefix)) {
          continue;
        }

        let slot: string;
        try {
          slot = decodeURIComponent(stored.data.key.slice(prefix.length));
        } catch {
          continue;
        }
        if (!slot || owner.key({ scope, slot }) !== stored.data.key) {
          continue;
        }

        const decoded = decodeStoredDraft(
          candidate,
          stored.data.key,
          scope,
          slot,
        );
        if (decoded.status === "found") {
          drafts.push(decoded.draft);
        }
      }
      drafts.sort(
        (left, right) =>
          right.updatedAt - left.updatedAt || left.key.localeCompare(right.key),
      );
      return { status: "available", drafts: Object.freeze(drafts) };
    } catch {
      return { status: "unavailable" };
    }
  }

  async function save(
    scope: AuthorityLocalScope | null | undefined,
    draft: ComposerDraftRecord,
  ): Promise<boolean> {
    let issued: ReturnType<typeof owner.encode>;
    try {
      issued = owner.encode({ scope, slot: draft.key, value: draft });
    } catch {
      return false;
    }
    if (!issued) {
      return false;
    }
    try {
      await sequenceDatabaseOperation(issued.key, () =>
        database.put({ envelope: issued.envelope, key: issued.key }),
      );
      return true;
    } catch {
      return false;
    }
  }

  /**
   * Commit edits based on a result from this repository's load or save.
   *
   * A conflict returns the latest observed baseline and the editable values
   * with nonconflicting changes applied. The caller can resolve the disputed
   * paths and submit against that baseline, which will be checked again.
   */
  async function saveChanges(
    scope: AuthorityLocalScope | null | undefined,
    baseline: ComposerDraftLoadResult,
    draft: ComposerDraftRecord,
    initialValues: ComposerDraftValues,
  ): Promise<ComposerDraftSaveResult> {
    try {
      const physicalKey = owner.key({ scope, slot: draft.key });
      const observed =
        baseline.status !== "unavailable" ? observedDrafts.get(baseline) : null;
      const update = database.update;
      if (
        !physicalKey ||
        !scope ||
        !update ||
        observed?.physicalKey !== physicalKey
      ) {
        return { status: "unavailable" };
      }

      const boundScope = { ...scope };
      const local = parseComposerDraft(draft);
      const observedStored = observed.stored;
      const base = decodeStoredDraft(
        observedStored,
        physicalKey,
        boundScope,
        draft.key,
      );
      if (!local || base.status === "unavailable") {
        return { status: "unavailable" };
      }
      const baseDraft =
        base.status === "found"
          ? base.draft
          : parseComposerDraft({ ...draft, values: initialValues });
      if (!baseDraft || !sameDraftSlot(local, baseDraft)) {
        return { status: "unavailable" };
      }

      return await sequenceDatabaseOperation(physicalKey, () =>
        update<ComposerDraftSaveResult>(physicalKey, (stored) => {
          const current = decodeStoredDraft(
            stored,
            physicalKey,
            boundScope,
            local.key,
          );
          if (
            current.status === "unavailable" ||
            (current.status === "found" && !sameDraftSlot(local, current.draft))
          ) {
            return { result: { status: "unavailable" } };
          }
          rememberDraft(current, physicalKey, stored);
          if (current.status === "missing" && base.status === "found") {
            return {
              result: { status: "conflict", reason: "removed", current },
            };
          }

          const conflicts: ComposerDraftFieldConflict[] = [];
          const storedValues =
            current.status === "found"
              ? current.draft.values
              : baseDraft.values;
          const baseSelection = baseDraft.problemFramingSelection ?? null;
          const localSelection = local.problemFramingSelection ?? null;
          const storedSelection =
            current.status === "found"
              ? (current.draft.problemFramingSelection ?? null)
              : baseSelection;
          const localSelectionChanged = !valuesEqual(
            baseSelection,
            localSelection,
          );
          const storedSelectionChanged = !valuesEqual(
            baseSelection,
            storedSelection,
          );
          if (
            localSelectionChanged &&
            storedSelectionChanged &&
            !valuesEqual(localSelection, storedSelection)
          ) {
            return { result: { status: "unavailable" } };
          }
          const mergedSelection = localSelectionChanged
            ? localSelection
            : storedSelection;
          const merged = valuesEqual(observedStored, stored)
            ? local.values
            : mergeConcurrentDraftValue(
                baseDraft.values,
                local.values,
                storedValues,
                [],
                conflicts,
              );
          if (conflicts.length > 0 && current.status === "found") {
            return {
              result: {
                status: "conflict",
                reason: "fields",
                current,
                conflicts,
                values: merged as ComposerDraftValues,
              },
            };
          }
          if (
            valuesEqual(storedValues, merged) &&
            valuesEqual(storedSelection, mergedSelection)
          ) {
            return { result: { status: "unchanged", current } };
          }

          const next = parseComposerDraft({
            ...local,
            updatedAt: clock().getTime(),
            values: merged,
            problemFramingSelection: mergedSelection,
          });
          const issued =
            next &&
            owner.encode({ scope: boundScope, slot: local.key, value: next });
          if (!next || !issued || issued.key !== physicalKey) {
            return { result: { status: "unavailable" } };
          }
          const saved = rememberDraft(
            { status: "found", draft: next } as const,
            physicalKey,
            issued,
          );
          return {
            result: { status: "saved", current: saved },
            nextEnvelope: issued.envelope,
          };
        }),
      );
    } catch {
      return { status: "unavailable" };
    }
  }

  async function mergeAndSave(
    scope: AuthorityLocalScope | null | undefined,
    draft: ComposerDraftRecord,
    currentValues: ComposerDraftValues,
    dirtyFields: unknown,
  ): Promise<boolean> {
    const physicalKey = owner.key({ scope, slot: draft.key });
    if (!physicalKey || !scope) {
      return false;
    }
    const draftSnapshot = cloneDraftValue(draft);
    const currentSnapshot = cloneDraftValue(currentValues);
    const dirtySnapshot = cloneDraftValue(dirtyFields);
    return sequenceDatabaseOperation(physicalKey, async () => {
      const stored = await readStoredDraft(physicalKey, scope, draft.key);
      if (stored.status === "unavailable") {
        return false;
      }
      const current = stored.status === "found" ? stored.draft : null;
      if (current && !sameDraftSlot(current, draftSnapshot)) {
        return false;
      }
      const draftSelection = draftSnapshot.problemFramingSelection ?? null;
      const currentSelection = current?.problemFramingSelection ?? null;
      if (current && !valuesEqual(draftSelection, currentSelection)) {
        return false;
      }
      const merge = mergeComposerDraftValues(
        current?.values ?? draftSnapshot.values,
        draftSnapshot.values,
        currentSnapshot,
        dirtySnapshot,
      );
      if (merge.patches.length === 0) {
        return false;
      }
      let issued: ReturnType<typeof owner.encode>;
      try {
        issued = owner.encode({
          scope,
          slot: draftSnapshot.key,
          value: {
            ...draftSnapshot,
            updatedAt: clock().getTime(),
            values: merge.values,
          },
        });
      } catch {
        return false;
      }
      if (!issued) {
        return false;
      }
      try {
        await database.put({ envelope: issued.envelope, key: issued.key });
        return true;
      } catch {
        return false;
      }
    });
  }

  async function remove(
    scope: AuthorityLocalScope | null | undefined,
    key: string,
  ): Promise<boolean> {
    const physicalKey = owner.key({ scope, slot: key });
    if (!physicalKey) {
      return false;
    }
    try {
      await sequenceDatabaseOperation(physicalKey, () =>
        database.delete(physicalKey),
      );
      return true;
    } catch {
      return false;
    }
  }

  return Object.freeze({
    delete: remove,
    load,
    loadResult,
    list,
    mergeAndSave,
    save,
    saveChanges,
  });
}

const composerDraftRepository = createComposerDraftRepository();

export function loadComposerDraft(
  scope: AuthorityLocalScope | null | undefined,
  key: string,
) {
  return composerDraftRepository.load(scope, key);
}

export function loadComposerDraftResult(
  scope: AuthorityLocalScope | null | undefined,
  key: string,
) {
  return composerDraftRepository.loadResult(scope, key);
}

/** Lists only valid, unexpired drafts for the supplied verified identity. */
export function listComposerDrafts(
  scope: AuthorityLocalScope | null | undefined,
) {
  return composerDraftRepository.list(scope);
}

export function saveComposerDraft(
  scope: AuthorityLocalScope | null | undefined,
  draft: ComposerDraftRecord,
) {
  return composerDraftRepository.save(scope, draft);
}

/** Commit one tab's edits against a scoped load or save observation. */
export function saveComposerDraftChanges(
  scope: AuthorityLocalScope | null | undefined,
  baseline: ComposerDraftLoadResult,
  draft: ComposerDraftRecord,
  initialValues: ComposerDraftValues,
) {
  return composerDraftRepository.saveChanges(
    scope,
    baseline,
    draft,
    initialValues,
  );
}

export function mergeAndSaveComposerDraft(
  scope: AuthorityLocalScope | null | undefined,
  draft: ComposerDraftRecord,
  currentValues: ComposerDraftValues,
  dirtyFields: unknown,
) {
  return composerDraftRepository.mergeAndSave(
    scope,
    draft,
    currentValues,
    dirtyFields,
  );
}

export function deleteComposerDraft(
  scope: AuthorityLocalScope | null | undefined,
  key: string,
) {
  return composerDraftRepository.delete(scope, key);
}
