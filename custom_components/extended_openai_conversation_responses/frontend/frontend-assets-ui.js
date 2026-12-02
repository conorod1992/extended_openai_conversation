export function showFrontendAssetFailure(panel, key, description) {
  const root = panel.shadowRoot;
  if (!root || panel._eocPresentationBlocked || root.querySelector(`[data-frontend-asset-error="${key}"]`)) return;
  const doc = root.ownerDocument;
  if (!doc?.createElement) return;
  const notice = doc.createElement("section");
  notice.dataset.frontendAssetError = key;
  notice.className = "notice warning";
  notice.setAttribute("role", "status");
  const message = doc.createElement("p");
  message.textContent = description;
  const reload = doc.createElement("button");
  reload.type = "button";
  reload.className = "secondary";
  reload.textContent = "Reload panel";
  // A user-triggered reload still passes the panel's beforeunload draft guard.
  reload.addEventListener("click", () => doc.defaultView.location.reload());
  notice.append(message, reload);
  if (key === "styles") root.prepend(notice);
  else {
    const target = key === "search" ? root.querySelector(".eoc-global-search") : root.querySelector("main .page-intro");
    target?.after(notice);
  }
}
