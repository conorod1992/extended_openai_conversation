import {CONFIG_OWNER_BY_KEY} from "./management-config-owners.js";

export function isConfigurationSnapshot(response, projection = "full", recovery = false) {
  const record = value => Boolean(value && typeof value === "object" && !Array.isArray(value));
  if (!record(response) || !record(response.config) || typeof response.title !== "string" || !response.title.trim()
      || typeof response.revision !== "string" || !response.revision.trim()
      || (response.options != null && !record(response.options))) return false;
  const keys = Object.keys(response.config);
  const retention = key => ["usage_request_retention_days", "usage_run_retention_days"].includes(key);
  if (projection === "retention") {
    return response.projection === "retention" && keys.length > 0 && keys.every(retention)
      && keys.every(key => Number.isSafeInteger(response.config[key]) && response.config[key] >= 0);
  }
  return (response.projection == null || response.projection === "full") && (!keys.length ? !recovery : keys.some(key => recovery ? Object.hasOwn(CONFIG_OWNER_BY_KEY, key) && !retention(key) : !retention(key)));
}

export function isConfigurationRevisionConflict(error) {
  return !["committed", "uncertain"].includes(error?.mutationOutcome)
    && /^Configuration changed in another tab(?:\.|$)/.test(error?.message || "");
}
