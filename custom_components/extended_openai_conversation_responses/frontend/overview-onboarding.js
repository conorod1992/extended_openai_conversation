import {captureOverviewFocus, restoreOverviewFocus} from "./overview-focus.js";
import {captureAuthentication} from "./authentication-presentation.js";

const STORAGE_VERSION = 1;
const STORAGE_PREFIX = `extended-openai-getting-started-v${STORAGE_VERSION}`;
const fallbackReviews = new Map();

const STEP_ACTIONS = {
  assistant_model: {page: "assistant", subsection: "model-responses", target: "config-chat_model"},
  instructions: {page: "assistant", subsection: "prompt-context", target: "prompt-editor"},
  home_assistant_access: {page: "capabilities", subsection: "home-assistant", target: ""},
  connection_test: {page: "usage-maintenance", subsection: "diagnostics", target: ""},
};

function defaultStorage() {
  try {
    return globalThis.localStorage || null;
  } catch (_) {
    return null;
  }
}

function providerLabel(value) {
  const normalized = String(value || "Provider").trim();
  if (normalized.toLowerCase() === "openai") return "OpenAI";
  if (normalized.toLowerCase() === "azure") return "Azure OpenAI";
  return normalized || "Provider";
}

function apiModeLabel(configuredMode, effectiveMode) {
  const configured = String(configuredMode || "").trim().toLowerCase();
  if (configured === "auto") return "Automatic API format";
  const mode = configured || String(effectiveMode || "").trim().toLowerCase();
  if (mode === "responses") return "Responses API";
  if (mode === "chat_completions") return "Chat Completions";
  return mode ? `${mode.replaceAll("_", " ")} API format` : "API format configured";
}

function normalizedReviewState(state = {}) {
  return {
    seen: state?.seen === true,
    completed: state?.completed === true,
    dismissed: state?.dismissed === true,
    reviewed: Array.from(new Set(Array.isArray(state?.reviewed) ? state.reviewed.filter((item) => typeof item === "string") : [])),
  };
}

export function onboardingStorageKey(agent = {}) {
  const entryId = String(agent?.entry_id || "").trim();
  const subentryId = String(agent?.subentry_id || "").trim();
  return entryId && subentryId ? `${STORAGE_PREFIX}:${entryId}:${subentryId}` : null;
}

export function readOnboardingReviewState(agent = {}, storage = defaultStorage()) {
  const key = onboardingStorageKey(agent);
  if (!key) return normalizedReviewState();
  const remembered = fallbackReviews.get(key);
  if (!storage?.getItem || remembered?.unwritten) return normalizedReviewState(remembered?.value);
  try {
    const raw = storage.getItem(key);
    return raw ? normalizedReviewState(JSON.parse(raw)) : normalizedReviewState();
  } catch (_) {
    return normalizedReviewState(remembered?.value);
  }
}

function writeOnboardingReviewState(agent, state, storage = defaultStorage()) {
  const key = onboardingStorageKey(agent);
  if (!key) return false;
  const value = normalizedReviewState(state);
  try {
    if (storage?.setItem) {
      storage.setItem(key, JSON.stringify(value));
      fallbackReviews.set(key, {value, unwritten:false});
      return true;
    }
  } catch (_) { /* Keep this document's progress if storage is unavailable. */ }
  fallbackReviews.set(key, {value, unwritten:true});
  return true;
}

export function markOnboardingSeen(agent, storage = defaultStorage()) {
  const current = readOnboardingReviewState(agent, storage);
  if (current.seen) return true;
  return writeOnboardingReviewState(agent, {...current, seen: true}, storage);
}

export function markOnboardingStepReviewed(agent, stepId, storage = defaultStorage()) {
  const current = readOnboardingReviewState(agent, storage);
  const reviewed = new Set(current.reviewed);
  reviewed.add(stepId);
  return writeOnboardingReviewState(agent, {...current, seen: true, reviewed: [...reviewed]}, storage);
}

export function completeOnboarding(agent, storage = defaultStorage()) {
  const current = readOnboardingReviewState(agent, storage);
  return writeOnboardingReviewState(agent, {...current, seen: true, completed: true}, storage);
}

export function dismissOnboarding(agent, storage = defaultStorage()) {
  const current = readOnboardingReviewState(agent, storage);
  return writeOnboardingReviewState(agent, {...current, seen: true, dismissed: true}, storage);
}

export function hasEstablishedUsage(result = {}) {
  const lifetime = result?.usage?.lifetime || {};
  return Number(lifetime.api_request_count || 0) > 0
    || Number(lifetime.conversation_count || 0) > 0
    || Number(lifetime.total_tokens || 0) > 0
    || Boolean(result?.usage?.latest);
}

function usageStatusKnown(result = {}) {
  const usage = result?.usage;
  const lifetime = usage?.lifetime;
  if (!Number.isSafeInteger(lifetime?.api_request_count) || lifetime.api_request_count < 0
      || !Number.isSafeInteger(lifetime.conversation_count) || lifetime.conversation_count < 0
      || usage.totals_available === false || usage.totals_available == null && usage.storage_warning
      || result.loading?.usage || result.stale?.usage || result.refreshing) return false;
  return !(Array.isArray(result?.load_errors)
    && result.load_errors.some((issue) => issue?.key === "usage"));
}

function accessSummary(facts, reviewed) {
  const count = facts.exposed_entity_count;
  const tools = facts.function_tools?.effective_count;
  const deviceList = facts.exposed_entities_enabled;
  if (deviceList === false && tools === 0) return {
    state: reviewed ? "ready" : "pending",
    value: "Device list and Function Tools are off",
    detail: "This is fine for chat. Exposing entities to Assist alone does not give this assistant device access.",
  };
  if (!Number.isFinite(count) || (deviceList !== true && !(tools > 0))) return {
    state: "unknown",
    value: "Assistant access not confirmed",
    detail: "Review the assistant’s device list, Function Tools and Assist exposure.",
  };
  if (count === 0) return {
    state: "warning",
    value: "No entities are exposed to Assist",
    detail: "Review Assist exposure. Leaving this at zero is valid for non-device conversations.",
  };
  return {
    state: "ready",
    value: `${count.toLocaleString()} ${count === 1 ? "entity" : "entities"} exposed to Assist`,
    detail: deviceList === true
      ? "Exposed entity context is enabled. Device control depends on the configured tools and permissions."
      : "Function Tools are configured. Which devices they can use depends on the tools and permissions.",
  };
}

export function buildGettingStarted({facts = {}, agent = {}, result = {}, reviewState = {}, isAdmin = false} = {}) {
  const review = normalizedReviewState(reviewState);
  if (!isAdmin || facts?.unavailable === true || review.completed || review.dismissed) return null;
  if (!review.seen && (!usageStatusKnown(result) || hasEstablishedUsage(result))) return null;

  const reviewed = new Set(review.reviewed);
  const runtime = facts.provider_runtime || {};
  const model = String(runtime.model || agent.model || "").trim();
  const provider = providerLabel(runtime.provider || agent.provider);
  const apiMode = apiModeLabel(runtime.configured_api_mode, facts.web_search?.effective_api_mode);
  const promptState = String(facts.prompt_state || "");
  const access = accessSummary(facts, reviewed.has("home_assistant_access"));

  const assistantReviewed = Boolean(model);
  const instructionsReviewed = promptState === "custom"
    || (promptState === "starter" && reviewed.has("instructions"));
  const accessReviewed = access.state === "ready"
    || reviewed.has("home_assistant_access");
  const connectionReviewed = reviewed.has("connection_test");

  const steps = [
    {
      id: "assistant_model",
      reviewed: assistantReviewed,
      state: assistantReviewed ? "ready" : "warning",
      title: "Assistant & model",
      value: model ? `${provider} · ${model} · ${apiMode}` : `${provider} · No model selected`,
      detail: assistantReviewed
        ? "The assistant has a model and provider configuration."
        : "Choose the model this assistant should normally use.",
      action: STEP_ACTIONS.assistant_model,
      actionLabel: "Review",
    },
    {
      id: "instructions",
      reviewed: instructionsReviewed,
      state: promptState === "empty" ? "warning" : instructionsReviewed ? "ready" : "pending",
      title: "Assistant instructions",
      value: promptState === "custom"
        ? "Custom instructions are in use"
        : promptState === "empty"
          ? "No instructions configured"
          : "Starter instructions are currently in use",
      detail: promptState === "empty"
        ? "Add system instructions before treating this setup step as complete."
        : promptState === "custom"
          ? "Permanent assistant instructions have been customised."
          : "The starter prompt is usable; review it once so you know where permanent instructions live.",
      action: STEP_ACTIONS.instructions,
      actionLabel: promptState === "empty" ? "Add instructions" : "Review",
    },
    {
      id: "home_assistant_access",
      reviewed: accessReviewed,
      title: "Home Assistant access",
      ...access,
      action: STEP_ACTIONS.home_assistant_access,
      actionLabel: "Review access",
    },
    {
      id: "connection_test",
      reviewed: connectionReviewed,
      state: connectionReviewed ? "ready" : "pending",
      title: "Test the connection",
      value: connectionReviewed ? "Diagnostics reviewed" : "Optional live test not reviewed",
      detail: "Diagnostics can send one minimal live request to the selected provider and model. Nothing runs automatically from Overview.",
      action: STEP_ACTIONS.connection_test,
      actionLabel: "Open Diagnostics",
    },
  ];

  const reviewedCount = steps.filter((step) => step.reviewed).length;
  return {
    complete: reviewedCount === steps.length,
    reviewed_count: reviewedCount,
    total_count: steps.length,
    remaining_count: steps.length - reviewedCount,
    steps,
  };
}

const STEP_ICONS = {
  ready: "mdi:check-circle-outline",
  pending: "mdi:circle-outline",
  warning: "mdi:alert-circle-outline",
  unknown: "mdi:help-circle-outline",
};

function renderGettingStarted(panel, model) {
  const steps = model.steps.map((step) => {
    const state = STEP_ICONS[step.state] ? step.state : "pending";
    const action = !step.reviewed
      ? `<button type="button" class="secondary setup-action" data-overview-focus="onboarding:${panel._e(step.id)}" data-onboarding-step="${panel._e(step.id)}" data-page="${panel._e(step.action.page)}" data-subsection="${panel._e(step.action.subsection)}" data-target="${panel._e(step.action.target || "")}">${panel._e(step.actionLabel)}</button>`
      : "";
    return `<article class="setup-check setup-check-${state}"><ha-icon class="setup-icon" icon="${STEP_ICONS[state]}" aria-hidden="true"></ha-icon><div class="setup-copy"><span>${panel._e(step.title)}</span><strong>${panel._e(step.value)}</strong><p>${panel._e(step.detail)}</p></div>${action}</article>`;
  }).join("");
  return `
    <section id="eoc-getting-started" class="getting-started" aria-label="Getting started">
      <div class="setup-heading">
        <div><span class="section-kicker"><ha-icon icon="mdi:map-marker-path"></ha-icon> First-time setup</span><h2>Getting started</h2><p>Review the core setup for this assistant. Optional capabilities such as Memory, Knowledge, Web Search and Function Tools are not required here.</p></div>
        <div class="setup-summary" role="status"><strong>${model.reviewed_count} of ${model.total_count} setup steps reviewed</strong><span>${model.remaining_count} ${model.remaining_count === 1 ? "step" : "steps"} remaining</span></div>
      </div>
      <div class="setup-grid">${steps}</div>
      <div class="getting-started-footer"><p>Configuration & health below remains the ongoing source of truth even after this one-time checklist is dismissed or completed.</p><button type="button" class="secondary getting-started-dismiss" id="eoc-dismiss-getting-started" data-overview-focus="onboarding:dismiss">Dismiss</button></div>
    </section>`;
}

export function bindGettingStarted(panel) {
  const root = panel.shadowRoot;
  if (!root) return;
  const previous = root.querySelector("#eoc-getting-started");
  const agent = panel._selectedAgent?.();
  const result = panel._result || {};
  const reviewState = readOnboardingReviewState(agent);
  const model = buildGettingStarted({
    facts: result.setup_health || {},
    agent,
    result,
    reviewState,
    isAdmin: panel._data?.is_admin === true && result.setup_health?.can_manage === true,
  });
  if (!model || model.complete) {
    if (model?.complete) completeOnboarding(agent);
    captureOverviewFocus(panel, previous);
    previous?.remove();
    if (panel._eocOverviewFocus?.key.startsWith("onboarding:")) restoreOverviewFocus(panel, root, true);
    return;
  }
  const intro = root.querySelector(".page-intro");
  if (!intro) return;
  const host = document.createElement("div");
  const markup = renderGettingStarted(panel, model).trim();
  if (previous?.__eocMarkup === markup) return;
  host.innerHTML = markup;
  const card = host.firstElementChild;
  if (!card) return;
  card.__eocMarkup = markup;
  captureOverviewFocus(panel, previous);
  previous?.remove();
  intro.insertAdjacentElement("afterend", card);
  if (panel._eocOverviewFocus?.key.startsWith("onboarding:")) restoreOverviewFocus(panel, root, true);
  markOnboardingSeen(agent);

  card.querySelectorAll("[data-onboarding-step]").forEach((button) => button.addEventListener("click", async () => {
    const authenticated = captureAuthentication(panel);
    const visited = await panel._navigate(button.dataset.page, button.dataset.subsection || null, {focus:button.dataset.target});
    if (visited && authenticated() && panel._agentId === agent?.subentry_id
        && panel._selectedAgent?.()?.entry_id === agent.entry_id) {
      markOnboardingStepReviewed(agent, button.dataset.onboardingStep);
    }
  }));
  card.querySelector("#eoc-dismiss-getting-started")?.addEventListener("click", () => {
    dismissOnboarding(agent);
    captureOverviewFocus(panel, card);
    card.remove();
    restoreOverviewFocus(panel, root, true);
  });
}
