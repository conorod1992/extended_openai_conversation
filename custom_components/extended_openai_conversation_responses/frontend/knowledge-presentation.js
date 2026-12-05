export function knowledgeSourceAvailabilityBadge(source) {
  const enabled = source?.enabled !== false;
  return `<span class="${enabled ? "availability-badge" : "disabled-badge"} knowledge-source-availability-badge">${enabled ? "Available" : "Unavailable"}</span>`;
}

export function knowledgeSourcesReadOnly(result) {
  return result?.sources_read_only === true || result?.stats?.knowledge_storage_repair_required === true;
}
