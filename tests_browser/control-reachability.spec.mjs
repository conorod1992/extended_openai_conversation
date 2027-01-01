import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import {fileURLToPath} from "node:url";
import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

const ROOT = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const routeInventory = JSON.parse(
  fs.readFileSync(path.join(ROOT, "tests_stress/frontend_route_inventory.json"), "utf8"),
);
const reachabilityInventory = JSON.parse(
  fs.readFileSync(path.join(ROOT, "tests_stress/frontend_control_reachability_inventory.json"), "utf8"),
);

const CONTROL_SELECTOR = [
  "button",
  'input:not([type="hidden"])',
  "select",
  "textarea",
  "summary",
  "a[href]",
  "ha-selector",
  "ha-yaml-editor",
  '[role="button"]',
  '[role="switch"]',
  '[role="checkbox"]',
  '[role="tab"]',
  '[tabindex]:not([tabindex="-1"])',
  '[contenteditable="true"]',
].join(",");

const ROUTE_EXTRAS = {
  "capabilities/quiet-hours": "&quiet_replacement=1",
  "data-memory/conversations": "&seed_conversations=1",
  "usage-maintenance/usage": "&usage_boundary=1",
};

const SURFACES = {
  "assistant/basics": [
    {
      name: "agent import dialog",
      open: ["#import-agent"],
      ready: "#import-dialog",
      close: "#import-cancel",
    },
  ],
  "assistant/prompt-context": [
    {
      name: "effective request preview",
      open: ["#preview-request"],
      ready: "#prompt-preview-dialog",
      close: "#prompt-preview-close",
    },
  ],
  "capabilities/functions": [
    {
      name: "Home Assistant tool picker",
      open: ["#function-add", "#add-ha-tools"],
      ready: "#ha-llm-tools-dialog [data-device]",
      close: "#ha-llm-tools-dialog [data-cancel]",
    },
    {
      name: "Function Tool editor",
      open: ["#function-add", "#add-tool"],
      ready: "#tool-dialog",
      close: "#tool-cancel",
    },
    {
      name: "Function Group editor",
      open: ["#function-add", "#add-group"],
      ready: "#group-dialog",
      close: "#group-cancel",
    },
  ],
  "capabilities/request-rules": [
    {
      name: "Request Rule editor",
      open: ["#rule-add, #rule-empty-add"],
      ready: "#rule-dialog",
      afterOpen: ["#rule-add-conditions"],
      close: "#rule-dialog .rule-close",
    },
    {
      name: "Request Rule group manager",
      open: ["#rule-groups-manage"],
      ready: "#rule-groups-dialog",
      close: "#rule-groups-done",
    },
  ],
  "data-memory/memories": [
    {
      name: "Memory editor",
      open: ["#add-memory"],
      ready: "#memory-dialog",
      close: "#memory-dialog .close-editor",
    },
    {
      name: "existing Memory advanced metadata",
      open: [".memory-edit-button"],
      ready: "#memory-dialog",
      afterOpen: ["#memory-advanced > summary"],
      close: "#memory-dialog .close-editor",
    },
  ],
  "data-memory/knowledge": [
    {
      name: "Knowledge editor",
      open: ["#add-source"],
      ready: "#knowledge-dialog",
      close: "#knowledge-dialog .close-editor",
    },
  ],
};

for (const viewport of reachabilityInventory.viewports) {
  test(`conditional recovery controls remain reachable (${viewport.name})`, async ({page}) => {
    await page.setViewportSize({width:viewport.width, height:viewport.height});
    await page.goto(fixtureUrl("assistant/basics"));
    const panel = page.locator("extended-openai-management-panel");
    await expect(panel.locator("#config-max_tokens")).toBeVisible();
    await panel.evaluate(host => {
      const original = host.hass.callWS.bind(host.hass);
      window.recoveryReachability = {memoryFailed:true, usageFailed:true};
      host.hass.callWS = async request => {
        if (request.section === "configuration" && request.action === "save") return {valid:false, errors:{max_tokens:"Must be at least 1"}};
        if (request.section === "memories" && request.action === "search") {
          if (window.recoveryReachability.memoryFailed) throw Error("Search unavailable");
          return {memories:[], total:0, offset:0, returned:0, has_more:false};
        }
        if (request.section === "usage" && ["daily", "runs"].includes(request.action) && window.recoveryReachability.usageFailed) throw Error("Usage unavailable");
        if (request.section === "diagnostics" && request.action === "test_agent") return {
          status: "Failed", authentication_rejected: true, checks: [
            {name: "Authentication", status: "Failed", message: "Replace the rejected credentials"},
            {name: "API mode", status: "Warning", message: "Review the API format"},
          ],
        };
        return original(request);
      };
    });
    await panel.locator("#config-max_tokens").fill("-1");
    const review = panel.locator("[data-review=config]");
    if (viewport.width <= 800) {
      await expect(review).toHaveAccessibleName("Review changes");
      await auditControls(page, panel, viewport.name + "/review assistant", review.locator(".."));
      await review.click();
      await expect(panel.locator("#dirty-state")).toBeFocused();
      await expect(panel.locator("#save-config")).toBeInViewport();
    } else {
      await expect(review).toBeHidden();
    }
    await panel.locator("#save-config").click();
    await expect(panel.locator("[data-config-error]")).toBeVisible();
    await auditControls(page, panel, `${viewport.name}/validation recovery`, panel.locator("#configuration-errors"));
    await panel.locator("[data-config-error]").click();
    await expect(panel.locator("#config-max_tokens")).toBeFocused();
    await panel.locator("#revert-config").click();
    await expect(review).toBeHidden();

    await panel.evaluate(host => host._navigate("data-memory", "memories"));
    await panel.locator("#list-search").fill("recovery-probe-no-matches");
    await expect(panel.locator("#retry-memory-search")).toBeVisible();
    await auditControls(page, panel, `${viewport.name}/memory recovery`, panel.locator("[data-persistent-memories]"));
    await page.evaluate(() => { window.recoveryReachability.memoryFailed = false; });
    await panel.locator("#retry-memory-search").click();
    await expect(panel.locator("#retry-memory-search")).not.toBeVisible();

    await panel.evaluate(host => host._navigate("usage-maintenance", "usage"));
    await expect(panel.locator("[data-usage-retry]").first()).toBeVisible();
    await auditControls(page, panel, `${viewport.name}/usage recovery`, panel.locator("[data-eoc-usage-warnings]"));
    await page.evaluate(() => { window.recoveryReachability.usageFailed = false; });
    await panel.locator("[data-usage-retry]").first().click();
    await expect(panel.locator("[data-usage-retry]")).toHaveCount(0);

    await expect.poll(() => panel.evaluate(host =>
      host._result?.days?.window_provenance?.requested_window)).toBe("30");
    const changedZone = await panel.evaluate(host => {
      const current = host.hass.config?.time_zone;
      const next = current === "Pacific/Auckland" ? "UTC" : "Pacific/Auckland";
      host.hass.config = {...host.hass.config, time_zone: next};
      host._render();
      return next;
    });
    const refresh = panel.getByRole("button", {name: "Refresh usage history"});
    await expect(refresh).toBeVisible();
    await refresh.scrollIntoViewIfNeeded();
    await refresh.click({trial:true});
    await refresh.click();
    await expect.poll(() => panel.evaluate(host =>
      host._result?.days?.window_provenance?.time_zone)).toBe(changedZone);
    await expect(refresh).not.toBeVisible();

    await panel.evaluate(host => host._navigate("usage-maintenance", "diagnostics"));
    await panel.locator("#test-agent").click();
    const diagnostic = panel.locator("#test-result");
    await expect(diagnostic.getByRole("link", {name: "Provider settings"})).toBeVisible();
    await auditControls(page, panel, viewport.name + "/diagnostic recovery", diagnostic);
    await diagnostic.locator("[data-recovery]").click();
    await expect(panel.locator("#config-api_mode")).toBeFocused();

    await page.goto(fixtureUrl("capabilities/request-rules"));
    const rule = panel.locator(".request-rule-card").first();
    await expect(rule).toBeVisible();
    await panel.evaluate(host => {
      const saved = host._result.rules[0];
      saved.continue_matching = true;
      saved.action.continue_to_ai = false;
    });
    await rule.locator(".rule-edit").click();
    const repair = panel.locator("#rule-matching-repair");
    await expect(repair).toBeVisible();
    await auditControls(page, panel, viewport.name + "/Request Rule repair", repair);
    const confirm = repair.locator("#rule-matching-repair-confirm");
    await confirm.check();
    await expect(confirm).toBeChecked();

    await page.goto(fixtureUrl("assistant/basics"));
    await expect(panel.locator("#config-max_tokens")).toBeVisible();
    await panel.evaluate(async host => {
      const saved = browserHarness.getState().configuration;
      const callWS = host.hass.callWS.bind(host.hass);
      await callWS({
        type:"extended_openai_conversation_responses/management",
        section:"configuration", action:"save", entry_id:"entry-1", subentry_id:"agent-1",
        revision:saved.revision, title:saved.title,
        config:{...saved.config, voice_scope_policy:"device_mapping",
          voice_device_mappings:{"assist_satellite.kitchen":"user:test-user", "device-kitchen":"unretained"}},
      });
      host.hass.callWS = request => request.type === "config/entity_registry/list"
        ? Promise.resolve([{entity_id:"assist_satellite.kitchen", device_id:"device-kitchen"}])
        : callWS(request);
      host._invalidateAfterMutation(host._agentId, "configuration", "save");
      host._clearConfigDraft();
      await host._navigate("assistant", "voice");
    });
    const assignments = panel.locator("#voice-mappings");
    const keep = assignments.locator(".keep-voice-mapping:visible");
    await expect(keep).toHaveCount(2);
    await expect(assignments.getByRole("button", {name:"Remove all assignments for this satellite"})).toBeVisible();
    await auditControls(page, panel, viewport.name + "/Voice alias reconciliation", assignments);
    await keep.first().click();
    await expect(assignments.locator("[data-voice-mapping-row]")).toHaveCount(1);
    expect(await panel.evaluate(host => host._draft.voice_device_mappings))
      .toEqual({"device-kitchen":"user:test-user"});
  });

  test(`assistant access, draft recovery and Overview controls remain reachable (${viewport.name})`, async ({page}) => {
    await page.setViewportSize({width:viewport.width, height:viewport.height});
    await page.goto(fixtureUrl("assistant/basics", "&agents=2&bundle=1"));
    const panel = page.locator("extended-openai-management-panel");
    const tokens = panel.locator("#config-max_tokens");
    await expect(tokens).toBeVisible();
    await panel.evaluate(host => {
      const original = host.hass.callWS.bind(host.hass);
      window.accessReachability = {admin:true, fail:false, removed:false, usageFailed:true};
      host.hass = {...host.hass, user:{id:"reachability-owner", is_admin:true}, callWS:async request => {
        if (request.action === "agents") {
          if (accessReachability.fail) throw new Error("Catalogue refresh unavailable");
          const result = await original(request);
          return {...result, is_admin:accessReachability.admin,
            agents:accessReachability.removed ? result.agents.slice(1) : result.agents};
        }
        if (request.section === "overview" && request.kind === "usage" && accessReachability.usageFailed) {
          throw new Error("Usage detail unavailable");
        }
        return original(request);
      }};
      window.setReachabilityRole = admin => {
        accessReachability.admin = admin;
        host.hass = {...host.hass, user:{id:"reachability-owner", is_admin:admin}};
      };
    });
    await tokens.fill("1571");
    await page.evaluate(() => { accessReachability.fail = true; setReachabilityRole(false); });
    const retryAccess = panel.locator("#retry-assistant-access");
    await expect(retryAccess).toBeVisible();
    await expect(panel.locator("[data-review=config]")).toBeHidden();
    await expect(panel.locator("#pending-config:not(:empty)")).toHaveCount(0);
    await auditControls(page, panel, viewport.name + "/assistant access", retryAccess.locator(".."));
    await expect(tokens).toHaveCount(0);
    await page.evaluate(() => { accessReachability.fail = false; });
    await retryAccess.click();
    await expect(retryAccess).toHaveCount(0);
    await page.evaluate(() => setReachabilityRole(true));
    await expect(tokens).toHaveValue("1571");
    if (viewport.width <= 800) await expect(panel.locator("[data-review=config]")).toBeVisible();

    await panel.evaluate(async host => {
      accessReachability.removed = true;
      await host._loadAgents(host._agentId);
    });
    const removed = panel.getByRole("region", {name:"Assistant removed"});
    await expect(removed.getByRole("textbox")).toHaveValue(/"max_tokens": 1571/);
    await expect(panel.locator("[data-review=config]")).toBeHidden();
    await auditControls(page, panel, viewport.name + "/removed assistant draft", removed);
    await removed.locator("[data-dismiss-recovery-copy]").click();
    await expect(panel.locator("#agent")).toHaveValue("scale-agent-1");
    await expect(removed).toHaveCount(0);

    await panel.evaluate(host => host._navigate("overview"));
    const retryUsage = panel.locator('[data-overview-refresh="usage"]');
    await expect(retryUsage).toBeVisible();
    await auditControls(page, panel, viewport.name + "/Overview detail retry", panel.locator(".overview-warnings"));
    await page.evaluate(() => { accessReachability.usageFailed = false; });
    await retryUsage.click();
    await expect(panel.locator('[data-overview-section="usage"]')).toContainText("1,234 tokens today");
    const refresh = panel.locator('[data-overview-refresh=""]');
    await auditControls(page, panel, viewport.name + "/Overview refresh", panel.locator("main > .page-intro"));
    await refresh.click();
    await expect(panel.locator('[data-overview-section="usage"]')).toContainText("1,234 tokens today");
  });
}

function identityFor(index, meta) {
  return [
    meta.id && `#${meta.id}`,
    meta.name && `[name="${meta.name}"]`,
    meta.aria && `[aria-label="${meta.aria}"]`,
    meta.role && `[role="${meta.role}"]`,
    meta.text && `${meta.tag}:${meta.text.slice(0, 80)}`,
    `${meta.tag}[${index}]`,
  ].find(Boolean);
}

async function expandDetails(panel) {
  await panel.evaluate((host) => {
    host.shadowRoot.querySelectorAll("details").forEach((details) => {
      // Floating menus cover unrelated controls; discover and audit them separately.
      const floating = Array.from(details.children).some((child) => {
        if (child.tagName === "SUMMARY") return false;
        return child.matches('[role="menu"]')
          || ["absolute", "fixed"].includes(getComputedStyle(child).position);
      });
      details.toggleAttribute("data-reachability-menu", floating);
      details.open = !floating;
    });
  });
}

async function hiddenReason(control, width) {
  return control.evaluate((element, viewportWidth) => {
    if (element.matches("[hidden], input[type=hidden]") || element.closest("[hidden], .hidden")) {
      return "hidden-contract";
    }
    if (element.closest("dialog:not([open])")) return "closed-dialog";
    if (element.closest("details:not([open])")) return "closed-details";
    const popover = element.closest("[popover]");
    if (popover && !popover.matches(":popover-open")) return "closed-popover";
    if (element.closest(".mobile-destinations,.mobile-search-toggle,[data-mobile-scope]") && viewportWidth > 800) return "desktop-mobile-nav";
    if (element.closest(".top-nav") && viewportWidth <= 800) return "mobile-desktop-nav";
    if (element.closest(".subsection-nav") && viewportWidth <= 800) return "mobile-subsection-nav";
    if (element.matches(".ha-sidebar-fallback") && !element.getRootNode().host.hasAttribute("data-ha-sidebar")) {
      return "host-sidebar-unavailable";
    }
    if (element.closest(".eoc-agent-context-row>.agent-picker") && viewportWidth <= 800) return "mobile-desktop-scope";
    if (element.closest("header:not([data-mobile-search-open]) .eoc-global-search") && viewportWidth <= 800) return "closed-mobile-search";
    if (element.closest(".broadcast-back")) return "closed-broadcast-destination";
    if (element.matches(".broadcast-shortcut") && viewportWidth > 800) return "desktop-inline-broadcast";
    if (element.closest("#broadcast-card") && viewportWidth <= 800) return "mobile-broadcast-shortcut";
    if (element.closest(".eoc-agent-context-row:not(:has([data-mobile-scope]> *))") && viewportWidth <= 800) return "global-route-scope";
    if (element.matches(".local-handling-review > summary")) return "conditional-review-summary";
    if (element.matches("ha-selector, ha-yaml-editor")
      && !customElements.get(element.localName)) return "unregistered-ha-element";
    return null;
  }, width);
}

async function auditControls(page, panel, label, scopeOverride = null) {
  if (!scopeOverride) await expandDetails(panel);

  const viewport = page.viewportSize();
  expect(viewport, `${label}: viewport is unavailable`).not.toBeNull();

  const overflow = await page.evaluate(() => {
    const host = document.querySelector("extended-openai-management-panel");
    return {
      documentWidth: document.documentElement.scrollWidth,
      bodyWidth: document.body.scrollWidth,
      viewportWidth: window.innerWidth,
      hostWidth: host?.scrollWidth || 0,
      hostClientWidth: host?.clientWidth || 0,
    };
  });
  expect(
    overflow.documentWidth,
    `${label}: document has unintended horizontal overflow`,
  ).toBeLessThanOrEqual(overflow.viewportWidth + 2);
  expect(
    overflow.bodyWidth,
    `${label}: body has unintended horizontal overflow`,
  ).toBeLessThanOrEqual(overflow.viewportWidth + 2);
  if (overflow.hostClientWidth) {
    expect(
      overflow.hostWidth,
      `${label}: management host has unintended horizontal overflow`,
    ).toBeLessThanOrEqual(overflow.hostClientWidth + 2);
  }

  const openDialogs = panel.locator("dialog[open]");
  const scope = scopeOverride || (await openDialogs.count() ? openDialogs.last() : panel);
  const controls = scope.locator(CONTROL_SELECTOR);
  const metadata = await controls.evaluateAll(elements => elements.map(element => ({
    tag: element.tagName.toLowerCase(),
    id: element.id || "",
    name: element.getAttribute("name") || "",
    aria: element.getAttribute("aria-label") || "",
    role: element.getAttribute("role") || "",
    type: element.getAttribute("type") || "",
    text: (element.textContent || element.getAttribute("placeholder") || "").trim(),
  })));
  const count = metadata.length;
  let audited = 0;
  let intentionallyHidden = 0;
  let unavailableHostControls = 0;

  for (const [index, meta] of metadata.entries()) {
    const control = controls.nth(index);
    const identity = identityFor(index, meta);
    const visible = await control.isVisible();
    if (!visible) {
      const reason = await hiddenReason(control, viewport.width);
      expect(
        reason,
        `${label}: ${identity} is CSS-hidden without an explicit conditional/responsive contract`,
       ).not.toBeNull();
      intentionallyHidden++;
      if (reason === "unregistered-ha-element") unavailableHostControls++;
      continue;
    }

    // Center once before checking clipping. The subsequent trial click still
    // verifies Playwright actionability for controls that accept pointer input.
    await control.evaluate((element) => element.scrollIntoView({block: "center", inline: "nearest", behavior: "instant"}));
    const box = await control.boundingBox();
    expect(box, `${label}: ${identity} has no rendered box`).not.toBeNull();
    expect(box.width, `${label}: ${identity} has zero width`).toBeGreaterThan(0);
    expect(box.height, `${label}: ${identity} has zero height`).toBeGreaterThan(0);

    expect(box.x, `${label}: ${identity} remains clipped to the left`).toBeGreaterThanOrEqual(-1);
    expect(
      box.x + box.width,
      `${label}: ${identity} remains clipped to the right`,
    ).toBeLessThanOrEqual(viewport.width + 1);

    if (box.height <= viewport.height - 2) {
      expect(box.y, `${label}: ${identity} remains clipped above the viewport`).toBeGreaterThanOrEqual(-1);
      expect(
        box.y + box.height,
        `${label}: ${identity} remains clipped below the viewport`,
      ).toBeLessThanOrEqual(viewport.height + 1);
    } else {
      expect(box.y + box.height, `${label}: ${identity} cannot intersect the viewport`).toBeGreaterThan(0);
      expect(box.y, `${label}: ${identity} cannot intersect the viewport`).toBeLessThan(viewport.height);
    }

    const disabled = await control.isDisabled().catch(() => false);
    const trialExcluded =
      meta.tag.startsWith("ha-")
      || (meta.tag === "input" && meta.type === "file");
    if (!disabled && !trialExcluded) {
      await test.step(`${label}: ${identity} receives pointer events`, async () => {
        await control.click({trial: true, timeout: 3_000});
      });
    }
    audited++;
  }

  expect(audited, `${label}: no rendered controls were audited`).toBeGreaterThan(0);
  return {discovered: count, audited, intentionallyHidden, unavailableHostControls};
}

async function openSurface(panel, surface) {
  for (const selector of surface.open) {
    const opener = panel.locator(selector).first();
    await opener.evaluate((element) => {
      const details = element.closest("details");
      if (details) details.open = true;
    });
    await expect(opener, `${surface.name}: opener ${selector}`).toBeVisible();
    await opener.click();
  }
  await expect(panel.locator(surface.ready), `${surface.name}: surface did not open`).toBeVisible();
  for (const selector of surface.afterOpen || []) {
    const control = panel.locator(selector).first();
    await expect(control, `${surface.name}: nested opener ${selector}`).toBeVisible();
    await control.click();
  }
}

async function closeSurface(panel, surface) {
  const close = panel.locator(surface.close).last();
  await expect(close, `${surface.name}: close control`).toBeVisible();
  await close.click();
  await expect(panel.locator(surface.ready), `${surface.name}: surface did not close`).not.toBeVisible();
}

test.describe("all rendered controls remain reachable across shipped routes and viewports", () => {
  test.describe.configure({mode: "parallel"});
  // Keep the full set of trial clicks within the per-test deadline, including
  // on slower runners. A new or duplicated section must never be overlooked.
  const allRoutes = Object.keys(routeInventory.routes);
  const groups = Object.entries(reachabilityInventory.route_groups).map(([group, sections]) => ({
    group, routes: allRoutes.filter(route => sections.includes(route.split("/", 1)[0])),
  }));
  assert.deepEqual(groups.flatMap(item => item.routes).sort(), [...allRoutes].sort());
  const checks = reachabilityInventory.viewports.flatMap(viewport =>
    groups.map(({group, routes}) => ({viewport, group, routes})));
  for (const {viewport, group, routes} of checks) {
    test(`reachable controls: ${viewport.name} / ${group}`, async ({page}, testInfo) => {
      test.setTimeout(180_000);
      const diagnostics = trackPageErrors(page);
      const evidence = [];
      await page.setViewportSize({width: viewport.width, height: viewport.height});

      try {
        for (const route of routes) {
          const extra = ROUTE_EXTRAS[route] || "";
          await page.goto(fixtureUrl(route, extra));
          const panel = page.locator("extended-openai-management-panel");
          await expect(panel).toHaveCount(1);
          await expect.poll(
            () => panel.evaluate((host) => host._viewKey?.()),
            {message: `${viewport.name}/${route}: route did not settle`},
          ).toBe(route);
          await panel.evaluate((host, narrow) => { host.narrow = narrow; }, viewport.width <= 800);

          if (route === "capabilities/quiet-hours") {
            await expect(panel.getByRole("button", {name:"Use replacement satellite"})).toBeVisible();
            await expect(panel.getByRole("button", {name:"Clear saved override"})).toBeVisible();
          }

          const record = {
            viewport: viewport.name, width: viewport.width, height: viewport.height,
            route, status: "started", surfaces: [],
          };
          evidence.push(record);
          Object.assign(record, await auditControls(page, panel, `${viewport.name}/${route}`));
          const menus = panel.locator("details[data-reachability-menu]");
          for (let index = 0; index < await menus.count(); index++) {
            const menu = menus.nth(index);
            const summary = menu.locator(":scope > summary");
            if (!await summary.isVisible()) continue;
            await summary.click();
            await expect(menu.locator(":scope > :not(summary)").first()).toBeVisible();
            const result = await auditControls(page, panel, `${viewport.name}/${route}/menu-${index}`, menu);
            record.surfaces.push({name: `menu-${index}`, ...result});
            await summary.click();
            await expect(menu.locator(":scope > :not(summary)").first()).not.toBeVisible();
          }
          for (const surface of SURFACES[route] || []) {
            await openSurface(panel, surface);
            const result = await auditControls(page, panel, `${viewport.name}/${route}/${surface.name}`);
            record.surfaces.push({name: surface.name, ...result});
            await closeSurface(panel, surface);
          }
          record.status = "passed";
        }
        await expectHarnessClean(page, diagnostics);
      } finally {
        const evidencePath = testInfo.outputPath("control-reachability-evidence.json");
        fs.writeFileSync(evidencePath, JSON.stringify(evidence, null, 2));
        await testInfo.attach("control-reachability-evidence", {
          path: evidencePath,
          contentType: "application/json",
        });
      }
    });
  }
});
