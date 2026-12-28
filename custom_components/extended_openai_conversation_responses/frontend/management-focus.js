// Keep a keyboard action's focus only until the user chooses another destination.
export function captureActionFocus(panel, button) {
  const root = panel.shadowRoot;
  const doc = panel.ownerDocument;
  if (!doc || !button || root.activeElement !== button) return () => {};
  const controller = new AbortController();
  const cancel = () => controller.abort();
  for (const type of ["focusin", "keydown", "pointerdown"]) {
    doc.addEventListener(type, cancel, {capture:true, signal:controller.signal});
  }
  return target => {
    if (controller.signal.aborted) return;
    cancel();
    if (target && panel.isConnected && !root.activeElement && doc.hasFocus()) {
      target.focus({preventScroll:true});
    }
  };
}

export function destinationHeading(root) {
  const heading = root.querySelector("main h1") || root.querySelector("main");
  if (heading && !heading.hasAttribute("tabindex")) heading.tabIndex = -1;
  return heading;
}
