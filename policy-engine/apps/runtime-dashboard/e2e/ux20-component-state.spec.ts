import {
  expect,
  test,
  type BrowserContext,
  type Locator,
  type Page,
} from "@playwright/test";

import {
  installDashboardTestState,
  waitForDashboardSurface,
} from "./helpers/runtime-dashboard";

const UX20_MATRIX = {
  default: "Default Textarea and save-status state",
  focus: "Keyboard-visible Textarea focus state",
  active: "Active conflict choice and pressed action state",
  disabledWithReason: "Disabled conflict action with its explanation",
  error: "IndexedDB write failure with retained draft bytes",
  waiting: "Pending IndexedDB completion acknowledgement",
  longText: "Long conflicting values in the actual Composer surface",
} as const;

const LAUNCH_PATH = /^\/api\/v1\/control\/runs(?:\/nl)?$/u;
const DRAFT_STORE = "composer-drafts";

type ComposerDraftRow = {
  key: string;
  envelope: {
    family: string;
    slot: string;
    encodedPayload: { values: { nlRequest: string } };
  };
};

function observeLaunchRequests(context: BrowserContext) {
  const launchRequests: string[] = [];
  context.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (request.method() === "POST" && LAUNCH_PATH.test(path)) {
      launchRequests.push(path);
    }
  });
  return launchRequests;
}

async function expectDesktopSnapshot(locator: Locator, filename: string) {
  if (process.platform === "darwin") {
    await expect(locator).toHaveScreenshot(filename, {
      animations: "disabled",
    });
  }
}

async function openNaturalLanguageComposer(
  page: Page,
  theme: "dark" | "light",
) {
  await installDashboardTestState(page, { theme });
  await page.goto("/compose?mode=nl");
  await waitForDashboardSurface(page, "composer");
  const brief = page.getByTestId("composer-nl-brief");
  await expect(brief).toBeVisible();
  return brief;
}

async function readComposerDraft(page: Page): Promise<ComposerDraftRow | null> {
  const rows = (await page.evaluate(async (storeName) => {
    const database = await new Promise<IDBDatabase>((resolve, reject) => {
      const request = indexedDB.open("runtime-dashboard-offline");
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
    });
    try {
      return await new Promise<unknown[]>((resolve, reject) => {
        const request = database
          .transaction(storeName, "readonly")
          .objectStore(storeName)
          .getAll();
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error);
      });
    } finally {
      database.close();
    }
  }, DRAFT_STORE)) as ComposerDraftRow[];

  return (
    rows.find(
      ({ envelope }) =>
        envelope?.family === "composer-draft" && envelope.slot === "nl:new",
    ) ?? null
  );
}

async function expectDraftValue(page: Page, value: string) {
  await expect
    .poll(
      async () =>
        (await readComposerDraft(page))?.envelope.encodedPayload.values
          .nlRequest,
    )
    .toBe(value);
}

function briefRegion(brief: ReturnType<Page["getByTestId"]>) {
  return brief.locator("xpath=..");
}

async function tabUntilFocused(page: Page, target: Locator) {
  for (let tabCount = 0; tabCount < 24; tabCount += 1) {
    if (
      await target.evaluate((element) => document.activeElement === element)
    ) {
      return;
    }
    await page.keyboard.press("Tab");
  }
  throw new Error(
    "Keyboard navigation did not reach the expected Composer control.",
  );
}

async function installDelayedComposerWriteAck(page: Page, delayMs: number) {
  await page.evaluate(
    ({ delayMs, storeName }) => {
      const prototype = IDBTransaction.prototype;
      const nativeAdd = prototype.addEventListener;
      const nativeRemove = prototype.removeEventListener;
      type WriteListener = NonNullable<Parameters<typeof nativeAdd>[1]>;
      const wrappedListeners = new WeakMap<
        WriteListener,
        (_event: Event) => void
      >();
      Object.defineProperty(window, "__ux20PendingWriteAcks", {
        configurable: true,
        value: 0,
        writable: true,
      });

      prototype.addEventListener = function addEventListener(
        type,
        listener,
        options,
      ) {
        if (
          type !== "complete" ||
          listener === null ||
          this.mode !== "readwrite" ||
          !this.objectStoreNames.contains(storeName)
        ) {
          return nativeAdd.call(this, type, listener, options);
        }

        const transaction = this;
        const wrapped = (event: Event) => {
          const marker = window as Window & {
            __ux20PendingWriteAcks?: number;
          };
          marker.__ux20PendingWriteAcks =
            (marker.__ux20PendingWriteAcks ?? 0) + 1;
          window.setTimeout(() => {
            if (typeof listener === "function") {
              listener.call(transaction, event);
            } else {
              listener.handleEvent(event);
            }
            marker.__ux20PendingWriteAcks = Math.max(
              0,
              (marker.__ux20PendingWriteAcks ?? 1) - 1,
            );
          }, delayMs);
        };
        wrappedListeners.set(listener, wrapped);
        return nativeAdd.call(this, type, wrapped, options);
      };

      prototype.removeEventListener = function removeEventListener(
        type,
        listener,
        options,
      ) {
        if (listener === null) {
          return nativeRemove.call(this, type, listener, options);
        }
        const wrapped = wrappedListeners.get(listener);
        if (wrapped) {
          wrappedListeners.delete(listener);
        }
        return nativeRemove.call(this, type, wrapped ?? listener, options);
      };
    },
    { delayMs, storeName: DRAFT_STORE },
  );
}

async function abortNextComposerDraftWrite(page: Page) {
  await page.evaluate((storeName) => {
    const prototype = IDBObjectStore.prototype;
    const nativePut = prototype.put;
    let abortNext = true;
    prototype.put = function put(...args) {
      const request = nativePut.apply(this, args);
      if (
        abortNext &&
        this.transaction.mode === "readwrite" &&
        this.transaction.objectStoreNames.contains(storeName)
      ) {
        abortNext = false;
        this.transaction.abort();
      }
      return request;
    };
  }, DRAFT_STORE);
}

async function createConflict(
  firstPage: Page,
  secondPage: Page,
  theme: "dark" | "light",
  localValue: string,
  storedValue: string,
) {
  const firstBrief = await openNaturalLanguageComposer(firstPage, theme);
  await firstBrief.fill("Initial shared draft");
  await expect(
    firstPage.getByText("Draft saved on this device", { exact: true }),
  ).toBeVisible();

  const secondBrief = await openNaturalLanguageComposer(secondPage, theme);
  await expect(secondBrief).toHaveValue("Initial shared draft");

  await firstBrief.fill(storedValue);
  await expectDraftValue(firstPage, storedValue);
  await secondBrief.fill(localValue);

  const conflict = secondPage.getByTestId("composer-draft-conflict");
  const field = secondPage.getByTestId(
    "composer-draft-conflict-field-nlRequest",
  );
  await expect(conflict).toBeVisible();
  await expect(field).toContainText(localValue.slice(0, 64));
  await expect(field).toContainText(storedValue.slice(0, 64));
  return { conflict, field, firstBrief, second: secondPage, secondBrief };
}

test.describe("UX-20 actual Composer component state matrix", () => {
  test.beforeEach(({ browserName }, testInfo) => {
    test.skip(
      browserName !== "chromium" || testInfo.project.name === "mobile-chromium",
      "This bounded UX-20 matrix targets the maintained desktop Chromium profile.",
    );
  });

  test(`${UX20_MATRIX.default} and ${UX20_MATRIX.focus} in light and dark themes`, async ({
    context,
    page,
  }) => {
    const launchRequests = observeLaunchRequests(context);
    const brief = await openNaturalLanguageComposer(page, "light");
    const region = briefRegion(brief);
    await expect(brief).toHaveValue("");
    await expectDesktopSnapshot(region, "ux20-brief-default-light.png");
    const lightStatus = page.getByText("Defaults in sync", { exact: true });
    await expect(lightStatus).toBeVisible();
    await expectDesktopSnapshot(lightStatus, "ux20-status-default-light.png");

    await page.getByTestId("composer-mode-nl").click();
    await tabUntilFocused(page, brief);
    await expect(brief).toBeFocused();
    await expect
      .poll(() =>
        brief.evaluate((element) => element.matches(":focus-visible")),
      )
      .toBe(true);
    await expectDesktopSnapshot(region, "ux20-brief-focus-light.png");

    const darkPage = await context.newPage();
    const darkBrief = await openNaturalLanguageComposer(darkPage, "dark");
    const darkRegion = briefRegion(darkBrief);
    await expect(darkBrief).toHaveValue("");
    await expectDesktopSnapshot(darkRegion, "ux20-brief-default-dark.png");
    const darkStatus = darkPage.getByText("Defaults in sync", { exact: true });
    await expect(darkStatus).toBeVisible();
    await expectDesktopSnapshot(darkStatus, "ux20-status-default-dark.png");
    await darkPage.getByTestId("composer-mode-nl").click();
    await tabUntilFocused(darkPage, darkBrief);
    await expect(darkBrief).toBeFocused();
    await expect
      .poll(() =>
        darkBrief.evaluate((element) => element.matches(":focus-visible")),
      )
      .toBe(true);
    await expectDesktopSnapshot(darkRegion, "ux20-brief-focus-dark.png");

    expect(launchRequests).toEqual([]);
  });

  test(`${UX20_MATRIX.waiting} and ${UX20_MATRIX.error}`, async ({
    context,
    page,
  }) => {
    const launchRequests = observeLaunchRequests(context);
    const brief = await openNaturalLanguageComposer(page, "light");
    await installDelayedComposerWriteAck(page, 1_800);

    const waitingText =
      "A committed local draft whose write acknowledgement is delayed.";
    await brief.fill(waitingText);
    const saving = page.getByText("Saving draft…", { exact: true });
    await expect(saving).toBeVisible();
    await expect
      .poll(() =>
        page.evaluate(
          () =>
            (window as Window & { __ux20PendingWriteAcks?: number })
              .__ux20PendingWriteAcks ?? 0,
        ),
      )
      .toBeGreaterThan(0);
    await expectDraftValue(page, waitingText);
    await expectDesktopSnapshot(saving, "ux20-draft-waiting.png");
    await expect(
      page.getByText("Draft saved on this device", { exact: true }),
    ).toBeVisible({ timeout: 5_000 });

    const before = await readComposerDraft(page);
    expect(before?.envelope.encodedPayload.values.nlRequest).toBe(waitingText);
    await abortNextComposerDraftWrite(page);
    const unsavedText =
      "The current text stays available after IndexedDB abort.";
    await brief.fill(unsavedText);
    const failure = page.getByText(/^Draft save failed\./u);
    await expect(failure).toBeVisible();
    await expect(failure).toHaveAttribute("role", "status");
    await expect(failure).toContainText("Draft save failed.");
    await expect(brief).toHaveValue(unsavedText);
    await expect
      .poll(async () => await readComposerDraft(page))
      .toEqual(before);
    await expectDesktopSnapshot(failure, "ux20-draft-error.png");
    expect(launchRequests).toEqual([]);
  });

  for (const theme of ["light", "dark"] as const) {
    test(`${UX20_MATRIX.disabledWithReason} and ${UX20_MATRIX.active} in ${theme}`, async ({
      context,
      page,
    }) => {
      const launchRequests = observeLaunchRequests(context);
      const localValue = "Local conflict value";
      const storedValue = "Latest saved value";
      const { conflict, field, second, secondBrief } = await createConflict(
        page,
        await context.newPage(),
        theme,
        localValue,
        storedValue,
      );

      const apply = second.getByRole("button", {
        name: "Apply choices",
        exact: true,
      });
      await expect(
        second.getByText(
          "Choose a value for each field edited here and in the saved draft.",
        ),
      ).toBeVisible();
      await expect(apply).toBeDisabled();
      await expectDesktopSnapshot(
        conflict,
        `ux20-conflict-disabled-reason-${theme}.png`,
      );

      const keep = field.getByRole("radio", { name: /^Keep my edit/ });
      await expect(conflict.locator("h3")).toBeFocused();
      await second.keyboard.press("Tab");
      await expect(keep).toBeFocused();
      await expect
        .poll(() =>
          keep.evaluate((element) => element.matches(":focus-visible")),
        )
        .toBe(true);
      await second.keyboard.press("Space");
      await expect(keep).toBeChecked();
      await expect(apply).toBeEnabled();
      await expectDesktopSnapshot(
        conflict,
        `ux20-conflict-active-choice-${theme}.png`,
      );

      const box = await apply.boundingBox();
      if (!box) {
        throw new Error("The enabled Apply choices action has no visible box.");
      }
      await second.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
      await second.mouse.down();
      await expect
        .poll(() => apply.evaluate((element) => element.matches(":active")))
        .toBe(true);
      await expectDesktopSnapshot(
        apply,
        `ux20-conflict-active-pressed-${theme}.png`,
      );
      await second.mouse.up();

      await expect(conflict).toHaveCount(0);
      await expect(secondBrief).toHaveValue(localValue);
      await expectDraftValue(second, localValue);
      expect(launchRequests).toEqual([]);
    });
  }

  test(`${UX20_MATRIX.longText} remains durable and fits the actual field`, async ({
    context,
    page,
  }) => {
    const launchRequests = observeLaunchRequests(context);
    const localValue = `Local version: ${"L".repeat(1_500)}`;
    const storedValue = `Saved version: ${"S".repeat(1_500)}`;
    const { field, second, secondBrief } = await createConflict(
      page,
      await context.newPage(),
      "light",
      localValue,
      storedValue,
    );

    await expectDraftValue(page, storedValue);
    await expectDraftValue(second, storedValue);
    await expect(secondBrief).toHaveValue(localValue);

    const localValueNode = field.getByText(localValue, { exact: true });
    const storedValueNode = field.getByText(storedValue, { exact: true });
    await expect(localValueNode).toBeVisible();
    await expect(storedValueNode).toBeVisible();
    const valuesFit = await Promise.all(
      [localValueNode, storedValueNode].map((node) =>
        node.evaluate((element) => element.scrollWidth <= element.clientWidth),
      ),
    );
    expect(valuesFit).toEqual([true, true]);
    await expectDesktopSnapshot(field, "ux20-conflict-long-text-light.png");
    expect(launchRequests).toEqual([]);
  });
});
