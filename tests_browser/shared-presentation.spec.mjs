import {expect, test} from "@playwright/test";
import {fixtureUrl} from "./browser-helpers.mjs";

const panelTag = "extended-openai-management-panel";

async function contrast(locator, pseudo = null) {
  return locator.evaluate((node, pseudo) => {
    const drawing = document.createElement("canvas").getContext("2d");
    const rgba = color => {
      drawing.clearRect(0,0,1,1);
      drawing.fillStyle = color;
      drawing.fillRect(0,0,1,1);
      return Array.from(drawing.getImageData(0,0,1,1).data, value => value / 255);
    };
    const over = ([r,g,b,a], [x,y,z,alpha]) => {
      const opacity = a + alpha * (1-a);
      return opacity === 0 ? [0,0,0,0] : [
        (r*a+x*alpha*(1-a))/opacity,
        (g*a+y*alpha*(1-a))/opacity,
        (b*a+z*alpha*(1-a))/opacity,
        opacity,
      ];
    };
    let ink = rgba(getComputedStyle(node, pseudo).color);
    let background = [0,0,0,0];
    for (let layer = node; layer; layer = layer.parentElement || layer.getRootNode().host) {
      const style = getComputedStyle(layer);
      const surface = rgba(style.backgroundColor);
      ink = over(ink,surface);
      background = over(background,surface);
      ink[3] *= Number(style.opacity);
      background[3] *= Number(style.opacity);
    }
    const canvas = [1,1,1,1];
    const luminance = color => color.slice(0,3).reduce((total, value, index) => {
      const linear = value <= .04045 ? value/12.92 : ((value+.055)/1.055)**2.4;
      return total + linear*[.2126,.7152,.0722][index];
    },0);
    const pair = [luminance(over(ink,canvas)),luminance(over(background,canvas))];
    return (Math.max(...pair)+.05)/(Math.min(...pair)+.05);
  },pseudo);
}

for (const mode of ["light", "dark"]) {
  test("Overview balances health cards and keeps Broadcast reachable in " + mode, async ({page}) => {
    await page.setViewportSize({width:1440, height:1000});
    await page.goto(fixtureUrl("overview", "&broadcast_ready=1&theme=" + mode));
    const panel = page.locator(panelTag);
    const intro = panel.locator(".overview-page-intro");
    const refresh = intro.getByRole("button", {name:"Refresh Overview"});
    const shortcut = intro.locator(".broadcast-shortcut");
    const composer = panel.locator("#broadcast-card");
    const cards = panel.locator(".configuration-health [data-overview-section]");
    await expect(cards).toHaveCount(6);
    await expect(panel.locator(".setup-health-warning")).toBeVisible();
    await expect(intro.locator('[data-subsection="scheduled-actions"]')).toHaveCount(0);
    await expect(shortcut).toBeHidden();
    await expect(composer.getByRole("textbox", {name:"Message"})).toBeVisible();
    const title = await intro.locator("h1").boundingBox();
    const action = await refresh.boundingBox();
    expect(action.y + action.height / 2).toBeCloseTo(title.y + title.height / 2, 0);
    expect(action.x + action.width).toBeCloseTo(await intro.evaluate(el => el.getBoundingClientRect().right), 0);
    for (const target of [refresh, cards.first().locator("button"), cards.first().locator("p"), panel.locator(".setup-health-summary strong")]) {
      expect(await contrast(target)).toBeGreaterThanOrEqual(7);
    }
    const health = panel.locator(".setup-health");
    const palette = await health.evaluate(el => {
      const style = getComputedStyle(el);
      const background = selector => getComputedStyle(el.querySelector(selector)).backgroundColor;
      return [style.borderInlineStartColor !== style.borderInlineEndColor,
        background(".setup-health-summary") !== style.backgroundColor,
        background(".dashboard-card") !== style.backgroundColor];
    });
    expect(palette).toEqual([true, true, true]);
    const statusColor = () => health.evaluate(el => getComputedStyle(el).borderInlineStartColor);
    const warning = await statusColor();
    await panel.evaluate(host => {
      host._result.setup_health.knowledge.source_count = 1;
      host._render();
    });
    await expect(health.locator(".setup-health-summary strong")).toHaveText("Core setup ready");
    const ready = await statusColor();
    await panel.evaluate(host => {
      host._result.setup_health.provider_runtime.client_loaded = false;
      host._render();
    });
    await expect(health.locator(".setup-health-summary strong")).toHaveText("Needs attention");
    expect(new Set([ready, warning, await statusColor()]).size).toBe(3);
    for (const [width, columns] of [[1440,3], [820,2], [390,1], [320,1]]) {
      await page.setViewportSize({width, height:900});
      const rows = await cards.evaluateAll(nodes => {
        const counts = new Map();
        for (const node of nodes) {
          const top = node.getBoundingClientRect().top;
          counts.set(top, (counts.get(top) || 0) + 1);
        }
        return [...counts.values()];
      });
      expect(rows).toEqual(Array(6 / columns).fill(columns));
      await expect(cards.first().locator(".dashboard-icon")).toBeVisible();
      await expect(composer).toBeVisible({visible:width > 800});
      await expect(shortcut).toBeVisible({visible:width <= 800});
      await refresh.click({trial:true});
      if (width <= 800) {
        await shortcut.click({trial:true});
        await expect(shortcut.locator("ha-icon")).toHaveAttribute("icon","mdi:bullhorn-outline");
      }
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    }
    await shortcut.click();
    await expect(intro.locator("h1")).toHaveText("Broadcast");
    await page.setViewportSize({width:1440, height:1000});
    await intro.getByRole("link", {name:"Back to Overview"}).click();
    await expect(intro.locator("h1")).toHaveText("Overview");
    await expect(intro.locator("h1")).toBeFocused();
    await expect(shortcut).toBeHidden();
  });

  test("shared EOAI text, intro spacing, and General fields in " + mode, async ({page}) => {
    await page.setViewportSize({width:1280,height:900});
    await page.goto(fixtureUrl("assistant/basics","&theme=" + mode));
    const panel = page.locator(panelTag);
    // Check what the component actually inherits. An init script can run
    // before documentElement exists and silently test the light palette twice.
    await expect(panel).toHaveCSS("color-scheme", mode);
    expect(await panel.evaluate(host =>
      getComputedStyle(host).getPropertyValue("--card-background-color").trim()
    )).toBe(mode === "light" ? "#fff" : "#1c1c1c");
    const controls = panel.locator(".general-grid :is(#config-__title,#config-max_tokens)");
    await expect(controls).toHaveCount(2);
    const rows = await controls.evaluateAll(nodes => nodes.map(node => {
      const box = node.getBoundingClientRect();
      return {y:box.y,height:box.height};
    }));
    expect(rows[1]).toEqual(rows[0]);

    for (const selector of [".general-grid label[for=config-__title]",'[data-field="max_tokens"] small']) {
      expect(await contrast(panel.locator(selector)),selector).toBeGreaterThanOrEqual(7);
    }
    await panel.getByText("Advanced request settings", {exact:true}).click();
    const limits = panel.locator("#config-provider_timeout,#config-satellite_provider_timeout");
    await expect(limits).toHaveCount(2);
    for (const key of ["provider_timeout", "satellite_provider_timeout"]) {
      for (const selector of ["label", "input", "small"]) {
        expect(await contrast(panel.locator(`[data-field="${key}"] ${selector}`)), key).toBeGreaterThanOrEqual(7);
      }
    }
    const placements = await limits.evaluateAll(inputs => inputs.map(input => {
      const {top, left, height} = input.getBoundingClientRect();
      return {top, left, height};
    }));
    expect(placements[0].height).toBe(placements[1].height);
    if (placements[0].left !== placements[1].left) expect(placements[0].top).toBe(placements[1].top);

    await page.goto(fixtureUrl("assistant/speech","&theme=" + mode));
    await expect(panel.locator("#config-speech_skip_struck")).toBeDisabled();
    for (const selector of ["strong", "small"]) {
      expect(await contrast(panel.locator(`[data-field="speech_skip_struck"] ${selector}`))).toBeGreaterThanOrEqual(7);
    }

    await page.goto(fixtureUrl("assistant/model-responses","&theme=" + mode));
    expect(await contrast(panel.locator("#config-chat_model"))).toBeGreaterThanOrEqual(7);

    await page.goto(fixtureUrl("capabilities/web-skills","&theme=" + mode));
    const webSearch = panel.locator("#config-web_search");
    await expect(webSearch).toBeAttached();
    if (await webSearch.isChecked()) await webSearch.uncheck();
    const disabled = panel.locator("#config-web_search_context");
    await expect(disabled).toBeDisabled();
    expect(await contrast(disabled)).toBeGreaterThanOrEqual(7);
    expect(await contrast(panel.locator('[data-field="web_search_context"] small'))).toBeGreaterThanOrEqual(7);

    await page.goto(fixtureUrl("data-memory/knowledge","&theme=" + mode));
    const search = panel.getByRole("searchbox", {name:"Search knowledge sources"});
    await expect(search).toBeVisible();
    expect(await contrast(search,"::placeholder")).toBeGreaterThanOrEqual(7);
    expect(await contrast(panel.locator("#add-source"))).toBeGreaterThanOrEqual(7);

    const introGap = async (intro, region) =>
      (await region.boundingBox()).y - await intro.evaluate(node => node.getBoundingClientRect().bottom);
    await page.goto(fixtureUrl("usage-maintenance/usage","&theme=" + mode));
    const range = panel.locator(".usage-range-card");
    await expect(range).toBeVisible();
    const usageGap = await introGap(panel.locator("main > .page-intro"),range);
    await page.goto(fixtureUrl("usage-maintenance/request-debug","&theme=" + mode));
    const debug = panel.locator("extended-openai-debug-panel");
    const privacy = debug.locator(".notice.warning");
    await expect(privacy).toContainText("private data");
    expect(await introGap(debug.locator(".debug-intro"),privacy)).toBeCloseTo(usageGap);
    expect(await contrast(privacy.locator("p").first())).toBeGreaterThanOrEqual(7);
  });
}

test("Overview moves focus only when a breakpoint hides the focused Broadcast control", async ({page}) => {
  const resize = width => page.setViewportSize({width, height:900});
  await resize(390);
  await page.goto(fixtureUrl("overview", "&bundle=1&broadcast_ready=1"));
  const panel = page.locator(panelTag);
  const shortcut = panel.locator(".broadcast-shortcut");
  const message = panel.locator("#broadcast-message");
  const refresh = panel.locator("[data-overview-refresh='']");
  await expect(shortcut).toHaveText("Send a broadcast");
  await shortcut.focus();
  await resize(801);
  await expect(panel.locator(".overview-page-intro h1")).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(refresh).toBeFocused();
  await resize(390);
  await expect(refresh).toBeFocused();
  await resize(801);
  await message.fill("Keep this draft");
  await resize(390);
  await expect(shortcut).toBeFocused();
  await shortcut.click();
  await expect(message).toHaveValue("Keep this draft");
  await message.focus();
  await resize(801);
  await resize(390);
  await expect(message).toBeFocused();
});

test("Diagnostics constrains a long model identifier independently of the assistant name", async ({page}) => {
  await page.goto(fixtureUrl("usage-maintenance/diagnostics", "&bundle=1"));
  const panel = page.locator(panelTag);
  await expect(panel.locator("#test-agent")).toBeVisible();
  for (const width of [801, 820]) {
    await page.setViewportSize({width, height:900});
    for (const [title, model] of [["Kitchen assistant", "model".repeat(25)], ["Küchenassistent".repeat(8), "gpt-5-mini"]]) {
      await panel.evaluate((host, data) => {
        Object.assign(host._selectedAgent(), data);
        host._render();
      }, {title, model});
      await expect(panel.locator(".agent-picker small")).toContainText(model);
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    }
  }
});

test("Overview separates loading, failure, recovery and provider guidance on phones", async ({page}) => {
  await page.setViewportSize({width:390, height:900});
  await page.goto(fixtureUrl("guide", "&bundle=1&broadcast_ready=1"));
  const panel = page.locator(panelTag);
  await expect(panel.locator(".guide-search")).toBeVisible();
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    const gate = new Promise(resolve => { host.releaseChecks = resolve; });
    let fail = true;
    host.hass.callWS = async request => {
      const result = await call(request);
      if (request.section !== "overview" || request.action !== "detail") return result;
      await gate;
      if (request.kind === "knowledge") result.setup_health.knowledge.source_count = 1;
      if (request.kind === "guest_mode" && fail) {
        fail = false;
        throw new Error("Guest status unavailable");
      }
      return result;
    };
    return host._navigate("overview");
  });
  const summary = panel.locator(".setup-health-summary");
  await expect(panel.locator(".setup-health-pending")).toBeVisible();
  await expect(summary).toContainText("Checking setup");
  await expect(summary).not.toContainText("unavailable");
  await panel.evaluate(host => host.releaseChecks());
  await expect(summary).toContainText("Status incomplete");
  await expect(panel.locator(".overview-warnings")).toContainText("Guest Mode could not be loaded");
  await panel.getByRole("button", {name:"Retry Guest Mode"}).click();
  await expect(summary).toContainText("Core setup ready");
  await panel.evaluate(host => {
    host._result.setup_health.provider_runtime.client_loaded = false;
    host._render();
  });
  await expect(panel.locator(".configuration-health-issues")).toContainText("Provider runtime could not be loaded");
  // If the warning clears while its action has keyboard focus, the action
  // moves into the collapsed details. Keep a visible tab stop at that point.
  const liveTest = panel.getByRole("button", {name:"Run live test"});
  await liveTest.focus();
  await panel.evaluate(host => {
    host._result.setup_health.provider_runtime.client_loaded = true;
    host._render();
  });
  const details = panel.locator("#overview-health-details");
  await expect(details.locator("summary")).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(liveTest).toBeVisible();
  await liveTest.click();
  await expect(panel.locator("#test-agent")).toBeVisible();
});

test("Overview follows a manually refreshed Guest Mode start and expiry across tab visibility", async ({page}) => {
  await page.clock.install();
  await page.goto(fixtureUrl("overview", "&bundle=1"));
  const panel = page.locator(panelTag);
  const guest = panel.locator('[data-overview-section="guest-mode"] strong');
  await expect(guest).toHaveText("Inactive");
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    const start = Date.now() + 5000, end = start + 5000;
    Object.defineProperty(document, "hidden", {configurable:true, get:() => host.background});
    host.hass.callWS = async request => {
      const result = await call(request);
      if (request.section === "overview" && request.kind === "guest_mode") {
        const scheduled = Date.now() < start;
        const active = !scheduled && Date.now() < end;
        result.agent.guest_mode = {
          state:scheduled ? "scheduled" : active ? "active" : "inactive",
          scheduled, currently_active:active,
          active_from:new Date(start).toISOString(), active_until:new Date(end).toISOString(),
        };
      }
      return result;
    };
  });
  await panel.getByRole("button", {name:"Refresh Overview", exact:true}).click();
  await expect(guest).toHaveText("Scheduled");
  await page.clock.fastForward(5500);
  await expect(guest).toHaveText("Active");
  await panel.evaluate(host => { host.background = true; });
  await page.clock.fastForward(5500);
  await expect(guest).toHaveText("Active");
  await panel.evaluate(host => {
    host.background = false;
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await expect(guest).toHaveText("Inactive");
});
