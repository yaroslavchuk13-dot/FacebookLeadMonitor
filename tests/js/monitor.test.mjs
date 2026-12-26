// Run: node --test tests/js/
// Runs the background monitor against a fake chrome.* API and a fake server (fetch).
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

// --- fake chrome API -------------------------------------------------------------------

const fake = {
  store: {},
  alarms: new Map(),
  tabs: new Map(),
  nextTabId: 1,
  navigations: [], // URLs opened in the monitor tab
  pageResult: null, // what the content script "returns" for the next parse
  badge: "",
  updatedListeners: new Set(),
  requests: [], // { path, body }
  serverUp: true,
};

globalThis.chrome = {
  storage: {
    local: {
      get: async (key) => ({ [key]: structuredClone(fake.store[key]) }),
      set: async (items) => Object.assign(fake.store, structuredClone(items)),
    },
  },
  alarms: {
    create: async (name, info) => fake.alarms.set(name, info),
    clear: async (name) => fake.alarms.delete(name),
    get: async (name) => fake.alarms.get(name),
  },
  tabs: {
    get: async (id) => {
      if (!fake.tabs.has(id)) throw new Error("No tab with id");
      return fake.tabs.get(id);
    },
    create: async ({ url }) => {
      const tab = { id: fake.nextTabId++, url };
      fake.tabs.set(tab.id, tab);
      return tab;
    },
    update: async (id, { url }) => {
      const tab = fake.tabs.get(id);
      tab.url = url;
      fake.navigations.push(url);
      if (fake.sendsComplete) {
        setTimeout(() => {
          for (const listener of fake.updatedListeners) listener(id, { status: "complete" }, tab);
        }, 0);
      }
      return tab;
    },
    onUpdated: {
      addListener: (fn) => fake.updatedListeners.add(fn),
      removeListener: (fn) => fake.updatedListeners.delete(fn),
    },
  },
  scripting: {
    executeScript: async ({ func, args }) => {
      if (!func) return [];
      if (func.name === "pageReady") return [{ result: fake.pageReady }]; // "is the page usable?" probe
      fake.scriptArgs.push(args ?? []);
      const page = typeof fake.pageResult === "function" ? fake.pageResult() : fake.pageResult;
      return [{ result: structuredClone(page) }];
    },
  },
  action: {
    setBadgeText: async ({ text }) => {
      fake.badge = text;
    },
    setBadgeBackgroundColor: async () => {},
  },
};

globalThis.fetch = async (url, init) => {
  if (!fake.serverUp) throw new TypeError("Failed to fetch");
  const path = new URL(url).pathname;
  if (path === "/api/control") {
    const control = { paused: fake.paused, profile_check: fake.profileCheck };
    return { ok: true, status: 200, json: async () => control };
  }
  const body = JSON.parse(init.body);
  fake.requests.push({ path, body });
  if (path === "/api/profile_result") fake.profileCheck = null; // the server closes the check
  // full_text: the server asks once for the full text of these cut posts
  const fullText = fake.fullText ?? [];
  if (path === "/api/posts") fake.fullText = [];
  const json = path === "/api/posts" ? { accepted: body.posts.length, rejected: 0, full_text: fullText } : { ok: true };
  return { ok: true, status: 200, json: async () => json };
};

const {
  ALARM_NAME,
  resumeIfRunning,
  runTick,
  startMonitor,
  stopByUser,
  stopMonitor,
  timing,
  watchdog,
  WATCHDOG_ALARM,
} = await import(
  "../../extension/background/monitor.js"
);
// Notifications are switched off by default in these tests (see the notifications tests below).
Object.assign(timing, {
  renderWaitMinMs: 0,
  renderWaitMaxMs: 0,
  emptyFeedRetryMs: 0,
  hiccupRetryMs: 0,
  profileRetryMs: 0,
  queueGapMinMs: 0,
  queueGapMaxMs: 0,
  stepGapMinMs: 1000, // not slept: singleStep stops the loop after one step
  stepGapMaxMs: 1000,
  singleStep: true,
  notificationsIntervalMs: Number.POSITIVE_INFINITY,
});

// --- helpers ---------------------------------------------------------------------------

const SETTINGS = { token: "t", port: 8765, groupIds: ["aaa", "bbb"] };
const post = (n) => ({
  group_id: "aaa",
  post_url: `https://www.facebook.com/groups/aaa/posts/${n}/`,
  text: `post ${n}`,
});
const okPage = (...posts) => ({ status: "ok", posts, skipped: 0 });
const monitor = () => fake.store.monitor;
const postRequests = () => fake.requests.filter((r) => r.path === "/api/posts");
const alertRequests = () => fake.requests.filter((r) => r.path === "/api/alert");

beforeEach(() => {
  Object.assign(fake, {
    store: { settings: structuredClone(SETTINGS), monitor: { running: true } },
    alarms: new Map(),
    tabs: new Map(),
    nextTabId: 1,
    navigations: [],
    pageResult: okPage(),
    badge: "",
    requests: [],
    serverUp: true,
    paused: false,
    profileCheck: null,
    scriptArgs: [],
    sendsComplete: true,
    pageReady: true,
    fullText: [],
  });
  Object.assign(timing, { pageLoadTimeoutMs: 45000, readyPollMs: 1000 });
});

// --- tests -----------------------------------------------------------------------------

test("start requires token and groups", async () => {
  fake.store.settings = { token: "", port: 8765, groupIds: ["aaa"] };
  assert.equal((await startMonitor()).ok, false);
  fake.store.settings = { token: "t", port: 8765, groupIds: [] };
  assert.equal((await startMonitor()).ok, false);
});

test("a tick visits the group, sends posts and schedules the next visit", async () => {
  fake.pageResult = okPage(post(1), post(2));
  await runTick();

  assert.deepEqual(fake.navigations, [
    "https://www.facebook.com/groups/aaa/?sorting_setting=CHRONOLOGICAL",
  ]);
  assert.equal(postRequests().length, 1);
  assert.equal(postRequests()[0].body.posts.length, 2);
  assert.equal(monitor().postsSent, 2);
  assert.equal(monitor().lastRun.status, "ok");

  const alarm = fake.alarms.get(ALARM_NAME);
  assert.equal(alarm.delayInMinutes, 1); // safety net if the worker dies mid-loop
  assert.ok(monitor().nextRunAt > Date.now());
});

test("continuous round: groups one after another, the same tab is reused", async () => {
  await runTick();
  await runTick();
  await runTick(); // all fresh -> the loop does not idle: the oldest one again
  assert.deepEqual(fake.navigations.map((u) => new URL(u).pathname), ["/groups/aaa/", "/groups/bbb/", "/groups/aaa/"]);
  assert.equal(fake.tabs.size, 1);
});

test("right after a profile check, an overdue group goes before the next one", async () => {
  const now = Date.now();
  fake.store.monitor.groupLastVisit = { aaa: now - 10_000, bbb: now - 200_000 };
  fake.store.monitor.lastProfileCheckAt = now - 20_000; // one was done 20 s ago
  fake.profileCheck = { id: 3, profile_url: "https://www.facebook.com/profile.php?id=42" };
  fake.pageResult = okPage(post(1));
  await runTick();
  assert.equal(new URL(fake.navigations[0]).pathname, "/groups/bbb/");
});

test("many groups, always some overdue: a profile check is not starved (once a minute)", async () => {
  const now = Date.now();
  fake.store.settings.groupIds = ["g1", "g2", "g3", "g4", "g5", "g6", "g7", "g8", "g9", "g10", "g11", "g12"];
  fake.store.monitor.groupLastVisit = Object.fromEntries(
    fake.store.settings.groupIds.map((id) => [id, now - 200_000]), // every group is overdue
  );
  fake.profileCheck = { id: 4, profile_url: "https://www.facebook.com/profile.php?id=42" };
  fake.pageResult = { status: "ok", profile: { status: "ok", friends: 300 } };
  await runTick();
  assert.deepEqual(fake.navigations, ["https://www.facebook.com/profile.php?id=42"]);
  assert.equal(fake.requests.find((r) => r.path === "/api/profile_result").body.check_id, 4);
  assert.ok(monitor().lastProfileCheckAt >= now);

  // The next check waits a minute: the overdue groups go first meanwhile.
  fake.profileCheck = { id: 5, profile_url: "https://www.facebook.com/profile.php?id=43" };
  fake.pageResult = okPage();
  await runTick();
  assert.equal(new URL(fake.navigations[1]).pathname, "/groups/g1/");
});

test("a closed monitor tab is reopened", async () => {
  await runTick();
  fake.tabs.clear(); // user closed the tab
  await runTick();
  assert.equal(fake.tabs.size, 1);
  assert.equal(monitor().lastRun.status, "ok");
});

test("a heavy page that never reports 'complete' is read once its feed is there", async () => {
  fake.sendsComplete = false; // videos / big images keep loading
  Object.assign(timing, { readyPollMs: 5, pageLoadTimeoutMs: 5000 });
  fake.pageResult = okPage(post(1));
  const started = Date.now();
  await runTick();
  assert.ok(Date.now() - started < 1000, "does not wait for the timeout");
  assert.equal(monitor().lastRun.status, "ok");
  assert.equal(postRequests()[0].body.posts.length, 1);
});

test("a page that never becomes usable fails at the timeout", async () => {
  fake.sendsComplete = false;
  fake.pageReady = false;
  Object.assign(timing, { readyPollMs: 5, pageLoadTimeoutMs: 30 });
  await runTick();
  assert.equal(monitor().lastRun.status, "error");
  assert.match(monitor().lastRun.error, /не завантажилась/);
  assert.equal(monitor().running, true);
});

test("an empty read (tab reloaded mid-parse) is retried instead of crashing", async () => {
  const pages = [null, okPage(post(1))];
  fake.pageResult = () => pages.shift() ?? okPage(post(1));
  await runTick();
  assert.equal(monitor().lastRun.status, "ok");
  assert.equal(postRequests()[0].body.posts.length, 1);
});

test("two empty reads in a row give a clear error, the loop goes on", async () => {
  fake.pageResult = null;
  await runTick();
  assert.equal(monitor().lastRun.status, "error");
  assert.match(monitor().lastRun.error, /не вдалося прочитати/);
  assert.doesNotMatch(monitor().lastRun.error, /Cannot read properties/);
  assert.equal(monitor().running, true);
});

test("Facebook showed another page once: the group is opened again at once, no alert", async () => {
  const pages = [{ status: "not_group", posts: [], pageUrl: "https://www.facebook.com/" }, okPage(post(1))];
  fake.pageResult = () => pages.shift() ?? okPage(post(1));
  await runTick();
  assert.equal(fake.navigations.length, 2);
  assert.equal(monitor().lastRun.status, "ok");
  assert.equal(alertRequests().length, 0);
  assert.equal(postRequests()[0].body.posts.length, 1);
});

test("another page twice: the alert says which page Facebook opened", async () => {
  fake.pageResult = { status: "not_group", posts: [], pageUrl: "https://www.facebook.com/home.php" };
  await runTick();
  assert.equal(fake.navigations.length, 2);
  assert.equal(alertRequests().length, 1);
  const message = alertRequests()[0].body.message;
  assert.match(message, /^Група aaa: замість групи Facebook відкрив головну сторінку \(https:\/\/www\.facebook\.com\/home\.php\)\./);
  assert.match(message, /\nПричина: .+\nЩо робити: .+/);
});

test("a group failing 3 times in a row gets a second alert, then stays quiet", async () => {
  fake.store.settings.groupIds = ["aaa"];
  fake.pageResult = { status: "no_feed", posts: [] };
  for (let i = 0; i < 4; i += 1) {
    if (fake.store.monitor.groupRetryAt) fake.store.monitor.groupRetryAt.aaa = Date.now() - 1;
    await runTick();
  }
  assert.equal(monitor().groupFailures.aaa, 4);
  assert.equal(alertRequests().length, 2); // 1st failure and 3rd failure only
  assert.match(alertRequests()[1].body.message, /не відкривається вже 3 рази поспіль \(~20 хв\)/);
});

test("page reloaded mid-read ('Frame was removed'): the group is opened again", async () => {
  let calls = 0;
  fake.pageResult = () => {
    calls += 1;
    if (calls === 1) throw new Error("Frame with ID 0 was removed.");
    return okPage(post(1));
  };
  await runTick();
  assert.equal(fake.navigations.length, 2);
  assert.equal(monitor().lastRun.status, "ok");
  assert.equal(alertRequests().length, 0);
});

test("a timeout is not retried at once (it already took 45 s)", async () => {
  fake.sendsComplete = false;
  fake.pageReady = false;
  Object.assign(timing, { readyPollMs: 5, pageLoadTimeoutMs: 30 });
  await runTick();
  assert.equal(fake.navigations.length, 1);
  assert.equal(alertRequests().length, 1);
});

test("posts wait in the outbox while the server is down", async () => {
  fake.serverUp = false;
  fake.pageResult = okPage(post(1));
  await runTick();
  assert.equal(fake.store.outbox.length, 1);
  assert.equal(monitor().postsSent, 0);
  assert.match(monitor().lastRun.error, /Сервер недоступний/);
  assert.ok(fake.alarms.has(ALARM_NAME), "keeps running");

  fake.serverUp = true;
  fake.pageResult = okPage(post(1), post(2)); // post 1 again: no duplicate
  await runTick();
  assert.equal(postRequests().at(-1).body.posts.length, 2);
  assert.deepEqual(fake.store.outbox, []);
  assert.equal(monitor().postsSent, 2);
});

for (const kind of ["checkpoint", "login_required"]) {
  test(`${kind} stops monitoring and raises an alert`, async () => {
    fake.alarms.set(ALARM_NAME, { delayInMinutes: 1 });
    fake.pageResult = { status: kind, posts: [] };
    await runTick();

    assert.equal(monitor().running, false);
    assert.equal(monitor().alert.kind, kind);
    assert.equal(fake.alarms.has(ALARM_NAME), false);
    assert.equal(fake.badge, "!");
    assert.equal(alertRequests().length, 1);
    assert.equal(alertRequests()[0].body.stopped, true);
    assert.equal(alertRequests()[0].body.kind, kind);
  });
}

test("a broken group alerts once, waits before a retry, and the loop continues", async () => {
  fake.store.settings.groupIds = ["aaa"];
  fake.pageResult = { status: "no_feed", posts: [] };
  await runTick();
  await runTick(); // retry not before 10 min -> idle
  assert.equal(fake.navigations.length, 1);
  assert.equal(alertRequests().length, 1);
  assert.equal(alertRequests()[0].body.kind, "no_feed");
  assert.equal(monitor().running, true);

  fake.store.monitor.groupRetryAt.aaa = Date.now() - 1; // 10 min later
  await runTick(); // broken again, but no repeated alert
  assert.equal(alertRequests().length, 1);

  fake.store.monitor.groupRetryAt.aaa = Date.now() - 1;
  fake.pageResult = okPage(post(1));
  await runTick(); // recovered
  assert.equal(monitor().groupFailures.aaa, undefined);
  assert.equal(fake.navigations.length, 3);
});

test("stop clears the alarm and nothing runs afterwards", async () => {
  fake.alarms.set(ALARM_NAME, { delayInMinutes: 1 });
  await stopMonitor();
  assert.equal(monitor().running, false);
  assert.equal(fake.alarms.has(ALARM_NAME), false);
  await runTick();
  assert.deepEqual(fake.navigations, []);
});

// --- watchdog / recovery -----------------------------------------------------------------

const waitFor = async (check) => {
  for (let i = 0; i < 100 && !check(); i += 1) await new Promise((r) => setTimeout(r, 5));
};

test("start creates the watchdog, stop removes it", async () => {
  fake.store.monitor = { running: false };
  assert.equal((await startMonitor()).ok, true);
  assert.ok(fake.alarms.get(WATCHDOG_ALARM).periodInMinutes > 0);
  await waitFor(() => Boolean(monitor()?.nextRunAt)); // the background step finished // first visit finished
  await stopMonitor();
  assert.equal(fake.alarms.has(WATCHDOG_ALARM), false);
  assert.equal(monitor().currentVisit, null);
});

test("watchdog restarts a lost loop (no tick alarm)", async () => {
  await watchdog();
  await waitFor(() => Boolean(monitor()?.nextRunAt)); // the background step finished
  assert.equal(fake.navigations.length, 1);
  assert.equal(monitor().currentVisit, null);
  assert.ok(monitor().nextRunAt > Date.now());
});


test("watchdog does nothing when monitoring is stopped", async () => {
  fake.store.monitor = { running: false };
  await watchdog();
  assert.deepEqual(fake.navigations, []);
});

test("service worker restart re-creates the watchdog for a running monitor", async () => {
  await resumeIfRunning();
  assert.ok(fake.alarms.has(WATCHDOG_ALARM));
  fake.store.monitor = { running: false };
  fake.alarms.clear();
  await resumeIfRunning();
  assert.equal(fake.alarms.has(WATCHDOG_ALARM), false);
});

test("last run keeps the group name for the popup", async () => {
  fake.pageResult = { ...okPage(), groupName: "Firestoppers UK Work" };
  await runTick();
  assert.equal(monitor().lastRun.groupName, "Firestoppers UK Work");
});

// --- pause from Telegram / start-stop notifications ----------------------------------------

test("paused from Telegram: no Facebook visit, next check is scheduled", async () => {
  fake.paused = true;
  await runTick();
  assert.deepEqual(fake.navigations, []);
  assert.equal(monitor().lastRun.status, "paused");
  assert.ok(fake.alarms.has(ALARM_NAME));

  fake.paused = false; // /resume
  await runTick();
  assert.equal(fake.navigations.length, 1);
});

test("start and stop are reported to the server", async () => {
  fake.store.monitor = { running: false };
  await startMonitor();
  await waitFor(() => Boolean(monitor()?.nextRunAt)); // the background step finished
  await stopByUser();
  const kinds = alertRequests().map((r) => r.body.kind);
  assert.deepEqual(kinds, ["started", "stopped"]);
  assert.equal(alertRequests()[1].body.stopped, true);
  assert.equal(monitor().running, false);
});

// --- author profile check (scam check) -----------------------------------------------------

const PROFILE_URL = "https://www.facebook.com/profile.php?id=42";

test("a queued profile check is done instead of a group visit", async () => {
  fake.profileCheck = { id: 7, profile_url: PROFILE_URL };
  fake.pageResult = { status: "ok", profile: { status: "ok", has_photo: true, friends: 300 } };
  fake.store.monitor.groupLastVisit = { aaa: Date.now(), bbb: Date.now() }; // all groups fresh
  await runTick();
  assert.deepEqual(fake.navigations, [PROFILE_URL]);
  const result = fake.requests.find((r) => r.path === "/api/profile_result");
  assert.deepEqual(result.body, { check_id: 7, profile: { status: "ok", has_photo: true, friends: 300 } });
  assert.equal(monitor().lastRun.groupName, "Перевірка автора");
  assert.ok(fake.alarms.has(ALARM_NAME));

  fake.pageResult = okPage();
  await runTick(); // no more checks -> back to groups
  assert.equal(new URL(fake.navigations[1]).pathname, "/groups/aaa/");
});

test("a profile that renders late is read again", async () => {
  fake.profileCheck = { id: 11, profile_url: PROFILE_URL };
  let reads = 0;
  fake.pageResult = () => {
    reads += 1;
    return { status: "ok", profile: { status: "ok", has_photo: null, friends: reads === 1 ? null : 300 } };
  };
  await runTick();
  assert.equal(reads, 2);
  assert.equal(fake.requests.find((r) => r.path === "/api/profile_result").body.profile.friends, 300);
});

test("checkpoint on a profile stops monitoring", async () => {
  fake.profileCheck = { id: 8, profile_url: PROFILE_URL };
  fake.pageResult = { status: "checkpoint" };
  await runTick();
  assert.equal(monitor().running, false);
  assert.equal(alertRequests()[0].body.kind, "checkpoint");
  assert.equal(fake.requests.some((r) => r.path === "/api/profile_result"), false);
});

test("a profile that fails to open is reported as an error", async () => {
  fake.profileCheck = { id: 9, profile_url: PROFILE_URL };
  fake.pageResult = null; // executeScript gives nothing -> exception inside the visit
  fake.store.monitor.groupLastVisit = { aaa: Date.now(), bbb: Date.now() }; // all groups fresh
  await runTick();
  const result = fake.requests.find((r) => r.path === "/api/profile_result");
  assert.deepEqual(result.body, { check_id: 9, profile: { status: "error" } });
  assert.equal(monitor().running, true);
});

test("a profile url outside facebook.com is ignored", async () => {
  fake.profileCheck = { id: 10, profile_url: "https://evil.example.com/x" };
  await runTick();
  assert.equal(new URL(fake.navigations[0]).pathname, "/groups/aaa/");
});

// --- deep scan after a break ------------------------------------------------------------------

test("first visit after a break scrolls deep, the next one is normal", async () => {
  fake.store.settings.groupIds = ["aaa"];
  fake.pageResult = okPage(post(1)); // non-empty feed: no "empty feed" retry
  await runTick(); // never visited -> deep
  fake.store.monitor.groupLastVisit.aaa = Date.now() - 61 * 60 * 1000; // backup round, 1 h later
  await runTick(); // -> normal
  assert.deepEqual(fake.scriptArgs.map((a) => a[0]), [60, 1]);
  assert.ok(fake.scriptArgs[0][1] > 0, "deep check has a time budget");
  assert.equal(fake.scriptArgs[1][1], null, "normal check has none");

  fake.store.monitor.groupLastVisit.aaa = Date.now() - 4 * 60 * 60 * 1000; // 4 h break
  await runTick();
  assert.equal(fake.scriptArgs.at(-1)[0], 60);
});

test("a failed visit is retried deep next time", async () => {
  fake.store.settings.groupIds = ["aaa"];
  fake.pageResult = { status: "no_feed", posts: [] };
  await runTick();
  fake.store.monitor.groupRetryAt.aaa = Date.now() - 1;
  fake.pageResult = okPage(post(1));
  await runTick();
  assert.deepEqual(fake.scriptArgs.map((a) => a[0]), [60, 60]); // never succeeded -> deep again
});

// --- Facebook notifications ------------------------------------------------------------------

const NOTIFICATIONS_URL = "https://www.facebook.com/notifications";
const visitedPaths = () => fake.navigations.map((u) => new URL(u).pathname);

async function withNotifications(fn) {
  timing.notificationsIntervalMs = 0; // due on every tick, unless checked just now
  try {
    await fn();
  } finally {
    timing.notificationsIntervalMs = Number.POSITIVE_INFINITY;
  }
}

test("a notification about a new post: its group is visited in the same step", async () => {
  await withNotifications(async () => {
    // Both groups were visited 5 minutes ago: without the notification nothing would be due.
    fake.store.monitor.groupLastVisit = { aaa: Date.now() - 5 * 60000, bbb: Date.now() - 5 * 60000 };
    fake.pageResult = {
      status: "ok",
      items: [
        { key: "k1", groupId: "bbb" },
        { key: "k2", groupId: "not-watched" },
      ],
      posts: [post(5)],
    };
    await runTick();
    assert.deepEqual(visitedPaths(), ["/notifications", "/groups/bbb/"]);
    assert.deepEqual(monitor().notifyQueue, []);
    assert.equal(monitor().notificationsInfo.queued, 1);
    assert.equal(postRequests().length, 1);
    assert.ok(fake.alarms.has(ALARM_NAME));
  });
});

test("several new posts: up to 3 groups in one step, the rest on the next one", async () => {
  await withNotifications(async () => {
    fake.store.settings.groupIds = ["g1", "g2", "g3", "g4"];
    const recent = Date.now() - 60000;
    fake.store.monitor.groupLastVisit = { g1: recent, g2: recent, g3: recent, g4: recent };
    fake.pageResult = {
      status: "ok",
      items: ["g1", "g2", "g3", "g4"].map((g) => ({ key: `k-${g}`, groupId: g })),
      posts: [post(1)],
    };
    await runTick();
    assert.deepEqual(visitedPaths(), ["/notifications", "/groups/g1/", "/groups/g2/", "/groups/g3/"]);
    assert.deepEqual(monitor().notifyQueue, ["g4"]);

    timing.notificationsIntervalMs = 60 * 60 * 1000; // not due on the next step
    await runTick();
    assert.equal(visitedPaths().at(-1), "/groups/g4/");
    assert.deepEqual(monitor().notifyQueue, []);
  });
});

test("the same notification is not handled twice", async () => {
  await withNotifications(async () => {
    fake.store.monitor.groupLastVisit = { aaa: Date.now(), bbb: Date.now() };
    fake.pageResult = { status: "ok", items: [{ key: "n:1", groupId: "aaa" }] };
    await runTick();
    fake.store.monitor.notifyQueue = []; // pretend the group was visited
    fake.store.monitor.lastNotificationsCheck = 0;
    await runTick(); // same key again
    assert.deepEqual(monitor().notifyQueue, []);
    assert.deepEqual(monitor().seenNotifications, ["n:1"]);
  });
});

test("checkpoint on the notifications page stops monitoring", async () => {
  await withNotifications(async () => {
    fake.pageResult = { status: "checkpoint", items: [] };
    await runTick();
    assert.equal(monitor().running, false);
    assert.equal(alertRequests()[0].body.kind, "checkpoint");
  });
});

test("a group saved by name learns its numeric id, then notifications find it", async () => {
  await withNotifications(async () => {
    timing.notificationsIntervalMs = 60 * 60 * 1000;
    fake.store.monitor.lastNotificationsCheck = Date.now();
    fake.store.settings.groupIds = ["firestoppersuk"];
    fake.pageResult = { ...okPage(post(1)), numericGroupId: "987654321" };
    await runTick(); // backup round visit by name
    assert.deepEqual(monitor().groupAliases, { 987654321: "firestoppersuk" });

    timing.notificationsIntervalMs = 0;
    fake.pageResult = { status: "ok", items: [{ key: "x1", groupId: "987654321" }], posts: [post(2)] };
    await runTick();
    assert.deepEqual(visitedPaths().slice(-2), ["/notifications", "/groups/firestoppersuk/"]);
  });
});

test("catch-up first (deep, 10 min / groups each), then the overdue groups (fast)", async () => {
  fake.store.settings.groupIds = ["never1", "aaa", "never2"];
  fake.store.monitor.groupLastVisit = { aaa: Date.now() - 200_000 };
  fake.pageResult = okPage(post(1));
  await runTick();
  await runTick();
  await runTick();
  assert.deepEqual(visitedPathsAll(), ["/groups/never1/", "/groups/never2/", "/groups/aaa/"]);
  assert.deepEqual(fake.scriptArgs.map((a) => a[0]), [60, 60, 1]);
  // 3 groups -> 10 min / 3 is capped at 90 s per group, minus the page opening time
  assert.equal(fake.scriptArgs[0][1], 90_000 - 8_000);
});

function visitedPathsAll() {
  return fake.navigations.map((u) => new URL(u).pathname);
}

test("posts sent once are passed to the parser as known next time", async () => {
  fake.store.settings.groupIds = ["aaa"];
  fake.pageResult = { ...okPage(post(1), post(2)) };
  await runTick();
  assert.deepEqual(fake.scriptArgs[0][2], []); // first visit: nothing known
  fake.store.monitor.groupLastVisit.aaa = Date.now() - 200_000;
  await runTick();
  assert.deepEqual(fake.scriptArgs[1][2], [post(1).post_url, post(2).post_url]);
});

test("a post cut by 'See more' is read again on the next visit (not passed as known)", async () => {
  fake.store.settings.groupIds = ["aaa"];
  fake.pageResult = okPage({ ...post(1), text_truncated: true }, post(2));
  await runTick();
  assert.equal(postRequests()[0].body.posts[0].text_truncated, true); // the server sees it too
  fake.store.monitor.groupLastVisit.aaa = Date.now() - 200_000;
  await runTick();
  assert.deepEqual(fake.scriptArgs[1][2], [post(2).post_url]);
});

test("a click that opened another page goes to the server log ('debug'), not as a group failure", async () => {
  fake.store.settings.groupIds = ["aaa"];
  const click = { button: "See more", page: "https://www.facebook.com/reel/1/", post: null, inText: false };
  fake.pageResult = { ...okPage(post(1)), leftPage: [click] };
  await runTick();
  const alerts = alertRequests().map((r) => r.body);
  assert.equal(alerts.length, 1);
  assert.equal(alerts[0].kind, "debug");
  assert.equal(alerts[0].group_id, "aaa");
  assert.match(alerts[0].message, /"See more" \(поза текстом поста\) відкрив https:\/\/www\.facebook\.com\/reel\/1\//);
});

test("posts are not remembered while the server is down (they are retried)", async () => {
  fake.store.settings.groupIds = ["aaa"];
  fake.serverUp = false;
  fake.pageResult = okPage(post(1));
  await runTick();
  assert.deepEqual(monitor().knownPosts?.aaa ?? [], []);
});


// --- full text of a post cut by "See more" ------------------------------------------------------

const CUT_POST = {
  ...post(7),
  text: "Fire door projects\nPaul from H and H Maintenance here.\nMy Client needs some fire doors works…",
  text_truncated: true,
};
const FULL_TEXT = `${CUT_POST.text}\nProjects across London, all required works`;

function feedThenPostPage(...postPages) {
  let reads = 0;
  return () => (reads++ === 0 ? okPage(CUT_POST) : postPages[Math.min(reads - 2, postPages.length - 1)]);
}

test("a cut post the server asks for: its own page is opened and the full text is sent", async () => {
  fake.fullText = [CUT_POST.post_url];
  fake.pageResult = feedThenPostPage({ status: "ok", text: FULL_TEXT, truncated: false });
  await runTick();

  assert.deepEqual(fake.navigations.map((u) => new URL(u).pathname), ["/groups/aaa/", "/groups/aaa/posts/7/"]);
  assert.deepEqual(fake.scriptArgs.at(-1), ["My Client needs some fire doors works"]); // to recognise the post
  const sent = postRequests().map((r) => r.body.posts.map((p) => p.text));
  assert.deepEqual(sent, [[CUT_POST.text], [FULL_TEXT]]);
  assert.equal(postRequests()[1].body.posts[0].text_truncated, false);
  assert.ok(monitor().knownPosts.aaa.includes(CUT_POST.post_url)); // read in full: not again
  assert.equal(alertRequests().length, 0);
});

test("the full text cannot be read: tries twice, alerts the tech bot, goes on; tries again next visit", async () => {
  const stuck = { status: "ok", text: CUT_POST.text, truncated: true, button: { label: "See more", inText: false } };
  fake.fullText = [CUT_POST.post_url];
  fake.pageResult = feedThenPostPage(stuck);
  await runTick();

  const pages = fake.navigations.map((u) => new URL(u).pathname);
  assert.deepEqual(pages, ["/groups/aaa/", "/groups/aaa/posts/7/", "/groups/aaa/posts/7/"]);
  assert.equal(alertRequests().length, 1);
  const alert = alertRequests()[0].body;
  assert.equal(alert.kind, "error");
  assert.equal(alert.group_id, "aaa");
  assert.match(alert.message, /не вдалося прочитати повний текст поста \(2 спроби\)/);
  assert.match(alert.message, /«See more» є \(поза блоком тексту поста\)/);
  assert.ok(alert.message.includes(CUT_POST.post_url));
  assert.ok(!(monitor().knownPosts.aaa ?? []).includes(CUT_POST.post_url)); // read again next time
  assert.equal(monitor().lastRun.status, "ok"); // the group visit itself is fine

  // next visit of the group: the server asks again -> the same alert again, until it works
  fake.fullText = [CUT_POST.post_url];
  fake.pageResult = feedThenPostPage(stuck);
  fake.store.monitor.groupLastVisit = { aaa: 0, bbb: Date.now() };
  await runTick();
  assert.equal(alertRequests().length, 2);
});

test("a login page on the post page stops the monitor like on a group", async () => {
  fake.fullText = [CUT_POST.post_url];
  fake.pageResult = feedThenPostPage({ status: "login_required" });
  await runTick();
  assert.equal(monitor().running, false);
  assert.equal(alertRequests().at(-1).body.kind, "login_required");
});
