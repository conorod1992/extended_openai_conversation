import {MANAGEMENT_THEME} from "./management-theme.js";
import {copyTextToClipboard} from "./clipboard.js";
import {callMutation, presentAcknowledgedMutation, requireMutationAcknowledgement} from "./configuration-acknowledgement.js";
import {readOptionalStorage, writeOptionalStorage} from "./browser-storage.js";
import {DEBUG_PROVIDER_PAGE_LIMIT, debugPageText, providerPageLabel, providerPageMeta, sessionLabel} from "./debug-management.js";

const WS_TYPE = "extended_openai_conversation_responses/request_debug";
const debugElement = (panel, selector) => panel.shadowRoot.querySelector(selector);

export class ExtendedOpenAIDebugPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({mode: "open"});
    this._hass = null;
    this._agents = [];
    this._agent = null;
    this._status = null;
    this._runs = [];
    this._loading = false;
    this._error = "";
    this._toastTimer = null;
    this._revision = 0;
    this._authenticationGeneration = 0;
    this._readToken = 0;
    this._agentLoadToken = 0;
    this._mutationTail = Promise.resolve();
  }

  set hass(value) {
    const first = !this._hass;
    const changed = !first && this._observedUserId !== value.user?.id;
    const target = this._managementAgent;
    const moved = this._entryId !== target?.entry_id || this._subentryId !== target?.subentry_id;
    this._entryId = target?.entry_id;
    this._subentryId = target?.subentry_id;
    this._observedUserId = value.user?.id;
    this._hass = value;
    if (changed) this._authenticationGeneration++;
    if (!first && (changed || moved)) {
      this._revision++;
      this._agents = []; this._agent = null; this._status = null; this._runs = []; this._error = "";
    }
    this.style.colorScheme = value.themes?.darkMode ? "dark" : "light";
    if (first || changed || moved) this._loadAgents();
  }

  _e(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#039;");
  }

  async _call(action, extra = {}, agent = this._agent) {
    const send = () => this._hass.callWS({
      type: WS_TYPE,
      action,
      ...(agent ? {
        entry_id: agent.entry_id,
        subentry_id: agent.subentry_id,
      } : {}),
      ...extra,
    });
    return await (["configure", "clear"].includes(action) ? callMutation(send) : send());
  }

  disconnectedCallback() {
    this._revision++;
    this._agentLoadToken++;
    this._readToken++;
    this._eocDebugRunLoadToken = (this._eocDebugRunLoadToken || 0) + 1;
    this._cancelClear?.();
    clearTimeout(this._toastTimer);
  }

  async _loadAgents() {
    const token = ++this._agentLoadToken;
    const revision = this._revision;
    this._loading = true;
    this._render();
    try {
      const result = await this._call("agents");
      if (token !== this._agentLoadToken || revision !== this._revision) return;
      const embedded = this.hasAttribute("embedded");
      const agents = result.agents || [];
      // Management owns both IDs. A different debug catalogue must not
      // substitute the first assistant or one saved by the standalone panel.
      this._agents = embedded ? agents.filter(item => this._entryId && this._subentryId
        && item.entry_id === this._entryId && item.subentry_id === this._subentryId) : agents;
      const saved = !embedded && readOptionalStorage("extended-openai-debug-agent");
      const agent = this._agents.find(item => item.subentry_id === saved) || this._agents[0];
      await this._selectAgent(agent?.subentry_id);
    } catch (err) {
      if (token === this._agentLoadToken && revision === this._revision) this._error = err.message || String(err);
    } finally {
      if (token === this._agentLoadToken && revision === this._revision) { this._loading = false; this._render(); }
    }
  }

  async _fetchRuns(agent, revision) {
    const token = ++this._readToken;
    const current = () => token === this._readToken && revision === this._revision && agent === this._agent;
    try {
      const result = await this._call("runs", {}, agent);
      if (!current()) return;
      if (typeof result?.enabled !== "boolean") throw new Error("Debug capture status is unavailable. Refresh to retry.");
      this._status = result;
      this._runs = result.runs || [];
      this._error = "";
    } catch (err) {
      if (current()) this._error = err.message || String(err);
    } finally {
      if (current()) { this._loading = false; this._render(); }
    }
  }

  async _loadRuns() {
    const agent = this._agent;
    const revision = this._revision;
    if (!agent) return;
    await this._mutationTail;
    if (agent === this._agent && revision === this._revision) {
      this._loading = true;
      this._render();
      await this._fetchRuns(agent, revision);
    }
  }

  async _selectAgent(subentryId) {
    this._revision++;
    this._eocDebugRunLoadToken = (this._eocDebugRunLoadToken || 0) + 1;
    this._cancelClear?.();
    this._agent = this._agents.find(item => item.subentry_id === subentryId) || null;
    this._status = null;
    this._runs = [];
    this._error = "";
    if (!this._agent) {
      if (this.hasAttribute("embedded")) this._error = "The selected assistant is unavailable for debugging. Refresh or choose another assistant.";
      this._loading = false;
      this._render();
      return;
    }
    if (!this.hasAttribute("embedded")) writeOptionalStorage("extended-openai-debug-agent", this._agent.subentry_id);
    this._loading = true;
    this._render();
    await this._loadRuns();
  }

  _mutate(action, extra, agent = this._agent) {
    if (!agent) return Promise.resolve();
    const authentication = this._authenticationGeneration;
    const revision = ++this._revision;
    const current = () => revision === this._revision && agent === this._agent;
    let presentation;
    const operation = this._mutationTail.then(async () => {
      // Queued work belongs to the account that requested it, including A-B-A.
      if (authentication !== this._authenticationGeneration) return;
      try {
        const result = await this._call(action, extra, agent);
        const frames = extra.capture_camera_frames;
        requireMutationAcknowledgement(action === "clear" ? Number.isInteger(result?.deleted) && result.deleted >= 0
          : typeof result?.enabled === "boolean" && (frames === undefined || result.capture_camera_frames === frames), "updating debugging");
        if (current() && action === "configure") {
          this._status = {...this._status, ...result};
          this._render();
        }
        const message = action === "clear" ? "Debug captures cleared"
          : (frames === undefined ? "Request debugging" : "Camera frame capture")
            + ((frames ?? result.enabled) ? " enabled" : " disabled");
        presentation = presentAcknowledgedMutation(this, current, message, () => this._fetchRuns(agent, revision), result);
      } catch (err) {
        if (current()) {
          presentation = this._fetchRuns(agent, revision).then(() => {
            if (current()) this._toast(err.message || String(err), true);
          });
        }
      }
    });
    this._mutationTail = operation.catch(() => {});
    return operation.then(() => presentation);
  }

  async _configure(extra) {
    // A known capture policy can still be changed during a refresh, especially
    // to turn capture off. Mutation revisions retire the older read.
    if (typeof this._status?.enabled !== "boolean") return;
    await this._mutate("configure", extra);
  }

  _confirmClear() {
    const dialog = debugElement(this, "#debug-confirm-dialog");
    const cancel = debugElement(this, "#debug-confirm-cancel");
    const accept = debugElement(this, "#debug-confirm-accept");
    if (!dialog || !cancel || !accept) return Promise.resolve(false);
    return new Promise((resolve) => {
      const finish = (value) => {
        this._cancelClear = null;
        cancel.onclick = null;
        accept.onclick = null;
        dialog.oncancel = null;
        if (dialog.open) dialog.close();
        resolve(value);
      };
      this._cancelClear = () => finish(false);
      cancel.onclick = () => finish(false);
      accept.onclick = () => finish(true);
      dialog.oncancel = (event) => { event.preventDefault(); finish(false); };
      dialog.showModal();
      cancel.focus();
    });
  }

  async _clear() {
    const agent = this._agent;
    const revision = this._revision;
    if (!await this._confirmClear() || agent !== this._agent || revision !== this._revision) return;
    await this._mutate("clear", {confirm: true}, agent);
  }

  async _getRun(debugId, providerOffset = 0) {
    return await this._call("get", {
      debug_id: debugId,
      provider_offset: Math.max(0, Number(providerOffset) || 0),
      provider_limit: DEBUG_PROVIDER_PAGE_LIMIT,
      ...(providerOffset > 0 ? {scope: "providers"} : {}),
    });
  }

  async _viewRun(debugId, providerOffset = 0) {
    const dialog = debugElement(this, "#debug-dialog");
    const title = debugElement(this, "#debug-dialog-title");
    const body = debugElement(this, "#debug-json");
    const copy = debugElement(this, "#copy-debug-log");
    const previous = debugElement(this, "#debug-provider-previous");
    const next = debugElement(this, "#debug-provider-next");
    const status = debugElement(this, "#debug-provider-status");
    const downloadStatus = debugElement(this, "#debug-download-status");
    if (downloadStatus) downloadStatus.textContent = "";
    const inspector = debugElement(this, "#debug-inspect");
    const camera = debugElement(this, "#debug-camera");
    if (camera) {
      camera.hidden = true;
      camera.querySelector("input").checked = false;
      const image = camera.querySelector("img");
      image.hidden = true;
      image.removeAttribute("src");
    }
    if (inspector) {
      inspector.hidden = true;
      inspector.textContent = "";
    }
    body.hidden = false;
    const agent = this._agent;
    const revision = this._revision;
    const token = (this._eocDebugRunLoadToken || 0) + 1;
    this._eocDebugRunLoadToken = token;
    this._eocDebugDialogToken = token;
    this._eocDebugId = debugId;
    title.textContent = "Loading debug run…";
    body.textContent = "Loading…";
    copy.disabled = true;
    copy.dataset.text = "";
    if (previous) previous.disabled = true;
    if (next) next.disabled = true;
    this._inspectionControls(false);
    if (!dialog.open) dialog.showModal();
    try {
      const result = await this._getRun(debugId, providerOffset);
      if (this._eocDebugRunLoadToken !== token || !dialog.open || agent !== this._agent || revision !== this._revision) return;
      const trace = result.trace || {};
      const meta = providerPageMeta(trace);
      const text = debugPageText(trace);
      this._eocDebugProviderOffset = Math.max(0, Number(meta.offset) || 0);
      this._eocDebugProviderMeta = meta;
      title.textContent = `Debug run ${debugId.slice(0, 8)}`;
      body.textContent = text;
      copy.dataset.text = text;
      copy.disabled = false;
      if (camera) camera.hidden = result.camera_frame_available !== true;
      if (status) {
        const projection = trace.management_projection;
        status.textContent = [
          providerPageLabel(trace),
          trace.capture_incomplete && "Capture incomplete",
          (projection?.presentation_truncated ?? projection?.truncated) && "Management view truncated",
          projection?.diagnostics_incomplete && "Some diagnostics unavailable",
        ].filter(Boolean).join(" · ");
      }
      if (previous) {
        previous.disabled = this._eocDebugProviderOffset === 0;
        previous.dataset.offset = String(Math.max(0, this._eocDebugProviderOffset - DEBUG_PROVIDER_PAGE_LIMIT));
      }
      if (next) {
        next.disabled = !meta.has_more;
        next.dataset.offset = String(meta.next_offset ?? (this._eocDebugProviderOffset + (Number(meta.returned) || 0)));
      }
      this._inspectionControls(true, Boolean(meta.returned));
    } catch (err) {
      if (this._eocDebugRunLoadToken !== token || !dialog.open || agent !== this._agent || revision !== this._revision) return;
      title.textContent = "Unable to load debug run";
      body.textContent = err.message || String(err);
      if (status) status.textContent = "";
    }
  }

  _inspectionControls(ready, provider = false) {
    for (const [id, enabled] of [["browse-run", ready], ["browse-provider", ready && provider], ["download", ready]]) {
      const button = debugElement(this, "#debug-" + id);
      if (button) button.disabled = !enabled;
    }
  }

  async _inspect(providerIndex, path = [], offset = 0, key = false) {
    const root = this.shadowRoot;
    const dialog = root.querySelector("#debug-dialog");
    const target = root.querySelector("#debug-inspect");
    const copy = root.querySelector("#copy-debug-log");
    const revision = this._revision, debugId = this._eocDebugId;
    const token = ++this._eocDebugRunLoadToken;
    const current = () => token === this._eocDebugRunLoadToken && revision === this._revision && dialog.open;
    root.querySelector("#debug-json").hidden = true;
    target.hidden = false;
    target.textContent = "Loading retained field…";
    copy.disabled = true;
    copy.dataset.text = "";
    try {
      const page = await this._call("inspect", {
        debug_id: debugId, path, offset, key,
        ...(providerIndex === undefined ? {} : {provider_index: providerIndex}),
      });
      if (!current()) return;
      const entries = (page.entries || []).map(item => {
        const index = this._e(item.index);
        return '<li><button data-value="' + index + '">' + this._e(item.name) +
          (item.key_truncated ? "…" : "") + "</button> " + this._e(item.kind) +
          (item.key_truncated ? ' <button data-key="' + index + '">Read full key</button>' : "") + "</li>";
      }).join("");
      target.innerHTML = '<button data-inspect="preview">Back to preview</button> ' +
        (path.length ? '<button data-inspect="up">Parent field</button> ' : "") +
        (page.previous_offset != null ? '<button data-inspect="previous">Previous part</button> ' : "") +
        (page.next_offset != null ? '<button data-inspect="next">Next part</button>' : "") +
        (page.entries ? "<ul>" + entries + "</ul>" : "<pre>" +
          this._e(page.text ?? JSON.stringify(page.value)) + "</pre>");
      target.querySelector('[data-inspect="preview"]').onclick = () => this._viewRun(debugId, this._eocDebugProviderOffset);
      target.querySelector('[data-inspect="up"]')?.addEventListener("click", () => this._inspect(providerIndex, path.slice(0, -1)));
      for (const direction of ["previous", "next"]) {
        target.querySelector('[data-inspect="' + direction + '"]')?.addEventListener("click",
          () => this._inspect(providerIndex, path, page[direction + "_offset"], key));
      }
      target.querySelectorAll("[data-value], [data-key]").forEach(button => button.addEventListener("click", () =>
        this._inspect(providerIndex, [...path, Number(button.dataset.value ?? button.dataset.key)], 0, button.dataset.key !== undefined)));
      copy.dataset.text = debugPageText(page);
      copy.disabled = false;
    } catch (err) {
      if (current()) {
        target.textContent = err.message || String(err);
        const back = document.createElement("button");
        back.textContent = "Back to preview";
        back.onclick = () => this._viewRun(debugId, this._eocDebugProviderOffset);
        target.append(back);
      }
    }
  }

  async _download(button) {
    const revision = this._revision, debugId = this._eocDebugId;
    const token = this._eocDebugDialogToken;
    const current = () => revision === this._revision && debugId === this._eocDebugId
      && token === this._eocDebugDialogToken && button.isConnected;
    button.disabled = true;
    try {
      const camera = debugElement(this, "#debug-camera");
      const include = Boolean(camera && !camera.hidden && camera.querySelector("input").checked);
      const result = await this._call("download", {
        debug_id: debugId,
        ...(include ? {include_camera_frame: true} : {}),
      });
      if (!current() || !debugElement(this, "#debug-dialog").open) return;
      const url = new URL(result.path, location.origin);
      if (url.origin !== location.origin || !url.pathname.startsWith("/api/" + WS_TYPE + "/")) {
        throw new Error("The download link is invalid");
      }
      if (!url.pathname.endsWith("/" + encodeURIComponent(debugId) + (include ? "/with_camera_frame" : ""))) {
        throw new Error("The requested download is unavailable. Check frame access or uncheck Include camera frame.");
      }
      if (include !== Boolean(camera && !camera.hidden && camera.querySelector("input").checked)) {
        throw new Error("Camera frame selection changed. Review the checkbox and download again.");
      }
      const link = document.createElement("a");
      link.href = url.href;
      link.target = "_blank";
      link.rel = "noopener";
      link.referrerPolicy = "no-referrer";
      link.click();
      debugElement(this, "#debug-download-status").textContent = "Download requested. Check your browser for the result.";
    } catch (err) {
      if (current()) debugElement(this, "#debug-download-status").textContent = err.message || String(err);
    } finally {
      if (current()) button.disabled = false;
    }
  }

  async _previewCamera(button) {
    const revision = this._revision, token = this._eocDebugRunLoadToken;
    const dialog = debugElement(this, "#debug-dialog");
    const image = debugElement(this, "#debug-camera img");
    const current = () => dialog.open && button.isConnected && revision === this._revision && token === this._eocDebugRunLoadToken;
    button.disabled = true;
    try {
      const result = await this._call("camera_preview", {debug_id: this._eocDebugId});
      if (!current()) return;
      const url = new URL(result.path, location.origin);
      if (url.origin !== location.origin || !url.pathname.startsWith("/api/" + WS_TYPE + "/") || !url.pathname.endsWith("/camera_preview")) {
        throw new Error("The camera preview link is invalid");
      }
      image.src = url.href;
    } catch (err) {
      if (current()) debugElement(this, "#debug-provider-status").textContent = err.message || String(err);
    } finally {
      if (button.isConnected) button.disabled = false;
    }
  }

  async _copyRun(debugId) {
    const revision = this._revision, authentication = this._authenticationGeneration, agent = this._agent;
    const current = () => this.isConnected && revision === this._revision && authentication === this._authenticationGeneration && agent === this._agent;
    try {
      const result = await this._getRun(debugId, 0);
      if (!current()) return;
      await this._copyText(debugPageText(result.trace));
      if (current()) this._toast("First debug page copied");
    } catch (err) {
      if (current()) this._toast(`Unable to copy debug log: ${err.message || String(err)}`, true);
    }
  }

  async _copyText(text) {
    const revision = this._revision, authentication = this._authenticationGeneration;
    await copyTextToClipboard(text, undefined, undefined, () => this.isConnected && revision === this._revision && authentication === this._authenticationGeneration);
  }

  _formatDate(value) {
    if (!value) return "—";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return value;
    try {
      return new Intl.DateTimeFormat(undefined, {
        year: "numeric",
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        timeZone: this._hass?.config?.time_zone,
      }).format(date);
    } catch (_) {
      return date.toLocaleString();
    }
  }

  _number(value) {
    const number = Number(value);
    return Number.isFinite(number) ? Math.trunc(number).toLocaleString() : "—";
  }

  _duration(value) {
    const ms = Number(value);
    if (!Number.isFinite(ms)) return "—";
    return ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(ms >= 10000 ? 1 : 2)} s`;
  }

  _toast(message, error = false) {
    const toast = debugElement(this, "#toast");
    if (!toast) return;
    toast.textContent = message;
    toast.className = `toast visible${error ? " error" : ""}`;
    clearTimeout(this._toastTimer);
    this._toastTimer = setTimeout(() => { toast.className = "toast"; }, 3500);
  }

  _styles() {
    return `<style>
      :host{--eoc-error-text:light-dark(color-mix(in srgb,var(--primary-text-color) 14%,var(--error-color,#db4437)),color-mix(in srgb,var(--primary-text-color) 24%,var(--error-color,#db4437)));--eoc-accent-text:light-dark(color-mix(in srgb,var(--primary-text-color) 31%,var(--primary-color)),color-mix(in srgb,var(--primary-text-color) 12%,var(--primary-color)));--eoc-action-background:light-dark(color-mix(in srgb,var(--primary-text-color) 20%,var(--primary-color)),var(--primary-color));--eoc-error-background:color-mix(in srgb,var(--error-color,#db4437) 97%,#000);display:block;color:var(--primary-text-color);box-sizing:border-box}
      #debug-inspect{padding:16px}#debug-inspect li{margin:4px 0;overflow-wrap:anywhere}
      [hidden]{display:none!important}
      #debug-provider-status{margin-right:auto}
      *{box-sizing:border-box}main{display:grid;grid-template-columns:minmax(0,1fr);gap:18px}
      h1,h2,p{margin:0}.page-intro{display:grid;gap:7px;max-width:780px}.page-intro h1{font-size:24px;font-weight:600;line-height:1.25}.page-intro p{color:var(--secondary-text-color);line-height:1.5}.debug-intro{display:flex;align-items:end;justify-content:space-between;gap:20px}
      .card-heading{display:flex;align-items:start;justify-content:space-between;gap:24px;margin:0 0 20px}.card-heading h2{margin:0;font-size:19px;font-weight:600;line-height:1.3}.card-heading p{margin:6px 0 0;color:var(--secondary-text-color);line-height:1.5}.card-heading + .table-wrap{margin-top:0}.card{background:var(--card-background-color);border:1px solid var(--divider-color);border-radius:12px;padding:24px}.warning{border-left:4px solid var(--warning-color,#ff9800)}
      .warning p{margin-top:7px;line-height:1.55}.controls{display:grid;grid-template-columns:minmax(150px,1fr) auto auto;gap:14px;align-items:end}
      label{display:grid;gap:7px;font-size:13px;color:var(--eoc-muted-text)}select,button{font:inherit;min-height:42px;border-radius:var(--eoc-control-radius);border:1px solid var(--divider-color);background:var(--eoc-surface);color:var(--primary-text-color);padding:8px 12px}
      button{cursor:pointer;color:var(--eoc-accent-text);font-weight:600}button.primary{background:var(--eoc-action-background);color:var(--eoc-action-text);border-color:var(--primary-color)}button.secondary{background:transparent;color:var(--eoc-accent-text);border-color:var(--primary-color)}button.danger{background:var(--eoc-error-background);color:#fff;border-color:var(--error-color,#db4437)}button:disabled{cursor:not-allowed;border:1px dashed var(--eoc-muted-text);background:var(--eoc-supporting-surface);color:var(--primary-text-color)}
      .switch-row{display:flex;align-items:center;gap:10px;min-height:42px}.switch-control{position:relative;display:block;width:44px;height:26px;flex:0 0 44px}.switch-control input{position:absolute;inset:0;z-index:2;width:44px;height:26px;margin:0;opacity:0;cursor:pointer}.switch-track{display:block;position:relative;width:44px;height:26px;border-radius:14px;background:var(--disabled-text-color,#9e9e9e)}.switch-track:after{content:"";position:absolute;left:3px;top:50%;width:20px;height:20px;transform:translateY(-50%);border-radius:50%;background:var(--card-background-color);box-shadow:0 1px 3px rgba(0,0,0,.35)}.switch-control input:checked+.switch-track{background:var(--primary-color)}.switch-control input:checked+.switch-track:after{transform:translate(18px,-50%)}.switch-control input:focus-visible+.switch-track{outline:2px solid var(--primary-color);outline-offset:2px}.switch-control input:disabled+.switch-track{opacity:.45}.status{font-size:13px;color:var(--eoc-muted-text);margin-top:12px}
      .table-wrap{overflow:auto}table{width:100%;border-collapse:collapse;min-width:1050px}th,td{text-align:left;padding:11px 10px;border-bottom:1px solid var(--divider-color);vertical-align:middle}th{font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--eoc-muted-text)}td{font-size:14px}.mono{font-family:var(--code-font-family,monospace);font-size:12px}.actions{display:flex;gap:7px;white-space:nowrap}.actions button{min-height:34px;padding:5px 9px;font-size:13px}
      .debug-mobile{display:none}
      @media(max-width:800px){
        .table-wrap:has(table){display:none}
        .debug-mobile{display:grid;gap:8px}
        .debug-mobile article{border-top:1px solid var(--divider-color);padding-block:12px;min-width:0}
        .debug-mobile strong,.debug-mobile small{display:block;overflow-wrap:anywhere}
        .debug-mobile details{margin-block:8px}
        .debug-mobile summary{cursor:pointer;padding-block:6px}
        .debug-mobile dl{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin:6px 0}
        .debug-mobile dt{color:var(--eoc-muted-text)}
        .debug-mobile dd{margin:0;overflow-wrap:anywhere}
        .debug-mobile .actions{flex-wrap:wrap}
      }
      .empty{padding:30px;text-align:center;color:var(--eoc-muted-text)}.error-box{padding:13px;border-radius:8px;background:color-mix(in srgb,var(--error-color) 12%,transparent);color:var(--eoc-error-text)}
      dialog{width:min(1200px,94vw);height:min(850px,90vh);border:1px solid var(--divider-color);border-radius:12px;background:var(--card-background-color);color:var(--primary-text-color);padding:0}dialog[open]:not(.confirm-dialog){display:grid;grid-template-rows:auto minmax(0,1fr) auto}dialog::backdrop{background:rgba(0,0,0,.45)}.confirm-dialog{width:min(520px,calc(100vw - 28px));height:auto}.dialog-head,.dialog-foot{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:12px 16px;border-bottom:1px solid var(--divider-color)}.dialog-foot{flex-wrap:wrap;border-top:1px solid var(--divider-color);border-bottom:0;justify-content:flex-end}.dialog-body{min-height:0;overflow:auto}.confirm-dialog .dialog-body{height:auto;padding:18px}pre{margin:0;padding:18px;white-space:pre-wrap;overflow-wrap:anywhere;font-family:var(--code-font-family,monospace);font-size:12px;line-height:1.5}
      .toast{position:fixed;right:24px;bottom:24px;z-index:10000;background:var(--primary-text-color);color:var(--primary-background-color);padding:11px 15px;border-radius:8px;opacity:0;pointer-events:none;transform:translateY(8px);transition:.15s}.toast.visible{opacity:1;transform:none}.toast.error{background:var(--error-color);color:white}
      @media(max-width:800px){.controls{grid-template-columns:1fr 1fr}.controls label:first-child{grid-column:1/-1}}
      @media(max-width:600px){.controls{grid-template-columns:1fr}.controls .switch-row{justify-content:space-between}.controls button{justify-self:start}}
    </style>`;
  }

  _render() {
    if (!this.shadowRoot) return;
    const focused = this.shadowRoot.activeElement?.id;
    this._cancelClear?.();
    const status = this._status || {};
    const known = typeof status.enabled === "boolean";
    const unavailable = !this._agent || !known;
    const statusText = !known ? (this._loading ? "Loading capture status…" : "Capture status unavailable. Refresh to retry.")
      : `${this._loading ? "Refreshing; last known state: " : this._error ? "Last known state (refresh failed): " : ""}${status.enabled ? `Capturing requests · ${this._number(status.count)} of ${this._number(status.limit)} slots used.` : "Capture is off. Normal usage history remains content-free."}`;
    const active = status.active_runs || [];
    const runUsage = (run, key) => run.usage_status === "unavailable" ? "—" : this._number(run[key]);
    const resultLabel = run => (run.successful === false ? this._e(run.error_type || "Failed") : run.successful === true ? "Success" : "Unknown")
      + (run.usage_status === "partial" ? " · Partial usage" : "") + (run.capture_incomplete ? " · Capture incomplete" : "")
      + (run.diagnostics_error ? " · Summary diagnostics unavailable" : "");
    const cachedInput = run => (run.provider_reported_model_cached_input_tokens == null ? "—" : this._number(run.provider_reported_model_cached_input_tokens))
      + (run.model_cache_status === "partial" ? " (partial)" : "");
    const replyReady = run => run.first_answer_ms == null ? "—" : this._e(this._duration(run.first_answer_ms));
    const controls = run => `<div class="actions"><button class="secondary" data-view="${this._e(run.debug_id)}">View</button><button class="secondary" data-copy="${this._e(run.debug_id)}">Copy first page</button></div>`;
    const mobile = this._runs.map(run => `<article>
      <strong>${resultLabel(run)}</strong><small>${this._e(this._formatDate(run.completed_at || run.started_at))} · Run ${this._e(this._duration(run.duration_ms))}</small>
      <details><summary>Timing and request details</summary><dl>
        ${[["Reply ready", replyReady(run)], ["Provider requests", this._number(run.provider_request_count)], ["Input tokens", runUsage(run, "input_tokens")], ["Cached input", cachedInput(run)], ["Session handling", this._e(sessionLabel(run))], ["Conversation ID", this._e(run.resolved_conversation_id || "—")]].map(([label, value]) => `<div><dt>${label}</dt><dd>${value}</dd></div>`).join("")}
      </dl>${controls(run)}</details></article>`).join("");
    const rows = this._runs.map((run) => `<tr>
      <td>${this._e(this._formatDate(run.completed_at || run.started_at))}</td>
      <td>${this._e(this._duration(run.duration_ms))}</td>
      <td>${runUsage(run, "input_tokens")}</td>
      <td>${cachedInput(run)}</td>
      <td>${this._number(run.provider_request_count)}</td>
      <td>${replyReady(run)}</td>
      <td class="mono" title="${this._e(run.resolved_conversation_id || "")}">${this._e((run.resolved_conversation_id || "—").slice(0,22))}${(run.resolved_conversation_id || "").length > 22 ? "…" : ""}</td>
      <td>${this._e(sessionLabel(run))}</td>
      <td>${resultLabel(run)}</td>
      <td>${controls(run)}</td>
    </tr>`).join("");

    this.shadowRoot.innerHTML = `${this._styles()}<main>
      <div class="debug-intro"><section class="page-intro"><h1>Request debugging</h1></section><button id="refresh" class="secondary" ${this._loading ? "disabled" : ""}>Refresh</button></div>
      <section class="card notice warning"><strong>Debug captures can contain private data</strong><p>Enable only while troubleshooting. Captures clear on restart.</p><details><summary>What is captured?</summary><p>Prompts, memories, provider events and tool results.</p></details></section>
      ${this._error ? `<div class="error-box" role="alert">${this._e(this._error)}</div>` : ""}
      <section class="card"><div class="controls">
        <label class="switch-row"><span id="capture-label">Request debugging</span><span class="switch-control"><input id="enabled" type="checkbox" role="switch" aria-labelledby="capture-label" ${status.enabled ? "checked" : ""} ${unavailable ? "disabled" : ""}><span class="switch-track" aria-hidden="true"></span></span><span>${!known ? "Unknown" : status.enabled ? "Enabled" : "Disabled"}</span></label>
        <label>Capture limit<select id="limit" ${unavailable ? "disabled" : ""}>${known ? "" : '<option value="">Unknown</option>'}${(status.allowed_limits || [5,10,25,50]).map((value) => `<option value="${value}" ${Number(status.limit) === Number(value) ? "selected" : ""}>${value} runs</option>`).join("")}</select></label>
        <button id="clear" class="danger" ${unavailable || !(status.count || active.length) ? "disabled" : ""}>Clear captures</button>
      </div><p><label class="switch-row"><input id="capture-camera-frames" type="checkbox" aria-describedby="frame-help" ${status.capture_camera_frames ? "checked" : ""} ${unavailable || (!status.enabled && !status.capture_camera_frames) ? "disabled" : ""}> Capture camera frames</label><small id="frame-help">While debugging, keep the still sent to OpenAI for up to 15 minutes. Turning this off clears retained frames.</small></p><p class="status">${this._e(statusText)}</p>
      ${active.length ? `<p class="status">Active captures · ${active.map(run => this._e(`${run.phase.replaceAll("_", " ")} (${this._duration(run.elapsed_ms)})`)).join(" · ")}</p>` : ""}
      ${status.resources ? `<details><summary>Capture resources</summary><pre>${this._e(debugPageText(status.resources))}</pre></details>` : ""}
      </section>
      <section class="card"><div class="card-heading"><div><h2>Recent debug runs</h2><p>Review captures for secrets before copying or sharing.</p><details><summary>How to read debug runs</summary><p>Reply ready measures when final speech was prepared. Provider timings start at dispatch. Session handling describes history reuse. Prompt-cache hits can be shared across separate sessions and do not imply shared conversation history.</p></details></div></div><div class="debug-run-list"><div class="table-wrap" tabindex="0" ${rows ? "" : "hidden"}><table><thead><tr><th>Completed</th><th>Run</th><th>Input</th><th>Cached</th><th>Requests</th><th>Reply ready</th><th>Conversation ID</th><th>Session handling</th><th>Result</th><th>Debug log</th></tr></thead><tbody>${rows}</tbody></table></div><div class="debug-mobile">${mobile}</div>${rows ? "" : `<div class="empty">${!known ? this._e(statusText) : this._error ? "Recent captures could not be refreshed." : status.enabled ? "No debug runs captured yet." : "Enable request debugging to capture future runs."}</div>`}</div></section>
    </main>
    <dialog id="debug-dialog" aria-labelledby="debug-dialog-title"><div class="dialog-head"><h2 id="debug-dialog-title">Debug run</h2><button id="close-debug" class="secondary" aria-label="Close">Close</button></div><div class="dialog-body"><div id="debug-camera" hidden><button id="debug-camera-preview" class="secondary">Preview camera frame</button> <label><input type="checkbox"> Include camera frame in download</label><p>A downloaded file is outside Home Assistant access controls.</p><img alt="Camera frame sent to OpenAI" referrerpolicy="no-referrer" style="max-width:100%" hidden></div><pre id="debug-json"></pre><div id="debug-inspect" hidden></div></div><div class="dialog-foot"><span id="debug-provider-status" class="status"></span><span id="debug-download-status" class="status" role="status"></span><button id="debug-provider-previous" class="secondary" disabled>Previous requests</button><button id="debug-provider-next" class="secondary" disabled>Next requests</button><button id="debug-browse-run" class="secondary" disabled>Browse run</button><button id="debug-browse-provider" class="secondary" disabled>Browse request</button><button id="debug-download" class="secondary" disabled>Download retained capture</button><span class="status">Review for secrets before sharing.</span><button id="copy-debug-log" class="primary" disabled>Copy visible page</button></div></dialog>
    <dialog id="debug-confirm-dialog" class="confirm-dialog" aria-labelledby="debug-confirm-title"><div class="dialog-head"><h2 id="debug-confirm-title">Clear debug captures?</h2></div><div class="dialog-body"><p>This removes retained captures and stops recording active captures for this assistant. Assistant requests continue.</p></div><div class="dialog-foot"><button id="debug-confirm-cancel" class="secondary">Cancel</button><button id="debug-confirm-accept" class="danger">Clear captures</button></div></dialog>
    <div id="toast" class="toast" role="status" aria-live="polite"></div>`;

    const onClick = (selector, handler) => debugElement(this, selector)?.addEventListener("click", handler);
    debugElement(this, "#enabled")?.addEventListener("change", (event) => this._configure({enabled:event.target.checked}));
    debugElement(this, "#capture-camera-frames")?.addEventListener("change", (event) => this._configure({capture_camera_frames:event.target.checked}));
    debugElement(this, "#limit")?.addEventListener("change", (event) => this._configure({limit:Number(event.target.value)}));
    onClick("#clear", () => this._clear());
    onClick("#refresh", async () => { try { if (this._agent) await this._loadRuns(); else await this._loadAgents(); } catch (err) { this._toast(err.message || String(err), true); } });
    this.shadowRoot.querySelectorAll("[data-view]").forEach((button) => button.addEventListener("click", () => this._viewRun(button.dataset.view)));
    this.shadowRoot.querySelectorAll("[data-copy]").forEach((button) => button.addEventListener("click", () => this._copyRun(button.dataset.copy)));
    onClick("#close-debug", () => debugElement(this, "#debug-dialog")?.close());
    onClick("#debug-browse-run", () => this._inspect());
    onClick("#debug-browse-provider", () => this._inspect(this._eocDebugProviderOffset));
    onClick("#debug-download", event => this._download(event.currentTarget));
    onClick("#debug-camera-preview", event => this._previewCamera(event.currentTarget));
    const cameraImage = debugElement(this, "#debug-camera img");
    cameraImage?.addEventListener("load", () => { cameraImage.hidden = false; });
    cameraImage?.addEventListener("error", () => {
      cameraImage.hidden = true;
      debugElement(this, "#debug-provider-status").textContent = "Camera frame is unavailable.";
    });
    debugElement(this, "#debug-dialog")?.addEventListener("close", () => {
      if (cameraImage) {
        cameraImage.hidden = true;
        cameraImage.removeAttribute("src");
      }
    });
    for (const direction of ["previous", "next"]) {
      const button = debugElement(this, `#debug-provider-${direction}`);
      button?.addEventListener("click", () => {
        if (this._eocDebugId) void this._viewRun(this._eocDebugId, Number(button.dataset.offset) || 0);
      });
    }
    onClick("#copy-debug-log", async (event) => {
      try { await this._copyText(event.currentTarget.dataset.text || ""); this._toast("Visible debug page copied"); }
      catch (err) { this._toast(`Unable to copy debug log: ${err.message || String(err)}`, true); }
    });
    // Disabling frame capture while paused disables that checkbox too.
    if (["enabled", "limit", "capture-camera-frames"].includes(focused)) {
      const field = this.shadowRoot.getElementById(focused);
      (field.disabled ? debugElement(this, "#enabled") : field).focus({preventScroll:true});
    }
  }
}

if (!customElements.get("extended-openai-debug-panel")) {
  customElements.define("extended-openai-debug-panel", ExtendedOpenAIDebugPanel);
}
