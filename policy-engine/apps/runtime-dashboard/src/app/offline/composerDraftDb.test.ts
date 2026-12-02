import { afterEach } from "vitest";

import { COMPOSER_DRAFTS_STORE, openOfflineDb } from "@/app/offline/db";
import {
  loadComposerDraftRecordsForScope,
  updateComposerDraftRecord,
} from "@/app/offline/composerDraftDb";

afterEach(() => vi.unstubAllGlobals());

vi.mock("@/app/offline/db", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/app/offline/db")>()),
  openOfflineDb: vi.fn(),
}));

function mockTransaction() {
  const current = { key: "draft", envelope: { saved: "A" } };
  const store = {
    get: vi.fn(async () => current),
    put: vi.fn(async () => "draft"),
  };
  let finish!: () => void;
  let abort!: (error: Error) => void;
  const done = new Promise<void>((resolve, reject) => {
    finish = resolve;
    abort = reject;
  });
  const database = {
    close: vi.fn(),
    transaction: vi.fn(() => ({ store, done })),
  };
  vi.mocked(openOfflineDb).mockResolvedValue(
    database as unknown as Awaited<ReturnType<typeof openOfflineDb>>,
  );
  return { abort, current, database, finish, store };
}

describe("updateComposerDraftRecord", () => {
  it("reads and writes within one transaction and waits for commit", async () => {
    const { current, database, finish, store } = mockTransaction();
    const published = vi.fn();
    const result = updateComposerDraftRecord("draft", (stored) => {
      expect(stored).toEqual(current);
      return { result: "saved", nextEnvelope: { saved: "B" } };
    });
    void result.then(published);

    await vi.waitFor(() => expect(store.put).toHaveBeenCalledTimes(1));
    expect(database.transaction).toHaveBeenCalledExactlyOnceWith(
      COMPOSER_DRAFTS_STORE,
      "readwrite",
    );
    expect(store.get).toHaveBeenCalledExactlyOnceWith("draft");
    expect(store.put).toHaveBeenCalledWith({
      key: "draft",
      envelope: { saved: "B" },
    });
    expect(published).not.toHaveBeenCalled();
    expect(database.close).not.toHaveBeenCalled();

    finish();
    await expect(result).resolves.toBe("saved");
    expect(published).toHaveBeenCalledWith("saved");
    expect(database.close).toHaveBeenCalledTimes(1);
  });

  it("leaves the object store untouched for a conflict", async () => {
    const { database, finish, store } = mockTransaction();
    const result = updateComposerDraftRecord("draft", () => ({
      result: "conflict",
    }));

    await vi.waitFor(() => expect(store.get).toHaveBeenCalledTimes(1));
    finish();
    await expect(result).resolves.toBe("conflict");
    expect(store.put).not.toHaveBeenCalled();
    expect(database.close).toHaveBeenCalledTimes(1);
  });

  it("propagates a failed commit after the individual put succeeds", async () => {
    const { abort, database, store } = mockTransaction();
    const result = updateComposerDraftRecord("draft", () => ({
      result: "saved",
      nextEnvelope: { saved: "B" },
    }));
    await vi.waitFor(() => expect(store.put).toHaveBeenCalledTimes(1));
    abort(new DOMException("Aborted", "AbortError"));
    await expect(result).rejects.toThrow("Aborted");
    expect(database.close).toHaveBeenCalledTimes(1);
  });
});

describe("loadComposerDraftRecordsForScope", () => {
  it("uses a bounded owner-prefix key range and closes the read database", async () => {
    const records = [{ key: "scoped-key", envelope: { version: 1 } }];
    const prefix =
      "polisyos.authority-local-state.v1:composer-draft:tenant-a:user-a:";
    const range = {
      lower: prefix,
      lowerOpen: false,
      upper: `${prefix}\uffff`,
      upperOpen: false,
    } as IDBKeyRange;
    const bound = vi.fn(() => range);
    vi.stubGlobal("IDBKeyRange", { bound });
    const database = {
      close: vi.fn(),
      getAll: vi.fn(
        async (
          _store: typeof COMPOSER_DRAFTS_STORE,
          _query?: IDBValidKey | IDBKeyRange,
        ) => records,
      ),
    };
    vi.mocked(openOfflineDb).mockResolvedValue(
      database as unknown as Awaited<ReturnType<typeof openOfflineDb>>,
    );
    await expect(loadComposerDraftRecordsForScope(prefix)).resolves.toEqual(
      records,
    );

    expect(bound).toHaveBeenCalledExactlyOnceWith(prefix, `${prefix}\uffff`);
    expect(database.getAll).toHaveBeenCalledTimes(1);
    expect(database.getAll.mock.calls[0]?.[0]).toBe(COMPOSER_DRAFTS_STORE);
    const usedRange = database.getAll.mock.calls[0]?.[1];
    expect(usedRange).toBe(range);
    expect(usedRange).toMatchObject({
      lower: prefix,
      lowerOpen: false,
      upper: `${prefix}\uffff`,
      upperOpen: false,
    });
    expect(database.close).toHaveBeenCalledTimes(1);
  });

  it("refuses an incomplete prefix before opening the database", async () => {
    vi.mocked(openOfflineDb).mockClear();

    await expect(loadComposerDraftRecordsForScope("")).rejects.toThrow(
      "A complete Composer draft owner prefix is required.",
    );
    expect(openOfflineDb).not.toHaveBeenCalled();
  });
});
