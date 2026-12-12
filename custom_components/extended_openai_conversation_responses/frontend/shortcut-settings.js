import {bindOwnedEvent} from "./management-owned-events.js";
import {initializeVoiceUserPicker, voiceUserCatalogue} from "./voice-user-picker.js";

const policies = [
  {value: "off", label: "Off"},
  {value: "admins", label: "Admins only"},
  {value: "selected", label: "Selected signed-in users"},
  {value: "anyone", label: "Anyone using this assistant"},
];

export function shortcutGrantText(grant) {
  if (!grant) return "";
  const policy = policies.find(({value}) => value === grant.policy)?.label || "Off";
  if (grant.policy === "off") return "Shortcut creation will be off.";
  const who = grant.policy === "selected" ? `${policy} (${grant.selected_users})` : policy;
  const satellite = grant.policy === "anyone" ? " Anyone speaking to a shared satellite using this assistant can create eligible shortcuts." : "";
  return `Shortcut creation after import: ${who}. Guest Mode creation ${grant.guest_mode ? "allowed within Guest Mode restrictions" : "off"}.${satellite}`;
}

const creators = config => Array.isArray(config.shortcut_creators) ? config.shortcut_creators : [];

export function cameraPermissionText(enabled, alreadyEnabled = false) {
  return enabled && !alreadyEnabled
    ? "Requests, including shared voice requests, can send one still from an Assist camera to OpenAI. Camera inspection is off during Guest Mode."
    : "";
}

export function permissionChangeText(before, after) {
  const changes = [];
  const camera = cameraPermissionText(after.camera_inspection, before.camera_inspection);
  if (camera) changes.push(camera);
  const old = before.shortcut_creation, policy = after.shortcut_creation;
  const users = creators(after);
  const guest = after.shortcut_creation_in_guest_mode;
  const added = policy === "selected"
    ? users.filter(id => old !== "selected" || !creators(before).includes(id)).length
    : old !== policy;
  if (policy && policy !== "off" && (policy !== "selected" || users.length)
      && ((old !== "anyone" && added) || (guest && !before.shortcut_creation_in_guest_mode))) {
    const who = policy === "anyone" ? "Anyone using this assistant, including speakers on shared satellites,"
      : policy === "admins" ? "Home Assistant admins" : "Selected signed-in users (" + users.length + ")";
    changes.push(who + " can save shortcuts as Request Rules.");
    if (policy === "selected" && added && old !== "anyone") {
      changes.push(added + (added === 1 ? " account added." : " accounts added."));
    }
    changes.push(guest ? "Creation is also allowed during Guest Mode. Guest Mode tool and device limits still apply." : "Guest Mode blocks creation.");
  }
  return changes.join(" ");
}

export function renderShortcutSettings(panel, config, select, toggle) {
  const policy = config.shortcut_creation || "off";
  return `<div class="setting-group config-stack" data-shortcut-settings>
    <div class="subheading"><h3>Shortcuts</h3><p>Save simple spoken shortcuts as Request Rules for this assistant.</p></div>
    ${select(panel, "shortcut_creation", "Who can create shortcuts?", policy, policies)}
    <p class="help" id="shortcut-policy-help" ${policy === "anyone" ? "" : "hidden"}>Anyone speaking to a shared satellite using this assistant can create eligible shortcuts.</p>
    <div class="dependent config-stack setting" data-setting data-field="shortcut_creators" data-shortcut-users ${policy === "selected" ? "" : "hidden"}>
      <label id="shortcut-picker-label" tabindex="-1" for="shortcut-user-picker">Add a Home Assistant user</label>
      <ha-user-picker id="shortcut-user-picker" label="Add a Home Assistant user" aria-labelledby="shortcut-picker-label"></ha-user-picker>
      <ul class="config-stack" data-shortcut-user-list aria-label="Selected shortcut creators"></ul>
      <p class="help" role="status" data-shortcut-user-status></p>
      <input type="hidden" id="config-shortcut_creators" data-field="shortcut_creators" data-config="shortcut_creators" value="${panel._e(JSON.stringify(creators(config)))}">
      <span class="field-error" data-error="shortcut_creators"></span>
    </div>
    <div class="dependent config-stack">
      ${toggle(panel, "shortcut_creation_in_guest_mode", "Allow shortcut creation during Guest Mode", config.shortcut_creation_in_guest_mode, "", policy === "off")}
      <p class="help" id="shortcut-guest-restrictions">Guest Mode tool and device restrictions still apply.</p>
      <p class="help" id="shortcut-guest-help" ${policy === "off" ? "" : "hidden"}>Choose who can create shortcuts to enable this option.</p>
    </div>
  </div>`;
}

export function bindShortcutSettings(panel) {
  const group = panel.shadowRoot.querySelector("[data-shortcut-settings]");
  if (!group || group.dataset.bound !== undefined) return;
  group.dataset.bound = "";
  const find = (selector) => group.querySelector(selector);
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
    const selectedPolicy = policy.value === "selected";
    users.hidden = !selectedPolicy;
    find("#shortcut-policy-help").hidden = policy.value !== "anyone";
    guest.disabled = policy.value === "off";
    find("#shortcut-guest-help").hidden = !guest.disabled;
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
  guest.setAttribute("aria-describedby", "shortcut-guest-restrictions shortcut-guest-help");
  bindOwnedEvent(policy, "change", "shortcut-policy", sync);
  bindOwnedEvent(picker, "value-changed", "shortcut-picker", (event) => {
    const id = event.detail?.value;
    if (policy.value !== "selected" || !ready || !picker.users?.some((user) => user.id === id)) return;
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
