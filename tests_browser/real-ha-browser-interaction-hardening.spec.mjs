import {expect, test} from "@playwright/test";
import {openColdHaRoute, replaceNativeYaml} from "./real-ha-shell-helpers.mjs";

const baseUrl = process.env.REAL_HA_FRONTEND_URL;
const authDataRaw = process.env.REAL_HA_FRONTEND_AUTH;

test.skip(!baseUrl || !authDataRaw, "requires the genuine Home Assistant browser harness");

async function openRoute(context, page, route) {
  return openColdHaRoute(context, page, route);
}

async function createSimpleRule(panel, name, phrase) {
  await panel.getByRole("button", {name: "Create rule", exact: true}).first().click();
  await panel.locator("#rule-name").fill(name);
  await panel.locator("#rule-phrases").fill(phrase);
  await panel.locator("#rule-match").selectOption("equals");
  await panel.locator("#rule-action-type").selectOption("model_routing");
  await panel.locator("#rule-model").fill("gpt-5-mini");
  await panel.locator("#rule-action-type").selectOption("conversation_settings");
  await panel.locator("#rule-routing-success").fill("Cross-agent pack executed");
  await panel.locator("#rule-save").click();
  await expect(panel.locator(".request-rule-card").filter({hasText:name})).toBeVisible();
}

test("stale Memory editor cannot resurrect state restored by another real HA tab", async ({context, page}) => {
  test.setTimeout(120000);
  const other = await context.newPage();
  const marker = "Browser restore authority marker";
  const preRestore = "Browser pre-restore marker";
  const staleDraft = "Browser stale draft must lose";
  try {
    const panelA = await openRoute(context, page, "data-memory/memories");
    await panelA.locator("#add-memory").click();
    await panelA.locator("#memory-content").fill(marker);
    await panelA.locator("#memory-category").fill("browser-hardening");
    await panelA.locator("#memory-save").click();
    await expect(panelA.getByText(marker, {exact:true})).toBeVisible();

    const backup = await panelA.evaluate(async host => host._call("backup", "create"));
    expect(backup.json).toBeTruthy();

    let card = panelA.locator(".list-card").filter({hasText:marker});
    await card.locator(".memory-edit-button").click();
    await panelA.locator("#memory-content").fill(preRestore);
    await panelA.locator("#memory-save").click();
    await expect(panelA.getByText(preRestore, {exact:true})).toBeVisible();

    const panelB = await openRoute(context, other, "data-memory/memories");
    card = panelA.locator(".list-card").filter({hasText:preRestore});
    await card.locator(".memory-edit-button").click();
    await panelA.locator("#memory-content").fill(staleDraft);

    await panelB.evaluate(async (host, json) => {
      const document = JSON.parse(json);
      await host._call("backup", "restore", {document, confirm:true});
    }, backup.json);

    await panelA.locator("#memory-save").click();
    await expect(panelA.locator("#memory-error")).toContainText(/changed|stale|restore/i);
    await expect(panelA.locator("#memory-content")).toHaveValue(staleDraft);

    await page.reload();
    await expect(panelA.getByText(marker, {exact:true})).toBeVisible();
    await expect(panelA.getByText(staleDraft, {exact:true})).toHaveCount(0);
    await expect(panelA.getByText(preRestore, {exact:true})).toHaveCount(0);
  } finally {
    await other.close();
  }
});

test("stale Request Rule editor cannot overwrite a backup restore from another tab", async ({context, page}) => {
  test.setTimeout(120000);
  const other = await context.newPage();
  const restoredName = "Backup restored rule authority";
  const preRestoreName = "Rule changed before restore";
  const staleName = "Stale rule editor must lose";
  try {
    const panelA = await openRoute(context, page, "capabilities/request-rules");
    await createSimpleRule(panelA, restoredName, "backup restored rule phrase");
    const backup = await panelA.evaluate(async host => host._call("backup", "create"));
    expect(backup.json).toBeTruthy();

    let card = panelA.locator(".request-rule-card").filter({hasText:restoredName});
    await card.locator(".rule-edit").click();
    await panelA.locator("#rule-name").fill(preRestoreName);
    await panelA.locator("#rule-save").click();
    await expect(panelA.locator(".request-rule-card").filter({hasText:preRestoreName})).toBeVisible();

    const panelB = await openRoute(context, other, "capabilities/request-rules");
    card = panelA.locator(".request-rule-card").filter({hasText:preRestoreName});
    await card.locator(".rule-edit").click();
    await panelA.locator("#rule-name").fill(staleName);

    await panelB.evaluate(async (host, json) => {
      await host._call("backup", "restore", {document:JSON.parse(json), confirm:true});
    }, backup.json);

    await panelA.locator("#rule-save").click();
    await expect(panelA.locator("#rule-error")).toContainText(/changed|stale|restore/i);
    await expect(panelA.locator("#rule-name")).toHaveValue(staleName);

    await page.reload();
    await expect(panelA.locator(".request-rule-card").filter({hasText:restoredName})).toBeVisible();
    await expect(panelA.locator(".request-rule-card").filter({hasText:staleName})).toHaveCount(0);
    await expect(panelA.locator(".request-rule-card").filter({hasText:preRestoreName})).toHaveCount(0);
  } finally {
    await other.close();
  }
});

test("nested Request Rule conditions can be authored through visible HA controls only", async ({context, page}) => {
  test.setTimeout(120000);
  const panel = await openRoute(context, page, "capabilities/request-rules");
  await panel.getByRole("button", {name:"Create rule", exact:true}).first().click();
  await panel.locator("#rule-name").fill("Visible nested condition rule");
  await panel.locator("#rule-phrases").fill("visible nested condition phrase");
  await panel.locator("#rule-action-type").selectOption("model_routing");
  await panel.locator("#rule-model").fill("gpt-5-mini");
  await panel.locator("#rule-action-type").selectOption("conversation_settings");
  await panel.locator("#rule-routing-success").fill("Visible nested condition matched");
  await panel.locator("#rule-add-conditions").click();

  const selector = panel.locator("#rule-condition-host > ha-selector");
  await expect(selector).toBeVisible();
  const add = selector.getByRole("button", {name:/add condition/i}).first();
  await expect(add).toBeVisible();
  await add.click();

  // Home Assistant owns these selector menus. Use their rendered controls and
  // accessible labels rather than assigning selector.value or editing YAML.
  await page.getByRole("button", {name:"Blocks", exact:true}).click();
  await page.getByRole("button", {name:/^and\b/i}).click();

  const rootRow = selector.locator("ha-automation-condition-row").first();
  const childAdd = rootRow.getByRole("button", {name:/add condition/i}).first();
  const expressions = ["{{ true }}", "{{ is_state('sun.sun', 'above_horizon') }}"];
  for (const [index, expression] of expressions.entries()) {
    await childAdd.click();
    await page.getByPlaceholder("Search", {exact:true}).fill("template");
    // Older HA uses a list item here. Both pickers show the same label.
    await page.getByText("Template", {exact:true}).click({timeout:15000});
    const editors = rootRow.locator(".cm-content[contenteditable=true]");
    await expect(editors).toHaveCount(index + 1);
    await editors.nth(index).click();
    await page.keyboard.press("ControlOrMeta+A");
    await page.keyboard.insertText(expression);
    // Tab indents a CodeMirror template. Move focus outside it to commit.
    await panel.locator("#rule-name").click();
    await expect.poll(() => selector.evaluate(element =>
      element.value[0]?.conditions?.map(item => item.value_template)
    )).toEqual(expressions.slice(0, index + 1));
  }

  await panel.locator("#rule-save").click();
  await expect(panel.locator("#rule-dialog")).toHaveJSProperty("open", false);
  const snapshot = await panel.evaluate(host => host._call("request_rules", "list"));
  const rule = snapshot.rules.find(item => item.name === "Visible nested condition rule");
  expect(rule.conditions).toHaveLength(1);
  expect(rule.conditions[0].condition).toBe("and");
  expect(rule.conditions[0].conditions).toHaveLength(2);
  expect(rule.conditions[0].conditions.every(item => item.condition === "template")).toBe(true);
  expect(rule.conditions[0].conditions.map(item => item.value_template)).toEqual(expressions);
});

test("RTL document, mixed-direction text and locale decimal input survive genuine HA saves", async ({browser}) => {
  test.setTimeout(120000);
  const context = await browser.newContext({locale:"ar-EG"});
  await context.addInitScript(() => {
    document.documentElement.lang = "ar";
    document.documentElement.dir = "rtl";
  });
  const page = await context.newPage();
  try {
    const panel = await openRoute(context, page, "assistant/prompt-context");
    await expect(page.locator("html")).toHaveAttribute("dir", "rtl");
    const prompt = panel.locator("#prompt-editor");
    const mixed = "مرحبا light.kitchen — sensor.درجة_الحرارة — اختبار 123";
    await prompt.fill(mixed);
    await panel.locator("#save-config").click();
    await expect(panel.locator(".save-bar")).toHaveCount(0);
    await page.reload();
    await expect(prompt).toHaveValue(mixed);

    await panel.evaluate(host => host._navigate("assistant", "model-responses"));
    const model = panel.locator("#config-chat_model");
    await model.fill("gpt-4.1");
    await model.press("Tab");
    const temperature = panel.locator("#config-temperature");
    const diversity = panel.locator("#config-top_p");
    const save = panel.locator("#save-config");
    await expect(temperature).toBeEnabled();
    await expect(panel.locator(".page-shell")).toHaveAttribute("lang", "en");
    await expect(panel.locator(".page-shell")).toHaveCSS("direction", "rtl");
    await expect(panel.locator(".page-intro p")).toHaveCSS("direction", "ltr");
    await expect(temperature).toHaveCSS("direction", "ltr");
    await expect(panel.locator("#detail-temperature")).toHaveCSS("direction", "ltr");
    await expect(panel.locator(".eoc-guidance-note").filter({hasText:"Automatic format resolved"})).toHaveCSS("direction", "ltr");
    await save.click();
    await expect(save).toHaveCount(0);

    const read = () => panel.evaluate(async host => (await host._call("configuration", "get")).config);
    const before = await read();
    await context.grantPermissions(["clipboard-read", "clipboard-write"], {origin:baseUrl});
    await page.evaluate(() => navigator.clipboard.writeText("0,\r\n1"));
    await temperature.selectText();
    await page.keyboard.press("ControlOrMeta+V");
    await expect(temperature).toHaveValue("0, 1");
    await save.click();
    await expect(temperature).toBeFocused();
    await expect(temperature).toHaveAttribute("aria-invalid", "true");
    expect(await read()).toMatchObject({temperature:before.temperature});
    await temperature.selectText();
    await page.keyboard.type("0,1");
    await expect(temperature).toHaveValue("0,1");
    await diversity.selectText();
    await page.keyboard.insertText("٠٫٥٫٦");
    await save.click();
    await expect(diversity).toBeFocused();
    await expect(diversity).toHaveAttribute("aria-invalid", "true");
    await expect(diversity).toHaveValue("٠٫٥٫٦");
    expect(await read()).toMatchObject({temperature:before.temperature, top_p:before.top_p});

    await diversity.selectText();
    await page.keyboard.insertText("٠٫٥");
    await save.click();
    await expect(save).toHaveCount(0);
    expect(await read()).toMatchObject({temperature:0.1, top_p:0.5});
    await page.reload();
    await expect(temperature).toHaveValue("0.1");
    await expect(diversity).toHaveValue("0.5");
  } finally {
    await context.close();
  }
});

test("IME composition preserves prompt, Knowledge, Memory, YAML comments and search input", async ({context, page}) => {
  test.setTimeout(120000);
  const compose = async (locator, value) => {
    await locator.dispatchEvent("compositionstart", {data:""});
    await locator.fill(value);
    await locator.dispatchEvent("keydown", {key:"Enter", code:"Enter", isComposing:true, keyCode:229});
    await expect(locator).toHaveValue(value);
    await locator.dispatchEvent("compositionend", {data:value});
    await expect(locator).toHaveValue(value);
  };

  let panel = await openRoute(context, page, "assistant/prompt-context");
  await compose(panel.locator("#prompt-editor"), "日本語プロンプト編集中");
  await panel.locator("#save-config").click();
  await expect(panel.locator(".save-bar")).toHaveCount(0);

  await panel.evaluate(host => host._navigate("data-memory", "knowledge"));
  await panel.locator("#add-source").click();
  await compose(panel.locator("#knowledge-title"), "知識タイトル");
  await compose(panel.locator("#knowledge-content"), "知識本文を変換中");
  await expect(panel.locator("#knowledge-dialog")).toHaveJSProperty("open", true);
  await panel.locator("#knowledge-save").click();
  await expect(panel.getByText("知識タイトル", {exact:true})).toBeVisible();

  await panel.evaluate(host => host._navigate("data-memory", "memories"));
  await panel.locator("#add-memory").click();
  await compose(panel.locator("#memory-content"), "記憶の入力候補");
  await expect(panel.locator("#memory-dialog")).toHaveJSProperty("open", true);
  await panel.locator("#memory-save").click();
  await expect(panel.getByText("記憶の入力候補", {exact:true})).toBeVisible();
  await compose(panel.locator("#list-search"), "記憶");
  await expect(panel.locator("#list-search")).toHaveValue("記憶");

  await panel.evaluate(host => host._navigate("capabilities", "functions"));
  await panel.locator("#function-add").click();
  await panel.locator("#add-tool").click();
  const yaml = panel.locator("#tool-yaml-native");
  await replaceNativeYaml(page, yaml, "spec:\n  name: ime_yaml_probe\n  description: IME YAML\n  parameters:\n    type: object\n    properties: {}\nfunction:\n  type: template\n  value_template: ok\n# 日本語コメント\n");
  const surface = yaml.locator('[contenteditable="true"], textarea').first();
  await surface.click();
  await page.keyboard.press("ControlOrMeta+End");
  await surface.dispatchEvent("compositionstart", {data:""});
  await page.keyboard.insertText("# 入力完了");
  await surface.dispatchEvent("compositionend", {data:"入力完了"});
  await expect.poll(() => yaml.evaluate(element => element.yaml)).toContain("# 入力完了");
  await expect.poll(() => yaml.evaluate(element => element.yaml)).toContain("# 日本語コメント");
  await panel.locator("#tool-save").click();
  await expect(panel.locator('[data-tool-key="ime_yaml_probe"]')).toBeVisible();
});

test("phone navigation opens a private support preview and copies only reviewed text", async ({context, page}) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"], {origin:baseUrl});
  await page.setViewportSize({width:390, height:844});
  const commands = [];
  page.on("websocket", socket => socket.on("framesent", ({payload}) => {
    if (typeof payload !== "string" || !payload.includes("diagnostics")) return;
    const message = JSON.parse(payload);
    if (message.section === "diagnostics") commands.push([message.action, message.settings]);
  }));
  const panel = await openRoute(context, page, "overview");
  await panel.locator(".mobile-destinations summary").click();
  await panel.getByRole("link", {name:"Diagnostics", exact:true}).click();
  const card = panel.locator("#support-report");
  await expect(card).toBeVisible();
  const summary = card.getByRole("switch", {name:"Include latest debug summary"});
  const preview = card.getByRole("button", {name:"Preview report"});
  const text = card.getByRole("textbox", {name:"Report preview"});
  await expect(summary).not.toBeChecked();
  await card.getByLabel("What changed recently?").selectOption({label:"Updated Home Assistant"});
  expect(commands).toEqual([]);
  await preview.press("Enter");
  await expect(text).toHaveValue(/Recent change — Updated Home Assistant/);
  expect(await text.inputValue()).not.toMatch(/capture|gpt|sk-|https?:|@/i);
  await summary.press("Space");
  await expect(text).toBeHidden();
  await preview.press("Enter");
  await expect(text).toHaveValue(/No finished request capture available/);
  const reviewed = await text.inputValue();
  expect(reviewed).toMatch(/Home Assistant \d{4}\.\d+\.\d+/);
  expect(reviewed).toMatch(/OpenAI SDK \d+\.\d+\.\d+/);
  expect(reviewed).toMatch(/Tool definitions \(including disabled\) — \d+/);
  await card.getByRole("button", {name:"Copy report"}).click();
  await expect(card.getByRole("status")).toHaveText("Report copied.");
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(reviewed);
  await card.getByRole("button", {name:"Clear preview"}).click();
  await expect(preview).toBeFocused();
  expect(commands).toEqual([
    ["support_preview", {include_debug:false}],
    ["support_preview", {include_debug:true}],
  ]);
});

test("real clipboard round-trip preserves multiline native YAML semantics", async ({context, page}) => {
  test.setTimeout(120000);
  await context.grantPermissions(["clipboard-read", "clipboard-write"], {origin:baseUrl});
  const panel = await openRoute(context, page, "capabilities/functions");
  await panel.locator("#function-add").click();
  await panel.locator("#add-tool").click();
  const editor = panel.locator("#tool-yaml-native");
  await expect(editor).toBeVisible({timeout:30000});
  await expect.poll(() => editor.evaluate(element => element.yaml?.length || 0)).toBeGreaterThan(0);

  const document = "spec:\r\n  name: clipboard_yaml_probe\r\n  description: \"Unicode Δ 東京\\tTabbed\"\r\n  parameters:\r\n    type: object\r\n    properties: {}\r\nfunction:\r\n  type: template\r\n  value_template: \"line one\\nline two\"\r\n# no final newline";
  await page.evaluate(value => navigator.clipboard.writeText(value), document);
  const surface = editor.locator('[contenteditable="true"], textarea').first();
  await surface.click();
  await page.keyboard.press("ControlOrMeta+A");
  await page.keyboard.press("ControlOrMeta+V");
  await expect.poll(() => editor.evaluate(element => element.yaml)).toContain("clipboard_yaml_probe");
  await expect.poll(() => editor.evaluate(element => element.yaml)).toContain("Unicode Δ 東京");

  // Copy back from the real CodeMirror surface before saving. Newline
  // normalization is allowed; semantic text and the missing trailing newline are not.
  await surface.click();
  await page.keyboard.press("ControlOrMeta+A");
  await page.keyboard.press("ControlOrMeta+C");
  const copied = await page.evaluate(() => navigator.clipboard.readText());
  expect(copied.replace(/\r\n/g, "\n")).toBe(document.replace(/\r\n/g, "\n"));

  await panel.locator("#tool-save").click();
  await expect(panel.locator('[data-tool-key="clipboard_yaml_probe"]')).toBeVisible();
  await panel.locator('[data-tool-key="clipboard_yaml_probe"] .edit-tool').click();
  await expect.poll(() => panel.locator("#tool-yaml-native").evaluate(element => element.yaml)).toContain("line one");
  await expect.poll(() => panel.locator("#tool-yaml-native").evaluate(element => element.yaml)).toContain("line two");
});
