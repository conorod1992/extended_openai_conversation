export const hasRoutingCapture = value => /\{(?:[A-Za-z_][A-Za-z0-9_]{0,63}\}|[{%#])/.test(value);

export function syncRequestRuleRoutingControls(root, efforts = null, selectedEffort = null, retainUnavailable = false) {
  const q = selector => root?.querySelector?.(selector);
  const reasoning = q("#rule-reasoning");
  const reset = Boolean(q("#rule-reset")?.checked);
  const fields = [q("#rule-model"), q("#rule-azure-model"), reasoning];
  for (const field of fields) if (field) field.disabled = reset;
  if (reasoning && Array.isArray(efforts)) {
    const desired = selectedEffort ?? reasoning.value;
    setReasoningOptions(root, efforts, desired, retainUnavailable);
  }
  const scope = q("#rule-routing-scope-label");
  if (scope) scope.hidden = q("#rule-action-type")?.value !== "model_routing"
    || !(reset || fields.some(field => field?.value.trim()));
}

export function setReasoningOptions(root, efforts, selected = "", retainUnavailable = false) {
  const reasoning = root?.querySelector?.("#rule-reasoning");
  if (!reasoning) return;
  const fixed = [...new Set(efforts.filter(value => value && !hasRoutingCapture(value)))];
  const legacy = hasRoutingCapture(selected);
  const unavailable = Boolean(selected && !fixed.includes(selected) && retainUnavailable);
  const options = legacy || unavailable ? ["", ...fixed, selected] : ["", ...fixed];
  reasoning.replaceChildren(...options.map((value) => {
    const option = reasoning.ownerDocument.createElement("option");
    option.value = value;
    option.disabled = (legacy || unavailable) && value === selected;
    option.textContent = option.disabled ? legacy ? `Previous capture ${value} (replace)` : `${value} (unavailable)`
      : value ? value.charAt(0).toUpperCase() + value.slice(1) : "Keep current";
    return option;
  }));
  reasoning.value = options.includes(selected) ? selected : "";
}
