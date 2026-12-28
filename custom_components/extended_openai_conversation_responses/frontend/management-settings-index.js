import {CONFIG_OWNER_BY_KEY} from "./management-config-owners.js";
import {SETTING_LOOKUP} from "./management-setting-lookup.js";
import {SETTING_ORDER} from "./management-setting-order.js";

// Search is lazy. Reuse the editor's exact field copy, even when search is
// the first feature opened. Unkeyed destinations own their own copy.
export const SETTINGS_INDEX = SETTING_ORDER.map(entry => {
  if (!Array.isArray(entry)) return entry;
  const [configKey, metadata] = entry;
  const {label, description, terms} = SETTING_LOOKUP[configKey];
  const [page, section] = CONFIG_OWNER_BY_KEY[configKey].split("/");
  return {label, description, terms, page, section, configKey, target: `config-${configKey}`, ...metadata};
});

export function searchSettings(query) {
  const normalized = String(query || "").trim().toLowerCase();
  const terms = normalized.split(/\s+/).filter(Boolean);
  if (!terms.length) return [];
  return SETTINGS_INDEX
    .map((item, index) => {
      const haystack = `${item.label} ${item.description} ${item.terms} ${item.configKey || ""}`.toLowerCase();
      if (!terms.every((term) => haystack.includes(term))) return null;
      const label = item.label.toLowerCase();
      const score = label === normalized ? 0 : label.startsWith(normalized) ? 1 : label.includes(normalized) ? 2 : 3;
      return {item, index, score};
    })
    .filter(Boolean)
    .sort((a, b) => a.score - b.score || a.index - b.index)
    .map(({item}) => item);
}
