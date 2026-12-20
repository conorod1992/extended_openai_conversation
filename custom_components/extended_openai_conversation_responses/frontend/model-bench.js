import {captureConfigurationOwner, configurationSubmissionIsCurrent} from "./configuration-acknowledgement.js";
import {invalidateUsageWindows} from "./management-cache.js";
import {beginOperation} from "./operation-ownership.js";

export const benchMarkup = `<section class="content-card" id="model-bench">
  <h2>Model Test Bench</h2>
  <p>Compare two or three model and tier choices using OpenAI Responses. Tests use fictional devices and send no home data. Home Assistant performs no device actions.</p>
  <button type="button" class="secondary" id="bench-load">Choose models</button>
  <div class="config-stack" hidden id="bench-options">
    <label>Test scenario<select id="bench-preset" aria-describedby="bench-task">
      <option value="simple">Simple device control</option>
      <option value="large" disabled>Large home and reasoning</option>
    </select></label>
    <p id="bench-task"></p>
    ${["first","second","third"].map((id,i) => `<div class="section-actions" ${i === 2 ? "hidden" : ""}>
      <label>${["First","Second","Third"][i]} model<select id="bench-${id}"></select></label>
      <label>Processing tier ${i+1}<select id="bench-${id}-tier"></select></label>
    </div>`).join("")}
    <button class="secondary" type="button" id="bench-toggle">Add third model</button>
    <label>Runs per choice<select id="bench-count"><option>3</option><option>4</option><option>5</option></select></label>
    <p>Each run sends one billable request at the recommended effort. Fast and Ultrafast may cost more. Auto uses the project setting. Leaving stops future runs.</p>
    <p>Times include network, provider processing and tool call validation. The first request may take longer. The first choice is the baseline. Compare medians over several runs.</p>
    <div class="section-actions"><button type="button" id="bench-run"></button><button type="button" class="secondary" id="bench-stop" hidden>Stop after this run</button></div>
  </div>
  <p role="status" id="bench-status"></p><div id="bench-results"></div>
</section>`;

const labels = new Map(Object.entries({default:"Standard", fast:"Fast", ultrafast:"Ultrafast", auto:"Auto", implicit:"Provider default", flex:"Flex"}));
const title = choice => choice.name + " · " + labels.get(choice.tier);

function statistics({tier, trials}) {
  const automatic = tier === "auto" || tier === "implicit";
  const passed = trials.filter(t => t.passed);
  const included = passed.filter(t => automatic || t.actual_tier === tier);
  const times = included.map(t => t.ms).sort((a,b) => a-b);
  const n = times.length;
  const mid = Math.floor(n / 2);
  return {
    passed:passed.length, n, automatic,
    unverified:included.some(t => !labels.has(t.actual_tier)),
    mixed:new Set(included.map(t => t.actual_tier).filter(t => labels.has(t))).size > 1,
    median:n % 2 ? times[mid] : n ? (times[mid-1] + times[mid]) / 2 : 0,
    average:n ? times.reduce((a,b) => a+b, 0) / n : 0,
    range:n ? times[n-1] - times[0] : 0,
  };
}

function difference(base, value, percent = false) {
  const delta = Math.round((base - value) * 10) / 10;
  if (!delta) return "No change";
  const amount = Math.abs(delta);
  const ratio = base ? 100 * amount / base : 0;
  const pct = percent && ratio ? ` (${ratio < 0.1 ? "<0.1" : ratio.toFixed(1)}%)` : "";
  return `${amount} ms ${delta > 0 ? "quicker" : "slower"}${pct}`;
}

function report(output, rows, count) {
  // Keep the disclosure and its keyboard focus across incoming trials.
  if (!output.childElementCount) {
    output.innerHTML = `<div class="metric-grid"></div>
      <p>Times shown are the median of successful runs. This reduces the effect of unusually slow responses.</p>
      <p class="bench-warning" hidden><b>The speed difference may not be consistent.</b> Run the comparison again to check.</p>
      <details><summary>Individual results and statistics</summary><div></div></details>
      <details><summary>Will I notice the difference?</summary>
        <p>As a rough guide, under 100 ms can be hard to notice. A few hundred milliseconds may feel quicker, and half a second is often noticeable. This varies by person and task.</p>
        <p>These times exclude speech recognition, device actions and spoken replies. A slow first run can skew the average more than the median.</p>
      </details>`;
  }
  const grid = output.querySelector(".metric-grid");
  const results = output.querySelector("details div");
  grid.replaceChildren();
  results.replaceChildren();
  const complete = rows.every(row => row.trials.length === count);
  const stats = rows.map(statistics);
  const base = stats[0];
  const comparable = s => s.n >= 3 && !s.unverified;
  let variable = false;
  rows.forEach((choice,i) => {
    const {tier, trials} = choice;
    const s = stats[i];
    const card = document.createElement("section");
    card.className = "metric";
    const line = (tag, text, parent = card) => {
      const node = document.createElement(tag);
      node.textContent = text;
      parent.append(node);
    };
    line("h3", title(choice));
    line("strong", s.n ? `${s.median} ms` : "No eligible times");
    const used = s.n < s.passed ? ` · ${s.n} used for timing` : "";
    line("span", `${s.passed} of ${trials.length} passed` + used);
    if (!s.automatic && trials.some(t => t.actual_tier !== tier)) {
      line("small", "A different or unverified tier was excluded from timing.");
    }
    if (s.unverified) line("small", "Includes times with unverified tiers.");
    if (s.mixed) line("small", "Includes multiple processing tiers.");
    if (!complete) line("small", `${trials.length} of ${count} runs complete`);
    const compare = i > 0 && complete && comparable(base) && comparable(s);
    if (!i) line("b", "Baseline");
    else if (compare) {
      line("b", difference(base.median, s.median, true));
      const spread = Math.max(s.range, base.range);
      if (spread && spread >= Math.abs(base.median - s.median)) variable = true;
    } else if (complete) {
      line("small", "Each choice needs at least three eligible times, all with verified tiers.");
    }
    grid.append(card);
    line("h4", title(choice) + (trials.length ? " · Effort " + (trials[0].effort ?? "unspecified") : ""), results);
    if (s.n) line("div", `${Math.round(s.average * 10) / 10} ms average`, results);
    if (compare) line("div", "Average difference vs baseline · " + difference(base.average, s.average), results);
    if (trials[0]?.preset === "large") {
      const known = trials.filter(t => t.cached_tokens != null);
      line("div", `Cache hits · ${known.filter(t => t.cached_tokens > 0).length} of ${known.length} reported` + (known.length < trials.length ? " · Partial data" : ""), results);
    }
    const list = document.createElement("ol");
    for (const trial of trials) {
      const row = document.createElement("li");
      const actual = labels.get(trial.actual_tier);
      const note = actual ? "Served on " + actual : "Tier unverified";
      row.textContent = `${trial.passed ? "Pass" : "Failed to request the correct action"} · ${trial.ms} ms · ${note}`;
      if (!s.automatic && trial.actual_tier !== tier) row.textContent += " · Excluded from timings";
      if (trial.preset) {
        const tokens = document.createElement("div");
        tokens.textContent = `Tokens · ${trial.input_tokens ?? "unknown"} input · ${trial.cached_tokens ?? "unknown"} cached · ${trial.output_tokens ?? "unknown"} output`;
        row.append(tokens);
      }
      list.append(row);
    }
    results.append(list);
  });
  output.querySelector(".bench-warning").hidden = !variable;
}

function unlock(box) {
  box.querySelector("#bench-stop").hidden = true;
  for (const field of box.querySelectorAll("select, #bench-run, #bench-toggle, #bench-load")) field.disabled = false;
}

export function retireBench(panel) {
  const box = panel.shadowRoot?.querySelector("#model-bench");
  if (!box?.querySelector("#bench-load:disabled:not([hidden]), #bench-stop:not([hidden])")) return;
  unlock(box);
  box.querySelector("#bench-status").textContent = "Test interrupted. An outstanding request may still be billed.";
}

export function bindBench(panel) {
  const box = panel.shadowRoot.querySelector("#model-bench");
  if (!box) return;
  const get = id => box.querySelector("#bench-" + id);
  const load = get("load"), run = get("run"), stop = get("stop"), status = get("status");
  const preset = get("preset"), count = get("count"), toggle = get("toggle"), output = get("results");
  const fields = ["first","second","third"].map(id => ({model:get(id), tier:get(id+"-tier")}));
  const third = fields[2].model.closest("div");
  const choices = () => fields.slice(0, third.hidden ? 2 : 3).map(({model,tier}) => ({
    name:model.value, tier:tier.value, trials:[],
  }));
  const update = () => {
    const rows = choices();
    run.disabled = new Set(rows.map(title)).size !== rows.length;
    const requests = rows.length * Number(count.value);
    run.textContent = `Compare · ${requests} requests`;
    get("task").textContent = preset.value === "large"
      ? `Find the warmest unoccupied upstairs bedroom and turn off its heater only if the window is open. About 10,000 input tokens per request (${requests * 10},000 total). This costs more than simple control. Prompt caching may affect timings and charges.`
      : "Turn off one simulated test switch.";
    status.textContent = run.disabled ? "Choose different model and tier combinations." : "";
    output.replaceChildren();
  };
  preset.onchange = count.onchange = update;
  toggle.onclick = () => {
    third.hidden = !third.hidden;
    toggle.textContent = third.hidden ? "Add third model" : "Remove third model";
    update();
    if (!third.hidden) fields[2].model.focus();
  };
  const ownership = () => {
    const owner = captureConfigurationOwner(panel);
    const visit = panel._eocViewAssetToken;
    const current = beginOperation(panel, "model-bench");
    return () => box.isConnected && current() && !panel._eocPresentationBlocked
      && panel._eocViewAssetToken === visit && panel._viewKey() === "usage-maintenance/diagnostics"
      && configurationSubmissionIsCurrent(panel, owner);
  };
  load.onclick = async () => {
    const current = ownership();
    load.disabled = true;
    status.textContent = "Loading models…";
    try {
      const {models,tiers,presets} = await panel._call("diagnostics", "bench_models");
      if (!current()) return;
      if (!tiers || !models.length || models.some(id => !tiers[id]?.length || tiers[id].some(t => !labels.has(t)))) {
        throw new Error("Processing tiers unavailable. Refresh Diagnostics and try again.");
      }
      preset.options[1].disabled = !presets?.includes("large");
      fields.forEach(({model,tier},i) => {
        model.replaceChildren(...models.map(id => new Option(id, id)));
        model.selectedIndex = i % models.length;
        const refresh = () => tier.replaceChildren(...tiers[model.value].map(t => new Option(labels.get(t),t)));
        refresh();
        model.onchange = () => { refresh(); update(); };
        tier.onchange = update;
      });
      load.hidden = true;
      get("options").hidden = false;
      update();
      fields[0].model.focus();
    } catch (error) {
      if (current()) {
        load.disabled = false;
        status.textContent = error.message || "Unable to load models. Try again.";
      }
    }
  };
  run.onclick = async () => {
    const current = ownership();
    const rows = choices();
    const scenario = preset.value;
    const size = rows.length;
    const start = Math.floor(Math.random() * size);
    const requests = Number(count.value) * size;
    const agentId = panel._agentId;
    let stopped = false;
    stop.onclick = () => {
      stopped = true;
      stop.disabled = true;
      status.textContent = "Stopping after the current request…";
    };
    for (const field of box.querySelectorAll("select, #bench-run, #bench-toggle")) field.disabled = true;
    stop.hidden = stop.disabled = false;
    output.replaceChildren();
    try {
      for (let i = 0; i < requests && !stopped; i++) {
        const round = Math.floor(i / size);
        const choice = rows[(start + round + i) % size];
        status.textContent = `Testing ${title(choice)} · Request ${i+1} of ${requests}`;
        const result = await panel._call("diagnostics", "bench_trial", {
          name:choice.name, settings:{service_tier:choice.tier, preset:scenario},
        }).finally(() => {
          // Usage can be recorded even when the acknowledgement is lost or
          // this view has closed. Never retry a potentially billed trial.
          invalidateUsageWindows(panel, agentId);
          panel._sectionCache.delete(agentId + "|overview");
          panel._eocSectionCacheTimes.delete(agentId + "|overview");
        });
        if (!current()) return;
        if ((result.preset ?? "simple") !== scenario) throw new Error("Scenario changed. Reload Diagnostics before retrying.");
        choice.trials.push(result);
        report(output, rows, requests / size);
      }
      status.textContent = stopped ? "Stopped." : "Comparison complete.";
    } catch (error) {
      if (current()) status.textContent = `Comparison stopped. ${error.message || "Check the connection."} The last request may be billed.`;
    } finally {
      if (current()) unlock(box);
    }
  };
}
