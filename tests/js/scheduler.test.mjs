// Run: node --test tests/js/
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  addToOutbox,
  catchUpBudgetMs,
  catchUpProgress,
  needsDeepScan,
  pickBackupGroup,
  pickNextGroup,
  postedAfter,
  PROFILE_CHECK_GAP_MS,
  profileCheckAllowed,
  rememberPosts,
  queueFromNotifications,
  nextGroupIndex,
  PAUSE_MAX_SEC,
  PAUSE_MIN_SEC,
  randomPauseSec,
} from "../../extension/lib/scheduler.js";
import "../../extension/content/page_state.js"; // classic script: fills globalThis.FLM

test("pause stays within 30..40 seconds", () => {
  assert.equal(randomPauseSec(() => 0), PAUSE_MIN_SEC);
  assert.equal(randomPauseSec(() => 0.9999999), PAUSE_MAX_SEC);
  assert.equal(randomPauseSec(() => 1), PAUSE_MAX_SEC); // defensive
  for (let i = 0; i < 1000; i += 1) {
    const sec = randomPauseSec();
    assert.ok(Number.isInteger(sec) && sec >= 30 && sec <= 40, String(sec));
  }
});

test("groups are visited round-robin", () => {
  assert.equal(nextGroupIndex(3, -1), 0);
  assert.equal(nextGroupIndex(3, undefined), 0);
  assert.equal(nextGroupIndex(3, 0), 1);
  assert.equal(nextGroupIndex(3, 2), 0);
  assert.equal(nextGroupIndex(2, 5), 0); // list got shorter
  assert.equal(nextGroupIndex(0, 0), -1);
});

test("outbox removes duplicates and keeps the newest posts", () => {
  const p = (n) => ({ post_url: `u${n}`, text: `t${n}` });
  assert.deepEqual(addToOutbox([], [p(1), p(2)]), [p(1), p(2)]);
  assert.deepEqual(addToOutbox([p(1), p(2)], [p(1)]).map((x) => x.post_url), ["u2", "u1"]);
  assert.deepEqual(addToOutbox([p(1), p(2)], [p(3)], 2).map((x) => x.post_url), ["u2", "u3"]);
  assert.deepEqual(addToOutbox(undefined, undefined), []);
});

test("page classification", () => {
  const { classifyPage } = globalThis.FLM;
  assert.equal(classifyPage({ path: "/groups/123/" }), "ok");
  assert.equal(classifyPage({ path: "/checkpoint/828281030927956/" }), "checkpoint");
  assert.equal(classifyPage({ path: "/groups/1/", hasCaptcha: true }), "checkpoint");
  assert.equal(classifyPage({ path: "/login/?next=x" }), "login_required");
  assert.equal(classifyPage({ path: "/groups/1/", hasPasswordField: true }), "login_required");
  assert.equal(classifyPage({}), "ok");
});

test("deep scan after a break of more than 3 hours", () => {
  const now = Date.UTC(2026, 10, 25, 9, 0);
  assert.equal(needsDeepScan(undefined, now), true);
  assert.equal(needsDeepScan(now - 60 * 60 * 1000, now), false);
  assert.equal(needsDeepScan(now - 10 * 60 * 60 * 1000, now), true);
  const visits = { a: now - 1000, b: now - 10 * 60 * 60 * 1000 };
  assert.deepEqual(catchUpProgress(["a", "b", "c"], visits, now), { done: 1, total: 3 });
  assert.deepEqual(catchUpProgress([], undefined, now), { done: 0, total: 0 });
});

test("backup round: never visited first, then the oldest after an hour, failed ones wait", () => {
  const now = Date.UTC(2026, 10, 25, 12, 0);
  const hour = 60 * 60 * 1000;
  assert.equal(pickBackupGroup(["a", "b"], {}, now), "a");
  assert.equal(pickBackupGroup(["a", "b"], { a: now }, now), "b");
  assert.equal(pickBackupGroup(["a", "b"], { a: now, b: now - 5000 }, now), null);
  assert.equal(pickBackupGroup(["a", "b"], { a: now - 2 * hour, b: now - 3 * hour }, now), "b");
  assert.equal(pickBackupGroup(["a"], {}, now, hour, { a: now + 1000 }), null);
});

test("notifications queue only watched groups, once per key", () => {
  const items = [{ key: "n:1", groupId: "a" }, { key: "n:2", groupId: "x" }, { key: "n:3", groupId: "a" }];
  const first = queueFromNotifications(items, ["a", "b"], [], []);
  assert.deepEqual(first, { queue: ["a"], seen: ["n:1", "n:2", "n:3"] });
  const again = queueFromNotifications(items, ["a", "b"], [], first.seen);
  assert.deepEqual(again.queue, []);
  const capped = queueFromNotifications([{ key: "n:9", groupId: "b" }], ["b"], [], ["k1", "k2"], 2);
  assert.deepEqual(capped.seen, ["k2", "n:9"]);
});

test("freshly notified groups go to the front of the queue", () => {
  const result = queueFromNotifications([{ key: "n", groupId: "c" }], ["a", "b", "c"], ["a", "b"], []);
  assert.deepEqual(result.queue, ["c", "a", "b"]);
  const again = queueFromNotifications([{ key: "m", groupId: "b" }], ["a", "b", "c"], ["c", "a", "b"], []);
  assert.deepEqual(again.queue, ["b", "c", "a"]);
});

test("a group saved by its name is matched through the alias", () => {
  const items = [{ key: "k", groupId: "123456789" }];
  const result = queueFromNotifications(items, ["firestoppersuk"], [], [], 500, { 123456789: "firestoppersuk" });
  assert.deepEqual(result.queue, ["firestoppersuk"]);
});

test("catch-up first, then the overdue groups", () => {
  const now = Date.UTC(2026, 10, 25, 12, 0);
  const visits = { a: now - 200_000, b: now - 10_000, old: now - 5 * 60 * 60 * 1000 };
  assert.equal(pickNextGroup(["a", "new1", "b"], visits, now, 150_000), "new1"); // never visited
  assert.equal(pickNextGroup(["a", "old", "b"], visits, now, 150_000), "old"); // after a 5 h break
  assert.equal(pickNextGroup(["a", "b"], visits, now, 150_000), "a"); // overdue
  assert.equal(pickNextGroup(["b"], visits, now, 150_000), null); // all fresh
  assert.equal(pickNextGroup(["a"], visits, now, 150_000, { a: now + 1 }), null); // failed: wait
});

test("catch-up budget: 10 minutes shared by the groups, 20-90 s each", () => {
  assert.equal(catchUpBudgetMs(12), 50_000);
  assert.equal(catchUpBudgetMs(10), 60_000);
  assert.equal(catchUpBudgetMs(3), 90_000); // capped
  assert.equal(catchUpBudgetMs(60), 20_000); // floor
});

test("remembered post links: no duplicates, newest last, capped, fallback links skipped", () => {
  const p = (n, linkFound = true) => ({ post_url: `u${n}`, link_found: linkFound });
  assert.deepEqual(rememberPosts([], [p(1), p(2)]), ["u1", "u2"]);
  assert.deepEqual(rememberPosts(["u1", "u2"], [p(1)]), ["u2", "u1"]);
  assert.deepEqual(rememberPosts(["u1", "u2"], [p(3)], 2), ["u2", "u3"]);
  assert.deepEqual(rememberPosts([], [p(4, false)]), []);
});

test("a post cut by 'See more' is not remembered: the next visit reads it again", () => {
  const cut = { post_url: "u1", link_found: true, text_truncated: true };
  assert.deepEqual(rememberPosts([], [cut, { post_url: "u2", link_found: true }]), ["u2"]);
  assert.deepEqual(rememberPosts(["u1"], [cut]), []); // remembered before, cut now: read again
});

test("profile check before overdue groups: at most once a minute", () => {
  const now = Date.UTC(2026, 11, 5, 12, 0);
  assert.equal(profileCheckAllowed(undefined, now), true); // never done
  assert.equal(profileCheckAllowed(null, now), true);
  assert.equal(profileCheckAllowed(now - 30_000, now), false);
  assert.equal(profileCheckAllowed(now - PROFILE_CHECK_GAP_MS, now), true);
});

test("posted_after: the previous regular check of the group, when Facebook hides the time", () => {
  const now = Date.UTC(2026, 11, 1, 17, 52);
  const last = now - 7 * 60 * 1000;
  assert.equal(postedAfter(last, 5, now), new Date(last).toISOString());
  assert.equal(postedAfter(undefined, 5, now), null); // never visited
  assert.equal(postedAfter(last, 0, now), null); // nothing known yet: an "unseen" post may be old
  assert.equal(postedAfter(now - 10 * 60 * 60 * 1000, 5, now), null); // after a break
});
