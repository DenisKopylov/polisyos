import { z } from "zod";

import {
  createAuthorityLocalStateEnvelopeFamily,
  type AuthorityLocalScope,
} from "@/app/offline/authorityLocalState";
import {
  deleteComposerDraftRecord,
  loadComposerDraftRecord,
  saveComposerDraftRecord,
} from "@/app/offline/composerDraftDb";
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
};

type StoredComposerDraft = Readonly<{ envelope: unknown; key: string }>;
export type ComposerDraftLoadResult =
  | { status: "found"; draft: ComposerDraftRecord }
  | { status: "missing" }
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
  put: (record: StoredComposerDraft) => Promise<void>;
}>;

const COMPOSER_DRAFT_TTL_MS = 24 * 60 * 60 * 1_000;
const COMPOSER_DRAFT_FAMILY = "composer-draft" as const;

const workflowDraftValuesSchema = workflowLaunchDraftSchema;
const naturalLanguageDraftValuesSchema = naturalLanguageLaunchSchema
  .safeExtend({
    nlRequest: z.string(),
    selectedLlmModels: z.array(
      naturalLanguageLaunchSchema.shape.selectedLlmModels.element,
    ),
  })
  .strict();
const workflowDraftSchema = z
  .object({
    fromRunId: z.string().min(1).nullable(),
    key: z.string().min(1),
    mode: z.literal("workflow"),
    updatedAt: z.number().int().nonnegative(),
    values: workflowDraftValuesSchema,
  })
  .strict();
const naturalLanguageDraftSchema = z
  .object({
    fromRunId: z.string().min(1).nullable(),
    key: z.string().min(1),
    mode: z.literal("nl"),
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
    put: saveComposerDraftRecord,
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

  async function readStoredDraft(
    physicalKey: string,
    scope: AuthorityLocalScope,
    slot: string,
  ): Promise<ComposerDraftLoadResult> {
    let stored: unknown;
    try {
      stored = await database.get(physicalKey);
    } catch {
      return { status: "unavailable" };
    }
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
      if (
        current &&
        (current.key !== draftSnapshot.key ||
          current.mode !== draftSnapshot.mode ||
          current.fromRunId !== draftSnapshot.fromRunId)
      ) {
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
    mergeAndSave,
    save,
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

export function saveComposerDraft(
  scope: AuthorityLocalScope | null | undefined,
  draft: ComposerDraftRecord,
) {
  return composerDraftRepository.save(scope, draft);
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
