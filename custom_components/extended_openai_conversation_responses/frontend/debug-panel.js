import {copyTextToClipboard} from "./clipboard.js";
import {callMutation, presentAcknowledgedMutation, requireMutationAcknowledgement} from "./configuration-acknowledgement.js";
import {readOptionalStorage, writeOptionalStorage} from "./browser-storage.js";
import {DEBUG_PROVIDER_PAGE_LIMIT, debugPageText, providerPageLabel, providerPageMeta, sessionLabel} from "./debug-management.js";

const WS_TYPE = "extended_openai_conversation_responses/request_debug";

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
    const changed = this._observedUserId !== undefined && this._observedUserId !== value.user?.id;
    this._observedUserId = value.user?.id;
    this._hass = value;
    if (changed) {
      this._authenticationGeneration++;
      this._revision++;
      this._agents = []; this._agent = null; this._status = null; this._runs = []; this._error = "";
      this._render();
      this._loadAgents();
    }
    this.style.colorScheme = value.themes?.darkMode ? "dark" : "light";
    if (first) this._loadAgents();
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
      this._agents = result.agents || [];
      const saved = (this.hasAttribute("embedded") && this._managementAgentId)
        || readOptionalStorage("extended-openai-debug-agent");
      const agent = this._agents.find(item => item.subentry_id === saved) || this._agents[0];
      if (agent) await this._selectAgent(agent.subentry_id);
      else { this._agent = null; this._status = null; this._runs = []; this._error = ""; }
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
    if (!this._agent) { this._loading = false; this._render(); return; }
    writeOptionalStorage("extended-openai-debug-agent", this._agent.subentry_id);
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
        requireMutationAcknowledgement(action === "clear" ? Number.isInteger(result?.deleted) && result.deleted >= 0 : typeof result?.enabled === "boolean", "updating debugging");
        if (current() && action === "configure") {
          this._status = {...this._status, ...result};
          this._render();
        }
        presentation = presentAcknowledgedMutation(this, current, action === "clear" ? "Debug captures cleared" : result.enabled ? "Request debugging enabled" : "Request debugging disabled", () => this._fetchRuns(agent, revision), result);
      } catch (err) {
        if (current()) {
          presentation = this._fetchRuns(agent, revision).then(() => {
            if (current()) this._toast(`Unable to update debugging: ${err.message || String(err)}`, true);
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
    const dialog = this.shadowRoot.querySelector("#debug-confirm-dialog");
    const cancel = this.shadowRoot.querySelector("#debug-confirm-cancel");
    const accept = this.shadowRoot.querySelector("#debug-confirm-accept");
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
      ...(this.hasAttribute("embedded") ? {
        provider_offset: Math.max(0, Number(providerOffset) || 0),
        provider_limit: DEBUG_PROVIDER_PAGE_LIMIT,
      } : {}),
    });
  }

  async _viewRun(debugId, providerOffset = 0) {
    const dialog = this.shadowRoot.querySelector("#debug-dialog");
    const title = this.shadowRoot.querySelector("#debug-dialog-title");
    const body = this.shadowRoot.querySelector("#debug-json");
    const copy = this.shadowRoot.querySelector("#copy-debug-log");
    const previous = this.shadowRoot.querySelector("#debug-provider-previous");
    const next = this.shadowRoot.querySelector("#debug-provider-next");
    const status = this.shadowRoot.querySelector("#debug-provider-status");
    const agent = this._agent;
    const revision = this._revision;
    const token = (this._eocDebugRunLoadToken || 0) + 1;
    this._eocDebugRunLoadToken = token;
    this._eocDebugId = debugId;
    title.textContent = "Loading debug run…";
    body.textContent = "Loading…";
    copy.disabled = true;
    copy.dataset.text = "";
    if (previous) previous.disabled = true;
    if (next) next.disabled = true;
    if (!dialog.open) dialog.showModal();
    try {
      const result = await this._getRun(debugId, providerOffset);
      if (this._eocDebugRunLoadToken !== token || !dialog.open || agent !== this._agent || revision !== this._revision) return;
      const trace = result.trace || {};
      const meta = providerPageMeta(trace);
      const text = this.hasAttribute("embedded") ? debugPageText(trace) : result.copy_text;
      this._eocDebugProviderOffset = Math.max(0, Number(meta.offset) || 0);
      this._eocDebugProviderMeta = meta;
      title.textContent = `Debug run ${debugId.slice(0, 8)}`;
      body.textContent = text;
      copy.dataset.text = text;
      copy.disabled = false;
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
    } catch (err) {
      if (this._eocDebugRunLoadToken !== token || !dialog.open || agent !== this._agent || revision !== this._revision) return;
      title.textContent = "Unable to load debug run";
      body.textContent = err.message || String(err);
      if (status) status.textContent = "";
    }
  }

  async _copyRun(debugId) {
    const revision = this._revision, authentication = this._authenticationGeneration, agent = this._agent;
    const current = () => this.isConnected && revision === this._revision && authentication === this._authenticationGeneration && agent === this._agent;
    try {
      const result = await this._getRun(debugId, 0);
      if (!current()) return;
      const embedded = this.hasAttribute("embedded");
      await this._copyText(embedded ? debugPageText(result.trace) : result.copy_text);
      if (current()) this._toast(embedded ? "First debug page copied" : "Entire debug log copied");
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

  _continuityLabel(run) {
    if (this.hasAttribute("embedded")) return sessionLabel(run);
    if (run.continuity_resumed === true) return "Restored";
    if (run.incoming_conversation_id
      && run.resolved_conversation_id
      && run.incoming_conversation_id === run.resolved_conversation_id) {
      return "Continuing";
    }
    return run.resolved_conversation_id ? "New" : "—";
  }

  _toast(message, error = false) {
    const toast = this.shadowRoot.querySelector("#toast");
    if (!toast) return;
    toast.textContent = message;
    toast.className = `toast visible${error ? " error" : ""}`;
    clearTimeout(this._toastTimer);
    this._toastTimer = setTimeout(() => { toast.className = "toast"; }, 3500);
  }

  _styles() {
    return `<style>
      :host{--eoc-success-text:light-dark(color-mix(in srgb,var(--primary-text-color) 32%,var(--success-color,#0f9d58)),color-mix(in srgb,var(--primary-text-color) 14%,var(--success-color,#0f9d58)));--eoc-error-text:light-dark(color-mix(in srgb,var(--primary-text-color) 14%,var(--error-color,#db4437)),color-mix(in srgb,var(--primary-text-color) 24%,var(--error-color,#db4437)));--eoc-accent-text:light-dark(color-mix(in srgb,var(--primary-text-color) 31%,var(--primary-color)),color-mix(in srgb,var(--primary-text-color) 12%,var(--primary-color)));--eoc-action-background:light-dark(color-mix(in srgb,var(--primary-text-color) 20%,var(--primary-color)),var(--primary-color));--eoc-error-background:color-mix(in srgb,var(--error-color,#db4437) 97%,#000);display:block;color:var(--primary-text-color);background:var(--primary-background-color);min-height:100vh;box-sizing:border-box}
      :host([embedded]){min-height:0;background:transparent}
      :host([embedded]) main{max-width:none;padding:0;min-height:0}
      [hidden]{display:none!important}
      #debug-provider-status{margin-right:auto}
      *{box-sizing:border-box}main{max-width:1450px;margin:0 auto;padding:24px;display:grid;grid-template-columns:minmax(0,1fr);gap:18px}
      h1,h2,p{margin:0}.heading{display:flex;justify-content:space-between;gap:20px;align-items:end}.heading p{margin-top:6px;color:var(--secondary-text-color);line-height:1.5}.page-intro{display:grid;gap:7px;max-width:780px}.page-intro h1{font-size:24px;font-weight:600;line-height:1.25}.page-intro p{color:var(--secondary-text-color);line-height:1.5}.debug-intro{display:flex;align-items:end;justify-content:space-between;gap:20px}
      .card-heading{display:flex;align-items:start;justify-content:space-between;gap:24px;margin:0 0 20px}.card-heading h2{margin:0;font-size:19px;font-weight:600;line-height:1.3}.card-heading p{margin:6px 0 0;color:var(--secondary-text-color);line-height:1.5}.card-heading + .table-wrap{margin-top:0}.card{background:var(--card-background-color);border:1px solid var(--divider-color);border-radius:12px;padding:24px}.warning{border-left:4px solid var(--warning-color,#ff9800)}
      .warning p{margin-top:7px;line-height:1.55}.controls{display:grid;grid-template-columns:minmax(220px,1fr) auto auto auto;gap:14px;align-items:end}
      label{display:grid;gap:7px;font-size:13px;color:var(--secondary-text-color)}select,button{font:inherit;min-height:42px;border-radius:8px;border:1px solid var(--divider-color);background:var(--card-background-color);color:var(--primary-text-color);padding:8px 12px}
      button{cursor:pointer;color:var(--eoc-accent-text);font-weight:600}button.primary{background:var(--eoc-action-background);color:var(--card-background-color);border-color:var(--primary-color)}button.secondary{background:transparent;color:var(--eoc-accent-text);border-color:var(--primary-color)}button.danger{background:var(--eoc-error-background);color:#fff;border-color:var(--error-color,#db4437)}button:disabled{opacity:.55;cursor:default}
      .switch-row{display:flex;align-items:center;gap:10px;min-height:42px}.switch-control{position:relative;display:block;width:44px;height:26px;flex:0 0 44px}.switch-control input{position:absolute;inset:0;z-index:2;width:44px;height:26px;margin:0;opacity:0;cursor:pointer}.switch-track{display:block;position:relative;width:44px;height:26px;border-radius:14px;background:var(--disabled-text-color,#9e9e9e)}.switch-track:after{content:"";position:absolute;left:3px;top:50%;width:20px;height:20px;transform:translateY(-50%);border-radius:50%;background:var(--card-background-color);box-shadow:0 1px 3px rgba(0,0,0,.35)}.switch-control input:checked+.switch-track{background:var(--primary-color)}.switch-control input:checked+.switch-track:after{transform:translate(18px,-50%)}.switch-control input:focus-visible+.switch-track{outline:2px solid var(--primary-color);outline-offset:2px}.switch-control input:disabled+.switch-track{opacity:.45}.status{font-size:13px;color:var(--secondary-text-color);margin-top:12px}
      .table-wrap{overflow:auto;margin-top:14px}table{width:100%;border-collapse:collapse;min-width:1050px}th,td{text-align:left;padding:11px 10px;border-bottom:1px solid var(--divider-color);vertical-align:middle}th{font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--secondary-text-color)}td{font-size:14px}.mono{font-family:var(--code-font-family,monospace);font-size:12px}.actions{display:flex;gap:7px;white-space:nowrap}.actions button{min-height:34px;padding:5px 9px;font-size:13px}
      .empty{padding:30px;text-align:center;color:var(--secondary-text-color)}.error-box{padding:13px;border-radius:8px;background:color-mix(in srgb,var(--error-color) 12%,transparent);color:var(--eoc-error-text)}
      dialog{width:min(1200px,94vw);height:min(850px,90vh);border:1px solid var(--divider-color);border-radius:12px;background:var(--card-background-color);color:var(--primary-text-color);padding:0}dialog::backdrop{background:rgba(0,0,0,.45)}.confirm-dialog{width:min(520px,calc(100vw - 28px));height:auto}.dialog-head,.dialog-foot{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:15px 18px;border-bottom:1px solid var(--divider-color)}.dialog-foot{flex-wrap:wrap;border-top:1px solid var(--divider-color);border-bottom:0;justify-content:flex-end}.dialog-body{height:calc(100% - 130px);overflow:auto;padding:0}.confirm-dialog .dialog-body{height:auto;padding:18px}pre{margin:0;padding:18px;white-space:pre-wrap;overflow-wrap:anywhere;font-family:var(--code-font-family,monospace);font-size:12px;line-height:1.5}
      .toast{position:fixed;right:24px;bottom:24px;z-index:10000;background:var(--primary-text-color);color:var(--primary-background-color);padding:11px 15px;border-radius:8px;opacity:0;pointer-events:none;transform:translateY(8px);transition:.15s}.toast.visible{opacity:1;transform:none}.toast.error{background:var(--error-color);color:white}
      @media(max-width:800px){main{padding:14px}.heading{display:grid}.controls{grid-template-columns:1fr 1fr}.controls label:first-child{grid-column:1/-1}}
      @media(max-width:600px){.controls{grid-template-columns:1fr}.switch-row{justify-content:space-between}.controls button{justify-self:start}}
    </style>`;
  }

  _render() {
    if (!this.shadowRoot) return;
    this._cancelClear?.();
    const embedded = this.hasAttribute("embedded");
    const status = this._status || {};
    const known = typeof status.enabled === "boolean";
    const unavailable = !this._agent || !known;
    const statusText = !known ? (this._loading ? "Loading capture status…" : "Capture status unavailable. Refresh to retry.")
      : `${this._loading ? "Refreshing; last known state: " : this._error ? "Last known state (refresh failed): " : ""}${status.enabled ? `Capturing requests · ${this._number(status.count)} of ${this._number(status.limit)} slots used.` : "Capture is off. Normal usage history remains content-free."}`;
    const agentOptions = this._agents.map((agent) => `<option value="${this._e(agent.subentry_id)}" ${agent.subentry_id === this._agent?.subentry_id ? "selected" : ""}>${this._e(agent.title)}</option>`).join("");
    const rows = this._runs.map((run) => `<tr>
      <td>${this._e(this._formatDate(run.completed_at || run.started_at))}</td>
      <td>${this._e(this._duration(run.duration_ms))}</td>
      <td>${this._number(run.input_tokens)}</td>
      <td>${this._number(run.cached_input_tokens)}</td>
      <td>${this._number(run.provider_request_count)}</td>
      <td>${run.first_text_ms == null ? "—" : this._e(this._duration(run.first_text_ms))}</td>
      <td class="mono" title="${this._e(run.resolved_conversation_id || "")}">${this._e((run.resolved_conversation_id || "—").slice(0,22))}${(run.resolved_conversation_id || "").length > 22 ? "…" : ""}</td>
      <td>${this._e(this._continuityLabel(run))}</td>
      <td>${run.successful === false ? this._e(run.error_type || "Failed") : run.successful === true ? "Success" : "Unknown"}${run.capture_incomplete ? " · Capture incomplete" : ""}${run.diagnostics_error ? " · Summary diagnostics unavailable" : ""}</td>
      <td><div class="actions"><button class="secondary" data-view="${this._e(run.debug_id)}">View</button><button class="secondary" data-copy="${this._e(run.debug_id)}">${embedded ? "Copy first page" : "Copy entire log"}</button></div></td>
    </tr>`).join("");

    this.shadowRoot.innerHTML = `${this._styles()}<main>
      <div class="debug-intro"><section class="page-intro"><h1>Request debugging</h1><p>Inspect retained request data and provider timings.</p></section><button id="refresh" class="secondary" ${this._loading ? "disabled" : ""}>Refresh</button></div>
      <section class="card warning"><strong>Debug captures can contain private data</strong><p>Captures may include prompts, conversations, entity states and private saved data. Enable only while troubleshooting.</p><details><summary>What is captured?</summary><p>Recent captures can include retrieved memories, tool schemas, provider events and tool results carried into later requests. Captures are bounded, held in memory and disappear when Home Assistant restarts.</p></details></section>
      ${this._error ? `<div class="error-box" role="alert">${this._e(this._error)}</div>` : ""}
      <section class="card"><div class="controls">
        <label ${embedded ? "hidden" : ""}>Conversation agent<select id="agent" ${this._loading ? "disabled" : ""}>${agentOptions}</select></label>
        <label>Capture limit<select id="limit" ${unavailable ? "disabled" : ""}>${known ? "" : '<option value="">Unknown</option>'}${(status.allowed_limits || [5,10,25,50]).map((value) => `<option value="${value}" ${Number(status.limit) === Number(value) ? "selected" : ""}>${value} runs</option>`).join("")}</select></label>
        <label class="switch-row"><span id="capture-label">Request debugging</span><span class="switch-control"><input id="enabled" type="checkbox" role="switch" aria-labelledby="capture-label" ${status.enabled ? "checked" : ""} ${unavailable ? "disabled" : ""}><span class="switch-track" aria-hidden="true"></span></span><span>${!known ? "Unknown" : status.enabled ? "Enabled" : "Disabled"}</span></label>
        <button id="clear" class="danger" ${unavailable || !status.count ? "disabled" : ""}>Clear captures</button>
      </div><p class="status">${this._e(statusText)}</p></section>
      <section class="card"><div class="card-heading"><div><h2>Recent debug runs</h2><p>Review captures for secrets before copying or sharing.</p><details><summary>How to read debug runs</summary><p>${embedded ? "Times are measured locally. First text is relative to provider request dispatch. Session handling describes how this run resolved conversation history. Prompt-cache hits can be shared across separate sessions and do not imply shared conversation history." : "Times are measured locally. First text is relative to provider request dispatch. Continuity shows whether the request started a new conversation, continued the incoming Home Assistant conversation, or restored integration-managed continuity."}</p></details></div></div><div class="table-wrap" tabindex="0"><table><thead><tr><th>Completed</th><th>Run</th><th>Input</th><th>Cached</th><th>Requests</th><th>First text</th><th>Conversation ID</th><th>${embedded ? "Session handling" : "Continuity"}</th><th>Result</th><th>Debug log</th></tr></thead><tbody>${rows}</tbody></table>${rows ? "" : `<div class="empty">${!known ? this._e(statusText) : this._error ? "Recent captures could not be refreshed." : status.enabled ? "No debug runs captured yet." : "Enable request debugging to capture future runs."}</div>`}</div></section>
    </main>
    <dialog id="debug-dialog" aria-labelledby="debug-dialog-title"><div class="dialog-head"><h2 id="debug-dialog-title">Debug run</h2><button id="close-debug" class="secondary" aria-label="Close">Close</button></div><div class="dialog-body"><pre id="debug-json"></pre></div><div class="dialog-foot">${embedded ? `<span id="debug-provider-status" class="status"></span><button id="debug-provider-previous" class="secondary" disabled>Previous requests</button><button id="debug-provider-next" class="secondary" disabled>Next requests</button>` : ""}<span class="status">Review for secrets before sharing.</span><button id="copy-debug-log" class="primary" disabled>${embedded ? "Copy visible page" : "Copy entire debug log"}</button></div></dialog>
    <dialog id="debug-confirm-dialog" class="confirm-dialog" aria-labelledby="debug-confirm-title"><div class="dialog-head"><h2 id="debug-confirm-title">Clear debug captures?</h2></div><div class="dialog-body"><p>This removes all captured debug runs for the selected assistant. This cannot be undone.</p></div><div class="dialog-foot"><button id="debug-confirm-cancel" class="secondary">Cancel</button><button id="debug-confirm-accept" class="danger">Clear captures</button></div></dialog>
    <div id="toast" class="toast" role="status" aria-live="polite"></div>`;

    this.shadowRoot.querySelector("#agent")?.addEventListener("change", (event) => this._selectAgent(event.target.value));
    this.shadowRoot.querySelector("#enabled")?.addEventListener("change", (event) => this._configure({enabled:event.target.checked}));
    this.shadowRoot.querySelector("#limit")?.addEventListener("change", (event) => this._configure({limit:Number(event.target.value)}));
    this.shadowRoot.querySelector("#clear")?.addEventListener("click", () => this._clear());
    this.shadowRoot.querySelector("#refresh")?.addEventListener("click", async () => { try { if (this._agent) await this._loadRuns(); else await this._loadAgents(); } catch (err) { this._toast(err.message || String(err), true); } });
    this.shadowRoot.querySelectorAll("[data-view]").forEach((button) => button.addEventListener("click", () => this._viewRun(button.dataset.view)));
    this.shadowRoot.querySelectorAll("[data-copy]").forEach((button) => button.addEventListener("click", () => this._copyRun(button.dataset.copy)));
    this.shadowRoot.querySelector("#close-debug")?.addEventListener("click", () => this.shadowRoot.querySelector("#debug-dialog")?.close());
    for (const direction of ["previous", "next"]) {
      const button = this.shadowRoot.querySelector(`#debug-provider-${direction}`);
      button?.addEventListener("click", () => {
        if (this._eocDebugId) void this._viewRun(this._eocDebugId, Number(button.dataset.offset) || 0);
      });
    }
    this.shadowRoot.querySelector("#copy-debug-log")?.addEventListener("click", async (event) => {
      try { await this._copyText(event.currentTarget.dataset.text || ""); this._toast(embedded ? "Visible debug page copied" : "Entire debug log copied"); }
      catch (err) { this._toast(`Unable to copy debug log: ${err.message || String(err)}`, true); }
    });
  }
}

if (!customElements.get("extended-openai-debug-panel")) {
  customElements.define("extended-openai-debug-panel", ExtendedOpenAIDebugPanel);
}
