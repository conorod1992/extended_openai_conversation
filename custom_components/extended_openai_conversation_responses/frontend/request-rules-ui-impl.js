import {requestInputs} from "./request-rule-response-summary.js";
import {requestRuleMutationNeedsRecovery} from "./request-rule-acknowledgement.js";
import {watchSelectorYaml, assertSelectorYamlReady, isSelectorValueEvent} from "./native-selector-drafts.js";
import {hasRoutingCapture, setReasoningOptions, syncRequestRuleRoutingControls} from "./request-rule-routing-controls.js";
import {beginOperation} from "./operation-ownership.js";
import {presentAcknowledgedMutation, captureConfigurationOwner, configurationSubmissionIsCurrent} from "./configuration-acknowledgement.js";
import {dialogState, setDialogBaseline} from "./management-dialogs.js";
import {same} from "./unsaved-state.js";
export {syncRequestRuleRoutingControls} from "./request-rule-routing-controls.js";
import {applyRequestRuleMutation, matchingControls, recoverRequestRuleMutation} from "./request-rules-ui-core.js";
export {recoverRequestRuleMutation, reconcileRequestRules, renderRequestRules} from "./request-rules-ui-core.js";

// One displayed line is one alternative; preserve authored bytes on unrelated edits.
export const phraseEditorText = phrases => phrases.map(value => value.replace(/\r\n?|\n/g, " ")).join("\n");
export const phraseEditorValues = (text, original = []) => text === phraseEditorText(original)
  ? [...original] : text.split("\n").map(value => value.trim()).filter(Boolean);

// Compare against the DOM's newline representation without rewriting an
// unchanged imported response. Native textareas expose CR/CRLF as LF.
export const ruleResponseValue = (text, original) => typeof original === "string"
  && text === original.replace(/\r\n?/g, "\n") ? original : text;

// HTML maxlength counts UTF-16 units and can truncate a valid paste. Match
// Python's character count on the submitted text, keeping the draft intact.
export function validateRuleText(name, custom) {
  if (Array.from(name.trim()).length > 120) throw new Error("Rule name must be 120 characters or fewer.");
  if (custom !== undefined && Array.from(custom).length > 2048) throw new Error("Custom request must be 2048 characters or fewer.");
}

const requiresFunctionResponseReview = diagnostic => diagnostic?.startsWith("Function response format changed.");

export function applySentencePatternHelper(value, selectionStart, selectionEnd, kind) {
  const start = Math.max(0, Math.min(Number(selectionStart) || 0, value.length));
  const end = Math.max(start, Math.min(Number(selectionEnd) || start, value.length));
  const selected = value.slice(start, end);
  let snippet;
  let editStart;
  let editEnd;
  if (kind === "optional") {
    const inner = selected || "optional words";
    snippet = `[${inner}]`;
    editStart = start + 1;
    editEnd = editStart + inner.length;
  } else if (kind === "choice") {
    const inner = selected ? `${selected}|alternative` : "one|two";
    snippet = `(${inner})`;
    editStart = start + 1;
    editEnd = editStart + inner.length;
  } else if (kind === "variable") {
    const name = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/.test(selected) ? selected : "name";
    snippet = `{${name}}`;
    editStart = start + 1;
    editEnd = editStart + name.length;
  } else if (kind === "range") {
    const name = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/.test(selected) ? selected : "level";
    snippet = `{${name}=0..100}`;
    editStart = start + 1;
    editEnd = editStart + name.length;
  } else {
    throw new Error(`Unknown sentence-pattern helper: ${kind}`);
  }
  return {
    value: `${value.slice(0, start)}${snippet}${value.slice(end)}`,
    selectionStart: editStart,
    selectionEnd: editEnd,
  };
}

export function requestRulesDialog() {
  return `<dialog id="rule-dialog" class="editor-dialog wide request-rule-dialog" aria-labelledby="rule-dialog-title">
<form id="rule-form">
<div class="dialog-header"><h2 id="rule-dialog-title">Create Request Rule</h2><button type="button" class="icon rule-close" aria-label="Close">×</button></div>
<div class="dialog-body">
<div id="rule-action-repair" class="notice warning" hidden><strong>Review this rule</strong><p id="rule-action-repair-message"></p><label id="rule-native-response-repair" hidden><input id="rule-native-response-reviewed" type="checkbox">I reviewed how the rule uses Function responses</label></div>
<div id="rule-matching-repair" class="notice" hidden><strong>This rule used Continue matching</strong><p>Combine the steps you still need in this rule.</p><label><input id="rule-matching-repair-confirm" type="checkbox">Save this as a first-match rule</label></div>
<label>Rule name<input id="rule-name" required placeholder="Shopping list"></label>
<label>Group<select id="rule-group"><option value="">Ungrouped</option></select></label>
<section>
<h3>What will you say?</h3>
<label>Trigger phrases or patterns<textarea id="rule-phrases" required aria-describedby="rule-slot-help" placeholder="Add {item} to my shopping list"></textarea><small>One trigger per line. Use the same capture names in each sentence pattern.</small></label>
<p id="rule-slot-help" class="help" hidden><span id="rule-slot-list"></span></p>
<label>How should it match?<select id="rule-match"><option value="equals">Equals</option><option value="starts_with">Starts with</option><option value="ends_with">Ends with</option><option value="contains">Contains</option><option value="sentence_pattern">Sentence pattern</option></select></label>
<div id="sentence-pattern-builder" class="section-actions" hidden><span class="help">Insert pattern:</span><button type="button" class="secondary pattern-helper" data-pattern-helper="optional">Optional</button><button type="button" class="secondary pattern-helper" data-pattern-helper="choice">Choice</button><button type="button" class="secondary pattern-helper" data-pattern-helper="variable">Capture</button><button type="button" class="secondary pattern-helper" data-pattern-helper="range">Number range</button></div>
<div id="sentence-pattern-help" hidden><details class="eoc-details-base"><summary>Sentence-pattern syntax reference</summary><p>Use <code>[optional words]</code>, <code>(one|two)</code>, <code>{room}</code>, <code>{room=kitchen|bedroom}</code>, or <code>{level=0..100}</code>. Escape syntax characters with <code>\\</code>.</p></details></div>
</section>
<section id="rule-conditions-section"><h3>Only when</h3><button type="button" class="secondary" id="rule-add-conditions" aria-controls="rule-conditions-body">Add conditions — optional</button><div id="rule-conditions-body" hidden><p class="help">When these Home Assistant conditions are false, skip to the next rule.</p><div id="rule-condition-host"></div></div></section>
<section>
<h3>What should happen?</h3>
<label>Behaviour<select id="rule-action-type"><option value="local_action">Run actions locally</option><option value="model_routing">Send request to AI</option><option value="conversation_settings">Change AI settings for this conversation</option></select></label>
<div id="rule-local-config">
<div id="rule-action-sequence-host"></div>
<p class="help">To generate a reply using action results or templates, add a <strong>Set conversation response</strong> action.</p>
<p id="rule-action-slot-help" class="help" hidden>Capture variables in actions <code id="rule-action-slot-list"></code></p>
<label class="matching-setting"><span class="matching-copy"><span class="matching-title" id="rule-handoff-title">Continue to AI</span><small id="rule-handoff-help" role="status">Leave off for a local reply. Turn on to choose an answer only or allow tools.</small></span><span class="switch-control"><input id="rule-local-continue-to-ai" type="checkbox" role="switch" aria-labelledby="rule-handoff-title" aria-describedby="rule-handoff-help"><span class="switch-track" aria-hidden="true"></span></span></label>
</div>
<div id="rule-routing-config" hidden>
<p class="help" id="rule-routing-scope-help" hidden>The assistant acknowledges the change locally. These settings apply for the rest of this conversation.</p>
<label class="config-toggle setting"><strong>Reset AI settings to defaults</strong><span class="switch-control"><input id="rule-reset" type="checkbox" role="switch"><span class="switch-track" aria-hidden="true"></span></span></label>
<div class="form-grid rule-routing-fields">
<label><span id="rule-model-title">Model</span><input id="rule-model" placeholder="Keep current model" aria-labelledby="rule-model-title" aria-describedby="rule-model-help"><small id="rule-model-help"></small></label>
<label>Reasoning effort<select id="rule-reasoning"><option value="">Keep current</option><option value="low">Low</option><option value="medium">Medium</option><option value="high">High</option></select></label>
<label id="rule-azure-model-label" hidden>Underlying Azure model<input id="rule-azure-model" placeholder="gpt-4.1-mini"><small>Enter the model behind a custom deployment name.</small></label>
<label id="rule-routing-scope-label">Apply settings to<select id="rule-scope"><option value="request">This request only</option><option value="conversation">This and subsequent requests in the conversation</option></select></label>
</div></div>
<div id="rule-ai-input-settings" hidden>
<label>What should be sent to AI?<select id="rule-ai-input-mode"><option value="original">Original request</option><option value="capture">Send only a captured value</option><option value="custom">Send a custom request</option></select></label>
<label id="rule-ai-capture-label" hidden>Captured value<select id="rule-ai-input-capture" aria-describedby="rule-ai-input-help"></select></label>
<p id="rule-ai-input-help" class="help" hidden></p>
<label id="rule-ai-custom-label" hidden><span id="rule-ai-custom-title">Custom request</span><textarea id="rule-ai-input-custom" rows="4" aria-labelledby="rule-ai-custom-title" aria-describedby="rule-ai-custom-help"></textarea><small id="rule-ai-custom-help"></small></label>
<h4>Context and tools for this request only</h4>
<p class="help">These settings do not change assistant permissions or remove information already shared in this conversation.</p>
<p class="help">For questions about current device states, leave one or both of the first two settings at the assistant default.</p>
<div class="form-grid">${requestInputs.map(([key,label,help]) => `<div><label>${label}<select id="rule-skip-${key}" aria-describedby="rule-help-${key}"><option value="default">Use assistant default</option><option value="skip">Skip</option></select></label><small id="rule-help-${key}">${help}</small></div>`).join("")}</div>
</div>
</section>
<section id="rule-response-section">
<h3>What should the assistant say?</h3>
<div id="rule-local-responses" class="form-grid">
<label>Success response<textarea id="rule-success" rows="2">Done</textarea><small>Used after successful local completion or Stop.<span data-rule-response-captures></span></small></label>
<label>Failure response<textarea id="rule-failure" rows="2">Sorry, that did not work</textarea><small>Used when a local action fails.<span data-rule-response-captures></span></small></label>
</div>
<label id="rule-routing-response" hidden>Acknowledgement<textarea id="rule-routing-success" rows="2">Updated</textarea><small>Spoken when the settings change.<span data-rule-response-captures></span></small></label>
</section>
<details id="rule-advanced" class="advanced-context-formatting eoc-details-base"><summary>Advanced matching settings</summary><label>Matching behaviour<select id="rule-matching-behavior"><option value="defaults">Use default settings</option><option value="custom">Customize for this rule</option></select></label>${matchingControls("rule", {word_forms:true,wording_alternatives:true}, true)}</details>
<div id="rule-error" class="inline-error" role="alert"></div>
</div>
<div class="dialog-actions"><button type="button" class="secondary rule-close">Cancel</button><button type="submit" id="rule-save">Save</button></div>
</form>
</dialog>`;
}


export function capturedSlotNames(text) {
  // Discover editor bindings without interpreting constrained values as syntax.
  // Backend validation remains authoritative for incomplete/invalid patterns.
  const source = String(text || ""), names = new Set();
  for (let index = 0; index < source.length; index += 1) {
    if (source[index] === "\\") { index += 1; continue; }
    if (source[index] !== "{") continue;
    let body = "", closed = false;
    while (++index < source.length) {
      if (source[index] === "\\") {
        body += source[index];
        if (++index < source.length) body += source[index];
      } else if (source[index] === "}") {
        closed = true;
        break;
      } else body += source[index];
    }
    const name = body.split("=", 1)[0].trim();
    if (closed && /^[A-Za-z_][A-Za-z0-9_]{0,63}$/.test(name)) names.add(name);
  }
  return [...names];
}

const MAX_TRIGGER_VARIANTS = 25;
const MAX_TRIGGER_CHARACTERS = 200;
const MAX_PATTERN_DEPTH = 8;
const TRIGGER_LENGTH_HELP = "Use up to 25 triggers and 200 characters per trigger.";

export function commonCapturedSlotNames(text, reportLimit = () => {}) {
  const source = String(text || "");
  // Bound raw drafts before splitting, including UTF-16 surrogate pairs and CRLF.
  if (source.length > MAX_TRIGGER_VARIANTS * (MAX_TRIGGER_CHARACTERS * 2 + 2)) {
    reportLimit(TRIGGER_LENGTH_HELP);
    return [];
  }
  const variants = source.split("\n").map(line => line.trim()).filter(Boolean);
  if (variants.length > MAX_TRIGGER_VARIANTS ||
      variants.some(variant => Array.from(variant).length > MAX_TRIGGER_CHARACTERS)) {
    reportLimit(TRIGGER_LENGTH_HELP);
    return [];
  }
  if (!variants.length) return [];
  const required=(variant)=>{
    let index=0;
    const sequence=(closing=null,depth=0)=>{
      if (depth > MAX_PATTERN_DEPTH) {
        reportLimit("Use at most 8 nesting levels in a sentence pattern.");
        return null;
      }
      const branches=[];
      let closed=false;
      let names=new Set();
      while(index<variant.length){
        const char=variant[index++];
        if(char==="\\"){index++;continue;}
        if(char===closing){branches.push(names);closed=true;break;}
        if(char===")"||char==="]")return null;
        if(char==="|"&&closing===")"){branches.push(names);names=new Set();continue;}
        if(char==="("||char==="["){
          const nested=sequence(char==="("?")":"]",depth+1);
          if(nested===null)return null;
          if(char==="(")for(const name of nested)names.add(name);
          continue;
        }
        if(char==="{"){
          let body="",closed=false;
          while(index<variant.length){
            const next=variant[index++];
            if(next==="\\"&&index<variant.length){body+=next+variant[index++];continue;}
            if(next==="}"){closed=true;break;}
            body+=next;
          }
          if(!closed)return null;
          const name=body.split("=",1)[0].trim();
          if(/^[A-Za-z_][A-Za-z0-9_]{0,63}$/.test(name))names.add(name);
        }
      }
      if(closing&&!closed)return null;
      if(!closing)branches.push(names);
      const common=new Set(branches[0]||[]);
      for(const branch of branches.slice(1))for(const name of common)if(!branch.has(name))common.delete(name);
      return common;
    };
    const names=sequence();
    return names===null?[]:[...names];
  };
  const requiredByVariant = variants.map(required);
  return requiredByVariant[0].filter(name => requiredByVariant.every(names => names.includes(name)));
}



const editorTranslations = new WeakMap();
const translationLanguage = hass => hass?.language || hass?.locale?.language;

export function ensureRequestRuleTranslations(panel) {
  const hass = panel.hass || panel._hass;
  if (!hass?.loadFragmentTranslation) return Promise.resolve();
  const language = translationLanguage(hass);
  const cached = editorTranslations.get(panel);
  if (cached?.language === language && cached.connection === hass.connection) return cached.promise;
  const record = {language, connection:hass.connection, promise:null};
  const current = () => editorTranslations.get(panel) === record
    && (panel.hass || panel._hass)?.connection === record.connection
    && translationLanguage(panel.hass || panel._hass) === record.language;
  record.promise = Promise.resolve(hass.loadFragmentTranslation("config")).then(localize => {
    if (!current()) return;
    panel.shadowRoot.querySelectorAll("#rule-condition-host ha-selector, #rule-action-sequence-host ha-selector").forEach(selector => {
      selector.hass = localize ? {...(panel.hass || panel._hass), localize} : (panel.hass || panel._hass);
    });
  }).catch(error => {
    if (!current()) return;
    editorTranslations.delete(panel);
    panel._toast?.(`Unable to load Home Assistant editor labels: ${error.message || String(error)}`, true);
  });
  editorTranslations.set(panel, record);
  return record.promise;
}

export function createRequestRuleActionSelector(panel, host) {
  const actionSelector = host.ownerDocument.createElement("ha-selector");
  actionSelector.hass = panel._hass;
  actionSelector.selector = {action:{}};
  actionSelector.value = [];
  actionSelector.addEventListener("value-changed", (event) => {
    if (isSelectorValueEvent(actionSelector, event)) actionSelector.value = event.detail.value || [];
  });
  host.querySelector?.("ha-selector")?.__eocStopYamlDraft?.();
  host.replaceChildren(actionSelector);
  watchSelectorYaml(actionSelector);
  return actionSelector;
}

export function createRequestRuleConditionSelector(panel, host) {
  const selector = host.ownerDocument.createElement("ha-selector");
  selector.hass = panel._hass;
  selector.selector = {condition:{}};
  selector.value = [];
  selector.addEventListener("value-changed", (event) => { if (!isSelectorValueEvent(selector, event)) return; selector.value = event.detail.value || []; updateConditionLabel(panel, selector); });
  host.querySelector?.("ha-selector")?.__eocStopYamlDraft?.();
  host.replaceChildren(selector);
  watchSelectorYaml(selector);
  updateConditionLabel(panel, selector);
  return selector;
}

function updateConditionLabel(panel, selector) {
  void labelConditionAddControl(panel, selector).catch(error => {
    if (selector.isConnected) console.warn("Unable to label the Home Assistant condition selector", error);
  });
}

async function waitForConditionLabel(panelRef, registry) {
  try {
    await registry.whenDefined("ha-selector");
    const panel = panelRef.deref();
    if (!panel?.isConnected) return;
    const selector = panel.shadowRoot?.querySelector("#rule-condition-host ha-selector");
    if (selector) await labelConditionAddControl(panel, selector);
  } finally {
    const panel = panelRef.deref();
    if (panel) panel._eocConditionLabelPending = false;
  }
}

async function labelConditionAddControl(panel, selector) {
  // The native selector owns the plus button inside its nested shadow roots.
  // Label that control after Lit finishes rendering, without replacing its UI.
  const registry = selector.ownerDocument?.defaultView?.customElements || globalThis.customElements;
  if (!registry) return;
  if (!registry.get("ha-selector")) {
    // One weak waiter per panel: repeated renders must not retain obsolete
    // selectors while HA's lazy component definition is still unavailable.
    if (panel._eocConditionLabelPending) return;
    panel._eocConditionLabelPending = true;
    return waitForConditionLabel(new WeakRef(panel), registry);
  }

  let element = selector;
  for (const tag of ["ha-selector-condition", "ha-automation-condition"]) {
    await element.updateComplete;
    await registry.whenDefined(tag);
    element = element.shadowRoot?.querySelector(tag);
    if (!element) return;
  }
  await element.updateComplete;
  if (selector.isConnected === false) return;
  const control = element.shadowRoot?.querySelector(".buttons ha-button, .buttons ha-icon-button");
  if (!control) return;
  const label = panel._hass?.localize?.("ui.panel.config.automation.editor.conditions.add") || "Add condition";
  control.setAttribute("aria-label", label);
  control.label = label;
  await control.updateComplete;
  control.shadowRoot?.querySelector("button")?.setAttribute("aria-label", label);
}

// Selector drafts come from the HA WebSocket as JSON. Older WebViews lack
// structuredClone, but editing must still leave nested saved values untouched.
function cloneRuleDraft(value) {
  return typeof structuredClone === "function" ? structuredClone(value) : JSON.parse(JSON.stringify(value));
}

export function loadRequestRuleActions(actionSelector, rule) {
  actionSelector.value = cloneRuleDraft(rule?.action?.actions || []);
}

export function readRequestRuleActions(actionSelector) {
  return actionSelector.value || [];
}



let modelCatalogModule = null;
let modelCatalogPromise = null;
function ensureModelCatalog() {
  if (modelCatalogModule) return Promise.resolve(modelCatalogModule);
  if (!modelCatalogPromise) {
    modelCatalogPromise = import("./model-catalog.js").then((module) => {
      modelCatalogModule = module;
      return module;
    }).finally(() => { modelCatalogPromise = null; });
  }
  return modelCatalogPromise;
}

export function requestRuleCapabilityModel(panel, override = "", underlyingModel = "") {
  const result = panel._result || {}, config = result.config || {};
  const azure = result.api_provider === "azure" || (!result.api_provider && config.azure_model);
  const configured = result.configured_model || config.chat_model;
  const binding = Object.hasOwn(result,"azure_model") ? result.azure_model : config.azure_model || result.effective_model;
  const model = azure && underlyingModel ? underlyingModel
    : azure && override && override === configured && binding ? binding : override;
  return [override, underlyingModel].some(hasRoutingCapture) ? "" : model;
}

function ensureDialog(panel) {
  const root = panel.shadowRoot;
  let dialog = root.querySelector("#rule-dialog");
  if (dialog) return dialog;
  const template = document.createElement("template");
  template.innerHTML = requestRulesDialog();
  dialog = template.content.firstElementChild;
  (root.querySelector("#eoc-dialog-host") || root).append(dialog);
  return dialog;
}

function editorState(panel) {
  panel._eocRuleEditorState ||= {dialog:null, actionSelector:null, revision:null};
  return panel._eocRuleEditorState;
}

function captureRuleEditorIntent(panel) {
  const state=editorState(panel), owner=state.owner, root=panel.shadowRoot;
  const dialog=state.dialog, actionSelector=state.actionSelector, conditionSelector=state.conditionSelector;
  return ()=>owner && state.owner===owner
    && panel.shadowRoot===root && root.querySelector("#rule-dialog")===dialog
    && state.actionSelector===actionSelector && state.conditionSelector===conditionSelector;
}

function captureRuleEditorOwner(panel) {
  const owner=editorState(panel).owner, ownsIntent=captureRuleEditorIntent(panel);
  return ()=>ownsIntent() && configurationSubmissionIsCurrent(panel,owner);
}

function describeHandoff(root) {
  const help = root.querySelector("#rule-handoff-help");
  const message = !root.querySelector("#rule-local-continue-to-ai").checked
    ? "Leave off for a local reply. Turn on to choose an answer only or allow tools."
    : root.querySelector("#rule-skip-function_tools").value === "skip"
      ? "Answer only. AI can reply after the actions finish. It cannot run Function Tools for this request."
      : "AI could repeat a local action. If you only need a reply, choose Skip under Function Tools below.";
  if (help.textContent !== message) help.textContent = message;
}

function refreshEditor(panel) {
  const root=panel.shadowRoot, q=(selector)=>root.querySelector(selector);
  const behaviour = q("#rule-action-type").value;
  const local = behaviour === "local_action";
  const settingsOnly = behaviour === "conversation_settings";
  const handoff = local ? q("#rule-local-continue-to-ai").checked : !settingsOnly;
  const grammar = q("#rule-match").value === "sentence_pattern";
  const phrases = q("#rule-phrases");
  let patternLimit = "";
  const common = grammar ? commonCapturedSlotNames(phrases.value, message => { patternLimit = message; }) : [];
  const slots = grammar && !patternLimit ? capturedSlotNames(phrases.value) : [];
  if (patternLimit) phrases.setAttribute("aria-invalid","true");
  else phrases.removeAttribute("aria-invalid");
  q("#rule-local-config").hidden=!local;
  const functionChoice = q("#rule-skip-function_tools");
  const toolModes = editorState(panel);
  if (toolModes.local !== local) {
    if (toolModes.local) toolModes.after = functionChoice.value;
    else toolModes.route = functionChoice.value;
    functionChoice.value = local ? toolModes.after : toolModes.route;
    toolModes.local = local;
  }
  functionChoice.options[0].textContent = local ? "Allow tools" : "Use assistant default";
  functionChoice.options[1].textContent = local ? "Skip · Answer only" : "Skip";
  if (local) describeHandoff(root);
  q("#rule-routing-config").hidden=local;
  q("#rule-routing-scope-help").hidden=!settingsOnly;
  q("#rule-response-section").hidden=!local && !settingsOnly;
  q("#rule-local-responses").hidden=!local;
  q("#rule-routing-response").hidden=!settingsOnly;
  q("#sentence-pattern-help").hidden=!grammar;
  q("#sentence-pattern-builder").hidden=!grammar;
  q("#rule-slot-help").hidden=!patternLimit && !slots.length;
  q("#rule-slot-list").textContent=patternLimit || `Captured values: ${slots.join(", ")}`;
  q("#rule-action-slot-help").hidden=!slots.length;
  q("#rule-action-slot-list").textContent=slots.map(name=>`{{ ${name} }}`).join(", ");
  q("#rule-advanced").hidden=grammar;
  q("#rule-matching-controls").hidden=grammar||q("#rule-matching-behavior").value!=="custom";
  const aiSettings=q("#rule-ai-input-settings"), mode=q("#rule-ai-input-mode"), capture=q("#rule-ai-input-capture"), label=q("#rule-ai-capture-label"), help=q("#rule-ai-input-help");
  aiSettings.hidden=!handoff;
  q("#rule-ai-custom-label").hidden=mode.value!=="custom";
  const captureHelp = common.length ? ` Available captures: ${common.map(name=>`{${name}}`).join(", ")}.` : "";
  q("#rule-ai-custom-help").textContent=captureHelp || "Enter the request to send.";
  root.querySelectorAll("[data-rule-response-captures]").forEach(node => { node.textContent=captureHelp; });
  const previous=capture.value;
  capture.replaceChildren(...common.map((name)=>{const option=document.createElement("option");option.value=name;option.textContent=name;return option;}));
  if(previous && !common.includes(previous)){const option=document.createElement("option");option.value=previous;option.textContent=`${previous} (unavailable)`;capture.prepend(option);}
  capture.value=previous || (common.length===1 ? common[0] : "");
  label.hidden=mode.value!=="capture";
  const invalid=mode.value==="capture" && !common.includes(capture.value);
  capture.setAttribute("aria-invalid",String(invalid));
  help.hidden=!invalid;
  help.textContent="Choose a capture present in every possible match.";
  const efforts = [...q("#rule-reasoning").options].filter(option => !option.disabled).map(option => option.value).filter(Boolean);
  const model=requestRuleCapabilityModel(panel,q("#rule-model").value.trim(),q("#rule-azure-model").value.trim());
  const state=editorState(panel), latest=beginOperation(panel,"rule-model-lookup");
  const retainUnavailable = state.retainSavedRoutingEffort;
  syncRequestRuleRoutingControls(root, efforts, null, retainUnavailable);
  if(local || q("#rule-reset").checked)return;
  const ownsEditor=captureRuleEditorOwner(panel), current=()=>latest() && ownsEditor() && state.dialog.open;
  void ensureModelCatalog().then((module)=>current() ? module.lookupModelData(panel,model,"lookup",current) : null).then((data)=>{
    if(current() && data) syncRequestRuleRoutingControls(root,data.reasoning_effort_options,null,retainUnavailable);
  }).catch((err)=>{if(current())panel._toast(`Unable to load model choices: ${err.message || String(err)}`,true);});
}

function hasRuleConditions(value) {
  if (Array.isArray(value)) return value.length > 0;
  if (value && typeof value === "object") return Object.keys(value).length > 0;
  return Boolean(value);
}

function showRuleConditions(panel, visible = true, focus = false) {
  const root = panel.shadowRoot;
  root.querySelector("#rule-add-conditions").hidden = visible;
  root.querySelector("#rule-conditions-body").hidden = !visible;
  if (visible && focus) {
    const selector = editorState(panel).conditionSelector;
    selector.tabIndex = -1;
    selector.focus();
  }
}

function createRuleSelectors(panel, state, q) {
  state.actionSelector=createRequestRuleActionSelector(panel,q("#rule-action-sequence-host"));
  state.conditionSelector=createRequestRuleConditionSelector(panel,q("#rule-condition-host"));
}

export function bindRequestRuleEditor(panel) {
  const root=panel.shadowRoot, dialog=ensureDialog(panel), state=editorState(panel);
  if(state.dialog===dialog)return dialog;
  state.dialog=dialog;
  const q=(selector)=>root.querySelector(selector);
  createRuleSelectors(panel, state, q);
  q("#rule-add-conditions").addEventListener("click", () => showRuleConditions(panel, true, true));
  q("#rule-form").addEventListener("invalid", (event) => {
    if (q("#rule-conditions-body").contains(event.target)) showRuleConditions(panel);
  }, true);
  for (const id of ["action-type", "match", "local-continue-to-ai", "ai-input-mode", "ai-input-capture", "reset", "matching-behavior"]) {
    q("#rule-" + id)?.addEventListener("change", () => refreshEditor(panel));
  }
  q("#rule-skip-function_tools")?.addEventListener("change",()=>describeHandoff(panel.shadowRoot));
  const routingModelChanged = () => {
    editorState(panel).retainSavedRoutingEffort = false;
    refreshEditor(panel);
  };
  q("#rule-model")?.addEventListener("input",routingModelChanged);
  q("#rule-azure-model")?.addEventListener("input",routingModelChanged);
  q("#rule-reasoning")?.addEventListener("change",()=>syncRequestRuleRoutingControls(root));
  root.querySelectorAll(".pattern-helper").forEach((button)=>button.addEventListener("click",()=>{
    const textarea=q("#rule-phrases");
    const result=applySentencePatternHelper(textarea.value,textarea.selectionStart,textarea.selectionEnd,button.dataset.patternHelper);
    textarea.value=result.value;textarea.focus();textarea.setSelectionRange(result.selectionStart,result.selectionEnd);refreshEditor(panel);
  }));
  q("#rule-phrases")?.addEventListener("input",()=>refreshEditor(panel));
  root.querySelectorAll(".rule-close").forEach((button)=>button.addEventListener("click",()=>dialog.close()));
  q("#rule-form")?.addEventListener("submit",async(event)=>{
    event.preventDefault();
    const save=q("#rule-save");if(save.disabled)return;
    const ownsIntent=captureRuleEditorIntent(panel), ownsEditor=captureRuleEditorOwner(panel), current=()=>ownsEditor() && dialog.open;
    if(!current())return;
    if (dialog.__eocUncertainMutation || requestRuleMutationNeedsRecovery(panel, state.owner)) {
      await recoverRequestRuleMutation(panel, new Error("Close and reopen the editor against the refreshed collection before saving"), "Request Rule outcome is unknown", current);
      return;
    }
    panel._setSaving(save,true);
    try{
      const behaviour = q("#rule-action-type").value;
      const local = behaviour === "local_action";
      const settingsOnly = behaviour === "conversation_settings";
      const handoff = local ? q("#rule-local-continue-to-ai").checked : !settingsOnly;
      if (local) assertSelectorYamlReady(state.actionSelector);
      assertSelectorYamlReady(state.conditionSelector);
      const actions = local ? readRequestRuleActions(state.actionSelector) : [];
      if(local&&!actions.length)throw new Error("Add at least one action before saving this rule.");
      const previous=(panel._result?.rules||[]).find((item)=>item.id===panel._editingRuleId);
      const rules=panel._result?.rules||[];
      const inputMode = handoff ? q("#rule-ai-input-mode").value : "original";
      const name = q("#rule-name").value;
      const custom = inputMode === "custom" ? ruleResponseValue(q("#rule-ai-input-custom").value, previous?.ai_input_custom) : undefined;
      validateRuleText(name, custom);
      if(inputMode==="capture" && q("#rule-ai-input-capture").getAttribute("aria-invalid")==="true") throw new Error(q("#rule-ai-input-help").textContent);
      if(inputMode==="custom" && !custom.trim()) throw new Error("Enter a custom request.");
      if(!q("#rule-matching-repair").hidden && !q("#rule-matching-repair-confirm").checked) {
        throw new Error("Confirm the repaired rule is ready to handle the request on its own.");
      }
      const reviewFunctionResponses=Boolean(previous && requiresFunctionResponseReview(panel._result?.diagnostics?.[previous.id]));
      if (reviewFunctionResponses && !q("#rule-native-response-reviewed").checked) {
        throw new Error("Confirm that you reviewed how this rule uses Function responses.");
      }
      let routingAction;
      if (!local) {
        const reset=q("#rule-reset").checked;
        const model=reset ? "" : q("#rule-model").value;
        const azureModel=reset ? "" : (q("#rule-azure-model")?.value.trim() || "");
        const effort=reset ? "" : q("#rule-reasoning").value;
        if (settingsOnly && !reset && !model.trim() && !effort) {
          throw new Error("Choose a model or reasoning effort, or reset to defaults.");
        }
        if ([model, azureModel, effort].some(hasRoutingCapture)) {
          throw new Error("Replace routing captures with a fixed model and reasoning choice.");
        }
        routingAction={model,...(azureModel?{azure_model:azureModel}:{}),reasoning_effort:effort,scope:settingsOnly?"conversation":q("#rule-scope").value,reset,continue_to_ai:handoff,success_response:ruleResponseValue(q("#rule-routing-success").value,previous?.action?.success_response)};
      }
      const skips = handoff ? requestInputs.map(([key]) => key).filter(key => q("#rule-skip-"+key).value === "skip") : [];
      const rule={
        ...(skips.length ? {request_skips:skips} : {}),
        ai_input_mode:inputMode,
        ai_input_capture:inputMode==="capture"?q("#rule-ai-input-capture").value:null,
        ...(inputMode==="custom" ? {ai_input_custom:custom} : {}),
        name,enabled:previous?.enabled??true,
        phrases:phraseEditorValues(q("#rule-phrases").value,state.originalPhrases),match_type:q("#rule-match").value,
        action_type:local?"local_action":"model_routing",
        action:local?{actions,success_response:ruleResponseValue(q("#rule-success").value,previous?.action?.success_response),failure_response:ruleResponseValue(q("#rule-failure").value,previous?.action?.failure_response),continue_to_ai:handoff}:routingAction,
        matching_behavior:q("#rule-matching-behavior").value,
        matching:{word_forms:q("#rule-word-forms").checked,wording_alternatives:q("#rule-wording").checked},
        order:previous?.order??rules.length,conditions:state.conditionSelector.value||[],group_id:q("#rule-group").value||null,
      };
      const action=panel._editingRuleId?"update":"create";
      const ruleId=panel._editingRuleId, revision=state.revision, baseline=panel._result;
      const submitted=dialogState(dialog);
      const result=await panel._call("request_rules",action,{...(ruleId?{rule_id:ruleId}:{}),rule,revision,...(reviewFunctionResponses?{confirm:true}:{})});
      if(!current()) {
        // Retired publication cannot turn this original intent into a fresh
        // create when its authored values are recovered by another panel.
        if(ownsIntent() && dialog.open) dialog.__eocUncertainMutation = new Error("This Request Rule save completed for its previous editor owner. Reopen the saved rule before saving again.");
        return;
      }
      // Identity belongs to the commit even if keyed rendering fails.
      panel._editingRuleId=result.rule.id;
      await presentAcknowledgedMutation(panel, state.owner, "Request Rule saved", () => {
        const unchanged=same(dialogState(dialog),submitted);
        setDialogBaseline(panel,dialog.id,submitted);
        panel._editingRuleId=result.rule.id;
        q("#rule-dialog-title").textContent="Edit Request Rule";
        // Advance only this editor's own authoring baseline. A newer accepted
        // collection remains authoritative and requires the normal conflict path.
        if(panel._result===baseline || [revision,result.revision].includes(panel._result?.revision)) {
          state.revision=result.revision;
          applyRequestRuleMutation(panel,action,result,{ruleId:result.rule.id});
        }
        if(unchanged) {
          // Updating a keyed card can replace the original opener. Native modal
          // focus restoration then targets a detached button (Firefox/WebKit can
          // lose sequential Tab navigation). Restore its current counterpart.
          dialog.close();
          if(action === "update")root.querySelector(`[data-rule-key="${CSS.escape(result.rule.id)}"] .rule-edit`)?.focus();
        }
      }, result);
    }catch(err){
      // Safety evidence belongs to the exact intent even when authentication
      // retires its authority to publish collection data or feedback.
      const committed = err?.mutationOutcome === "committed";
      const needsRecovery = committed || err?.mutationOutcome === "uncertain";
      if(ownsIntent() && dialog.open && needsRecovery) dialog.__eocUncertainMutation=err;
      if(!current())return;
      if (needsRecovery) {
        await recoverRequestRuleMutation(panel, err, committed ? "Request Rule saved" : "Request Rule outcome is unknown", current);
      }
      const message = err.message || String(err);
      q("#rule-error").textContent = message;
      if (hasRuleConditions(state.conditionSelector.value)
          || /condition/i.test(`${err.code || ""} ${err.field || ""} ${message}`)) {
        showRuleConditions(panel);
      }
    }
    finally{if(ownsIntent())panel._setSaving(save,false);}
  });
  return dialog;
}

export function openRequestRuleEditor(panel,id=null) {
  const dialog=bindRequestRuleEditor(panel), root=panel.shadowRoot, q=(selector)=>root.querySelector(selector), state=editorState(panel);
  state.owner=captureConfigurationOwner(panel);
  delete dialog.__eocUncertainMutation;
  panel._setSaving(q("#rule-save"),false);
  // Native YAML children retain their own draft and mode. Each opening owns
  // fresh selectors, so Cancel cannot leak an unsaved child draft into saved data.
  createRuleSelectors(panel, state, q);
  void ensureRequestRuleTranslations(panel);
  state.revision=panel._result?.revision;
  const rule=(panel._result?.rules||[]).find((item)=>item.id===id);
  panel._editingRuleId=id;
  q("#rule-dialog-title").textContent=rule?"Edit Request Rule":"Create Request Rule";
  q("#rule-name").value=rule?.name||"";
  const diagnostic=rule ? panel._result?.diagnostics?.[rule.id] : "";
  q("#rule-action-repair").hidden=!diagnostic;
  q("#rule-action-repair-message").textContent=diagnostic || "";
  q("#rule-native-response-repair").hidden=!requiresFunctionResponseReview(diagnostic);
  q("#rule-native-response-reviewed").checked=false;
  q("#rule-matching-repair").hidden=!(rule?.continue_matching && !rule.action?.continue_to_ai);
  q("#rule-matching-repair-confirm").checked=false;
  for (const [key] of requestInputs) {
    q("#rule-skip-"+key).value = rule?.request_skips?.includes(key) ? "skip" : "default";
  }
  q("#rule-ai-input-mode").value=rule?.ai_input_mode||"original";
  q("#rule-ai-input-capture").innerHTML=rule?.ai_input_capture?`<option value="${panel._e(rule.ai_input_capture)}">${panel._e(rule.ai_input_capture)}</option>`:"";
  q("#rule-ai-input-custom").value=rule?.ai_input_custom||"";
  state.originalPhrases=[...(rule?.phrases||[])];
  q("#rule-phrases").value=phraseEditorText(state.originalPhrases);
  q("#rule-match").value=rule?.match_type||"equals";
  const legacyContinuation = !["equals","sentence_pattern"].includes(rule?.match_type);
  q("#rule-action-type").value = rule?.action_type === "model_routing"
    ? (rule.action?.continue_to_ai ?? legacyContinuation) ? "model_routing" : "conversation_settings"
    : "local_action";
  q("#rule-success").value=rule?.action?.success_response||"Done";
  q("#rule-failure").value=rule?.action?.failure_response||"Sorry, that did not work";
  const toolChoice = q("#rule-skip-function_tools");
  const toolModes = editorState(panel);
  toolModes.local = rule?.action_type !== "model_routing";
  toolModes.after = rule?.action_type === "local_action" && rule.action?.continue_to_ai ? toolChoice.value : "skip";
  toolModes.route = rule?.action_type === "model_routing" ? toolChoice.value : "default";
  toolChoice.value = toolModes.local ? toolModes.after : toolModes.route;
  q("#rule-local-continue-to-ai").checked=rule?.action_type==="local_action" ? Boolean(rule?.action?.continue_to_ai) : false;
  state.conditionSelector.value=cloneRuleDraft(rule?.conditions||[]);
  showRuleConditions(panel, hasRuleConditions(state.conditionSelector.value));
  const groupSelect=q("#rule-group");
  groupSelect.replaceChildren(...[{id:"",name:"Ungrouped"},...(panel._result?.groups||[])].map((group)=>{const option=groupSelect.ownerDocument.createElement("option");option.value=group.id;option.textContent=group.name;return option;}));
  groupSelect.value=rule?.group_id||"";
  q("#rule-model").value=rule?.action?.model||"";
  q("#rule-azure-model").value=rule?.action?.azure_model||"";
  const azure = panel._result?.api_provider === "azure";
  q("#rule-model-title").textContent = azure ? "Deployment name" : "Model";
  q("#rule-model-help").textContent = azure ? "Enter the Azure deployment name." : "Enter an exact model name.";
  q("#rule-azure-model-label").hidden=!azure && !q("#rule-azure-model").value;
  const savedEffort = rule?.action?.reasoning_effort || "";
  state.retainSavedRoutingEffort = Boolean(savedEffort);
  // Keep a saved effort representable while its model's catalogue is loading.
  const initialEfforts = [...q("#rule-reasoning").options].map(option => option.value).filter(Boolean);
  setReasoningOptions(root, [...new Set([...initialEfforts, ...(savedEffort ? [savedEffort] : [])])], savedEffort);
  q("#rule-scope").value=rule?.action?.scope||"request";
  q("#rule-reset").checked=rule?.action?.reset||false;
  q("#rule-routing-success").value=rule?.action?.success_response||"Updated";
  q("#rule-matching-behavior").value=rule?.matching_behavior||"defaults";
  q("#rule-word-forms").checked=rule?.matching?.word_forms??true;
  q("#rule-wording").checked=rule?.matching?.wording_alternatives??true;
  loadRequestRuleActions(state.actionSelector,rule);
  q("#rule-error").textContent="";
  dialog.showModal();
  refreshEditor(panel);
  panel._captureDialogBaseline?.(dialog);
}
