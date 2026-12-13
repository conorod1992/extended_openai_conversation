import {clickRuleAction} from "./browser-helpers.mjs";
import {retentionGrowth, sampleRetainedRuntime} from "./browser-retention-metrics.mjs";
import {expect, test} from "@playwright/test";
import {mkdirSync, writeFileSync} from "node:fs";
import {acceptConfirmation, expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

const routes = [
  "assistant/basics", "assistant/conversation", "assistant/voice",
  "capabilities/home-assistant", "capabilities/request-rules", "capabilities/functions",
  "capabilities/guest-mode", "capabilities/quiet-hours", "data-memory/memories",
  "data-memory/knowledge", "usage-maintenance/usage", "usage-maintenance/backup-restore",
];

function seededRandom(seed) {
  let state = seed >>> 0;
  return () => {
    state = (Math.imul(1664525, state) + 1013904223) >>> 0;
    return state / 0x100000000;
  };
}

test("one mounted panel survives a long seeded route journey", async ({page}, testInfo) => {
  test.setTimeout(300_000);
  const seed = Number(process.env.STRESS_SEED || 237101);
  const count = process.env.CROSS_BROWSER_NIGHTLY === "1"
    ? (process.env.STRESS_INTENSITY === "heavy" ? 48 : 24)
    : (process.env.STRESS_INTENSITY === "heavy" ? 320 : 80);
  const random = seededRandom(seed ^ 0xB20E);
  const operations = [];
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/basics"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator("#agent")).toHaveValue("agent-1");
  await panel.evaluate((host, value) => { host.__nightlyMount = value; }, seed);
  let maxNodes = 0;
  let mutations = 0;
  const counts = {creates: 0, edits: 0, deletes: 0, refreshes: 0, backForward: 0};
  const retention = [];
  let retentionFindings = [];
  const owned = {memory: [], knowledge: [], rule: []};
  try {
    for (let index = 0; index < count; index++) {
      const action = index % 5 === 0 ? ["memory", "knowledge", "rule"][Math.floor(random() * 3)] : null;
      const route = action === "memory" ? "data-memory/memories" : action === "knowledge" ? "data-memory/knowledge" : action === "rule" ? "capabilities/request-rules" : routes[Math.floor(random() * routes.length)];
      operations.push({number: index + 1, operation: "navigate", route});
      await page.evaluate((nextRoute) => {
        history.pushState({}, "", `/extended-openai/${nextRoute}`);
        window.browserHarness.panel.route = {};
      }, route);
      await expect(page).toHaveURL(new RegExp(`/extended-openai/${route}$`));
      await expect(panel.locator("#agent")).toHaveValue("agent-1");
      if (action === "memory") {
        const mode = owned.memory.length ? ["create", "edit", "delete"][Math.floor(index / 5) % 3] : "create";
        let marker = owned.memory[0];
        if (mode === "create") {
          marker = `Endurance memory ${seed}-${index}`;
          await panel.locator("#add-memory").click();
          await panel.locator("#memory-content").fill(marker);
          await panel.locator("#memory-category").fill("endurance");
          await panel.locator("#memory-save").click();
          owned.memory.unshift(marker); counts.creates++;
        } else if (mode === "edit") {
          await panel.locator(".list-card").filter({hasText: marker}).locator(".memory-edit-button").click();
          const updated = `${marker} edited ${index}`;
          await panel.locator("#memory-content").fill(updated);
          await panel.locator("#memory-save").click();
          owned.memory[0] = updated; marker = updated; counts.edits++;
        } else {
          await panel.locator(".list-card").filter({hasText: marker}).locator(".delete-memory").click();
          await acceptConfirmation(panel);
          owned.memory.shift(); counts.deletes++;
        }
        await expect(panel.locator("#memory-dialog")).not.toBeVisible();
        const stored = await page.evaluate((value) => window.browserHarness.getState().memories.filter((item) => item.content === value).length, marker);
        expect(stored).toBe(mode === "delete" ? 0 : 1);
        operations.push({number: index + 1, operation: `memory_${mode}`, marker});
        mutations++;
      } else if (action === "knowledge") {
        const mode = owned.knowledge.length ? ["create", "edit", "delete"][Math.floor(index / 5) % 3] : "create";
        let marker = owned.knowledge[0];
        if (mode === "create") {
          marker = `Endurance source ${seed}-${index}`;
          await panel.locator("#add-source").click();
          await panel.locator("#knowledge-title").fill(marker);
          await panel.locator("#knowledge-content").fill(`Content for ${marker}`);
          await panel.locator("#knowledge-save").click();
          owned.knowledge.unshift(marker); counts.creates++;
        } else if (mode === "edit") {
          await panel.locator(".list-card").filter({hasText: marker}).locator(".source-edit-button").click();
          const updated = `${marker} edited ${index}`;
          await panel.locator("#knowledge-title").fill(updated);
          await panel.locator("#knowledge-save").click();
          owned.knowledge[0] = updated; marker = updated; counts.edits++;
        } else {
          await panel.locator(".list-card").filter({hasText: marker}).locator(".delete-source").click();
          await acceptConfirmation(panel);
          owned.knowledge.shift(); counts.deletes++;
        }
        await expect(panel.locator("#knowledge-dialog")).not.toBeVisible();
        const stored = await page.evaluate((value) => window.browserHarness.getState().knowledgeSources.filter((item) => item.title === value).length, marker);
        expect(stored).toBe(mode === "delete" ? 0 : 1);
        operations.push({number: index + 1, operation: `knowledge_${mode}`, marker});
        mutations++;
      } else if (action === "rule") {
        const mode = owned.rule.length ? ["create", "edit", "delete"][Math.floor(index / 5) % 3] : "create";
        let marker = owned.rule[0];
        if (mode === "create") {
          marker = `Endurance rule ${seed}-${index}`;
          await panel.getByRole("button", {name: "Create rule", exact: true}).first().click();
          await panel.locator("#rule-name").fill(marker);
          await panel.locator("#rule-phrases").fill(`endurance phrase ${seed} ${index}`);
          await panel.locator("#rule-action-type").selectOption("model_routing");
          await panel.locator("#rule-model").fill("gpt-5-mini");
          await panel.locator("#rule-save").click();
          owned.rule.unshift(marker); counts.creates++;
        } else if (mode === "edit") {
          await panel.locator(".request-rule-card").filter({hasText: marker}).locator(".rule-edit").click();
          const updated = `${marker} edited ${index}`;
          await panel.locator("#rule-name").fill(updated);
          await panel.locator("#rule-save").click();
          owned.rule[0] = updated; marker = updated; counts.edits++;
        } else {
          await clickRuleAction(panel.locator(".request-rule-card").filter({hasText: marker}).locator(".rule-delete"));
          await acceptConfirmation(panel);
          owned.rule.shift(); counts.deletes++;
        }
        await expect(panel.locator("#rule-dialog")).not.toBeVisible();
        const stored = await page.evaluate((value) => window.browserHarness.getState().requestRules.rules.filter((item) => item.name === value).length, marker);
        expect(stored).toBe(mode === "delete" ? 0 : 1);
        operations.push({number: index + 1, operation: `rule_${mode}`, marker});
        mutations++;
      }
      if (index > 0 && index % 19 === 0) {
        await page.goBack();
        await page.goForward();
        await expect(page).toHaveURL(new RegExp(`/extended-openai/${route}$`));
        counts.backForward++;
      }
      if (index > 0 && index % 23 === 0) {
        // The static fixture server does not route /extended-openai/* on a
        // hard refresh. Reopen its entry document at the same route; this
        // remounts the panel and reloads the persisted fixture backend.
        await page.goto(fixtureUrl(route));
        await expect(panel.locator("#agent")).toHaveValue("agent-1");
        await panel.evaluate((host, value) => { host.__nightlyMount = value; }, seed);
        counts.refreshes++;
        operations.push({number: index + 1, operation: "refresh", route});
      }
      await expect(panel).toHaveCount(1);
      expect(await panel.evaluate((host) => host.__nightlyMount)).toBe(seed);
      const nodes = await panel.evaluate((host) => host.shadowRoot.querySelectorAll("*").length);
      maxNodes = Math.max(nodes, maxNodes);
      expect(nodes).toBeLessThan(6000);
      if (index % 12 === 0) await expect(panel.getByRole("alert")).toHaveCount(0);
    }
    if (testInfo.project.name === "chromium") {
      const session = await page.context().newCDPSession(page);
      const visit = async route => {
        await page.evaluate(next => { history.replaceState({}, "", `/extended-openai/${next}`); window.browserHarness.panel.route = {}; }, route);
        await expect(panel.locator("#agent")).toHaveValue("agent-1");
        await panel.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      };
      try {
        // Warm all lazy modules/cards twice, then keep this document mounted and
        // fixture data constant. Earlier hard refreshes cannot mask retention.
        for (let pass = 0; pass < 2; pass++) for (const route of routes) await visit(route);
        const windows = process.env.STRESS_INTENSITY === "heavy" ? 16 : 8;
        for (let window = 0; window < windows; window++) {
          for (const route of routes) await visit(route);
          await visit("assistant/basics");
          retention.push({window, ...await sampleRetainedRuntime(session)});
        }
        retentionFindings = retentionGrowth(retention);
        expect(retentionFindings, JSON.stringify(retention)).toEqual([]);
      } finally { await session.detach(); }
    }
    await expectHarnessClean(page, errors);
  } finally {
    const report = {seed, test: testInfo.title, count, mutations, ...counts, maxNodes, operations, retention, retentionFindings};
    mkdirSync(process.env.STRESS_ARTIFACT_DIR || "stress-artifacts", {recursive: true});
    writeFileSync(`${process.env.STRESS_ARTIFACT_DIR || "stress-artifacts"}/browser-endurance.json`, JSON.stringify(report, null, 2));
    await testInfo.attach("endurance-operations", {body: JSON.stringify(report, null, 2), contentType: "application/json"});
    console.log(`ENHANCED BROWSER seed=${seed} transitions=${count} creates=${counts.creates} edits=${counts.edits} deletes=${counts.deletes} refreshes=${counts.refreshes} max_dom_nodes=${maxNodes}`);
  }
});
