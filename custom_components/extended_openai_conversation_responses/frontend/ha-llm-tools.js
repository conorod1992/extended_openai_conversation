import {filterHATools, isHALlmTool} from "./ha-llm-tools-list.js";
import {captureAuthentication} from "./authentication-presentation.js";
import {captureConfigurationSubmission} from "./configuration-acknowledgement.js";
import {cacheTimestampIsFresh} from "./management-cache.js";
export {filterHATools, haToolName, isHALlmTool, renderHAToolCard, toolDescription} from "./ha-llm-tools-list.js";

const HA_TOOL_CATALOG_TTL_MS = 30_000;

function discoveryHelp({tools, discovery: info = {}, unavailable_sources: offline = []}) {
  const hints = [];
  if (info.read_only) hints.push("This assistant is read-only. Added tools stay inactive.");
  if (info.registered_apis === 0) hints.push("No tool sources are registered. Set up Assist or a tool integration in Home Assistant.");
  if (info.disabled_mcp) hints.push("An MCP integration is disabled. Review it in Devices & services.");
  if (offline.length) hints.push("Some sources are unavailable.");
  if (info.denied_sources) hints.push("Home Assistant denied access to a source. Check account permissions.");
  if (offline.length > (info.denied_sources || 0)) hints.push("Check the integration and its server, then refresh tools.");
  if (info.invalid_tools) hints.push("A source returned an invalid tool definition. Check the integration for updates.");
  if (info.ambiguous_tools) hints.push("Some tool identities are unclear. Check for duplicate names in the original source.");
  if (info.withheld_commands) hints.push("“Send delayed actions to Function Tools” under Home Assistant & local handling hides Home Assistant’s scheduling tool.");
  if (!tools?.length && info.registered_apis !== 0) hints.push("Try another preview device or check which tools the source offers.");
  return hints.join(" ") || "Select individual tools. Future additions stay unselected.";
}

export function bindHALlmTools(panel, acknowledge) {
  if (!panel?._draft) return;
  const root = panel.shadowRoot;
  const host = root.querySelector(".tools-surface");
  if (!host || host.__eocHaBound) return;
  host.__eocHaBound = true;
  const agentId = panel._agentId, entryId = panel._selectedAgent?.()?.entry_id;
  const view = panel._viewKey?.();
  const ownsAgent = () => panel._agentId === agentId && panel._selectedAgent?.()?.entry_id === entryId;
  const captureVisit = () => {
    const authenticated = captureAuthentication(panel);
    const visit = panel._eocViewAssetToken;
    // The route generation survives rendering replacement controls within a visit.
    return () => ownsAgent() && authenticated() && panel.isConnected !== false
      && panel.shadowRoot === root && panel._viewKey?.() === view && panel._eocViewAssetToken === visit;
  };
  const load = (current = captureVisit()) => {
    if (!current()) return Promise.resolve(null);
    if (panel._haCatalogLoad?.current()) return panel._haCatalogLoad.promise;
    const request = {current, promise: null};
    panel._haCatalogLoad = request;
    const ownsLoad = () => panel._haCatalogLoad === request && request.current();
    request.promise = (async () => {
      try {
        const catalog = await panel._call("tools", "ha_catalog");
        if (!ownsLoad()) return null;
        panel._haCatalog = catalog;
        panel._haCatalogAgent = agentId;
        panel._haCatalogLoadedAt = Date.now();
        return catalog;
      } catch (error) {
        if (ownsLoad()) throw error;
        return null;
      } finally {
        if (panel._haCatalogLoad === request) panel._haCatalogLoad = null;
      }
    })();
    return request.promise;
  };
  const refresh = async () => {
    const current = captureVisit();
    const visible = () => current() && root.querySelector(".tools-surface");
    try {
      if (await load(current) && visible() && !root.querySelector("dialog[open]")) panel._render();
    } catch (err) {
      if (visible()) panel._toast(err.message, true);
    }
  };
  const catalogFresh = panel._haCatalogAgent === agentId
    && cacheTimestampIsFresh(panel._haCatalogLoadedAt, HA_TOOL_CATALOG_TTL_MS);
  if ((panel._draft.functions || []).some(isHALlmTool) && !catalogFresh && !panel._haCatalogLoad?.current()) {
    void refresh();
  }
  root.querySelector("#refresh-ha-tools")?.addEventListener("click", async (event) => {
    const button = event.currentTarget;
    if (button.disabled) return;
    button.disabled = true;
    try { await refresh(); }
    finally { if (button.isConnected) button.disabled = false; }
  });
  panel._openHALlmTools = async () => {
    const existing = root.querySelector('dialog[data-ha-llm-tools-dialog][open]');
    if (existing) { existing.focus?.(); return; }
    const currentVisit = captureVisit();
    const dialog = document.createElement("dialog");
    dialog.id = "ha-llm-tools-dialog";
    dialog.className = "editor-dialog";
    dialog.dataset.haLlmToolsDialog = "";
    dialog.setAttribute("aria-label", "Add Home Assistant tools");
    dialog.innerHTML = `<div class="dialog-header"><h2 tabindex="-1" autofocus>Add Home Assistant tools</h2></div><div class="dialog-body">
      <p>These tools are provided by Home Assistant or installed integrations. Only selected tools are added. Function Groups can help by loading tools only when needed.</p>
      <label>Preview device<select data-device><option value="">No device</option></select><small>Choose the satellite you use for device-specific tools. Each request uses its own device and permissions.</small></label>
      <p role="status" tabindex="-1" data-status>Loading available tools…</p>
      <button type="button" class="secondary" data-refresh-catalog>Refresh tools</button>
      <label>Search Home Assistant tools<input type="search" data-search placeholder="Name, description or source"></label>
      <label>Sources<select multiple data-sources aria-label="Filter by sources"></select><small>Leave sources unselected to show all sources.</small></label>
      <button type="button" class="secondary" data-reset hidden>Clear filters</button>
      <label>Function Group<select data-group><option value="">No group</option>${(panel._draft.function_groups || []).map(group => `<option value="${panel._e(group.id)}">${panel._e(group.name)}${group.enabled === false ? " (off)" : ""}</option>`).join("")}</select><small>Ungrouped tools are offered on every eligible request. Guest Mode and read-only mode block these tools.</small></label>
      <div class="actions"><button type="button" class="secondary" data-all>Select all shown</button><button type="button" class="secondary" data-clear>Clear selection</button></div>
      <div id="ha-tool-selection" data-summary role="status"></div><div data-tools></div></div>
      <div class="dialog-actions"><button type="button" class="secondary" data-cancel>Cancel</button><button type="button" data-add aria-describedby="ha-tool-selection" disabled>Add tools</button></div>`;
    const field = name => dialog.querySelector(`[data-${name}]`);
    const device = field("device"), group = field("group"), sources = field("sources"), search = field("search");
    const status = field("status"), summary = field("summary"), list = field("tools");
    const add = field("add"), cancel = field("cancel"), retry = field("refresh-catalog");
    const all = field("all"), clear = field("clear"), reset = field("reset");
    const active = () => currentVisit() && dialog.open && dialog.isConnected;
    // Identity survives filtering, catalogue reordering and panel recreation.
    const key = reference => JSON.stringify(reference, Object.keys(reference).sort());
    const selected = new Map();
    const filters = () => [...sources.selectedOptions].map(option => option.value);
    const missingOption = select => select.selectedOptions[0]?.disabled;
    const restore = (select, value, label) => {
      if (value && ![...select.options].some(option => option.value === value)) {
        const option = new Option(`Unavailable selected ${label}`, value);
        option.disabled = true;
        select.append(option);
      }
      select.value = value || "";
    };
    let available = [], shown = [], missing = [];
    let loading = false, saving = false, request = 0, catalog;
    const update = () => {
      const shownSelected = shown.filter(tool => selected.has(key(tool.reference))).length;
      const hidden = selected.size - shownSelected;
      const blocked = missingOption(device) ? "Choose an available preview device."
        : missingOption(group) ? "Choose an available Function Group or No group."
        : missing.length ? "A selected tool is unavailable or already added. Switch devices or remove unavailable selections." : "";
      summary.textContent = loading || !catalog ? ""
        : [`${shown.length} shown. ${selected.size} selected.`, blocked || (hidden ? `${hidden} hidden by filters.` : "")].join(" ");
      all.disabled = !shown.some(tool => !tool.already_added && !selected.has(key(tool.reference)));
      clear.disabled = !selected.size || loading;
      clear.textContent = missing.length ? "Remove unavailable selections" : "Clear selection";
      reset.hidden = !search.value && !filters().length;
      retry.ariaDisabled = String(loading);
      retry.textContent = loading ? "Refreshing…" : "Refresh tools";
      add.disabled = !catalog || loading || saving || !selected.size || Boolean(blocked);
      add.textContent = saving ? "Adding…" : selected.size ? `Add ${selected.size} tool${selected.size === 1 ? "" : "s"}` : "Add tools";
    };
    const render = () => {
      const allowed = new Set(available.filter(tool => !tool.already_added).map(tool => key(tool.reference)));
      missing = catalog ? [...selected.keys()].filter(id => !allowed.has(id)) : [];
      shown = filterHATools(available, search.value, filters());
      list.innerHTML = shown.map((tool, index) =>
        `<label class="group-function-choice"><input type="checkbox" data-index="${index}" ${selected.has(key(tool.reference)) ? "checked" : ""} ${tool.already_added ? "disabled" : ""}><span><strong>${panel._e(tool.name)}${tool.already_added ? " · Already added" : ""}</strong><small>${panel._e(tool.source)} · ${panel._e(tool.description)}</small></span></label>`
      ).join("") || (!catalog ? "" : available.length ? "No matching tools. Clear filters to see all tools." : "No matching tools are available in this context.");
      update();
    };
    const reload = async () => {
      if (!active() || saving) return;
      const id = ++request;
      const preview = device.value;
      catalog = null;
      available = [];
      loading = true;
      status.textContent = "Loading available tools…";
      render();
      try {
        const result = preview
          ? await panel._call("tools", "ha_catalog", {preview_device_id: preview})
          : await load(currentVisit);
        if (!active() || id !== request || !result) return;
        catalog = result;
        available = result.tools || [];
        const applied = filters();
        const names = new Set(available.map(tool => tool.source));
        sources.replaceChildren(...[...new Set([...names, ...applied])].sort().map(source =>
          new Option(names.has(source) ? source : `${source} (unavailable)`, source, false, applied.includes(source))));
        device.options.length = 1;
        for (const item of result.preview_devices || []) device.add(new Option(item.name, item.device_id));
        restore(device, preview, "device");
        status.textContent = discoveryHelp(result);
      } catch (error) {
        if (active() && id === request) {
          status.textContent = `Could not load tools. ${error.message || error} Check the preview device and refresh tools.`;
        }
      } finally {
        if (active() && id === request) {
          loading = false;
          render();
        }
      }
    };
    device.onchange = reload;
    retry.onclick = () => { if (!loading) void reload(); };
    search.oninput = sources.onchange = render;
    group.onchange = update;
    reset.onclick = () => {
      search.value = "";
      sources.selectedIndex = -1;
      search.focus();
      render();
    };
    list.onchange = event => {
      const tool = shown[event.target.dataset.index];
      if (!tool || tool.already_added || saving) return;
      if (event.target.checked) selected.set(key(tool.reference), tool.reference);
      else selected.delete(key(tool.reference));
      update();
    };
    all.onclick = () => {
      for (const tool of shown) if (!tool.already_added) selected.set(key(tool.reference), tool.reference);
      render();
      clear.focus();
    };
    clear.onclick = () => {
      if (missing.length) for (const id of missing) selected.delete(id);
      else selected.clear();
      render();
      if (clear.disabled) (all.disabled ? search : all).focus();
    };
    cancel.onclick = () => dialog.close();
    dialog.onclose = () => dialog.remove();
    add.onclick = async () => {
      if (!active() || add.disabled) return;
      const body = dialog.querySelector(".dialog-body");
      dialog.ariaBusy = "true";
      body.inert = cancel.disabled = saving = true;
      update();
      try {
        const submission = captureConfigurationSubmission(panel);
        const previewDevice = device.value;
        const result = await panel._call("tools", "ha_add", {
          tools: [...selected.values()], group_id: group.value,
          ...(previewDevice ? {preview_device_id: previewDevice} : {}),
        });
        await acknowledge(result, submission, () => {
          dialog.close();
          if (previewDevice) {
            panel._haCatalogLoad = null;
            panel._haCatalogLoadedAt = null;
          } else if (result.ha_saved) {
            const latest = panel._haCatalogAgent === agentId ? panel._haCatalog : catalog;
            panel._haCatalog = {...latest, saved: {...latest?.saved, ...result.ha_saved}};
          }
          panel._render();
          if (previewDevice && !panel._haCatalogLoad?.current()) void refresh();
        });
      } catch (error) {
        if (active()) status.textContent = error.message || String(error);
      } finally {
        dialog.ariaBusy = "false";
        body.inert = cancel.disabled = saving = false;
        update();
        if (active()) status.focus();
      }
    };
    dialog.__eocReadDraft = () => ({tools:[...selected.values()], group:group.value, device:device.value});
    dialog.__eocRestoreDraft = draft => {
      selected.clear();
      for (const reference of draft.tools || []) selected.set(key(reference), reference);
      restore(group, draft.group, "group");
      restore(device, draft.device, "device");
      if (device.value && !missingOption(device)) void reload();
      else render();
    };
    root.append(dialog);
    dialog.showModal();
    panel._captureDialogBaseline?.(dialog);
    await reload();
  };
  root.querySelector("#add-ha-tools")?.addEventListener("click", () => { void panel._openHALlmTools(); });
}
