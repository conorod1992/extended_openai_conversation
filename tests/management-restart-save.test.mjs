import assert from "node:assert/strict";
import test from "node:test";
import {fixture, edit, flushUntil, retire, saveConfiguration} from "./management-ownership-harness.mjs";

for (const conflicts of [false, true]) {
  test(`a rejected revision refreshes on explicit action and reviews conflicting values, conflicts=${conflicts}`, async () => {
    const {state, create, agentA} = fixture(), panel = create();
    const latest = state.records.get(agentA);
    latest.revision = "r1";
    latest.server_epoch = "new-process";
    Object.assign(latest.config, {chat_model:"gpt-5-mini", api_mode:"responses", max_tokens:200});
    if (conflicts) latest.config.prompt = "New saved prompt";
    edit(panel, "prompt", "My draft");
    const write = state.holdWrite("conflict"), saving = saveConfiguration(panel);
    await flushUntil(() => write.entered);
    write.release.resolve();
    await saving;
    assert.equal(state.writes.length, 1);
    assert.equal(panel._configDataStale, true);
    assert.equal(panel._draft.prompt, "My draft");
    await saveConfiguration(panel);
    assert.equal(state.writes.length, 1, "refresh is a read-only action");
    assert.equal(panel._draft.prompt, "My draft");
    assert.equal(panel._draft.max_tokens, 200);
    assert.equal(panel._configData.revision, "r1");
    let reviews = 0;
    panel._confirm = async title => {
      assert.equal(title, "Save over newer settings?");
      return ++reviews > 1;
    };
    if (conflicts) {
      await saveConfiguration(panel);
      assert.equal(state.writes.length, 1, "declining review is inert");
    }
    await saveConfiguration(panel);
    assert.equal(reviews, conflicts ? 2 : 0);
    assert.deepEqual(state.writes.map(request => request.revision), ["r0", "r1"]);
    assert.equal(state.snapshot(agentA).config.prompt, "My draft");
    retire(panel);
  });
}
