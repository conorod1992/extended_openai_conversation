export const DECISION_GUIDANCE_STYLES = `
    .eoc-decision-badge{display:inline-flex;align-items:center;min-height:20px;padding:2px 7px;border-radius:999px;border:1px solid var(--divider-color);background:var(--secondary-background-color);color:var(--eoc-muted-text);font-size:11px;font-weight:650;line-height:1.25;white-space:nowrap}
    .eoc-decision-badge.recommended{border-color:color-mix(in srgb,var(--primary-color) 45%,var(--divider-color));color:var(--primary-text-color)}
    .eoc-confirm-scope,.eoc-restore-scope{margin:12px 0 0;padding:10px 12px;border-radius:8px;background:var(--secondary-background-color);color:var(--eoc-muted-text);line-height:1.4}
    .eoc-confirm-scope strong,.eoc-restore-scope strong{color:var(--primary-text-color)}
    .eoc-more-phrases{opacity:.8}
    .eoc-live-request-test{margin-top:16px}
    .eoc-live-request-test>summary{cursor:pointer;display:flex;align-items:center;justify-content:space-between;gap:12px;font-weight:650}
    .eoc-live-request-body{padding-top:14px}
    .eoc-live-request-result{margin-top:12px;white-space:pre-wrap;line-height:1.45}
    .eoc-live-label{display:inline-flex;align-items:center;min-height:22px;padding:2px 8px;border-radius:999px;border:1px solid var(--error-color);color:var(--eoc-error-text);font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.04em}
  `;

export function assistantScopeLabel(agent) {
  if (!agent) return "";
  const title = String(agent.title || "Unnamed assistant").trim();
  const entryTitle = String(agent.entry_title || "").trim();
  return entryTitle && entryTitle !== title ? `${title} — ${entryTitle}` : title;
}

export function restoreConfirmationFocus(panel, button) {
  // A disabled opener can't receive native focus when the dialog closes.
  // Chromium may still report Cancel as active until the next layout.
  const active = panel.shadowRoot.activeElement;
  const doc = panel.ownerDocument;
  if (button?.isConnected && (active?.closest("#confirm-dialog:not([open])")
      || !active && doc.activeElement === doc.body)) button.focus({preventScroll:true});
}

function addScopeNode(container, className, agentLabel, subject = "") {
  if (!container) return;
  let node = container.querySelector(`.${className}`);
  if (!agentLabel) {
    node?.remove();
    return;
  }
  if (!node) {
    node = document.createElement("p");
    node.className = className;
    container.prepend(node);
  }
  node.replaceChildren();
  const strong = document.createElement("strong");
  strong.textContent = "Assistant: ";
  node.append(strong, document.createTextNode(agentLabel));
  if (subject) node.append(document.createElement("br"), document.createTextNode(`Item: ${subject}`));
}


export function enhanceConfirmationScope(panel, subject, agent) {
  const dialog = panel.shadowRoot?.querySelector("#confirm-dialog");
  const body = dialog?.querySelector(".dialog-body");
  addScopeNode(body, "eoc-confirm-scope", assistantScopeLabel(agent), subject);
  const scope = body?.querySelector(".eoc-confirm-scope");
  if (scope) scope.id = "confirm-scope";
  dialog?.setAttribute("aria-describedby", scope ? "confirm-scope confirm-message" : "confirm-message");
}

export function prepareConfirmationDetails(dialog) {
  const body = dialog.querySelector(".dialog-body");
  body.scrollTop = 0;
  // Give the first Shift+Tab a target immediately. ResizeObserver can arrive
  // a frame later, and is still needed for text or viewport changes.
  if (typeof ResizeObserver === "undefined") { body.tabIndex = 0; return; }
  const update = () => {
    if (body.scrollHeight > body.clientHeight) body.tabIndex = 0;
    else body.removeAttribute("tabindex");
  };
  update();
  if (body.__eocConfirmationObserver) return;
  const observer = body.__eocConfirmationObserver = new ResizeObserver(update);
  observer.observe(body);
  observer.observe(dialog.querySelector("#confirm-message"));
}
