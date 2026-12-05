import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import {crc32} from "node:zlib";

import {
  base64ToBytes,
  bytesToBase64,
  renderBackupTransferPanel,
  renderRestoreTransferDialog,
  downloadFullBackup,
  openBackupPicker,
  uploadFullBackup,
  WS_BACKUP_TRANSFER,
} from "../custom_components/extended_openai_conversation_responses/frontend/backup-transfer-ui.js";

const makePanel = (handler) => ({
  _selectedAgent: () => ({entry_id: "entry-1", subentry_id: "agent-1"}),
  _hass: {callWS: handler},
});

assert.deepEqual([...base64ToBytes(bytesToBase64(new Uint8Array([0, 1, 127, 128, 255])))], [0, 1, 127, 128, 255]);

for (const failDownload of [false, true]) {
  const firstAgent = {entry_id:"entry-A", subentry_id:"agent-A"};
  let selected = firstAgent;
  const requests = [];
  const panel = {_selectedAgent:() => selected, _hass:{async callWS(message) {
    requests.push(message);
    assert.equal(message.entry_id, "entry-A");
    assert.equal(message.subentry_id, "agent-A", "chunks and cleanup retain the export's owner after switching agents");
    if (message.action === "export_start") return {session_id:"owned-export", size:2, chunk_count:2, crc32:crc32(Uint8Array.of(0, 1))};
    if (message.action === "export_chunk") {
      const index = message.data.index;
      if (index === 0) {
        selected = {entry_id:"entry-B", subentry_id:"agent-B"};
        firstAgent.subentry_id = "mutated-agent-A";
      }
      if (failDownload && index === 1) throw new Error("second chunk failed");
      return {session_id:"owned-export", index, offset:index, bytes:1, data:bytesToBase64([index])};
    }
    if (message.action === "export_cancel") return {cancelled:true};
    throw new Error(`Unexpected ${message.action}`);
  }}};
  let saved = false;
  const download = downloadFullBackup(panel, async () => { saved = true; });
  if (failDownload) await assert.rejects(download, /second chunk failed/);
  else await download;
  assert.equal(saved, !failDownload);
  assert.equal(requests.at(-1).action, "export_cancel");
  assert.equal(requests.at(-1).subentry_id, "agent-A");
}

{
  const source = new Uint8Array([1, 2, 3, 4, 5]);
  const calls = [];
  let saved = null;
  const panel = makePanel(async (message) => {
    calls.push(message);
    assert.equal(message.type, WS_BACKUP_TRANSFER);
    if (message.action === "export_start") {
      return {session_id: "export-1", size: source.length, chunk_count: 2, content_type: "application/zip", filename: "agent.zip", crc32:crc32(source)};
    }
    if (message.action === "export_chunk") {
      const start = message.data.index === 0 ? 0 : 3;
      const bytes = source.slice(start, message.data.index === 0 ? 3 : 5);
      return {
        session_id: "export-1",
        index: message.data.index,
        offset: start,
        bytes: bytes.length,
        data: bytesToBase64(bytes),
      };
    }
    if (message.action === "export_cancel") return {cancelled: true};
    throw new Error(`Unexpected action ${message.action}`);
  });

  const manifest = await downloadFullBackup(panel, async (blob, filename) => {
    saved = {bytes: new Uint8Array(await blob.arrayBuffer()), filename};
  });

  assert.equal(manifest.filename, "agent.zip");
  assert.deepEqual([...saved.bytes], [...source]);
  assert.equal(saved.filename, "agent.zip");
  assert.deepEqual(calls.map((item) => item.action), ["export_start", "export_chunk", "export_chunk", "export_cancel"]);
}

{
  const calls = [];
  const panel = makePanel(async (message) => {
    calls.push(message.action);
    if (message.action === "export_start") return {session_id: "bad", size: 4, chunk_count: 1, crc32:0};
    if (message.action === "export_chunk") return {session_id: "bad", index: 0, offset: 1, bytes: 4, data: bytesToBase64(new Uint8Array([1, 2, 3, 4]))};
    if (message.action === "export_cancel") return {cancelled: true};
    throw new Error("unexpected action");
  });

  await assert.rejects(() => downloadFullBackup(panel, async () => {}), /out-of-order/);
  assert.deepEqual(calls, ["export_start", "export_chunk", "export_cancel"]);
}

{
  const calls = [];
  const panel = makePanel(async ({action}) => {
    calls.push(action);
    if (action === "export_start") return {session_id:"bad-crc", size:2, chunk_count:1, crc32:crc32(Uint8Array.of(1, 2))};
    if (action === "export_chunk") return {session_id:"bad-crc", index:0, offset:0, bytes:2, data:bytesToBase64([1, 3])};
    return {cancelled:true};
  });
  await assert.rejects(() => downloadFullBackup(panel, () => assert.fail("Corrupt data must not be saved")), /checksum does not match/);
  assert.deepEqual(calls, ["export_start", "export_chunk", "export_cancel"]);
}

{
  const source = new Uint8Array([9, 8, 7, 6, 5]);
  const file = new Blob([source], {type: "application/json"});
  Object.defineProperty(file, "name", {value: "legacy.json"});
  const received = [];
  const calls = [];
  let inspectionAttempts = 0;
  const panel = makePanel(async (message) => {
    calls.push(message.action);
    if (message.action === "import_start") {
      assert.equal(message.data.filename, "legacy.json");
      assert.equal(message.data.size, source.length);
      return {session_id: "import-1", chunk_size: 2, chunk_count: 3};
    }
    if (message.action === "import_chunk") {
      const bytes = base64ToBytes(message.data.data);
      received.push(...bytes);
      return {
        session_id: "import-1",
        next_index: message.data.index + 1,
        received: received.length,
      };
    }
    if (message.action === "import_inspect") {
      assert.equal(message.data.session_id, "import-1");
      if (inspectionAttempts++ === 0) {
        throw Object.assign(new Error("Backup inspection is still running"), {code: "inspection_pending"});
      }
      return {
        valid: true,
        title: "Agent",
        summary: {created_at: "2026-09-07T00:00:00+00:00", integration_version: "4.6.0"},
      };
    }
    throw new Error(`Unexpected action ${message.action}`);
  });

  const result = await uploadFullBackup(panel, file);
  assert.equal(result.session_id, "import-1");
  assert.equal(result.title, "Agent");
  assert.deepEqual(received, [...source]);
  assert.deepEqual(calls, ["import_start", "import_chunk", "import_chunk", "import_chunk", "import_inspect", "import_inspect"]);
}

{
  let selectedAgent = "agent-before-switch";
  const requests = [];
  const panel = {
    _selectedAgent: () => ({entry_id:"entry-1", subentry_id:selectedAgent}),
    _hass: {async callWS(message) {
      requests.push(message);
      if (message.action === "import_start") {
        selectedAgent = "agent-after-switch";
        return {session_id:"pinned-agent-upload", chunk_size:1, chunk_count:1};
      }
      if (message.action === "import_chunk") return {session_id:message.data.session_id, next_index:1, received:1};
      if (message.action === "import_inspect") return {valid:true, title:"Agent", preview:{}};
      if (message.action === "import_cancel") return {cancelled:true};
      throw new Error(`Unexpected ${message.action}`);
    }},
  };
  const file = new Blob(["x"]);
  await uploadFullBackup(panel, file);
  assert.deepEqual(requests.map(request => request.subentry_id), [
    "agent-before-switch", "agent-before-switch", "agent-before-switch",
  ], "every upload request stays scoped to the agent selected when the upload began");
}

{
  let resolveCleanup;
  const calls = [];
  const panel = makePanel((message) => {
    calls.push(message);
    return new Promise((resolve) => { resolveCleanup = resolve; });
  });
  panel._backupTransferSession = {session_id:"old-import", owner:{entry_id:"entry-1", subentry_id:"agent-1"}};
  let clicked = false;
  const input = {
    value: "stale",
    click() { clicked = true; },
  };

  openBackupPicker(panel, input);

  assert.equal(clicked, true);
  assert.equal(input.value, "");
  assert.equal(panel._backupTransferSession, null);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].action, "import_cancel");
  assert.equal(calls[0].data.session_id, "old-import");
  resolveCleanup({cancelled: true});
  await Promise.resolve();
}

{
  const markup = renderBackupTransferPanel();
  assert.doesNotMatch(markup, /id="create-backup"/);
  assert.doesNotMatch(markup, /id="restore-backup"/);
  assert.match(markup, /id="create-backup-transfer"/);
  assert.match(markup, /id="restore-backup-transfer"/);
  assert.match(markup, /application\/zip/);

  const dialog = renderRestoreTransferDialog();
  assert.match(dialog, /restore-transfer-cancel/);
  assert.match(dialog, /restore-transfer-apply/);
  assert.match(dialog, /restore-transfer-user-mappings/);
  assert.match(dialog, /Map Home Assistant users/);
  assert.doesNotMatch(dialog, /id="restore-apply"/);
}

{
  const editorSource = await readFile(
    new URL("../custom_components/extended_openai_conversation_responses/frontend/agent-config-editor-base.js", import.meta.url),
    "utf8",
  );
  assert.doesNotMatch(editorSource, /#create-backup"|#restore-backup"|#backup-file"|#restore-apply"/);
  assert.match(editorSource, /renderBackup = null/);
  assert.doesNotMatch(editorSource, /backup-transfer-ui\.js/);
  const panelSource = await readFile(
    new URL("../custom_components/extended_openai_conversation_responses/frontend/management-panel.js", import.meta.url),
    "utf8",
  );
  assert.match(panelSource, /getRouteFeature\(view\)\?\.renderRetentionSettings\(this\)/);
  assert.doesNotMatch(panelSource, /renderBackup: specialized\?\.renderBackupTransferPanel/);
  assert.match(panelSource, /getRouteFeature\("usage-maintenance\/backup-restore"\)\?\.renderRestoreTransferDialog/);
}
