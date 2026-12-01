const personalUser = (value) => typeof value === "string" ? value.replace(/^user:/, "") : "";
const assignments = (value) => value && typeof value === "object" && !Array.isArray(value) ? value : {};

export const selectableVoiceUser = (user) => !user.system_generated && user.is_active !== false;

export function unavailableVoiceUser(panel, value) {
  const hass = panel.hass || panel._hass;
  return Boolean(value && panel._voiceUsersConnection === (hass?.connection || hass)
    && Array.isArray(panel._voiceUsers)
    && !panel._voiceUsers.some(user => user.id === value && selectableVoiceUser(user)));
}

export function voiceIdentitySummary(config = {}, users = [], isUnavailable = () => false) {
  const describe = (policy) => {
    if (policy === "shared") return "shared household data";
    if (policy === "default_user") {
      const id = personalUser(config.voice_default_user_id);
      if (!id) return "no saved personal data because no default user is selected";
      if (isUnavailable(id)) return "no saved personal data because the default user is unavailable";
      const name = users.find((user) => user.id === id)?.name || "the selected Home Assistant user";
      return `the default user's retained data (${name})`;
    }
    return "no saved personal data";
  };
  if (config.voice_scope_policy !== "device_mapping") {
    return `Unidentified voice requests use ${describe(config.voice_scope_policy)}.`;
  }
  const count = Object.keys(assignments(config.voice_device_mappings)).length;
  return `Unidentified voice requests use device assignments (${count} saved). Requests without a usable assignment use ${describe(config.voice_unmapped_policy)}.`;
}

function personalTarget(config, device, canonicalDevice, isUnavailable) {
  let policy = config.voice_scope_policy;
  if (policy === "device_mapping") {
    const mapped = assignments(config.voice_device_mappings);
    const key = canonicalDevice !== undefined && Object.hasOwn(mapped, canonicalDevice)
      ? canonicalDevice : device;
    const owner = key !== undefined && Object.hasOwn(mapped, key) ? mapped[key] : undefined;
    if (["unretained", "shared", "shared:household"].includes(owner)) return "";
    const user = personalUser(owner);
    if (user && !isUnavailable(user)) return user;
    policy = config.voice_unmapped_policy;
  }
  if (policy !== "default_user") return "";
  const user = personalUser(config.voice_default_user_id);
  return user && !isUnavailable(user) ? user : "";
}

export function broadensPersonalVoiceAccess(before, after, canonicalDeviceFor, isUnavailable = () => false) {
  const changedOwner = (source, canonical) => {
    const user = personalTarget(after, source, canonical, isUnavailable);
    return Boolean(user && user !== personalTarget(before, source, canonical, isUnavailable));
  };
  // First check the policy for sources with no usable assignment, then check
  // exact saved sources and canonical-only requests affected by alias changes.
  if (changedOwner(undefined, undefined)) return true;
  const sources = new Set([
    ...Object.keys(assignments(before.voice_device_mappings)),
    ...Object.keys(assignments(after.voice_device_mappings)),
  ]);
  for (const source of sources) {
    const canonical = canonicalDeviceFor(source);
    if (changedOwner(source, canonical) || (canonical !== source && changedOwner(canonical, canonical))) {
      return true;
    }
  }
  return false;
}
