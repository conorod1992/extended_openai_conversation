import {captureConfigurationOwner, configurationSubmissionIsCurrent} from "./configuration-acknowledgement.js";
import {beginOperation} from "./operation-ownership.js";

export const benchMarkup = `<section class="content-card" id="model-bench">
  <h2>Model Test Bench</h2>
  <p>Compare two models on “Turn off the test switch” using OpenAI Responses. The switch is simulated. Only the test prompt and tool are sent. Home Assistant performs no device actions.</p>
  <button type="button" class="secondary" id="bench-load">Choose models</button>
  <div class="config-stack" hidden id="bench-options">
    <label>First model<select id="bench-first"></select></label>
    <label>Second model<select id="bench-second"></select></label>
    <label>Runs per model<select id="bench-count"><option>3</option><option>4</option><option>5</option></select></label>
    <p>Each run sends one billable request using the recommended effort. Times include the provider round trip through validation of the tool call. Leaving stops future runs.</p>
    <div class="section-actions"><button type="button" id="bench-run"></button><button type="button" class="secondary" id="bench-stop" hidden>Stop after this run</button></div>
  </div>
  <p role="status" id="bench-status"></p><div id="bench-results"></div>
</section>`;

function report(output, rows, count) {
  output.replaceChildren();
  for (const [model, trials] of rows) {
    const times = trials.filter(t => t.passed).map(t => t.ms).sort((a,b) => a-b);
    const middle = Math.floor(times.length / 2);
    const median = times.length % 2 ? times[middle] : (times[middle-1] + times[middle]) / 2;
    const heading = document.createElement("h3");
    heading.textContent = model;
    const summary = document.createElement("p");
    summary.textContent = `${times.length} of ${trials.length} passed · ${count} planned`;
    if (times.length) summary.textContent += ` · Median time to correct call ${median} ms`;
    if (trials.length) summary.textContent += ` · Effort ${trials[0].effort ?? "unspecified"}`;
    const list = document.createElement("ol");
    for (const trial of trials) {
      const row = document.createElement("li");
      row.textContent = `${trial.passed ? "Pass" : "Failed to request the correct action"} · ${trial.ms} ms`;
      list.append(row);
    }
    output.append(heading, summary, list);
  }
}

function unlock(box) {
  box.querySelector("#bench-stop").hidden = true;
  for (const field of box.querySelectorAll("select, #bench-run, #bench-load")) field.disabled = false;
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
  const first = get("first"), second = get("second"), count = get("count");
  const output = get("results");
  const update = () => {
    run.disabled = first.value === second.value;
    run.textContent = `Compare · ${2 * Number(count.value)} requests`;
    status.textContent = run.disabled ? "Choose two different models." : "";
    output.replaceChildren();
  };
  for (const field of [first, second, count]) field.onchange = update;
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
      const {models} = await panel._call("diagnostics", "bench_models");
      if (!current()) return;
      if (models.length < 2) throw new Error("Two compatible models are required.");
      for (const select of [first, second]) select.replaceChildren(...models.map(id => new Option(id, id)));
      second.selectedIndex = 1;
      load.hidden = true;
      get("options").hidden = false;
      update();
      first.focus();
    } catch (error) {
      if (current()) {
        load.disabled = false;
        status.textContent = error.message || "Unable to load models. Try again.";
      }
    }
  };
  run.onclick = async () => {
    const current = ownership();
    const models = [first.value, second.value];
    const total = Number(count.value);
    const rows = new Map(models.map(model => [model, []]));
    let stopped = false;
    stop.onclick = () => {
      stopped = true;
      stop.disabled = true;
      status.textContent = "Stopping after the current request…";
    };
    for (const field of [run, first, second, count]) field.disabled = true;
    stop.hidden = stop.disabled = false;
    output.replaceChildren();
    try {
      for (let i = 0; i < total * 2 && !stopped; i++) {
        const name = models[i % 2];
        status.textContent = `Testing ${name} · Request ${i+1} of ${total*2}`;
        const result = await panel._call("diagnostics", "bench_trial", {name});
        if (!current()) return;
        rows.get(name).push(result);
        report(output, rows, total);
      }
      status.textContent = stopped ? "Stopped." : "Comparison complete.";
    } catch (error) {
      if (current()) status.textContent = `Comparison stopped. ${error.message || "Check the connection."} The last request may be billed.`;
    } finally {
      if (current()) unlock(box);
    }
  };
}
