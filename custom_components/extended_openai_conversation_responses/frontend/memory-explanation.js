import {captureAuthentication} from "./authentication-presentation.js";
import {decodeCollectionId} from "./collection-identifiers.js";
import {memoryCollectionIdentity} from "./management-data-state.js";
import {bindOwnedEvent} from "./management-owned-events.js";

export function memoryExplanation(panel, item) {
  return `<details data-memory-why data-updated="${panel._e(item.updated_at || "")}" data-origin="${panel._e(item.source || "")}">
    <summary><bdi>Why did it remember this?</bdi></summary><div role="status" dir="auto"></div></details>`;
}

const origins = new Map([
  ["explicit", "Marked as explicitly saved."],
  ["implicit", "Saved in the background."],
  ["manual", "Saved or edited manually."],
  ["automatic", "Saved by the assistant."],
]);
const identities = new Map([
  ["authenticated_user","The signed-in user took priority over voice settings."],
  ["device_mapping","A device assignment chose the owner. It cannot identify who spoke."],
  ["agent_default_user","Voice used the default user."],
  ["shared_voice_policy","Voice used shared household data."],
]);
const modes = new Map([["user","User session"],["device","Device session"],["ha_default","Home Assistant session"]]);
const selections = new Map([
  ["included","EOAI included this saved item automatically."],
  ["earlier","EOAI included an earlier version of this item."],
  ["absent","Automatic recall left this item out. A tool could still have retrieved it."],
]);

function explain(panel, details, result) {
  if (!result?.available || !result.updated_at || result.updated_at !== details.dataset.updated) {
    return [["This memory changed, expired or is no longer available. Refresh the list before checking it again."]];
  }
  const short = panel._memoryKind === "temporary";
  const shared = panel._scopeId === "shared:household";
  const owner = panel._scopeId === "__anonymous__" ? "Legacy memory. Assign an owner to use it."
    : shared ? "Shared household memory." : "Personal memory.";
  const {session} = result;
  const lines = session ? [
    [`Latest eligible prompt · ${panel._formatDate(session.at)}`,
      (selections.get(session.automatic) || "Automatic recall could not be verified.")
        + (!shared && session.shared_context ? " Shared household facts were also included." : "")],
    [`${modes.get(session.mode) || "Session"} · expires at ${panel._formatDate(session.expires_at)} if idle`,
      identities.get(session.identity) || "The identity source is unknown."],
  ] : [["No live prompt information for this owner.", "Guest and private turns are excluded."]];
  lines.push([owner, [
    origins.get(details.dataset.origin) || "Unknown source.",
    short ? "The expiry shown above still applies when off." : "Long-term memories have no automatic expiry.",
    result.automatic_enabled ? "" : "Automatic recall is off.",
  ].join(" ").trim()]);
  lines.push(["EOAI cannot tell which facts shaped a reply. Conversation history, Knowledge and Archive are separate sources."]);
  if (result.repeat_enabled) lines.push(["Anyone at the same satellite can ask to repeat an eligible reply for two minutes."]);
  lines.push(["Use Edit to correct it or Delete to remove it.", "Previous replies and backups may keep copies."]);
  return lines;
}

export function bindMemoryExplanations(panel, host) {
  bindOwnedEvent(host, "toggle", "memory-why", async event => {
    const details = event.target;
    if (!details.matches?.("[data-memory-why]")) return;
    const output = details.querySelector('[role="status"]');
    const marker = document.createElement("p");
    output.replaceChildren();
    if (!details.open) return;
    const identity = memoryCollectionIdentity(panel), authenticated = captureAuthentication(panel);
    const current = () => details.isConnected && details.open && marker.parentNode === output
      && authenticated() && identity === memoryCollectionIdentity(panel) && panel._viewKey() === "data-memory/memories";
    marker.textContent = "Checking the latest live session…";
    output.append(marker);
    try {
      const result = await panel._call("memories", "explain", {
        scope_id: panel._scopeId, scope_kind: panel._memoryKind === "temporary" ? "temporary" : "memory",
        memory_id: decodeCollectionId(details.closest("[data-memory-id]").dataset.memoryId),
      });
      if (current()) output.replaceChildren(...explain(panel, details, result).map(([line, detail]) => {
        const p = document.createElement("p");
        if (detail) {
          const label = document.createElement("strong");
          label.textContent = line;
          p.append(label, " ", detail);
        } else p.textContent = line;
        return p;
      }));
    } catch {
      if (current()) marker.textContent = "Could not check the session. Your memory is unchanged. Close and reopen this explanation to retry.";
    }
  }, {capture:true});
}
