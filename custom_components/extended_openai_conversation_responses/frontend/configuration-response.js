const fullSnapshotFields = ["chat_model", "api_mode", "prompt", "functions", "function_groups"];
const optionalModelFields = new Set(["reasoning_effort", "service_tier"]);

export function isConfigurationSnapshot(response, projection = "full", {baseline, submitted = [], recovery = false} = {}) {
  const record = value => Boolean(value && typeof value === "object" && !Array.isArray(value));
  if (!record(response) || !record(response.config) || typeof response.title !== "string" || !response.title.trim()
      || typeof response.revision !== "string" || !response.revision.trim()
      || (response.options != null && !record(response.options))) return false;
  const keys = Object.keys(response.config);
  if (Object.hasOwn(response.config, "read_only") && typeof response.config.read_only !== "boolean") return false;
  const retention = key => ["usage_request_retention_days", "usage_run_retention_days"].includes(key);
  if (projection === "retention") {
    // The backend deliberately projects raw damaged windows for repair.
    return response.projection === "retention" && keys.length === 2 && keys.every(retention);
  }
  if (response.projection != null && response.projection !== "full") return false;
  const previous = Object.keys(baseline || {}).filter(key => !optionalModelFields.has(key));
  const has = key => Object.hasOwn(response.config, key);
  // Current full reads declare a server epoch. Legacy responses can be
  // narrower, but a refresh must cover the previously established fields.
  const requiresFullShape = response.projection === "full" || response.server_epoch != null
    || (recovery && previous.filter(key => !retention(key)).length < 2);
  if (requiresFullShape && !fullSnapshotFields.every(has)) return false;
  if (!previous.every(has)) return false;
  if (!submitted.every(key => has(key) || key === "reasoning_effort" && (
    typeof response.inactive_reasoning_effort === "string" || response.model_capabilities?.reasoning?.supported === false
  ))) return false;
  return !keys.length || keys.some(key => !retention(key));
}

export function isConfigurationRevisionConflict(error) {
  return !["committed", "uncertain"].includes(error?.mutationOutcome)
    && /^Configuration changed in another tab(?:\.|$)/.test(error?.message || "");
}
