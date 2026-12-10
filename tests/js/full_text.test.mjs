// Run: node --test tests/js/
import assert from "node:assert/strict";
import { test } from "node:test";

import { fullTextFailureMessage, fullTextOutcome, sampleLine } from "../../extension/lib/full_text.js";

const CUT = "Fire door projects\nPaul from H and H Maintenance here.\nMy Client needs some fire doors works to be quoted for..…";

test("sample: the longest line of the cut text, without the cut mark", () => {
  assert.equal(sampleLine(CUT), "My Client needs some fire doors works to be quoted for..");
  assert.equal(sampleLine("short\n" + "x".repeat(100)), "x".repeat(60));
  assert.equal(sampleLine(""), "");
});

test("outcome: a longer text is the full text, otherwise a reason in plain words", () => {
  const full = `${CUT}\nProjects across London`;
  assert.deepEqual(fullTextOutcome(CUT, { status: "ok", text: full, truncated: false }), {
    ok: true, text: full, truncated: false,
  });
  const stuck = fullTextOutcome(CUT, { status: "ok", text: CUT, truncated: true, button: { label: "See more", inText: false } });
  assert.equal(stuck.ok, false);
  assert.match(stuck.reason, /«See more» є \(поза блоком тексту поста\)/);
  assert.match(fullTextOutcome(CUT, { status: "ok", text: CUT, truncated: false }).reason, /не довший/);
  assert.match(fullTextOutcome(CUT, { status: "login_required" }).reason, /увійти/);
  assert.match(fullTextOutcome(CUT, { status: "not_found", reason: "немає тексту" }).reason, /немає тексту/);
  assert.match(fullTextOutcome(CUT, null).reason, /не вдалося прочитати/);
});

test("alert: group id, post link, reason, what to do; never over 500 chars", () => {
  const url = "https://www.facebook.com/groups/565494965411962/posts/1555240363104079/";
  const message = fullTextFailureMessage("565494965411962", url, "кнопка не спрацювала", 2);
  assert.match(message, /^Група 565494965411962: не вдалося прочитати повний текст поста \(2 спроби\)/);
  assert.ok(message.includes(url) && message.includes("Причина: кнопка не спрацювала.") && message.includes("Що робити"));
  assert.ok(fullTextFailureMessage("1", url, "x".repeat(600), 2).length <= 500);
});
