import {expect, test} from "@playwright/test";

const backendUrl = process.env.REAL_HA_BACKEND_URL;
const controlUrl = process.env.REAL_HA_CONTROL_URL;
const seed = process.env.STRESS_SEED || "0";
test.skip(!backendUrl || !controlUrl, "requires the scheduled/manual genuine HA WebSocket bridge");

const fixture = route => `/tests_browser/real-ha-fixture.html?route=${encodeURIComponent(route)}&backend=${encodeURIComponent(backendUrl)}`;
const panel = page => page.locator("extended-openai-management-panel");
const title = page => panel(page).locator('[data-config="__title"]');
const save = page => panel(page).getByRole("button", {name: "Save changes", exact: true});
const unsaved = page => panel(page).getByText("Unsaved changes", {exact: true});
const toast = page => panel(page).locator("#toast");

const saveOutcomes = page => page.evaluate(() => window.browserHarness.calls.flatMap((call, index) =>
  call.section === "configuration" && call.action === "save"
    ? [window.browserHarness.outcomes[index]?.success] : []));

async function retrySave(page, draft, {mustRefresh = false} = {}) {
  const failures = await saveOutcomes(page);
  expect(failures.length).toBeGreaterThan(0);
  expect(failures.every(success => success === false)).toBe(true);
  const action = panel(page).locator("#save-config");
  await expect(action).toHaveText(mustRefresh ? "Refresh settings" : /^(Refresh settings|Save changes)$/);
  await action.click();
  await expect.poll(async () => {
    if (!await unsaved(page).isVisible()) return "saved";
    return (await toast(page).textContent()).includes("Configuration refreshed") ? "refreshed" : "waiting";
  }).toMatch(mustRefresh ? /^refreshed$/ : /^(refreshed|saved)$/);
  if (await unsaved(page).isVisible()) {
    await expect(title(page)).toHaveValue(draft);
    expect(await saveOutcomes(page)).toEqual(failures);
    await save(page).click();
  }
  await expect(unsaved(page)).toHaveCount(0);
  expect(await saveOutcomes(page)).toEqual([...failures, true]);
}

async function control(page, identity = "owner", delay_ms = 0) {
  const response = await page.evaluate(async ({url, identity, delay_ms}) => fetch(url, {
    method: "POST", body: JSON.stringify({identity, delay_ms}),
  }).then(result => result.json()), {url: controlUrl, identity, delay_ms});
  expect(response.identity).toBe(identity);
}

test("dropped save keeps its draft and the authoritative HA state", async ({page}) => {
  await page.goto(fixture("assistant/basics"));
  await expect(title(page)).toBeVisible();
  const original = await title(page).inputValue();
  const draft = `Dropped save ${seed}`;
  await title(page).fill(draft);
  let dropped = 0;
  await page.route(`${backendUrl}*`, route => {
    const body = route.request().postDataJSON();
    if (dropped === 0 && body?.section === "configuration" && body?.action === "save") {
      dropped++;
      return route.abort("failed");
    }
    return route.continue();
  });
  await save(page).click();
  await expect.poll(() => dropped).toBe(1);
  await expect(toast(page)).toContainText("Unable to save configuration");
  await expect(title(page)).toHaveValue(draft);
  await expect(unsaved(page)).toBeVisible();

  const fresh = await page.context().newPage();
  try {
    await fresh.goto(fixture("assistant/basics"));
    await expect(title(fresh)).toHaveValue(original);
  } finally { await fresh.close(); }

  await page.unroute(`${backendUrl}*`);
  await retrySave(page, draft, {mustRefresh: true});
  await page.goto(fixture("assistant/basics"));
  await expect(title(page)).toHaveValue(draft);
});

test("expired transport and owner-to-restricted change never claim a successful save", async ({page}) => {
  for (const identity of ["expired", "restricted"]) {
    // Each identity must reach the backend with a real save attempt.
    await page.goto(fixture("assistant/basics"));
    await expect(title(page)).toBeVisible();
    const original = await title(page).inputValue();
    const draft = `Protected ${identity} draft ${seed}`;
    const before = (await saveOutcomes(page)).length;
    await title(page).fill(draft);
    await control(page, identity);
    await save(page).click();
    await expect.poll(async () => (await saveOutcomes(page)).slice(before)).toEqual([false]);
    await expect(toast(page)).toContainText("Unable to save configuration");
    await expect(title(page)).toHaveValue(draft);
    await expect(unsaved(page)).toBeVisible();
    await control(page, "owner");
    const fresh = await page.context().newPage();
    try {
      await fresh.goto(fixture("assistant/basics"));
      await expect(title(fresh)).toHaveValue(original);
    } finally { await fresh.close(); }
  }
  const draft = `Protected restricted draft ${seed}`;
  await retrySave(page, draft);
  await page.goto(fixture("assistant/basics"));
  await expect(title(page)).toHaveValue(draft);
});

test("slow reads and a dropped read converge on real HA state", async ({page}) => {
  await page.goto(fixture("assistant/basics"));
  await expect(title(page)).toBeVisible();
  await control(page, "owner", 900);
  const delayedRead = page.waitForResponse(response => {
    if (!response.url().startsWith(backendUrl) || response.request().method() !== "POST") return false;
    const body = response.request().postDataJSON();
    return body?.section === "memories" && body?.action === "list";
  });
  const start = Date.now();
  await page.goto(fixture("data-memory/memories"));
  await expect(panel(page).getByRole("heading", {name: "Memories", exact: true})).toBeVisible();
  // The route heading intentionally precedes its data. Certify the delayed HA
  // read, then the usable collection, instead of timing the shell's first paint.
  const response = await delayedRead;
  expect(response.ok()).toBe(true);
  await response.finished();
  expect(Date.now() - start).toBeGreaterThanOrEqual(800);
  await expect(panel(page).locator("#add-memory")).toBeVisible();
  await control(page);

  let dropped = 0;
  await page.route(`${backendUrl}*`, route => {
    const body = route.request().postDataJSON();
    if (dropped === 0 && body?.section === "memories" && body?.action === "list") {
      dropped++;
      return route.abort("failed");
    }
    return route.continue();
  });
  await page.goto(fixture("data-memory/memories"));
  await expect.poll(() => dropped).toBe(1);
  await page.unroute(`${backendUrl}*`);
  await page.goto(fixture("data-memory/memories"));
  await expect(panel(page).getByRole("heading", {name: "Memories", exact: true})).toBeVisible();
  await expect(panel(page).locator("#add-memory")).toBeVisible();
});

test("long-lived browser and fresh browser agree after seeded saves", async ({page}) => {
  await page.goto(fixture("assistant/basics"));
  await expect(title(page)).toBeVisible();
  for (let index = 0; index < 12; index++) {
    const value = `Nightly ${seed} revision ${index}`;
    await title(page).fill(value);
    await panel(page).getByRole("button", {name: "Save changes", exact: true}).click();
    await expect(panel(page).getByText("Unsaved changes", {exact: true})).toHaveCount(0);
  }
  const expected = `Nightly ${seed} revision 11`;
  const fresh = await page.context().newPage();
  try {
    await fresh.goto(fixture("assistant/basics"));
    await expect(title(fresh)).toHaveValue(expected);
    await expect(title(page)).toHaveValue(expected);
  } finally { await fresh.close(); }
});
