import assert from "node:assert/strict";
import test from "node:test";

const frontend = new URL(
  "../custom_components/extended_openai_conversation_responses/frontend/",
  import.meta.url,
);

const {renderRequestRules} = await import(new URL("request-rules-ui.js", frontend));
const {ensureGuideModule, renderGuide} = await import(new URL("guide-page.js", frontend));
await ensureGuideModule();
const panel = {_e:(value) => String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll("'", "&#39;"), _empty:String};

test("Request Rules UI exposes revision-safe move controls", async () => {
  const markup = renderRequestRules({...panel, _result:{rules:[{id:"one",name:"One",enabled:true,phrases:["one"],action_type:"local_action",action:{},match_type:"equals"}]}});

  assert.match(markup, /class=\"secondary rule-move\"/);
  assert.match(markup, /data-direction=\"up\" disabled/);
  assert.match(markup, /data-direction=\"down\" disabled/);
});

test("Request Rules links to its Guide topic instead of repeating routing help", async () => {
  const source = renderRequestRules(panel);

  assert.match(source, /data-guide-topic="request-rules">Learn how routing works/);
  assert.doesNotMatch(source, /rule-routing-help|<summary>Learn how routing works<\/summary>/);
});

test("Guide explains current Request Rules matching and AI handoff", async () => {
  const source = renderGuide(panel).split('id="guide-request-rules"')[1].split("</details>")[0];

  for (const label of [
    "Run actions locally", "Send request to AI", "Change AI settings for this conversation",
    "Sentence pattern", "Reset AI settings to defaults", "Preview match",
  ]) assert.ok(source.includes(label), `Guide should use the current label: ${label}`);
  assert.match(source, /features\/request-rules\/#ai-routing/);
  assert.doesNotMatch(source, /Fuzzy matching/i);
  assert.doesNotMatch(source, /Home Assistant sentence patterns|Hassil sentence format/i);
});
