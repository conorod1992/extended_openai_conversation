// Describe only statically knowable outcomes; branches/templates remain runtime decisions.
export function localRuleActionSummary(action = {}) {
  const actions = Array.isArray(action.actions) ? action.actions : [];
  const prefix = `Runs ${actions.length} local step${actions.length === 1 ? "" : "s"}`;
  let response;
  let stopped = false;
  let failed = false;
  let dynamic = false;
  for (const step of actions) {
    if (!step || step.enabled === false) continue;
    if ((step.enabled !== undefined && typeof step.enabled !== "boolean") || ["choose", "if", "repeat", "parallel", "sequence", "condition"].some(key => key in step)) {
      dynamic = true;
      break;
    }
    if ("set_conversation_response" in step) response = step.set_conversation_response;
    if ("stop" in step) {
      stopped = true;
      failed = step.error === true;
      break;
    }
  }
  if (dynamic) return `${prefix} · response depends on local actions${action.continue_to_ai ? " · may continue to AI unless actions respond, stop, or fail" : " without an AI request"}`;
  if (failed) response = action.failure_response;
  else if (response === undefined || response === null) {
    if (action.continue_to_ai && !stopped) return `${prefix} then continues to AI`;
    response = action.success_response;
  }
  const text = String(response ?? "");
  const reply = /\{[{%#]/.test(text) ? " · replies using a conversation response template" : ` · replies “${text}”`;
  return `${prefix} without an AI request${failed ? " · aborts" : stopped ? " · stops" : ""}${reply}`;
}

export const requestInputs = [
  ["exposed_states", "Exposed device states", "Skip automatic state collection and camera inspection. Tools can still look up states."],
  ["function_tools", "Function Tools", "EOAI will omit Function Tool definitions and reject requests from the model to run them during this request. Local rule actions are unaffected."],
  ["saved_memories", "Saved memories", "Skip automatic recall and saved memory tools. Temporary memories are separate."],
  ["knowledge", "Knowledge sources", "Skip searches of this assistant’s knowledge sources."],
];

export function skippedInputLabels(action) {
  const skips = action?.request_skips;
  return Array.isArray(skips) ? requestInputs.filter(([key]) => skips.includes(key)).map(([,label]) => label) : [];
}
