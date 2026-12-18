import {expect, test} from "@playwright/test";
import fs from "node:fs";
import {fixtureUrl, trackPageErrors, expectHarnessClean} from "./browser-helpers.mjs";

const reachabilityInventory = JSON.parse(fs.readFileSync(new URL("../tests_stress/frontend_control_reachability_inventory.json", import.meta.url), "utf8"));
for (const viewport of reachabilityInventory.viewports) for (const bundled of [false, true]) test(`Usage request pages expose later failures (${viewport.name}, ${bundled})`, async ({page}) => {
  const errors = trackPageErrors(page);
  await page.setViewportSize({width:viewport.width,height:viewport.height});
  await page.clock.install({time:new Date("2026-09-29T12:00:00Z")});
  await page.goto(fixtureUrl("overview", bundled ? "&bundle=1" : ""));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".dashboard-grid")).toBeVisible();
  await panel.evaluate(async (host, retryPage) => {
    const original = host._hass.callWS.bind(host._hass);
    host.__requestPages = [];
    host._hass.callWS = async message => {
      if (message.section !== "usage") return original(message);
      if (message.action === "summary") return {today:{date:"2026-09-29",total_tokens:110},lifetime:{total_tokens:110}};
      if (message.action === "daily") return {days:[{date:"2026-09-29",total_tokens:110}]};
      if (message.action === "retention") return {};
      if (message.action === "runs") return {runs:[
        {run_id:"embedding-run",completed_at:"2026-09-29T12:00:00Z",total_tokens:110,request_count:110,successful:false,error_type:"EmbeddingFailure"},
        {run_id:"successful-run",completed_at:"2026-09-29T12:00:00Z",request_count:1,successful:true},
      ]};
      if (message.action === "requests") {
        host.__requestPages.push(structuredClone(message));
        if (message.all_requests || message.run_id === "successful-run") {
          return {requests:[{successful:true, model:message.all_requests ? "detached-request" : "successful-request"}]};
        }
        const offset = message.offset || 0;
        if (offset === 100 && retryPage && !host.__pageRetrySeen) {
          host.__pageRetrySeen = true;
          throw new Error("Temporary page error");
        }
        const count = Math.min(message.limit, 110 - offset);
        return {requests:Array.from({length:count}, (_, i) => ({successful:offset+i!==105,error_type:offset+i===105?"LateEmbeddingFailure":null,provider:"OpenAI",model:"embedding",total_tokens:1,timestamp:"2026-09-29T12:00:00Z"})),offset,limit:message.limit,returned:count,has_more:offset+count<110,next_offset:offset+count<110?offset+count:null};
      }
      return original(message);
    };
    await host._navigate("usage-maintenance", "usage");
  }, !bundled);
  await panel.locator('[data-usage-run-id="embedding-run"]').click();
  await expect(panel.locator(".usage-request-card")).toHaveCount(100);
  await expect(panel.locator("#usage-request-range")).toHaveText("Requests 1–100");
  await expect(panel.locator("#usage-request-previous")).toBeDisabled();
  await panel.locator("#usage-request-next").click();
  if (!bundled) {
    await expect(panel.locator("#usage-request-body [role=alert]")).toHaveText("Temporary page error");
    await panel.locator("#usage-request-retry").click();
  }
  await expect(panel.locator(".usage-request-card")).toHaveCount(10);
  await expect(panel.locator("#usage-request-range")).toHaveText("Requests 101–110");
  await expect(panel.locator(".usage-request-card h3").filter({hasText:"LateEmbeddingFailure"})).toHaveText("Request 106 · LateEmbeddingFailure");
  await expect(panel.locator("#usage-request-next")).toBeDisabled();
  await panel.locator("#usage-request-previous").click();
  await expect(panel.locator(".usage-request-card")).toHaveCount(100);
  await expect(panel.locator("#usage-request-range")).toHaveText("Requests 1–100");
  expect(await panel.evaluate(host => host.__requestPages.map(call => call.offset || 0))).toEqual(bundled ? [0,100,0] : [0,100,100,0]);
  await panel.locator(".close-usage-requests").first().click();
  await expect(panel.locator("#usage-request-dialog")).toHaveJSProperty("open", false);
  await panel.locator("[data-eoc-usage-runs] tr").filter({hasText:"Success"}).locator("[data-usage-recent-run-id]").click();
  await expect(panel.locator("#usage-request-body")).toContainText("successful-request");
  await panel.locator(".close-usage-requests").first().click();
  await panel.locator("[data-usage-all-requests]").click();
  await expect(panel.locator("#usage-request-body")).toContainText("detached-request");
  await panel.locator(".close-usage-requests").first().click();
  await expectHarnessClean(page,errors);
});

test.describe("Usage dashboard visits", () => {
  test.use({timezoneId:"America/Los_Angeles", locale:"en-GB"});
  for (const bundled of [false, true]) {
    test("Window reads belong to one visit and recover after errors, bundled=" + bundled, async ({page}) => {
      const errors = trackPageErrors(page);
      await page.clock.install({time:new Date("2026-09-29T12:00:00Z")});
      await page.goto(fixtureUrl("overview", bundled ? "&bundle=1" : ""));
      const panel = page.locator("extended-openai-management-panel");
      await expect(panel.locator(".dashboard-grid")).toBeVisible();
      await panel.evaluate(async host => {
        const original = host._hass.callWS.bind(host._hass);
        host._hass.config.time_zone = "Europe/Dublin";
        let visits = 0;
        host._hass.callWS = async msg => {
          if (msg.section !== "usage") return original(msg);
          if (msg.action === "runs") return {runs:["Z",""].map((suffix, index) => ({
            run_id:"run-" + index, completed_at:"2026-09-13T18:00:00" + suffix,
            total_tokens:10, request_count:1, successful:true,
          }))};
          if (msg.action !== "daily") return original(msg);
          const daily = tokens => ({days:[{date:msg.end_date, total_tokens:tokens, input_tokens:tokens}]});
          if (msg.start_date !== "2026-09-23") return daily(++visits === 1 ? 45 : 77);
          return new Promise((resolve, reject) => {
            host.releaseWindow = fail => {
              delete host.releaseWindow;
              if (fail) reject(new Error("Window unavailable"));
              else resolve(daily(12));
            };
          });
        };
        await host._navigate("usage-maintenance","usage");
      });
      const selector = panel.locator("#usage-window");
      const choose = async () => {
        await selector.selectOption("7");
        await expect(selector).toBeDisabled();
        await expect.poll(() => panel.evaluate(h => !!h.releaseWindow)).toBe(true);
      };
      await expect(panel.locator("time")).toHaveCount(2);
      for (const time of await panel.locator("time").all()) {
        await expect(time).toHaveAttribute("datetime", "2026-09-13T18:00:00Z");
        await expect(time).toHaveText(/13 Sept.*19:00/);
      }
      for (const reject of [false,true]) {
        await choose();
        await panel.locator(".subsection-nav button[data-subsection=usage]").click();
        await expect(selector).toBeEnabled();
        await expect(selector).toHaveValue("30");
        // A second choice belongs to the new visit. The retired response
        // cannot re-enable it or change the period, even on failure.
        await panel.evaluate(h => { h.oldWindow = h.releaseWindow; delete h.releaseWindow; });
        await choose();
        await panel.evaluate((h, fail) => {
          const current = h.releaseWindow;
          h.oldWindow(fail);
          h.releaseWindow = current;
        }, reject);
        await expect(selector).toBeDisabled();
        await expect(selector).toHaveValue("7");
        await expect(panel.locator("#toast")).not.toContainText("Window unavailable");
        await panel.evaluate(h => h._navigate("overview"));
        await expect(panel.locator(".dashboard-grid")).toBeVisible();
        await page.clock.fastForward(125000);
        await panel.evaluate(h => h._navigate("usage-maintenance", "usage"));
        await expect(panel.locator(".chart-column")).toHaveAttribute("aria-label", /77 total/);
        await panel.evaluate((host, fire) => new Promise(resolve => {
          host.releaseWindow(fire);
          requestAnimationFrame(() => resolve());
        }), reject);
        await expect(selector).toHaveValue("30");
        await expect(panel.locator(".chart-column")).toHaveAttribute("aria-label", /77 total/);
        await expect(panel.locator("#toast")).not.toContainText("Window unavailable");
      }
      await choose();
      await panel.evaluate(host => host.releaseWindow(true));
      await expect(selector).toBeEnabled();
      await expect(selector).toHaveValue("30");
      await expect(panel.locator("#toast")).toContainText("Window unavailable");
      await choose();
      await panel.evaluate(host => host.releaseWindow(false));
      await expect(panel.locator(".chart-column")).toHaveAttribute("aria-label", /12 total/);
      await expectHarnessClean(page, errors);
    });
  }
});

test("Browse retained requests preserves both page anchors and retries", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("usage-maintenance/usage", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator("#usage-window")).toBeVisible();
  await panel.evaluate(host => {
    const original = host._hass.callWS.bind(host._hass);
    host.pages = [];
    host._hass.callWS = async msg => {
      if (msg.section !== "usage" || msg.action !== "requests") return original(msg);
      host.pages.push([msg.offset, msg.request_anchor ?? null]);
      if (host.pages.length === 2) throw new Error("Temporary request error");
      const id = msg.request_anchor || (host.pages.length === 1 ? "150" : "151");
      const next = id === "150" ? "50" : null;
      return {requests:[{request_id:id, model:"model-" + id, successful:true}],
        has_more:!!next, next_offset:100, next_request_anchor:next};
    };
  });
  await panel.locator("[data-usage-all-requests]").click();
  await panel.locator("#usage-request-next").click();
  await panel.locator("#usage-request-retry").click();
  await expect(panel.locator(".usage-request-card")).toContainText("model-50");
  await panel.locator("#usage-request-previous").click();
  await expect(panel.locator(".usage-request-card")).toContainText("model-150");
  await expect(panel.locator("#usage-request-previous")).toBeDisabled();
  expect(await panel.evaluate(host => host.pages)).toEqual([[0,null],[100,"50"],[100,"50"],[0,"150"]]);
  await expectHarnessClean(page,errors);
});
