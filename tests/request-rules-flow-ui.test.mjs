import assert from "node:assert/strict";
import test from "node:test";

import {
  applySentencePatternHelper,
  commonCapturedSlotNames,
  requestRulesDialog,
} from "../custom_components/extended_openai_conversation_responses/frontend/request-rules-ui-impl.js";

test("Request Rule dialog exposes three behaviours and local continuation", () => {
  const html = requestRulesDialog();
  assert.match(html, /Run actions locally/);
  assert.match(html, /Send request to AI/);
  assert.match(html, /Change AI settings for this conversation/);
  assert.match(html, /id="rule-local-continue-to-ai"/);
  assert.doesNotMatch(html, /id="rule-continue-to-ai"/);
});

test("AI input offers original or common required captures", () => {
  const html = requestRulesDialog();
  assert.match(html, /id="rule-ai-input-mode"/);
  assert.match(html, /<option value="original">Original request<\/option>/);
  assert.match(html, /<option value="capture">Send only a captured value<\/option>/);
  assert.match(html, /<option value="custom">Send a custom request<\/option>/);
  assert.deepEqual(commonCapturedSlotNames("deep think {question}\nthink carefully {question}"), ["question"]);
  assert.deepEqual(commonCapturedSlotNames("deep think {question}\nthink carefully"), []);
  assert.deepEqual(commonCapturedSlotNames("deep think [{question}]"), []);
  assert.deepEqual(commonCapturedSlotNames("deep think (about {question}|carefully)"), []);
  assert.deepEqual(commonCapturedSlotNames("deep think (about {question}|on {question})"), ["question"]);
  assert.deepEqual(commonCapturedSlotNames("deep think {question=why|how}"), ["question"]);
});

test("sentence-pattern helper controls are present after the match selector", () => {
  const html = requestRulesDialog();
  for (const helper of ["optional", "choice", "variable", "range"]) {
    assert.match(html, new RegExp(`data-pattern-helper="${helper}"`));
  }
  assert.ok(html.indexOf('id="rule-match"') < html.indexOf('id="sentence-pattern-builder"'));
});

test("sentence-pattern helpers insert editable raw syntax", () => {
  assert.deepEqual(applySentencePatternHelper("turn light on", 5, 10, "optional"), {
    value: "turn [light] on",
    selectionStart: 6,
    selectionEnd: 11,
  });
  assert.deepEqual(applySentencePatternHelper("set ", 4, 4, "variable"), {
    value: "set {name}",
    selectionStart: 5,
    selectionEnd: 9,
  });
  assert.deepEqual(applySentencePatternHelper("set ", 4, 4, "range"), {
    value: "set {level=0..100}",
    selectionStart: 5,
    selectionEnd: 10,
  });
  assert.equal(applySentencePatternHelper("", 0, 0, "choice").value, "(one|two)");
});

test("sentence-pattern helper rejects unknown helper types", () => {
  assert.throws(() => applySentencePatternHelper("", 0, 0, "unknown"), /Unknown sentence-pattern helper/);
});
