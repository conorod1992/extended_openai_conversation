import {copyTextToClipboard} from "./clipboard.js";
import {captureConfigurationOwner, configurationSubmissionIsCurrent} from "./configuration-acknowledgement.js";
import {option, scalarSelect, switchControl} from "./form-controls.js";
import {beginOperation, invalidateOperation} from "./operation-ownership.js";

const changes = [
  "Not sure", "Updated Home Assistant", "Updated Extended OpenAI",
  "Changed assistant settings", "Changed a tool", "Changed provider or model",
];

export function supportMarkup(panel) {
  return `<section class="content-card" id="support-report">
    <h2>Prepare a support report</h2>
    <p>Use saved settings to describe a problem. Previewing stays in Home Assistant and sends nothing to your provider.</p>
    <div class="config-stack">
      ${scalarSelect({
        id:"support-change",
        label:'<span class="setting-label-row"><label dir="auto" for="support-change">What changed recently?</label></span>',
        options:changes.map((label, index) => option(panel, index, 0, label)).join(""),
      })}
      <div class="config-toggle setting">
        <span class="setting-copy"><label for="support-debug"><strong>Include latest debug summary</strong></label>
          <small id="support-hint">Uses this assistant’s latest finished Request Debugging capture. It may be a different request. Includes the outcome, last recorded step and tool receipt. No messages or images.</small>
        </span>
        ${switchControl("support-debug", false, 'aria-describedby="support-hint"')}
      </div>
    </div>
    <div class="section-actions"><button type="button" class="secondary" id="support-preview">Preview report</button></div>
    <div id="support-result" hidden>
      <label class="setting">Report preview<textarea id="support-text" readonly dir="ltr" spellcheck="false" rows="16" aria-describedby="support-review"></textarea></label>
      <small id="support-review">Review before sharing. Copying puts this text on your clipboard. Describe the problem separately and leave out keys, addresses and private messages.</small>
      <div class="section-actions">
        <button type="button" class="secondary" id="support-copy">Copy report</button>
        <button type="button" class="quiet" id="support-clear">Clear preview</button>
      </div>
    </div>
    <p role="status" id="support-status"></p>
  </section>`;
}

const api = {chat_completions:"Chat Completions", responses:"Responses"};
const steps = {
  identity_resolution:"Identify speaker", guest_policy:"Check guest access",
  continuity_resolution:"Find conversation", request_rules:"Check rules",
  request_rule_matched:"Rule matched", local_repeat:"Repeat reply",
  local_routing:"Handle locally", memory_retrieval:"Find memories",
  prompt_preparation:"Prepare prompt", provider_dispatch:"Send request",
  provider_response:"Provider response", function_tool_execution:"Run tool",
  function_tool_exchange:"Handle tool result", camera_acquisition:"Get camera image",
  camera_continuation:"Continue with image", conditional_finalizer_accepted:"Finish reply",
  conditional_finalizer_retry:"Retry final reply", speech_processing:"Prepare speech",
};
const unavailable = "Unavailable";
const category = (map, key) => typeof key === "string" && Object.hasOwn(map, key) ? map[key] : unavailable;
const version = value => typeof value === "string" && /^[0-9]{1,5}(?:\.[0-9]{1,5}){2}(?:(?:a|b|rc|\.dev)[0-9]{1,5})?$/.test(value) ? value : unavailable;

// A second allowlist keeps unexpected fields from a different backend version
// out of the preview and clipboard. The local choice never leaves this view.
export function formatSupportReport(data, change, include) {
  if (data?.schema !== 1 || data.assistant !== "conversation") throw Error("Unsupported report");
  const lines = [
    `Extended OpenAI ${version(data.integration)} · Home Assistant ${version(data.core)} · OpenAI SDK ${version(data.sdk)}`,
    "Assistant — Conversation",
    "Read-only mode — " + (data.read_only === true ? "On" : data.read_only === false ? "Off" : unavailable),
    "Provider — " + category({openai:"OpenAI", azure:"Azure", compatible:"OpenAI-compatible"}, data.provider),
    "Model — " + (data.catalogue_model === true ? "Bundled catalogue model, name withheld" : "Name withheld"),
    "Saved API — " + category({...api, auto:"Auto"}, data.configured_api),
    "Resolved API — " + category(api, data.effective_api),
    "Tool definitions (including disabled) — " + (Number.isSafeInteger(data.definitions) && data.definitions >= 0 ? data.definitions : unavailable),
    "Recent change — " + (changes[change] || changes[0]),
  ];
  if (include) {
    const run = data.capture;
    if (!run) lines.push("No finished request capture available");
    else lines.push(
      run.incomplete ? "Last finished capture (incomplete)" : "Last finished capture",
      "Request — " + category({succeeded:"Succeeded", failed:"Failed", cancelled:"Cancelled"}, run.result),
      "Last recorded step — " + category(steps, run.phase),
      "Last recorded tool receipt — " + category({
        scheduled:"Scheduled", completed:"Completed", partial:"Partly completed",
        uncertain:"Unconfirmed", rejected:"Rejected",
      }, run.effect),
      "A receipt cannot confirm the physical result.",
    );
  }
  return lines.join("\n");
}

const retire = new WeakMap();
export function retireSupport(panel) {
  invalidateOperation(panel, "support");
  retire.get(panel.shadowRoot?.querySelector("#support-report"))?.();
}

export function bindSupport(panel) {
  const section = panel.shadowRoot.querySelector("#support-report");
  if (!section || retire.has(section)) return;
  const get = name => section.querySelector("#support-" + name);
  const recent = get("change");
  const debug = get("debug");
  const preview = get("preview");
  const status = get("status");
  const result = get("result");
  const text = get("text");
  const copy = get("copy");
  let report;

  function clear(message = "") {
    invalidateOperation(panel, "support");
    report = null;
    text.value = "";
    result.hidden = true;
    preview.removeAttribute("aria-disabled");
    copy.removeAttribute("aria-disabled");
    status.textContent = message;
  }
  retire.set(section, () => {
    clear();
    recent.selectedIndex = 0;
    debug.checked = false;
  });
  const changed = () => clear(report || preview.hasAttribute("aria-disabled") ? "Preview again to use these choices." : "");
  recent.addEventListener("change", changed);
  debug.addEventListener("change", changed);
  get("clear").addEventListener("click", () => {
    clear("Preview cleared.");
    preview.focus();
  });

  const here = () => section.isConnected && panel._data?.is_admin === true &&
    !panel._eocPresentationBlocked && panel._viewKey() === "usage-maintenance/diagnostics" &&
    panel.shadowRoot.querySelector("#support-report") === section;

  preview.addEventListener("click", async () => {
    if (!here() || preview.hasAttribute("aria-disabled")) return;
    clear("Preparing report…");
    preview.setAttribute("aria-disabled", "true");
    const owner = captureConfigurationOwner(panel);
    const visit = panel._eocViewAssetToken;
    const latest = beginOperation(panel, "support");
    const change = recent.selectedIndex;
    const include = debug.checked;
    const current = () => latest() && here() && panel._eocViewAssetToken === visit &&
      configurationSubmissionIsCurrent(panel, owner) &&
      change === recent.selectedIndex && include === debug.checked;
    try {
      const data = await panel._call("diagnostics", "support_preview", {settings:{include_debug:include}});
      if (!current()) return;
      const value = formatSupportReport(data, change, include);
      report = {value, current};
      text.value = value;
      result.hidden = false;
      status.textContent = include && !data.capture
        ? "No finished capture available. The preview only includes saved settings and your recent change."
        : "Preview ready. Review the report before copying.";
      text.setSelectionRange(0, 0);
      if (panel.shadowRoot.activeElement === preview) text.focus();
      text.scrollTop = 0;
    } catch {
      if (current()) status.textContent = "Couldn’t prepare the report. Check your connection and preview again.";
    } finally {
      if (latest()) {
        preview.removeAttribute("aria-disabled");
        if (!current()) clear();
      }
    }
  });

  copy.addEventListener("click", async () => {
    if (copy.hasAttribute("aria-disabled")) return;
    if (!report?.current() || report.value !== text.value) {
      clear("Settings changed. Preview the report again.");
      preview.focus();
      return;
    }
    const {value, current} = report;
    copy.setAttribute("aria-disabled", "true");
    try {
      await copyTextToClipboard(value, navigator, document, current);
      if (current()) status.textContent = "Report copied.";
    } catch {
      if (!current()) return;
      text.focus();
      text.select();
      status.textContent = "Text selected. Use your device’s Copy command.";
    } finally {
      if (report?.current === current) copy.removeAttribute("aria-disabled");
    }
  });
}
