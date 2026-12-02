import { COMPOSER_DRAFTS_STORE, openOfflineDb } from "@/app/offline/db";

export async function loadComposerDraftRecord(key: string) {
  const database = await openOfflineDb();
  return await database.get(COMPOSER_DRAFTS_STORE, key);
}

/** Read draft records under one already-verified owner prefix. */
export async function loadComposerDraftRecordsForScope(prefix: string) {
  if (
    !prefix.startsWith("polisyos.authority-local-state.v1:composer-draft:") ||
    !prefix.endsWith(":")
  ) {
    throw new TypeError("A complete Composer draft owner prefix is required.");
  }
  const database = await openOfflineDb();
  try {
    const range = IDBKeyRange.bound(prefix, `${prefix}\uffff`);
    return await database.getAll(COMPOSER_DRAFTS_STORE, range);
  } finally {
    database.close();
  }
}

export async function saveComposerDraftRecord(draft: { key: string }) {
  const database = await openOfflineDb();
  await database.put(COMPOSER_DRAFTS_STORE, draft);
}

export type ComposerDraftStorageDecision<Result> = Readonly<{
  result: Result;
  nextEnvelope?: unknown;
}>;

/** Read and optionally replace one draft in a single IndexedDB transaction. */
export async function updateComposerDraftRecord<Result>(
  key: string,
  decide: (stored: unknown) => ComposerDraftStorageDecision<Result>,
): Promise<Result> {
  const database = await openOfflineDb();
  try {
    const transaction = database.transaction(
      COMPOSER_DRAFTS_STORE,
      "readwrite",
    );
    const apply = async () => {
      const decision = decide(await transaction.store.get(key));
      if ("nextEnvelope" in decision) {
        await transaction.store.put({ key, envelope: decision.nextEnvelope });
      }
      return decision.result;
    };
    const [result] = await Promise.all([apply(), transaction.done]);
    return result;
  } finally {
    database.close();
  }
}

export async function deleteComposerDraftRecord(key: string) {
  const database = await openOfflineDb();
  await database.delete(COMPOSER_DRAFTS_STORE, key);
}
