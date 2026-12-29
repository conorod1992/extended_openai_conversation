import {formatManagementTimestamp} from "./management-data-state.js";
import {usageRetentionDeletionNotice} from "./retention-settings-ui.js";
import {captureAuthentication} from "./authentication-presentation.js";
import {restoreScopeMarkup} from "./management-decision-guidance.js";
import {bindExportOptions, TRANSFER_SECTIONS} from "./backup-transfer-shell.js";
import {backupSummaryLines, unassignedTemporaryMemoryNotice} from "./backup-summary.js";
import {callMutation, captureConfigurationSubmission, captureConfigurationOwner, configurationSubmissionIsCurrent, presentAcknowledgedMutation, processMutationResponse, requireMutationAcknowledgement, retireReplacedConfigurationDraft} from "./configuration-acknowledgement.js";
export {backupSummaryLines};
export {TRANSFER_SECTIONS, renderBackupTransferPanel} from "./backup-transfer-shell.js";
export const WS_BACKUP_TRANSFER = "extended_openai_conversation_responses/management/backup_transfer";

const CREATE_ID = "create-backup-transfer";
const RESTORE_ID = "restore-backup-transfer";
const FILE_ID = "backup-file-transfer";
const CANCEL_ID = "restore-transfer-cancel";
const APPLY_ID = "restore-transfer-apply";
const EXPORT_MODE_ID = "transfer-export-mode";
const RESTORE_SECTIONS_ID = "restore-transfer-sections";
const RESTORE_USER_MAPPINGS_ID = "restore-transfer-user-mappings";
const RESTORE_STATUS_ID = "restore-transfer-status";
const IMPORT_PREVIEW_DEBOUNCE_MS = 150;

const SECTION_LABELS = Object.freeze(Object.fromEntries(TRANSFER_SECTIONS));

// ZIP's CRC-32 polynomial. Chunked verification works on local HTTP and avoids
// allocating a second archive-sized buffer for Web Crypto's one-shot digest.
const CRC32_TABLE = Uint32Array.from({length: 256}, (_, index) => {
  let value = index;
  for (let bit = 0; bit < 8; bit++) {
    value = (value >>> 1) ^ ((value & 1) ? 0xedb88320 : 0);
  }
  return value;
});

function selectedAgent(panel) {
  const agent = panel?._selectedAgent?.();
  if (!agent?.entry_id || !agent?.subentry_id) throw new Error("Select a conversation agent first");
  return transferOwner(panel, agent);
}

function transferOwner(panel, owner) {
  // A transfer's transport belongs to its admitting HA connection. In
  // particular, cleanup must not borrow a replacement account's authority.
  const callWS = owner.callWS ?? panel?._hass?.callWS?.bind(panel._hass);
  if (typeof callWS !== "function") throw new Error("Home Assistant connection is unavailable");
  return Object.freeze({entry_id: owner.entry_id, subentry_id: owner.subentry_id, callWS});
}

function transferSession(sessionId, owner) {
  return Object.freeze({session_id: sessionId, owner});
}

function ownsTransfer(panel, session) {
  const current = panel?._selectedAgent?.();
  return Boolean(session?.owner && current?.entry_id === session.owner.entry_id && current?.subentry_id === session.owner.subentry_id);
}

export async function callBackupTransfer(panel, action, data = {}, owner = selectedAgent(panel)) {
  const agent = transferOwner(panel, owner);
  const send = () => agent.callWS({
    type: WS_BACKUP_TRANSFER,
    action,
    entry_id: agent.entry_id,
    subentry_id: agent.subentry_id,
    data,
  });
  const result = action === "import_restore" ? await callMutation(send) : await send();
  if (action === "import_restore") {
    requireMutationAcknowledgement(result?.status === "restored", "restoring selected sections");
    processMutationResponse(result, () => panel._invalidateAfterMutation?.(agent.subentry_id, "backup", "restore"));
  }
  return result;
}

async function inspectBackup(panel, data, owner, requireCurrent) {
  for (;;) {
    requireCurrent();
    try {
      return await callBackupTransfer(panel, "import_inspect", data, owner);
    } catch (error) {
      if (error.code !== "inspection_pending") throw error;
      await new Promise(resolve => setTimeout(resolve, 500));
    }
  }
}

export function bytesToBase64(bytes) {
  const source = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  let binary = "";
  const block = 0x8000;
  for (let offset = 0; offset < source.length; offset += block) {
    binary += String.fromCharCode(...source.subarray(offset, offset + block));
  }
  return globalThis.btoa(binary);
}

export function base64ToBytes(value) {
  const binary = globalThis.atob(String(value || ""));
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index);
  return bytes;
}

async function defaultSaveBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  try {
    const link = document.createElement("a");
    link.href = url;
    link.download = filename || "conversation-agent-export";
    link.click();
  } finally {
    setTimeout(() => URL.revokeObjectURL(url), 0);
  }
}

export async function downloadArchiveBackup(panel, {mode = "full", sections = null} = {}, saveBlob = defaultSaveBlob) {
  const current = captureAuthentication(panel);
  const requireOwner = () => { if (!current()) throw Error("Export authentication changed; start a new export."); };
  const owner = selectedAgent(panel);
  let session = null;
  try {
    const data = {mode};
    if (sections != null) data.sections = sections;
    requireOwner();
    const manifest = await callBackupTransfer(panel, "export_start", data, owner);
    session = transferSession(manifest.session_id, owner);
    requireOwner();
    if (!session.session_id || !Number.isInteger(manifest.chunk_count) || manifest.chunk_count < 1 || !Number.isInteger(manifest.size) || manifest.size < 1) {
      throw new Error("The backup server returned an invalid transfer manifest");
    }
    if (!Number.isInteger(manifest.crc32) || manifest.crc32 !== (manifest.crc32 >>> 0)) {
      throw new Error("The backup server returned an invalid download checksum");
    }
    const parts = [];
    let received = 0;
    let checksum = -1;
    for (let index = 0; index < manifest.chunk_count; index += 1) {
      requireOwner();
      const chunk = await callBackupTransfer(panel, "export_chunk", {session_id: session.session_id, index}, session.owner);
      requireOwner();
      if (chunk.session_id !== session.session_id || chunk.index !== index || chunk.offset !== received || !Number.isInteger(chunk.bytes) || chunk.bytes < 1) {
        throw new Error("The backup server returned an out-of-order chunk");
      }
      const bytes = base64ToBytes(chunk.data);
      if (bytes.byteLength !== chunk.bytes || received + bytes.byteLength > manifest.size) {
        throw new Error("The backup server returned an incomplete or oversized chunk");
      }
      for (const byte of bytes) {
        checksum = (checksum >>> 8) ^ CRC32_TABLE[(checksum ^ byte) & 255];
      }
      parts.push(bytes);
      received += bytes.byteLength;
    }
    if (received !== manifest.size) throw new Error("The backup download is incomplete");
    if (((checksum ^ -1) >>> 0) !== manifest.crc32) throw new Error("The backup download checksum does not match");
    const blob = new Blob(parts, {type: manifest.content_type || "application/zip"});
    if (blob.size !== manifest.size) throw new Error("The backup download is incomplete");
    requireOwner();
    await saveBlob(blob, manifest.filename, manifest);
    return manifest;
  } finally {
    if (session?.session_id) {
      try {
        await callBackupTransfer(panel, "export_cancel", {session_id: session.session_id}, session.owner);
      } catch (_err) {
        // The server expires abandoned sessions. Cleanup failure after a complete
        // browser download must not make the successful export appear to fail.
      }
    }
  }
}

export async function downloadFullBackup(panel, saveBlob = defaultSaveBlob) {
  return downloadArchiveBackup(panel, {mode: "full"}, saveBlob);
}

export async function downloadCustomBackup(panel, sections, saveBlob = defaultSaveBlob) {
  if (!Array.isArray(sections) || !sections.length) throw new Error("Select at least one section for the custom backup");
  return downloadArchiveBackup(panel, {mode: "custom", sections}, saveBlob);
}

export async function uploadFullBackup(panel, file, isCurrent = () => true, owner = selectedAgent(panel)) {
  owner = transferOwner(panel, owner);
  const authenticationIsCurrent = captureAuthentication(panel);
  const requireCurrent = () => {
    if (!authenticationIsCurrent() || !isCurrent()) throw new Error("The selected backup was superseded");
  };
  let sessionId = null;
  try {
    requireCurrent();
    const manifest = await callBackupTransfer(panel, "import_start", {
      filename: file.name || "backup",
      size: file.size,
    }, owner);
    sessionId = manifest.session_id;
    if (sessionId) {
      panel._backupTransferUploads ||= new Map();
      panel._backupTransferUploads.set(sessionId, transferSession(sessionId, owner));
    }
    if (!sessionId || !Number.isInteger(manifest.chunk_size) || manifest.chunk_size < 1 || !Number.isInteger(manifest.chunk_count) || manifest.chunk_count < 1) {
      throw new Error("The backup server returned an invalid upload manifest");
    }
    requireCurrent();
    let sent = 0;
    for (let index = 0; index < manifest.chunk_count; index += 1) {
      requireCurrent();
      const end = Math.min(file.size, sent + manifest.chunk_size);
      const bytes = new Uint8Array(await file.slice(sent, end).arrayBuffer());
      requireCurrent();
      if (!bytes.byteLength) throw new Error("The selected transfer file ended unexpectedly");
      const result = await callBackupTransfer(panel, "import_chunk", {
        session_id: sessionId,
        index,
        data: bytesToBase64(bytes),
      }, owner);
      requireCurrent();
      sent += bytes.byteLength;
      if (result.session_id !== sessionId || result.next_index !== index + 1 || result.received !== sent) {
        throw new Error("The backup server rejected the upload sequence");
      }
    }
    if (sent !== file.size) throw new Error("The selected transfer file was not uploaded completely");
    const inspection = await inspectBackup(panel, {session_id: sessionId, inspect_only: true}, owner, requireCurrent);
    requireCurrent();
    if (!inspection?.valid) throw new Error("The transfer could not be validated");
    return {...inspection, session_id: sessionId, session: transferSession(sessionId, owner)};
  } catch (err) {
    if (sessionId) {
      try {
        await callBackupTransfer(panel, "import_cancel", {session_id: sessionId}, owner);
      } catch (_cleanupErr) {
        // Server-side expiry is the final cleanup fallback.
      }
    }
    throw err;
  } finally {
    if (sessionId) panel._backupTransferUploads?.delete(sessionId);
  }
}

function cancelUploadingBackups(panel) {
  for (const session of panel?._backupTransferUploads?.values() || []) {
    // The upload's own catch also attempts cleanup if its current request settles
    // after this cancellation. Both paths are safe if the server already removed it.
    void cancelBackupImportSession(panel, session);
  }
}

export async function cancelBackupImport(panel, session = panel?._backupTransferSession) {
  if (panel?._backupRestoreOperations?.has(session)) return;
  if (!session) return;
  if (panel?._backupTransferSession === session) {
    invalidateImportPreview(panel);
    panel._backupTransferSession = null;
  }
  await cancelBackupImportSession(panel, session);
}

async function cancelBackupImportSession(panel, session) {
  if (!session?.session_id) return;
  try {
    await callBackupTransfer(panel, "import_cancel", {session_id: session.session_id}, session.owner);
  } catch (_err) {
    // Closing the dialog should remain reliable; the server expires the session.
  }
}

export function openBackupPicker(panel, input) {
  if (panel) panel._backupImportGeneration = (panel._backupImportGeneration || 0) + 1;
  cancelUploadingBackups(panel);
  invalidateImportPreview(panel);
  const previousSession = panel?._backupTransferSession;
  if (previousSession && panel) panel._backupTransferSession = null;
  input.value = "";
  // Keep the picker invocation in the original click task. Awaiting server cleanup
  // first can consume the browser's transient user-activation permission.
  input.click();
  if (previousSession) void cancelBackupImport(panel, previousSession);
}

function sectionChoices(panel, {className, checked = true, available = null} = {}) {
  const allowed = available ? new Set(available) : null;
  return TRANSFER_SECTIONS
    .filter(([key]) => !allowed || allowed.has(key))
    .map(([key, label]) => `<label class="group-function-choice"><input type="checkbox" class="${className}" value="${panel?._e ? panel._e(key) : key}" ${checked ? "checked" : ""}><span><strong>${panel?._e ? panel._e(label) : label}</strong></span></label>`)
    .join("");
}

export function renderRestoreTransferDialog(panel) {
  const dirtyWarning = panel?._configDirty
    ? '<p class="inline-error">Your unsaved configuration changes will be discarded if configuration is one of the restored sections.</p>'
    : "";
  return `<dialog id="restore-dialog" class="editor-dialog" aria-labelledby="restore-dialog-title"><div class="dialog-header"><h2 id="restore-dialog-title">Import / Restore</h2></div><div class="dialog-body">${restoreScopeMarkup(panel)}<div><strong id="restore-backup-name"></strong><p id="restore-backup-meta" class="meta"></p></div><ul id="restore-summary" class="restore-summary"></ul><label id="restore-provider-choice" hidden><input type="checkbox" id="restore-provider-connection"> Also restore the provider connection and credentials for all agents sharing it.</label><fieldset class="setting-group"><legend><strong>Sections to replace</strong></legend><p class="help">Only sections in this file are shown.</p><div id="${RESTORE_SECTIONS_ID}" class="group-function-choices"></div></fieldset><fieldset class="setting-group" id="${RESTORE_USER_MAPPINGS_ID}" hidden><legend><strong>Map Home Assistant users</strong></legend><p class="help">Choose an eligible destination owner for each source user who needs a mapping.</p><div data-user-scope-mapping-list></div></fieldset><div id="${RESTORE_STATUS_ID}" class="validation" role="status" aria-live="polite"></div><div class="notice"><p>Selected sections replace existing data on this agent.</p></div>${dirtyWarning}</div><div class="dialog-actions"><button type="button" class="secondary" id="${CANCEL_ID}">Cancel</button><button type="button" class="danger" id="${APPLY_ID}" disabled>Restore selected sections</button></div></dialog>`;
}

function selectedValues(root, selector) {
  return [...root.querySelectorAll(selector)].filter((item) => item.checked).map((item) => item.value);
}

function formatSourceKind(value) {
  return {
    portable_transfer: "Legacy Shareable Setup",
    custom_backup: "Custom Backup",
    full_backup: "Full Backup",
    legacy_setup: "Legacy setup export",
  }[value] || "Extended OpenAI transfer";
}

function restoreRetentionNotice(preview) {
  const archive = preview?.archive_retention;
  const usage = preview?.usage_retention;
  return [
    archive && `Archive retention (${archive.days} days) removes ${archive.expired_sessions} conversations and ${archive.expired_turns} turns from the backup.`,
    usage ? `Usage retention removes ${usage.expired_runs} runs and ${usage.expired_requests} requests. ${preview.selected_sections?.includes("usage") ? "The backup’s lifetime totals and daily history are retained through pruning." : "Usage totals will be kept."}`
      : usageRetentionDeletionNotice(preview?.shortened_usage_retention),
  ].filter(Boolean).join(" ");
}

function ownershipNoticeFor(preview) {
  const plan = preview?.user_scope_mapping;
  const count = plan?.merged_personal_data_destinations;
  const merge = count > 0
    ? `These mappings combine personal data from different source users under ${count === 1 ? "one destination user" : `${count} destination users`}. Each destination user can access the data assigned to them.`
    : "";
  return [plan?.assignment_summary, merge].filter(Boolean).join(" ");
}

function usageClearNotice(preview) {
  return preview?.selected_sections?.includes("usage")
    && preview.replacement_impact?.cleared_sections?.includes("usage")
    ? "Existing Usage will be cleared."
    : "";
}

const headerRemovalWarning = "This removes the custom HTTP headers for all agents sharing this connection. You may need to enter them again.";
const excludedConnectionWarning = "This backup contains custom HTTP headers. Its entire provider connection is excluded. Keep the file private.";

export function restorePreviewSummaryLines(preview = {}, panel) {
  if (preview.validation_complete === false) return [];
  const count = (key) => Number(preview[key] || 0);
  const sections = new Set(preview.selected_sections || []);
  if (preview.usage_retention) sections.add("usage");
  const lines = [
    ["configuration", "Agent configuration and Function Tools"],
    ["request_rules", `${count("request_rules")} Request Rules`],
    ["persistent_memory", `${count("persistent_memories")} persistent memories`],
    ["temporary_memory", `${count("temporary_memories")} active temporary memories`],
    ["knowledge", `${count("knowledge_sources")} Knowledge sources`],
    ["conversation_archive", `${count("archive_sessions")} archived conversations (${count("archive_turns")} turns)`],
    ["usage", `Usage history (${count("usage_runs")} runs, ${count("usage_requests")} requests)`],
    ["guest_mode", `Guest Mode schedule ${preview.guest_mode_scheduled ? "included" : "inactive"}`],
  ];
  const summary = lines.filter(([section]) => sections.has(section)).map(([, line]) => line);
  if (preview.removes_custom_headers) summary.unshift(headerRemovalWarning);
  const current = preview.replacement_impact?.current;
  if (current) {
    const cleared = new Set(preview.replacement_impact?.cleared_sections || []);
    const row = (section, label, before, after) => {
      if (sections.has(section)) summary.push(`${label} (${before} current → ${after} after restore).${cleared.has(section) && section !== "usage" ? " Existing data will be cleared." : ""}`);
    };
    summary.length = 0;
    if (sections.has("configuration")) summary.push("Agent configuration and Function Tools");
    const quantity = (amount, label) => `${amount} ${label}${amount === 1 ? "" : "s"}`;
    const rules = (values) => "request_rule_groups" in values
      ? [quantity(values.request_rules, "rule"), quantity(values.request_rule_wording_groups, "wording group"), quantity(values.request_rule_groups, "rule group")].join(", ")
      : values.request_rules;
    row("request_rules", "Request Rules", rules(current), rules(preview));
    if (sections.has("request_rules") && preview.request_rule_defaults_changed) summary.push("Request Rule matching defaults will change.");
    row("persistent_memory", "Persistent memories", current.persistent_memories, count("persistent_memories"));
    if (current.unassigned_legacy_temporary_memories || count("unassigned_legacy_temporary_memories")) {
      row("temporary_memory", "Temporary memories", `${current.temporary_memories} active, ${current.unassigned_legacy_temporary_memories} unassigned`, `${count("temporary_memories")} active, ${count("unassigned_legacy_temporary_memories")} unassigned`);
    } else {
      row("temporary_memory", "Active temporary memories", current.temporary_memories, count("temporary_memories"));
    }
    row("knowledge", "Knowledge sources", current.knowledge_sources, count("knowledge_sources"));
    row("conversation_archive", "Conversation Archive", `${current.archive_sessions} conversations, ${current.archive_turns} turns`, `${count("archive_sessions")} conversations, ${count("archive_turns")} turns`);
    row("usage", "Usage details", `${current.usage_runs} runs, ${current.usage_requests} requests`, `${count("usage_runs")} runs, ${count("usage_requests")} requests`);
    if (preview.selected_sections?.includes("usage") && "usage_days" in current) {
      const lifetime = (values) => `${Number(values.usage_conversations).toLocaleString()} conversations, ${Number(values.usage_api_requests).toLocaleString()} API requests, ${Number(values.usage_tokens).toLocaleString()} tokens`;
      row("usage", "Lifetime Usage", lifetime(current), lifetime(preview));
      row("usage", "Daily Usage history", `${current.usage_days} days`, `${count("usage_days")} days`);
      const changedDays = count("usage_daily_changed_days");
      if (changedDays && current.usage_days === count("usage_days")) {
        summary.push(`Daily totals change for ${changedDays} ${changedDays === 1 ? "day" : "days"}.`);
      }
    }
    const usageNotice = usageClearNotice(preview);
    if (usageNotice) summary.push(usageNotice);
    row("guest_mode", "Guest Mode schedule", current.guest_mode_scheduled ? "present" : "none", preview.guest_mode_scheduled ? "present" : "none");
  }
  if (sections.has("temporary_memory")) {
    const unassigned = unassignedTemporaryMemoryNotice(preview);
    if (unassigned) summary.push(unassigned);
  }
  const retentionNotice = restoreRetentionNotice(preview);
  if (retentionNotice) summary.push(retentionNotice);
  for (const issue of preview.destination_references?.issues || []) summary.push(issue.summary);
  for (const issue of preview.compatibility_warnings || []) summary.push(issue.summary);
  const ownershipNotice = ownershipNoticeFor(preview);
  if (ownershipNotice) summary.push(ownershipNotice);
  const access = restoreAccessNotice(preview, panel);
  if (sections.has("configuration") && access) summary.push(access);
  return summary;
}

function restoreAccessNotice(preview, panel) {
  return importedAccessText(preview?.read_only, preview?.enables_camera_inspection,
    preview?.shortcut_creation?.restored, preview?.read_only && sharesConnection(panel));
}

function updateSensitiveStatus(panel, preview) {
  const root = panel.shadowRoot;
  const status = root.querySelector(`#${RESTORE_STATUS_ID}`);
  if (!status) return;
  const preserved = Number(preview?.preserved_sensitive_field_count || 0);
  if (preserved) {
    status.className = "validation success";
    status.textContent = `${preserved} redacted secret field${preserved === 1 ? " was" : "s were"} preserved from the current destination configuration.`;
  } else {
    status.className = "validation success";
    status.textContent = "The selected sections passed validation.";
  }
}

function selectedUserScopeMappings(root) {
  const result = {};
  const host = root?.querySelector?.(`#${RESTORE_USER_MAPPINGS_ID}`);
  host?.querySelectorAll?.("[data-user-scope-source]").forEach((control) => {
    const source = control.dataset.userScopeSource;
    if (source && control.value) result[source] = control.value;
  });
  return result;
}

function updateUserScopeMappingUI(panel, preview) {
  const root = panel.shadowRoot;
  const fieldset = root?.querySelector(`#${RESTORE_USER_MAPPINGS_ID}`);
  const list = fieldset?.querySelector("[data-user-scope-mapping-list]");
  if (!fieldset || !list) return 0;
  const plan = preview?.user_scope_mapping || {};
  const required = Array.isArray(plan.required_source_user_ids) ? plan.required_source_user_ids : [];
  if (!required.length) {
    fieldset.hidden = true;
    list.innerHTML = "";
    return 0;
  }
  const previous = selectedUserScopeMappings(root);
  const resolved = plan.resolved && typeof plan.resolved === "object" ? plan.resolved : {};
  const users = Array.isArray(plan.destination_users) ? plan.destination_users : [];
  const voiceSources = new Set(plan.voice_source_user_ids || []);
  const shortcutSources = new Set(plan.shortcut_source_user_ids || []);
  const ineligibleVoiceUsers = new Set(plan.ineligible_voice_destination_user_ids || []);
  fieldset.hidden = false;
  list.innerHTML = required.map((source) => {
    const selected = resolved[source] || previous[source] || "";
    const available = voiceSources.has(source) ? users.filter(user => !ineligibleVoiceUsers.has(user.user_id)) : users;
    const options = available.map((user) => {
      const id = String(user?.user_id || "");
      const label = String(user?.name || id);
      return `<option value="${panel._e(id)}" ${id === selected ? "selected" : ""}>${panel._e(label)}</option>`;
    }).join("");
    const help = shortcutSources.has(source)
      ? "This maps a saved Request Rule creator and any selected personal data. Only the Selected users policy uses this list."
      : "Choose the destination for this source user's restored configuration or personal data.";
    return `<label class="setting"><span class="setting-copy"><strong>Source user ${panel._e(source)}</strong><small>${help}</small></span><select data-user-scope-source="${panel._e(source)}"><option value="">Choose a destination user…</option>${options}</select></label>`;
  }).join("");
  list.querySelectorAll("[data-user-scope-source]").forEach((control) => {
    control.addEventListener("change", () => void refreshImportPreview(panel));
  });
  return Array.isArray(plan.missing_source_user_ids) ? plan.missing_source_user_ids.length : required.filter((source) => !(resolved[source] || previous[source])).length;
}

function updateRestorePreviewStatus(panel, preview) {
  const missingUsers = updateUserScopeMappingUI(panel, preview);
  const status = panel.shadowRoot?.querySelector(`#${RESTORE_STATUS_ID}`);
  if (missingUsers) {
    if (status) {
      status.className = "validation error";
      status.textContent = preview?.user_scope_mapping?.destination_users?.length === 0
        ? "No eligible destination users are available for this mapping."
        : `Map ${missingUsers} source Home Assistant user${missingUsers === 1 ? "" : "s"} before restoring.`;
    }
    return missingUsers;
  }
  updateSensitiveStatus(panel, preview);
  return 0;
}

function previewWork(panel) {
  return panel._backupTransferPreviewWork ||= {timer: null, inFlight: null, latest: null};
}

function retireBackupImports(panel) {
  panel._backupImportGeneration = (panel._backupImportGeneration || 0) + 1;
  cancelUploadingBackups(panel);
  invalidateImportPreview(panel);
  // Once restore has been submitted, cancellation cannot undo its commit.
  // Retire its presentation while keeping the execution's outcome reporting.
  if (panel._backupRestoreOperations?.has(panel._backupTransferSession)) panel._backupTransferSession = null;
  else void cancelBackupImport(panel);
  panel._backupTransferInspection = null;
  const dialog = panel.shadowRoot?.querySelector("#restore-dialog");
  if (dialog) dialog.__eocBackupSession = null;
  if (dialog?.open) dialog.close();
}

function invalidateImportPreview(panel) {
  if (!panel) return 0;
  const work = previewWork(panel);
  if (work.timer !== null) clearTimeout(work.timer);
  work.timer = null;
  work.latest = null;
  panel._backupTransferPreview = null;
  panel._backupTransferPreviewToken = null;
  const summary = panel.shadowRoot?.querySelector("#restore-summary");
  if (summary) summary.innerHTML = "";
  const apply = panel.shadowRoot?.querySelector(`#${APPLY_ID}`);
  if (apply) apply.disabled = true;
  return panel._transferPreviewToken = (panel._transferPreviewToken || 0) + 1;
}

function sendLatestImportPreview(panel) {
  const work = previewWork(panel);
  if (work.timer !== null || !work.latest) return;
  if (work.inFlight?.session === work.latest.session) return;
  const request = work.latest;
  work.latest = null;
  const current = () => panel._backupTransferSession === request.session
    && ownsTransfer(panel, request.session) && panel._transferPreviewToken === request.token;
  if (!current()) return;
  work.inFlight = request;
  void (async () => {
    const status = panel.shadowRoot?.querySelector(`#${RESTORE_STATUS_ID}`);
    const apply = panel.shadowRoot?.querySelector(`#${APPLY_ID}`);
    try {
      const result = await inspectBackup(panel, {session_id: request.session.session_id, sections: request.sections, user_scope_mappings: request.userScopeMappings, ...(request.restoreProvider ? {restore_provider_connection:true} : {})}, request.session.owner, () => {
        if (!current()) throw new Error("The backup preview was superseded");
      });
      if (!current()) return;
      const usableToken = typeof result.preview_token === "string" && result.preview_token.length > 0
        && result.preview && typeof result.preview === "object" && result.preview.validation_complete !== false;
      panel._backupTransferPreview = result.preview;
      panel._backupTransferPreviewToken = usableToken ? result.preview_token : null;
      const summary = panel.shadowRoot?.querySelector("#restore-summary");
      if (summary) {
        summary.innerHTML = restorePreviewSummaryLines(result.preview, panel)
          .map((line) => `<li>${panel._e(line)}</li>`).join("");
      }
      const missingUsers = updateRestorePreviewStatus(panel, result.preview);
      if (!usableToken && !missingUsers && status) {
        status.className = "validation error";
        status.textContent = "The restore preview could not be verified. Select the backup again.";
      }
      if (apply) apply.disabled = !usableToken || missingUsers > 0;
    } catch (err) {
      if (!current()) return;
      panel._backupTransferPreview = null;
      if (status) {
        status.className = "validation error";
        status.textContent = err.message || String(err);
      }
      if (apply) apply.disabled = true;
    } finally {
      if (work.inFlight === request) work.inFlight = null;
      sendLatestImportPreview(panel);
    }
  })();
}

export function refreshImportPreview(panel) {
  if (panel._backupRestoreOperations?.has(panel._backupTransferSession)) return false;
  const root = panel.shadowRoot;
  const token = invalidateImportPreview(panel);
  const session = panel._backupTransferSession;
  if (!session) return false;
  if (!ownsTransfer(panel, session)) { void cancelBackupImport(panel, session); return false; }
  const sections = selectedValues(root, ".transfer-restore-section");
  const providerControl = root.querySelector("#restore-provider-connection");
  if (providerControl) {
    providerControl.disabled = !sections.includes("configuration");
    if (providerControl.disabled) providerControl.checked = false;
  }
  const status = root.querySelector(`#${RESTORE_STATUS_ID}`);
  if (!sections.length) {
    if (status) {
      status.className = "validation error";
      status.textContent = "Select at least one section to restore.";
    }
    return false;
  }
  if (status) {
    status.className = "validation";
    status.textContent = "Validating selected sections…";
  }
  const work = previewWork(panel);
  work.latest = {session, sections, token, userScopeMappings: selectedUserScopeMappings(root), restoreProvider:Boolean(providerControl?.checked)};
  work.timer = setTimeout(() => {
    work.timer = null;
    sendLatestImportPreview(panel);
  }, IMPORT_PREVIEW_DEBOUNCE_MS);
  return true;
}

export function bindBackupTransfer(panel) {
  panel.shadowRoot?.querySelector("#restore-provider-connection")?.addEventListener("change", () => refreshImportPreview(panel));
  const root = panel?.shadowRoot;
  if (!root) return;
  panel._eocBackupTransferCleanup = () => retireBackupImports(panel);
  const restoreDialog = root.querySelector("#restore-dialog");
  if (restoreDialog && !restoreDialog.__eocBackupBound) {
    restoreDialog.__eocBackupBound = true;
    const dismiss = (event) => {
      const session = restoreDialog.__eocBackupSession;
      if (panel._backupRestoreOperations?.has(session)) { event?.preventDefault?.(); return; }
      restoreDialog.__eocBackupSession = null;
      if (session && panel._backupTransferSession === session) {
        panel._backupTransferInspection = null;
        void cancelBackupImport(panel, session);
      }
    };
    restoreDialog.addEventListener("cancel", dismiss);
    restoreDialog.addEventListener("close", () => { if (!restoreDialog.open) dismiss(); });
  }

  const exportMode = root.querySelector(`#${EXPORT_MODE_ID}`);
  bindExportOptions(root);

  root.querySelector(`#${CREATE_ID}`)?.addEventListener("click", async () => {
    const button = root.querySelector(`#${CREATE_ID}`);
    const mode = exportMode?.value || "full";
    const sections = selectedValues(root, ".transfer-custom-section");
    if (mode === "custom" && !sections.length) {
      panel._toast("Select at least one section for the custom backup", true);
      return;
    }
    panel._setSaving(button, true);
    try {
      if (mode === "custom") await downloadCustomBackup(panel, sections);
      else await downloadFullBackup(panel);
      panel._toast(mode === "custom" ? "Custom backup download started" : "Full backup download started");
    } catch (err) {
      panel._toast(`Unable to create export: ${err.message || String(err)}`, true);
    } finally {
      panel._setSaving(button, false);
    }
  });

  root.querySelector(`#${RESTORE_ID}`)?.addEventListener("click", () => {
    openBackupPicker(panel, root.querySelector(`#${FILE_ID}`));
  });

  root.querySelector(`#${FILE_ID}`)?.addEventListener("change", async (event) => {
    const file = event.target.files?.[0];
    if (!file) return;
    const generation = (panel._backupImportGeneration || 0) + 1;
    panel._backupImportGeneration = generation;
    const owner = selectedAgent(panel);
    const ownerView = panel._viewKey?.();
    const isCurrent = () => panel._backupImportGeneration === generation
      && panel._selectedAgent?.()?.entry_id === owner.entry_id
      && panel._selectedAgent?.()?.subentry_id === owner.subentry_id
      && panel._viewKey?.() === ownerView;
    const apply = root.querySelector(`#${APPLY_ID}`);
    apply.disabled = true;
    const previousSession = panel._backupTransferSession;
    panel._backupTransferSession = null;
    invalidateImportPreview(panel);
    if (previousSession) void cancelBackupImport(panel, previousSession);
    cancelUploadingBackups(panel);
    try {
      const result = await uploadFullBackup(panel, file, isCurrent, owner);
      if (!isCurrent()) {
        await cancelBackupImportSession(panel, result.session);
        return;
      }
      panel._backupTransferSession = result.session;
      panel._backupTransferInspection = result;
      panel._backupTransferPreview = result.preview;
      panel._backupTransferPreviewToken = result.preview_token;
      root.querySelector("#restore-backup-name").textContent = result.title;
      const created = result.summary?.created_at ? formatManagementTimestamp(result.summary.created_at, panel._hass?.config?.time_zone) : "legacy export";
      const version = result.summary?.integration_version ? ` · integration ${result.summary.integration_version}` : "";
      root.querySelector("#restore-backup-meta").textContent = `${formatSourceKind(result.source_kind)} · ${created}${version}${result.summary?.excluded_header_connection ? " · " + excludedConnectionWarning : ""}`;
      // Header-only inspection has not decoded section contents yet. Do not
      // present its placeholder zeroes as the contents of a destructive restore.
      root.querySelector("#restore-summary").innerHTML = "";
      const providerChoice = root.querySelector("#restore-provider-choice");
      if (providerChoice) providerChoice.hidden = !result.summary?.provider_connection_available;
      const providerCheckbox = root.querySelector("#restore-provider-connection");
      if (providerCheckbox) providerCheckbox.checked = false;
      const sectionRoot = root.querySelector(`#${RESTORE_SECTIONS_ID}`);
      sectionRoot.innerHTML = sectionChoices(panel, {className: "transfer-restore-section", available: result.available_sections});
      sectionRoot.querySelectorAll(".transfer-restore-section").forEach((input) => input.addEventListener("change", () => void refreshImportPreview(panel)));
      const missingUsers = updateRestorePreviewStatus(panel, result.preview);
      apply.disabled = result.preview_token === null || missingUsers > 0;
      root.querySelector("#restore-dialog").__eocBackupSession = result.session;
      root.querySelector("#restore-dialog").showModal();
      refreshImportPreview(panel);
    } catch (err) {
      if (!isCurrent()) return;
      void cancelBackupImport(panel);
      panel._backupTransferSession = null;
      panel._backupTransferInspection = null;
      panel._backupTransferPreview = null;
      panel._backupTransferPreviewToken = null;
      apply.disabled = true;
      panel._toast(err.message || String(err), true);
    }
  });

  root.querySelector(`#${CANCEL_ID}`)?.addEventListener("click", () => {
    if (!panel._backupRestoreOperations?.has(panel._backupTransferSession)) retireBackupImports(panel);
  });

  root.querySelector(`#${APPLY_ID}`)?.addEventListener("click", async () => {
    const session = panel._backupTransferSession;
    if (!session || panel._backupRestoreOperations?.has(session)) return;
    if (!ownsTransfer(panel, session)) { void cancelBackupImport(panel, session); return; }
    const owner = captureConfigurationOwner(panel);
    // Configuration restoration deliberately retires the draft. Authentication
    // still owns confirmation and presentation throughout that transition.
    delete owner.draftGeneration;
    const ownsAuthentication = () => {
      const current = captureConfigurationOwner(panel);
      return current.userId === owner.userId && current.authenticationGeneration === owner.authenticationGeneration;
    };
    const generation = panel._backupImportGeneration || 0;
    const ownerView = panel._viewKey?.();
    const ownsUI = () => ownsTransfer(panel, session)
      && configurationSubmissionIsCurrent(panel, owner)
      && (panel._backupImportGeneration || 0) === generation && panel._viewKey?.() === ownerView;
    const sections = selectedValues(root, ".transfer-restore-section");
    if (!sections.length) return;
    const restoreProvider = root.querySelector("#restore-provider-connection")?.checked;
    const labels = sections.map((key) => SECTION_LABELS[key] || key).join(", ");
    const previewToken = panel._transferPreviewToken;
    const serverPreviewToken = panel._backupTransferPreviewToken;
    const referenceAcknowledgement = panel._backupTransferPreview?.destination_references?.warning;
    const removesHeaders = panel._backupTransferPreview?.removes_custom_headers === true;
    if (!serverPreviewToken || ((referenceAcknowledgement || removesHeaders) && !panel._confirm)) return;
    const restoredDraft = captureConfigurationSubmission(panel);
    const retentionNotice = restoreRetentionNotice(panel._backupTransferPreview);
    const ownershipNotice = ownershipNoticeFor(panel._backupTransferPreview);
    const usageNotice = usageClearNotice(panel._backupTransferPreview);
    const access = sections.includes("configuration") && restoreAccessNotice(panel._backupTransferPreview, panel);
    if (panel._confirm) {
      const losesDraft = panel._configDirty && panel._draftAgentId === panel._agentId && sections.includes("configuration");
      const confirmed = await panel._confirm(
        "Restore selected sections?",
        [`Replace ${labels} for this agent.`, restoreProvider && "This replaces the provider connection and credentials for all its agents.", removesHeaders && headerRemovalWarning, losesDraft && "Unsaved configuration changes will be lost.", usageNotice, retentionNotice, ownershipNotice, referenceAcknowledgement, access].filter(Boolean).join(" "),
        removesHeaders ? "Remove headers and restore" : referenceAcknowledgement ? "Acknowledge and restore" : retentionNotice ? "Restore and delete" : "Restore",
      );
      if (!confirmed) return;
    }
    if (panel._backupTransferSession !== session || !ownsUI() || panel._transferPreviewToken !== previewToken || root.querySelector(`#${APPLY_ID}`)?.disabled) return;
    const button = root.querySelector(`#${APPLY_ID}`);
    const cancel = root.querySelector(`#${CANCEL_ID}`);
    panel._backupRestoreOperations ||= new Set();
    panel._backupRestoreOperations.add(session);
    if (cancel) cancel.disabled = true;
    const status = root.querySelector(`#${RESTORE_STATUS_ID}`);
    if (status) status.textContent = "Restoring selected sections… Please wait for the result.";
    let mustReselectFile = false;
    let restoreCommitted = false;
    let outcome;
    let providerNotice = "";
    const refreshOwner = {agentId: session.owner.subentry_id, entryId: session.owner.entry_id};
    panel._setSaving(button, true);
    try {
      outcome = await callBackupTransfer(panel, "import_restore", {session_id: session.session_id, sections, preview_token: serverPreviewToken, ...(restoreProvider && {restore_provider_connection: true}), ...(removesHeaders && {confirm_header_removal: true}), ...(retentionNotice && {confirm_retention: true}), ...(referenceAcknowledgement && {confirm_references: true})}, session.owner);
      providerNotice = [
        outcome?.provider_connection_message,
        outcome?.cleanup_pending ? "Cleanup of the private staged backup is still pending on the server." : "",
      ].filter(Boolean).join(" ");
      restoreCommitted = true;
      const ownedDialog = panel._backupTransferSession === session && ownsUI();
      // Retire this acknowledged session before cache, modal or refresh work.
      // A newer dialog retains its own session and preview.
      if (panel._backupTransferSession === session) {
        panel._backupTransferSession = null;
        panel._backupTransferInspection = null;
        panel._backupTransferPreview = null;
        panel._backupTransferPreviewToken = null;
      }
      await processMutationResponse(outcome, async () => {
        if (sections.includes("configuration")) retireReplacedConfigurationDraft(panel, restoredDraft);
        panel._invalidateCleanConfiguration?.(session.owner.subentry_id);
        if (!ownedDialog) {
          // Navigation retires the preview, not its owner's refresh obligation.
          if (configurationSubmissionIsCurrent(panel, owner) && ownsTransfer(panel, session) && panel._viewKey?.() !== "usage-maintenance/backup-restore") {
            await panel._loadAgents(session.owner.subentry_id, refreshOwner);
          }
          return;
        }
        root.querySelector("#restore-dialog").close();
        await panel._loadAgents(session.owner.subentry_id, refreshOwner);
      });
      // A provider-connection warning is still an acknowledged agent restore.
      return await presentAcknowledgedMutation(panel, ownsAuthentication,
        (ownsUI() ? "Selected sections restored" : `Selected sections restored for agent ${session.owner.subentry_id}`) + (providerNotice ? `. ${providerNotice}` : ""),
        null, outcome, {warning:Boolean(providerNotice)});
    } catch (err) {
      const unknown = err?.mutationOutcome === "uncertain";
      const committed = err?.mutationOutcome === "committed";
      const pending = err?.recoveryPending === true;
      const label = committed ? "Restore committed" : unknown ? "Restore outcome is unknown" : pending ? "Restore rejected" : "Unable to restore";
      const followUp = pending ? "Recovery is pending. Complete recovery before preparing another restore."
        : committed || unknown ? "Refresh the agent's state before preparing another restore."
        : "Re-select the transfer file to retry.";
      const message = `${label}. ${err.message || String(err)} ${followUp}`;
      if (!ownsAuthentication()) return;
      if (committed) await processMutationResponse(err, () => {
        if (sections.includes("configuration")) retireReplacedConfigurationDraft(panel, restoredDraft);
        panel._invalidateAfterMutation?.(session.owner.subentry_id, "backup", "restore");
        panel._invalidateCleanConfiguration?.(session.owner.subentry_id);
      });
      if (panel._backupTransferSession !== session || !ownsUI()) {
        panel._toast(`${label} for agent ${session.owner.subentry_id}. ${err.message || String(err)} ${followUp}`, true);
        return;
      }
      void cancelBackupImportSession(panel, session);
      panel._backupTransferSession = null;
      invalidateImportPreview(panel);
      mustReselectFile = true;
      button.disabled = true;
      if (status) {
        status.className = "validation error";
        status.textContent = message;
      }
      panel._toast(message, true);
    } finally {
      const finish = () => {
        panel._backupRestoreOperations.delete(session);
        if (ownsUI() && cancel) cancel.disabled = false;
        if (ownsUI() && mustReselectFile) {
          button.disabled = true;
          button.textContent = button.dataset.label || "Restore selected sections";
        } else if (ownsUI()) {
          panel._setSaving(button, false);
        }
      };
      if (restoreCommitted) processMutationResponse(outcome, finish);
      else finish();
    }
  });
}
import {importedAccessText, sharesConnection} from "./shortcut-settings.js";
