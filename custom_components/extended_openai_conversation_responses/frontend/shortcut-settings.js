import {bindOwnedEvent} from "./management-owned-events.js";
import {initializeVoiceUserPicker, voiceUserCatalogue} from "./voice-user-picker.js";

const modes = [
  {value: "disabled", label: "Disabled", help: "The assistant cannot create rules in conversation. Existing rules still work."},
  {value: "on_request", label: "On request", help: "The assistant can create a Request Rule when you explicitly ask."},
  {value: "proactive", label: "Proactive", help: "The assistant can create rules on request and occasionally suggest a useful one. Ask to save it separately."},
];

const policies = [
  {value: "admins", label: "Administrators only"},
  {value: "selected", label: "Selected signed-in users"},
  {value: "anyone", label: "Anyone using this assistant"},
];

export function shortcutGrantText(grant, readOnly = false) {
  if (!grant) return "";
  const policy = policies.find(({value}) => value === grant.policy)?.label || "Off";
  if (grant.policy === "off" || grant.mode === "disabled") return "Request Rule creation will be disabled.";
  const who = grant.policy === "selected" ? `${policy} (${grant.selected_users})` : policy;
  if (readOnly) {
    const proactive = grant.mode === "proactive" ? " The assistant could also suggest rules." : "";
    const guest = grant.guest_mode ? "Guest Mode restrictions still apply." : "Guest Mode would block creation.";
    const shared = grant.policy === "anyone" ? " This includes anyone using a shared satellite." : "";
    return `If you turn off read-only, ${who.toLowerCase()} could create Request Rules on request.${shared}${proactive} ${guest}`;
  }
  const satellite = grant.policy === "anyone" ? " Anyone speaking to a shared satellite using this assistant can create Request Rules." : "";
  return `Request Rule creation after import: ${grant.mode === "proactive" ? "Proactive" : "On request"}. ${who}. Guest Mode creation ${grant.guest_mode ? "allowed within Guest Mode restrictions" : "off"}.${satellite}`;
}

const creators = config => Array.isArray(config.shortcut_creators) ? config.shortcut_creators : [];

export function cameraPermissionText(enabled, alreadyEnabled = false) {
  return enabled && !alreadyEnabled
    ? "Requests, including shared voice requests, can send one still from an Assist camera to OpenAI. Camera inspection is off during Guest Mode."
    : "";
}

export const readOnlyNotice = "Read-only blocks actions, scripts, external tools, cameras, web search, Skills and changes to memory or privacy settings in conversation.\n\nHome Assistant can act first through local handling or sentence triggers. Commands usually handled locally may reach your provider. Your history and usage settings still apply.";

const sharedNotice = "In Assist and automations, choose this assistant’s conversation entity. The shared connection ID can reach a different assistant after reload.";

export function sharesConnection(panel, assistant = panel?._selectedAgent?.()) {
  return Boolean(assistant?.entry_id && panel._data?.agents?.some(item =>
    item.entry_id === assistant.entry_id && item.subentry_id !== assistant.subentry_id));
}

export function importedAccessText(readOnly, camera, grant, shared) {
  return [
    readOnly && shared && sharedNotice,
    readOnly && readOnlyNotice,
    readOnly && camera
      ? "If you turn off read-only, shared voice requests could send a still from an Assist camera to OpenAI. Camera inspection stays off during Guest Mode."
      : cameraPermissionText(camera),
    shortcutGrantText(grant, readOnly),
  ].filter(Boolean).join("\n\n");
}

export function permissionChangeText(before, after, sharedConnection = false) {
  const changes = [];
  if (before.read_only && after.read_only === false) {
    changes.push("Saved permissions will apply again, including local actions, Request Rules and tools. Check that you trust the saved settings and anyone using this assistant.");
    before = {};
  }
  const camera = cameraPermissionText(after.camera_inspection, before.camera_inspection);
  if (camera) changes.push(camera);
  const old = before.shortcut_creation_mode === "disabled" ? "off" : before.shortcut_creation;
  const policy = after.shortcut_creation_mode === "disabled" ? "off" : after.shortcut_creation;
  const users = creators(after);
  const guest = after.shortcut_creation_in_guest_mode;
  const added = policy === "selected"
    ? users.filter(id => old !== "selected" || !creators(before).includes(id)).length
    : old !== policy;
  if (policy && policy !== "off" && (policy !== "selected" || users.length)
      && ((old !== "anyone" && added) || (guest && !before.shortcut_creation_in_guest_mode))) {
    const who = policy === "anyone" ? "Anyone using this assistant, including speakers on shared satellites,"
      : policy === "admins" ? "Home Assistant admins" : "Selected signed-in users (" + users.length + ")";
    changes.push(who + " can create Request Rules in conversation.");
    if (policy === "selected" && added && old !== "anyone") {
      changes.push(added + (added === 1 ? " account added." : " accounts added."));
    }
    changes.push(guest ? "Creation is also allowed during Guest Mode. Guest Mode tool and device limits still apply." : "Guest Mode blocks creation.");
  }
  if (after.read_only) {
    if (changes.length) changes.unshift("These permissions apply only when read-only is off.");
    if (!before.read_only) {
      changes.unshift(readOnlyNotice + "\n\nPending Scheduled Actions must finish or be cancelled before you can turn this on.");
      if (sharedConnection) changes.unshift(sharedNotice);
    }
  }
  return changes.join("\n\n");
}

export function renderShortcutSettings(panel, config, select, toggle) {
  const policy = config.shortcut_creation || "off";
  const mode = policy === "off" ? "disabled" : config.shortcut_creation_mode ?? "on_request";
  const disabled = mode === "disabled";
  return `<div class="setting-group config-stack" data-shortcut-settings>
    <div class="subheading"><h3>Request Rule creation</h3></div>
    ${select(panel, "shortcut_creation_mode", "Creation mode", mode, modes)}
    <p class="help" id="shortcut-mode-help">${modes.find(item => item.value === mode)?.help || ""}</p>
    <div class="config-stack" data-shortcut-permissions ${disabled ? "hidden" : ""}>
    <p class="help">Use an exact phrase for up to five immediate light or media player actions. Saving a rule does not run it.</p>
    ${select(panel, "shortcut_creation", "Who can create Request Rules?", policy, policy === "off" ? [{value:"off", label:"Disabled"}, ...policies] : policies)}
    <p class="help" id="shortcut-policy-help" ${policy === "anyone" ? "" : "hidden"}>Anyone speaking to a shared satellite using this assistant can create Request Rules.</p>
    <div class="dependent config-stack setting" data-setting data-field="shortcut_creators" data-shortcut-users ${policy === "selected" ? "" : "hidden"}>
      <label id="shortcut-picker-label" tabindex="-1" for="shortcut-user-picker">Add a Home Assistant user</label>
      <ha-user-picker id="shortcut-user-picker" label="Add a Home Assistant user" aria-labelledby="shortcut-picker-label"></ha-user-picker>
      <ul class="config-stack" data-shortcut-user-list aria-label="Selected Request Rule creators"></ul>
      <p class="help" role="status" data-shortcut-user-status></p>
      <input type="hidden" id="config-shortcut_creators" data-field="shortcut_creators" data-config="shortcut_creators" value="${panel._e(JSON.stringify(creators(config)))}">
      <span class="field-error" data-error="shortcut_creators"></span>
    </div>
    <div class="dependent config-stack">
      ${toggle(panel, "shortcut_creation_in_guest_mode", "Allow Request Rule creation in Guest Mode", config.shortcut_creation_in_guest_mode, "", disabled)}
      <p class="help" id="shortcut-guest-restrictions">Guest Mode tool and device restrictions still apply.</p>
    </div>
    </div>
  </div>`;
}

export function bindShortcutSettings(panel) {
  const group = panel.shadowRoot.querySelector("[data-shortcut-settings]");
  if (!group || group.dataset.bound !== undefined) return;
  group.dataset.bound = "";
  const find = (selector) => group.querySelector(selector);
  const mode = find("#config-shortcut_creation_mode");
  const permissions = find("[data-shortcut-permissions]");
  const policy = find("#config-shortcut_creation");
  const guest = find("#config-shortcut_creation_in_guest_mode");
  const users = find("[data-shortcut-users]");
  const picker = find("#shortcut-user-picker");
  const list = find("[data-shortcut-user-list]");
  const ids = find("#config-shortcut_creators");
  const status = find("[data-shortcut-user-status]");
  let loading = false;
  let ready = false;
  const selected = () => JSON.parse(ids.value);
  const show = () => {
    const catalogue = new Map(voiceUserCatalogue(panel).map((user) => [user.id, user.name]));
    list.innerHTML = selected().map((id) => {
      const name = panel._e(catalogue.get(id) || "Unavailable Home Assistant user");
      return `<li>${name} <button type="button" class="secondary compact-button" aria-label="Remove ${name}" data-remove-shortcut-user="${panel._e(id)}">Remove</button></li>`;
    }).join("");
    status.textContent = loading ? "Loading Home Assistant users…" : ready
      ? selected().length ? "" : "No users selected."
      : "Home Assistant users are unavailable. Reopen this setting to retry.";
  };
  const saveSelection = (value) => {
    ids.value = JSON.stringify(value);
    ids.dispatchEvent(new Event("input", {bubbles: true}));
    show();
  };
  const sync = () => {
    const disabled = mode.value === "disabled" || !mode.value;
    permissions.hidden = disabled;
    find("#shortcut-mode-help").textContent = modes.find(item => item.value === mode.value)?.help || "";
    const selectedPolicy = !disabled && policy.value === "selected";
    users.hidden = !selectedPolicy;
    find("#shortcut-policy-help").hidden = policy.value !== "anyone";
    guest.disabled = disabled;
    if (selectedPolicy && !loading && !ready) {
      loading = true;
      picker.disabled = true;
      Promise.resolve(initializeVoiceUserPicker(panel, picker, "", () => {
        ready = true;
      })).finally(() => {
        if (!group.isConnected) return;
        loading = false;
        picker.disabled = !ready;
        show();
      });
    }
    if (selectedPolicy) show();
  };
  policy.setAttribute("aria-describedby", "shortcut-policy-help");
  guest.setAttribute("aria-describedby", "shortcut-guest-restrictions");
  mode.setAttribute("aria-describedby", "shortcut-mode-help");
  // The legacy Off permission grants nothing. Only an explicit mode edit
  // selects an audience, using the narrowest permission for first enablement.
  const off = policy.querySelector('option[value="off"]');
  if (off) off.hidden = off.disabled = true;
  bindOwnedEvent(mode, "change", "shortcut-mode", () => {
    if (off && mode.value !== "disabled" && policy.value === "off") {
      policy.value = "admins";
      policy.dispatchEvent(new Event("input", {bubbles:true}));
    }
    sync();
  });
  bindOwnedEvent(policy, "change", "shortcut-policy", sync);
  bindOwnedEvent(picker, "value-changed", "shortcut-picker", (event) => {
    const id = event.detail?.value;
    if (permissions.hidden || policy.value !== "selected" || !ready || !picker.users?.some((user) => user.id === id)) return;
    if (!selected().includes(id)) saveSelection([...selected(), id]);
    picker.value = "";
  });
  bindOwnedEvent(list, "click", "shortcut-users", (event) => {
    const button = event.target.closest("[data-remove-shortcut-user]");
    if (!button) return;
    saveSelection(selected().filter((id) => id !== button.dataset.removeShortcutUser));
    if (picker.disabled) (list.querySelector("button") || policy).focus();
    else picker.focus();
  });
  sync();
}
