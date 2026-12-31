import "/tests_browser/native-selector-fixture.mjs";
import {createBackupTransferBackend} from "/tests_browser/backup-transfer-harness.mjs";
import {createStateBackend} from "/tests_browser/harness-state.mjs";

const params = new URLSearchParams(location.search);
// The default HA theme values used by the EOAI text and surface tokens.
// https://github.com/home-assistant/frontend/blob/dev/src/resources/theme/color/color.globals.ts
const fixtureThemes = {
  light:["#212121","#727272","#fafafa","#e5e5e5","#fff","rgb(0 0 0 / 12%)"],
  dark:["#e1e1e1","#9b9b9b","#111","#282828","#1c1c1c","rgb(225 225 225 / 12%)"],
};

const fixtureTheme = params.get("theme");
if (Object.hasOwn(fixtureThemes, fixtureTheme)) {
  const root = document.documentElement;
  const names = ["primary-text", "secondary-text", "primary-background", "secondary-background", "card-background", "divider"];
  root.style.colorScheme = fixtureTheme;
  names.forEach((name, index) => root.style.setProperty("--" + name + "-color", fixtureThemes[fixtureTheme][index]));
  root.style.setProperty("--primary-color", "#009ac7");
}
const route = params.get("route") || (location.pathname.startsWith("/extended-openai/") ? location.pathname.slice("/extended-openai/".length) : "guide");
const isAdmin = params.get("admin") !== "0";
let failCatalogueOnce = params.get("fail_catalogue_once") === "1";
const predefine = params.get("predefine") === "1";
const agentCount = params.get("agents") === "0" ? 0 : Math.max(1, Math.min(100, Number.parseInt(params.get("agents") || "1", 10) || 1));
const backend = createStateBackend({partialOverview: params.get("partial") === "1", failConfigurationOnce: params.get("fail_config_once") === "1", seedConversations: params.get("seed_conversations") === "1", seedUsageBoundary: params.get("usage_boundary") === "1", seedQuietReplacement: params.get("quiet_replacement") === "1"});
const backupTransfer = createBackupTransferBackend(backend);
const managementType = "extended_openai_conversation_responses/management";
const backupTransferType = "extended_openai_conversation_responses/management/backup_transfer";
const broadcastType = "extended_openai_conversation_responses/broadcast";
const requestDebugType = "extended_openai_conversation_responses/request_debug";
const modelCatalogType = "extended_openai_conversation_responses/model_catalog";
const credentialType = "extended_openai_conversation_responses/management/update_api_key";
const calls = [];
const broadcastReady = params.get("broadcast_ready") === "1";
const broadcastSatellites = broadcastReady
  ? [{id:"assist_satellite.kitchen", name:"Kitchen", state:"idle"}]
  : [];
const broadcast = {enabled: broadcastReady, builtin_voice_command:true, history: []};
history.replaceState({}, "", `/extended-openai/${route}${location.hash}`);

const hass = {
  themes: {darkMode: params.get("theme") === "dark"},
  config: {time_zone: "Europe/Dublin"},
  callWS: async (message) => {
    calls.push(structuredClone(message));
    if (message.type === managementType && message.action === "agents" && !message.section) {
      if (failCatalogueOnce) {
        failCatalogueOnce = false;
        throw new Error("Initial assistant catalogue unavailable");
      }
      const primary = backend.agent();
      if (isAdmin) {
        primary.provider_revision = "fixture-revision";
        primary.provider_validation_skipped = params.get("skip_provider_probe") === "1";
      }
      return {is_admin: isAdmin, agents: Array.from({length:agentCount}, (_, index) => index === 0 ? primary : {
        ...primary, entry_id:params.get("shared_entry") === "1" ? primary.entry_id : `scale-entry-${index}`,
        subentry_id:`scale-agent-${index}`, title:`Scale agent ${index}`,
      }), scopes: backend.scopes()};
    }
    if (message.type === backupTransferType) return backupTransfer(message);
    if (message.type === requestDebugType) return backend.debugCall(message);
    if (message.type === broadcastType) {
      if (message.action === "status") return {enabled:broadcast.enabled, can_manage:isAdmin, has_pending:broadcast.history.some(item => item.status === "queued")};
      if (message.action === "snapshot") return {enabled: broadcast.enabled, builtin_voice_command:broadcast.builtin_voice_command, can_manage: isAdmin, retry_token: broadcastReady ? "a".repeat(32) + ":1234" : "fixture-window", catalog: {satellites: broadcastSatellites, areas: []}, history: structuredClone(broadcast.history)};
      if (message.action === "set_enabled") {
        if (!isAdmin || typeof message.enabled !== "boolean") throw new Error("Invalid EOAI Broadcast setting request");
        broadcast.enabled = message.enabled;
        return {enabled: broadcast.enabled};
      }
      if (message.action === "set_builtin_voice_command") {
        if (!isAdmin || typeof message.enabled !== "boolean") throw new Error("Invalid EOAI Broadcast setting request");
        broadcast.builtin_voice_command = message.enabled;
        return {builtin_voice_command:broadcast.builtin_voice_command};
      }
      if (message.action === "send") {
        if (!isAdmin || !String(message.message || "").trim() || (!message.whole_home && !message.entity_ids?.length)) throw new Error("Invalid EOAI Broadcast send request");
        const item = {message: message.message, status: "queued", entity_ids: message.entity_ids || []};
        broadcast.history.unshift(item);
        if (broadcastReady) return {
          id:"fixture-admission",
          targets:message.whole_home ? broadcastSatellites.map(satellite => satellite.id) : message.entity_ids,
        };
        return structuredClone(item);
      }
      throw new Error(`Unsupported EOAI Broadcast fixture request: ${JSON.stringify(message)}`);
    }
    if (message.type === modelCatalogType) {
      if (!["lookup", "check", "update", "apply", "reset"].includes(message.action)) throw new Error(`Unsupported EOAI model catalogue fixture request: ${JSON.stringify(message)}`);
      if (message.model !== undefined && typeof message.model !== "string") throw new Error("Model catalogue model must be a string");
      return {catalog_version: 1, update_available: false, last_error: null, model_capabilities: {}, model_metadata: {}, catalog_models: [], reasoning_effort_options: ["low", "medium", "high"]};
    }
    if (message.type === credentialType) {
      if (!isAdmin || typeof message.entry_id !== "string" || !String(message.api_key || "").trim()) throw new Error("Invalid EOAI credential fixture request");
      return {status: "updated", entry_id: message.entry_id, updated:true, validation_performed:params.get("skip_provider_probe") !== "1", reload_requested:true, provider_revision:"updated-revision"};
    }
    if (message.type !== managementType) {
      if (message.type?.startsWith("extended_openai_conversation_responses/")) throw new Error(`Unsupported EOAI fixture WebSocket type: ${JSON.stringify(message)}`);
      return {};
    }
    return backend.call(message);
  },
};

window.browserHarness = {calls, hass, getState: backend.state, resetState: backend.reset, windowErrors: [], rejections: []};
window.addEventListener("error", (event) => window.browserHarness.windowErrors.push(String(event.error || event.message)));
window.addEventListener("unhandledrejection", (event) => window.browserHarness.rejections.push(String(event.reason)));

let panel;
if (predefine) {
  panel = document.createElement("extended-openai-management-panel");
  panel.narrow = false;
  panel.hass = hass;
  panel.route = {path: location.pathname};
  document.body.append(panel);
}
const frontendRoot = "/custom_components/extended_openai_conversation_responses/frontend/";
if (params.get("bundle") === "1") {
  const manifest = await (await fetch(`${frontendRoot}dist/manifest.json`)).json();
  const entry = Object.values(manifest).find((item) => item.isEntry && item.name === "management");
  await import(`${frontendRoot}dist/${entry.file}`);
} else {
  await import(`${frontendRoot}management-panel.js`);
}
if (!panel) {
  panel = document.createElement("extended-openai-management-panel");
  document.body.append(panel);
  panel.hass = hass;
}
window.browserHarness.panel = panel;
// Home Assistant supplies a new route property when its browser history changes.
window.addEventListener("popstate", () => {
  const mounted = document.querySelector("extended-openai-management-panel");
  if (mounted) mounted.route = {path: location.pathname};
});
