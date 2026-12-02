import assert from 'node:assert/strict';
import {bindBackupTransfer, refreshImportPreview, restorePreviewSummaryLines} from '../custom_components/extended_openai_conversation_responses/frontend/backup-transfer-ui.js';
import {backupSummaryLines} from '../custom_components/extended_openai_conversation_responses/frontend/backup-summary.js';
import {deferred} from './frontend-test-helpers.mjs';

const element = () => ({handlers: {}, disabled: false, innerHTML: '', textContent: '',
  addEventListener(type, fn) { this.handlers[type] = fn; }, querySelectorAll() { return []; },
  showModal() {}, close() {}});
const nodes = new Map(['#create-backup-transfer', '#restore-backup-transfer', '#backup-file-transfer',
  '#restore-transfer-apply', '#restore-transfer-cancel', '#restore-backup-name', '#restore-backup-meta',
  '#restore-summary', '#restore-transfer-sections', '#restore-transfer-status', '#restore-dialog'].map(id => [id, element()]));
const section = {checked: true, value: 'persistent_memory', addEventListener() {}};
nodes.get('#restore-transfer-sections').querySelectorAll = () => [section];
const actualSummary = {persistent_memories: 1, selected_sections: ['persistent_memory']};
let validationFails = false;
const headerSummary = {persistent_memories: 0};
const panel = {_selectedAgent: () => ({entry_id:'entry', subentry_id:'agent'}), _e: String,
  _setSaving() {}, _toast(message) { throw new Error(message); },
  shadowRoot: {querySelector: selector => nodes.get(selector) || null, querySelectorAll: () => [section]},
  _hass: {async callWS(message) {
    if (message.action === 'import_start') return {session_id:'upload', chunk_size:1, chunk_count:1};
    if (message.action === 'import_chunk') return {session_id:'upload', next_index:1, received:1};
    if (message.action === 'import_inspect' && message.data.inspect_only) return {
      valid:true, title:'Agent', source_kind:'custom_backup', available_sections:['persistent_memory'], summary:headerSummary, preview_token:null};
    if (message.action === 'import_inspect') {
      if (validationFails) throw new Error('Selected section failed validation');
      return {preview:actualSummary, preview_token:'valid-token'};
    }
    throw new Error(`Unexpected action ${message.action}`);
  }}
};
bindBackupTransfer(panel, backupSummaryLines);
const file = new Blob(['x']); Object.defineProperty(file, 'name', {value:'backup.json'});
await nodes.get('#backup-file-transfer').handlers.change({target:{files:[file]}});
assert.equal(nodes.get('#restore-summary').innerHTML, '', 'header-only placeholder counts must stay hidden');
assert.equal(nodes.get('#restore-transfer-apply').disabled, true);

// A slower earlier file must not replace the session selected after it.
const oldInspect = deferred();
const abandonedFullPreview = deferred();
let fullPreviewStarted = false;
let holdFullPreview = false;
const raceCalls = [];
const raceSection = {checked:true, value:'persistent_memory', addEventListener(){}};
const raceNodes = new Map(['#create-backup-transfer', '#restore-backup-transfer', '#backup-file-transfer',
  '#restore-transfer-apply', '#restore-transfer-cancel', '#restore-backup-name', '#restore-backup-meta',
  '#restore-summary', '#restore-transfer-sections', '#restore-transfer-status', '#restore-dialog'].map(id => [id, {
    handlers:{}, disabled:false, innerHTML:'', textContent:'', addEventListener(type, fn) { this.handlers[type] = fn; },
    querySelectorAll() { return [raceSection]; }, showModal(){}, close(){},
  }]));
const racePanel = {_selectedAgent: () => ({entry_id:'entry', subentry_id:'agent'}), _e:String, _setSaving(){},
  _toast(message) { raceCalls.push(['toast', message]); },
  shadowRoot:{querySelector:selector => raceNodes.get(selector) || null, querySelectorAll:()=>[raceSection]},
  _hass:{async callWS(message) {
    const {action, data} = message; raceCalls.push([action, data]);
    if (action === 'import_start') return {session_id:data.filename, chunk_size:1, chunk_count:1};
    if (action === 'import_chunk') return {session_id:data.session_id, next_index:1, received:1};
    if (action === 'import_inspect' && data.inspect_only && data.session_id === 'A') return oldInspect.promise;
    if (action === 'import_inspect' && data.inspect_only) return {valid:true,title:'B',source_kind:'full_backup',available_sections:['persistent_memory'],preview:{selected_sections:['persistent_memory']},preview_token:'B-token'};
    if (action === 'import_inspect' && !data.inspect_only && data.session_id === 'B' && holdFullPreview) {
      fullPreviewStarted = true;
      return abandonedFullPreview.promise;
    }
    if (action === 'import_inspect') return {preview:{selected_sections:['persistent_memory']},preview_token:`${data.session_id}-preview`};
    if (action === 'import_cancel') return {cancelled:true};
    throw new Error(`Unexpected ${action}`);
  }}};
bindBackupTransfer(racePanel);
const fileNamed = name => { const file = new Blob(['x']); Object.defineProperty(file, 'name', {value:name}); return file; };
const uploadA = raceNodes.get('#backup-file-transfer').handlers.change({target:{files:[fileNamed('A')]}});
await new Promise(resolve => setTimeout(resolve, 0));
await raceNodes.get('#backup-file-transfer').handlers.change({target:{files:[fileNamed('B')]}});
assert.ok(raceCalls.some(([action, data]) => action === 'import_cancel' && data.session_id === 'A'),
  'superseding a fully-uploaded file cancels its still-active inspection session immediately');
await new Promise(resolve => setTimeout(resolve, 180));
assert.equal(racePanel._backupTransferPreviewToken, 'B-preview');
assert.equal(raceNodes.get('#restore-transfer-apply').disabled, false);
oldInspect.resolve({valid:true,title:'A',source_kind:'full_backup',available_sections:['persistent_memory'],preview:{selected_sections:['persistent_memory']},preview_token:'A-token'});
await uploadA;
assert.equal(racePanel._backupTransferSession.session_id, 'B');
assert.equal(racePanel._backupTransferInspection.title, 'B');
assert.equal(racePanel._backupTransferPreviewToken, 'B-preview', 'canceling stale A must preserve B\'s prepared preview token');
assert.equal(raceNodes.get('#restore-summary').innerHTML, '<li>0 persistent memories</li>', 'stale cleanup must not clear B\'s preview summary');
assert.equal(raceNodes.get('#restore-transfer-apply').disabled, false, 'stale cleanup must leave B restorable');
assert.ok(raceCalls.some(([action, data]) => action === 'import_cancel' && data.session_id === 'A'));

// A full preview that has not settled must not hold the panel-wide dispatch slot
// when a different backup is selected. Its eventual completion must remain stale.
// Inject a server delay through the already-admitted transport; replacing the
// panel's callWS must no longer redirect an existing session.
holdFullPreview = true;
refreshImportPreview(racePanel);
await new Promise(resolve => setTimeout(resolve, 180));
assert.equal(fullPreviewStarted, true);
await raceNodes.get('#backup-file-transfer').handlers.change({target:{files:[fileNamed('C')]}});
await new Promise(resolve => setTimeout(resolve, 180));
assert.equal(racePanel._backupTransferSession.session_id, 'C');
assert.equal(racePanel._backupTransferPreviewToken, 'C-preview', 'C validates while the superseded full preview is still unresolved');
assert.equal(raceNodes.get('#restore-transfer-apply').disabled, false);
assert.ok(raceCalls.some(([action, data]) => action === 'import_cancel' && data.session_id === 'B'));
abandonedFullPreview.reject(new Error('Superseded inspection cancelled'));
await new Promise(resolve => setTimeout(resolve, 0));
assert.equal(racePanel._backupTransferPreviewToken, 'C-preview');
assert.equal(raceNodes.get('#restore-transfer-apply').disabled, false);
await new Promise(resolve => setTimeout(resolve, 200));
assert.equal(panel._backupTransferPreviewToken, 'valid-token');
assert.equal(panel._backupTransferPreview.persistent_memories, 1);
assert.match(nodes.get('#restore-summary').innerHTML, /1 persistent memories/);
assert.equal(nodes.get('#restore-transfer-apply').disabled, false);
assert.equal(nodes.get('#restore-summary').innerHTML, '<li>1 persistent memories</li>');
assert.deepEqual(restorePreviewSummaryLines({selected_sections:['configuration','knowledge'], knowledge_sources:2, persistent_memories:99}),
  ['Agent configuration and Function Tools','2 Knowledge sources']);
assert.deepEqual(restorePreviewSummaryLines({validation_complete:false, selected_sections:['request_rules']}), []);
assert.deepEqual(restorePreviewSummaryLines({
  selected_sections:['knowledge'], knowledge_sources:0,
  replacement_impact:{current:{knowledge_sources:2}, cleared_sections:['knowledge']},
  user_scope_mapping:{merged_personal_data_destinations:1},
  compatibility_warnings:[{summary:'A literal service is unavailable.'}],
}), [
  'Knowledge sources (2 current → 0 after restore). Existing data will be cleared.',
  'A literal service is unavailable.',
  'These mappings combine personal data from different source users under one destination user. Each destination user can access the data assigned to them.',
]);

section.value = 'knowledge';
validationFails = true;
refreshImportPreview(panel);
assert.equal(nodes.get('#restore-summary').innerHTML, '', 'selection changes invalidate counts immediately');
assert.equal(nodes.get('#restore-transfer-apply').disabled, true);
await new Promise(resolve => setTimeout(resolve, 200));
assert.equal(nodes.get('#restore-summary').innerHTML, '', 'failed validation cannot retain old counts');
assert.match(nodes.get('#restore-transfer-status').textContent, /failed validation/);
assert.equal(panel._backupTransferPreviewToken, null);

validationFails = false;
actualSummary.selected_sections = ['knowledge'];
actualSummary.knowledge_sources = 2;
refreshImportPreview(panel);
await new Promise(resolve => setTimeout(resolve, 200));
assert.equal(nodes.get('#restore-summary').innerHTML, '<li>2 Knowledge sources</li>');
assert.equal(nodes.get('#restore-transfer-apply').disabled, false);
section.checked = false;
refreshImportPreview(panel);
assert.equal(nodes.get('#restore-summary').innerHTML, '');
assert.equal(nodes.get('#restore-transfer-apply').disabled, true);
assert.deepEqual(restorePreviewSummaryLines({
  selected_sections: ["configuration"],
  shortened_usage_retention: {usage_request_retention_days: 0, usage_run_retention_days: 7},
}), ["Agent configuration and Function Tools", "Shorter Usage retention will delete all request details and run details older than 7 days. Usage totals will be kept."]);
assert.deepEqual(restorePreviewSummaryLines({
  selected_sections: ["conversation_archive"],
  archive_sessions: 0,
  archive_turns: 0,
  archive_retention: {days: 7, expired_sessions: 2, expired_turns: 4},
}), ["0 archived conversations (0 turns)", "Archive retention (7 days) removes 2 conversations and 4 turns from the backup."]);
assert.deepEqual(restorePreviewSummaryLines({
  selected_sections: ["usage"],
  usage_runs: 1,
  usage_requests: 0,
  usage_retention: {expired_runs: 0, expired_requests: 3},
}), ["Usage history (1 runs, 0 requests)", "Usage retention removes 0 runs and 3 requests. The backup’s lifetime totals and daily history are retained through pruning."]);
assert.deepEqual(restorePreviewSummaryLines({
  selected_sections: ["configuration"],
  usage_runs: 1,
  usage_requests: 0,
  usage_retention: {expired_runs: 0, expired_requests: 3},
  shortened_usage_retention: {usage_request_retention_days: 0},
}), ["Agent configuration and Function Tools", "Usage history (1 runs, 0 requests)", "Usage retention removes 0 runs and 3 requests. Usage totals will be kept."]);


const legacyTemporaryPreview = {
  selected_sections: ['temporary_memory'],
  temporary_memories: 1,
  unassigned_legacy_temporary_memories: 2,
};
const legacyTemporaryLines = restorePreviewSummaryLines(legacyTemporaryPreview);
assert.equal(legacyTemporaryLines[0], '1 active temporary memories');
assert.match(legacyTemporaryLines[1], /2 legacy temporary memories have no verified owner/);
assert.match(legacyTemporaryLines[1], /original expiry/);
assert.match(legacyTemporaryLines[1], /Assistants cannot access them/);
assert.deepEqual(restorePreviewSummaryLines({
  ...legacyTemporaryPreview,
  selected_sections: ['knowledge'],
}), ['0 Knowledge sources']);

assert.deepEqual(restorePreviewSummaryLines({
  selected_sections: ['configuration'],
  destination_references: {
    issues: [
      {summary:'Unresolved Guest Mode control exclusion (label) — private and 1 more. Guest Mode may allow control.'},
      {summary:'Unresolved Voice Identity assignment (satellite) — assist_satellite.kitchen. The unmapped policy may apply.'},
    ],
  },
}), [
  'Agent configuration and Function Tools',
  'Unresolved Guest Mode control exclusion (label) — private and 1 more. Guest Mode may allow control.',
  'Unresolved Voice Identity assignment (satellite) — assist_satellite.kitchen. The unmapped policy may apply.',
]);
