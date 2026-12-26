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
