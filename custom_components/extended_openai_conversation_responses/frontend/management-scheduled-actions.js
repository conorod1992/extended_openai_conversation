import {
  captureConfigurationOwner,
  configurationSubmissionIsCurrent,
} from "./configuration-acknowledgement.js";
import {callMutation} from "./mutation-response.js";

const VIEW = "capabilities/scheduled-actions";
const WRITE_BUTTONS = "[data-cancel-action], #cleanup-scheduled-actions";
const writes = new WeakMap();

function writeKey({agentId, entryId, userId, authenticationGeneration}) {
  return JSON.stringify([agentId, entryId, userId, authenticationGeneration]);
}

function timestamp(panel, action, field) {
  const utc = action[field];
  const local = action[field + "_local"];
  const label = typeof local === "string" && local
    ? local.replace("T", " ").replace(/\.\d+(?=[+-])/, "")
    : panel._formatDate(utc, "shortOffset");
  return {
    label,
    html: '<time datetime="' + panel._e(utc) + '" title="UTC ' + panel._e(utc)
      + '">' + panel._e(label) + '</time>',
  };
}

function renderHealth(health, busy) {
  if (!health) return "";
  if (health.state === "quarantined") {
    return '<p class="notice warning">Saved queue needs repair. Check the Home Assistant logs before restarting.</p>';
  }
  if (health.state === "recovering") {
    return '<p class="notice" role="status">Checking saved storage before resuming the queue.</p>';
  }
  if (health.state !== "available") return "";
  const count = field => Number.isSafeInteger(health[field]) && health[field] > 0 ? health[field] : 0;
  const expired = count("expired");
  const cleanup = count("cleanup");
  const executing = count("executing");
  const longRunning = count("long_running");
  const withoutWaiter = count("without_waiter");
  const warnings = [];
  if (expired) warnings.push(expired + " expired");
  if (cleanup) warnings.push(cleanup + " awaiting cleanup");
  if (executing) warnings.push(executing + " executing");
  if (longRunning) warnings.push(longRunning + " running for at least 5 minutes");
  if (withoutWaiter) warnings.push(withoutWaiter + " without a worker. Cancel them or restart Home Assistant to resume");
  if (!warnings.length) return "";
  return '<p class="notice" role="status">' + warnings.join(" · ") + '</p>'
    + (expired || cleanup
      ? '<button type="button" class="secondary" id="cleanup-scheduled-actions"'
        + (busy ? " disabled" : "") + '>Clean up non-executable actions</button>'
      : "");
}

export function renderScheduledActions(panel) {
  const result = panel._result;
  const escape = value => panel._e(String(value));
  const busy = writes.get(panel)?.has(writeKey(captureConfigurationOwner(panel)));
  let content;
  if (result?.status === "unavailable") {
    content = '<p class="notice warning" role="status">The scheduled action queue is unavailable.</p>';
  } else if (result?.status !== "ok" || !Array.isArray(result.actions)) {
    content = '<p class="notice warning" role="alert">Unable to read scheduled actions. Refresh to try again.</p>';
  } else if (!result.actions.length) {
    content = '<section class="content-card"><h2>No pending actions for this assistant.</h2>'
      + '<p>Scheduled tools appear here with their start times. Select Refresh to check for new actions.</p></section>';
  } else {
    content = '<div class="list">' + result.actions.map(action => {
      const {html: scheduled, label: date} = timestamp(panel, action, "scheduled_at");
      const description = escape(action.description);
      const created = action.created_at ? "Created " + timestamp(panel, action, "created_at").html : "";
      const reference = action.reference ? "Reference " + escape(action.reference) : "";
      const detail = [created, reference].filter(Boolean).join(" · ");
      return '<article class="content-card"><div class="section-heading"><div><h2>' + description
        + '</h2><p>' + scheduled + '</p>' + (detail ? '<p>' + detail + '</p>' : "")
        + '</div><button type="button" class="secondary" data-cancel-action="' + escape(action.action_id)
        + '" aria-label="Cancel ' + description + ' at ' + escape(date)
        + (reference ? ' · ' + reference : "")
        + '"' + (busy ? " disabled" : "") + '>Cancel</button></div></article>';
    }).join("") + '</div>';
  }
  return '<section class="page-intro queue-heading"><h1>Scheduled Actions</h1>'
    + '<button type="button" class="secondary" id="refresh-scheduled-actions">Refresh</button>'
    + '<p>Review or cancel pending Function Tools for this assistant. Home Assistant timers and delayed conversation commands are managed separately.</p></section>'
    + renderHealth(result?.health, busy) + content;
}

export function bindScheduledActions(panel) {
  panel.shadowRoot.querySelector("#refresh-scheduled-actions")?.addEventListener("click", () => panel._loadSection());
  panel.shadowRoot.querySelector("#cleanup-scheduled-actions")?.addEventListener("click", () => submitAction(panel, "cleanup"));
  for (const button of panel.shadowRoot.querySelectorAll("[data-cancel-action]")) {
    button.addEventListener("click", () => cancelAction(panel, button.dataset.cancelAction));
  }
}

export async function cancelAction(panel, actionId) {
  return submitAction(panel, "cancel", actionId);
}

async function submitAction(panel, action, actionId) {
  const owner = captureConfigurationOwner(panel);
  const inView = () => panel.isConnected !== false && panel._viewKey() === VIEW && panel._data?.is_admin === true;
  const isCurrent = () => inView() && configurationSubmissionIsCurrent(panel, owner);
  const key = writeKey(owner);
  let pending = writes.get(panel);
  if (!pending) writes.set(panel, pending = new Set());
  if (!isCurrent() || pending.has(key)) return;
  pending.add(key);
  for (const button of panel.shadowRoot.querySelectorAll(WRITE_BUTTONS)) button.disabled = true;
  const cleaning = action === "cleanup";
  const successMessage = cleaning ? "Non-executable actions cleaned up" : "Scheduled action cancelled";
  const unconfirmed = cleaning ? "Cleanup could not be confirmed." : "Cancellation could not be confirmed.";
  try {
    const result = await callMutation(
      () => cleaning
        ? panel._call("scheduled_actions", "cleanup", {})
        : panel._call("scheduled_actions", "cancel", {action_id: actionId}),
    );
    if (!isCurrent()) return;
    if (cleaning ? result?.status === "cleaned" : result?.status === "cancelled" && result.action_id === actionId) {
      panel._toast(successMessage);
    } else if (result?.status === "not_pending") {
      panel._toast("This action is no longer pending.", true);
    } else if (result?.status === "unavailable") {
      panel._toast("The scheduled action queue is unavailable.", true);
    } else {
      panel._toast(unconfirmed, true);
    }
  } catch (error) {
    if (isCurrent()) {
      if (error?.mutationOutcome === "committed") {
        panel._toast(successMessage);
      } else if (error?.mutationOutcome === "rejected") {
        panel._toast(cleaning ? unconfirmed : "The scheduled action could not be cancelled.", true);
      } else {
        panel._toast(unconfirmed, true);
      }
    }
  } finally {
    pending.delete(key);
    // The normal route loader owns incoming data after switching assistants.
    if (inView() && writeKey(captureConfigurationOwner(panel)) === key) await panel._loadSection();
  }
}
