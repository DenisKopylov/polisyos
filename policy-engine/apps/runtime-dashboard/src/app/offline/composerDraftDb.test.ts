import { COMPOSER_DRAFTS_STORE, openOfflineDb } from "@/app/offline/db";
import { updateComposerDraftRecord } from "@/app/offline/composerDraftDb";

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
