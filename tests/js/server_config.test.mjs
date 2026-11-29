// Run: node --test tests/js/
import assert from "node:assert/strict";
import { test } from "node:test";

import { mergeServerConfig, shouldAutostart } from "../../extension/lib/server_config.js";

const saved = { token: "old", port: 8765, groupIds: ["a"] };

test("server file sets token, port and groups", () => {
  const merged = mergeServerConfig(saved, {
    token: " new-token ",
    port: 9000,
    groups: ["https://www.facebook.com/groups/123/", "facebook.com/groups/x.y", "not a link", "https://www.facebook.com/groups/123/?ref=1"],
  });
  assert.deepEqual(merged, { token: "new-token", port: 9000, groupIds: ["123", "x.y"] });
});

test("empty or broken values keep the saved settings", () => {
  assert.deepEqual(mergeServerConfig(saved, { token: "", port: "abc", groups: [] }), saved);
  assert.deepEqual(mergeServerConfig(saved, null), saved);
  assert.deepEqual(mergeServerConfig(saved, { port: 80 }), saved);
});

test("autostart only when not stopped by the user or by a checkpoint", () => {
  const idle = { running: false, stoppedByUser: false, alert: null };
  assert.equal(shouldAutostart({ autostart: true }, idle), true);
  assert.equal(shouldAutostart({ autostart: false }, idle), false);
  assert.equal(shouldAutostart({ autostart: true }, { ...idle, running: true }), false);
  assert.equal(shouldAutostart({ autostart: true }, { ...idle, stoppedByUser: true }), false);
  assert.equal(shouldAutostart({ autostart: true }, { ...idle, alert: { kind: "checkpoint" } }), false);
});
