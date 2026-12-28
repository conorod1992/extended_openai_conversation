// Shared markup for editor settings and local, unsaved forms. Only persisted
// settings should pass data-config or participate in assistant draft handling.
export const option = (panel, value, selected, label = null, disabled = false) => `<option value="${panel._e(value)}" ${disabled ? "disabled" : ""} ${String(value) === String(selected) ? "selected" : ""}>${panel._e(label || panel._titleCase(value))}</option>`;

export function scalarSelect({id, label, options, detail = "", attributes = "", field = "", unavailable = false}) {
  return `<div class="setting eoc-scalar-field ${unavailable ? "is-disabled eoc-unavailable-model-setting" : ""}" ${field}>${label}<select id="${id}" ${attributes}>${options}</select><div class="eoc-field-detail" dir="auto">${detail}</div></div>`;
}

export function switchControl(id, checked, attributes = "") {
  return `<span class="switch-control"><input id="${id}" type="checkbox" role="switch" ${checked ? "checked" : ""} ${attributes}><span class="switch-track" aria-hidden="true"></span></span>`;
}
