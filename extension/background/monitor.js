// Monitor loop: continuous round of the groups (each checked at least every 2.5 min) -> server.
// Stops completely on a checkpoint / login page — no attempts to bypass it.
import { failureMessage, REPEATED_FAILURES, repeatedFailureMessage } from "../lib/failures.js";
import {
  FULL_TEXT_ATTEMPTS,
  FULL_TEXT_PER_VISIT,
  fullTextFailureMessage,
  fullTextOutcome,
  sampleLine,
} from "../lib/full_text.js";
import { groupFeedUrl } from "../lib/groups.js";
import {
  addToOutbox,
  catchUpBudgetMs,
  BACKUP_VISIT_MS,
  GROUP_TARGET_MS,
  DEEP_SCROLL_STEPS,
  needsDeepScan,
  NORMAL_SCROLL_STEPS,
  NOTIFICATIONS_INTERVAL_MS,
  pickBackupGroup,
  pickNextGroup,
  postedAfter,
  profileCheckAllowed,
  rememberPosts,
  queueFromNotifications,
  SEEN_NOTIFICATIONS_LIMIT,
} from "../lib/scheduler.js";
import {
  loadMonitor,
  loadOutbox,
  loadSettings,
  saveOutbox,
  updateMonitor,
} from "../lib/storage.js";
import { getControl, sendAlert, sendPosts, sendProfileResult } from "./server_api.js";

export const ALARM_NAME = "monitor-tick";
// Restarts the loop if Chrome dropped the tick alarm (extension reload, service worker restart).
export const WATCHDOG_ALARM = "monitor-watchdog";
const WATCHDOG_PERIOD_MIN = 1;

const CONTENT_SCRIPTS = ["content/post_links.js", "content/page_state.js", "content/feed_parser.js"];
const PROFILE_SCRIPTS = ["content/page_state.js", "content/profile_parser.js"];
const NOTIFICATIONS_SCRIPTS = ["content/page_state.js", "content/notifications_parser.js"];
const NOTIFICATIONS_URL = "https://www.facebook.com/notifications";
// A group page is usable once its feed (or a first post) is on the page.
const FEED_READY_SELECTOR = '[role="feed"], [role="article"]';
// Waits inside one visit (tests set them to 0).
export const timing = {
  pageLoadTimeoutMs: 45000,
  readyPollMs: 1000, // how often to check whether the page is already usable
  renderWaitMinMs: 1000, // let Facebook render the feed after "load"
  renderWaitMaxMs: 2000,
  emptyFeedRetryMs: 3000,
  hiccupRetryMs: 5000, // another page / reload mid-read: open the group again after this pause
  // Continuous loop: a short pause between visits; every group is checked at least this often.
  pageOverheadMs: 8000, // opening + rendering a group page (subtracted from the catch-up budget)
  minParseBudgetMs: 10000,
  stepGapMinMs: 1000,
  stepGapMaxMs: 2000,
  groupTargetMs: GROUP_TARGET_MS,
  pausedPollMs: 30000, // /pause in Telegram: check the pause flag this often
  errorPauseMs: 10000,
  singleStep: false, // tests: one step per runTick()
  notificationsIntervalMs: NOTIFICATIONS_INTERVAL_MS,
  backupVisitMs: BACKUP_VISIT_MS,
  failedRetryMs: 10 * 60 * 1000,
  maxQueuePerTick: 3, // groups with new posts visited in one step (keeps the step short)
  queueGapMinMs: 3000, // short pause between those visits
  queueGapMaxMs: 6000,
  profileRetryMs: 2000, // the profile header may render late: read the page again after this long
  profileLoadTimeoutMs: 20000, // a heavy profile must not hold the verdict for 45 s
};
const STOP_STATES = new Set(["checkpoint", "login_required"]);

const STOP_MESSAGES = {
  checkpoint: "Facebook показав перевірку безпеки (checkpoint). Моніторинг зупинено — пройдіть перевірку вручну.",
  login_required: "Facebook просить увійти в акаунт. Моніторинг зупинено — увійдіть і запустіть знову.",
};

let busy = false; // one tick at a time inside this service worker

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const randomBetween = (min, max) => min + Math.floor(Math.random() * (max - min + 1));

// --- public API ------------------------------------------------------------------

export async function startMonitor() {
  const settings = await loadSettings();
  if (!settings.token) return { ok: false, error: "Спершу вкажіть і збережіть токен." };
  if (!settings.groupIds.length) return { ok: false, error: "Спершу додайте і збережіть групи." };

  await updateMonitor({ running: true, alert: null, stoppedByUser: false, groupFailures: {}, currentVisit: null });
  await setBadge("ON", "#1a7f37");
  await chrome.alarms.create(WATCHDOG_ALARM, { periodInMinutes: WATCHDOG_PERIOD_MIN });
  await sendAlert(settings, {
    kind: "started",
    message: `Моніторинг запущено (груп: ${settings.groupIds.length}).`,
  });
  runTick(); // first visit right away, do not wait for it
  return { ok: true };
}

/** "Stop" button: stop and tell the server (so it does not report the silence as a problem). */
export async function stopByUser() {
  await stopMonitor();
  await updateMonitor({ stoppedByUser: true });
  await sendAlert(await loadSettings(), {
    kind: "stopped",
    message: "Моніторинг зупинено вручну (кнопка «Стоп» у розширенні).",
    stopped: true,
  });
}

export async function stopMonitor(alert = null) {
  await chrome.alarms.clear(ALARM_NAME);
  await chrome.alarms.clear(WATCHDOG_ALARM);
  await updateMonitor({
    running: false,
    nextRunAt: null,
    currentVisit: null,
    ...(alert ? { alert } : {}),
  });
  await setBadge(alert ? "!" : "", "#c62828");
}

/**
 * Runs every minute while monitoring. If the loop is not running in this service worker
 * (it was restarted), start it again.
 */
export async function watchdog() {
  const monitor = await loadMonitor();
  if (!monitor.running || busy) return;
  console.warn("Monitor loop was lost — restarting it");
  runTick();
}

/**
 * Entry point for the alarm, the watchdog and "start". Runs the continuous loop: one step,
 * a pause of a few seconds, the next step... until monitoring stops. Never throws.
 */
export async function runTick() {
  if (busy) return;
  busy = true;
  try {
    while ((await loadMonitor()).running) {
      // Safety net: if this worker dies mid-loop, the alarm starts the loop again in a minute.
      await chrome.alarms.create(ALARM_NAME, { delayInMinutes: 1 });
      let pauseMs;
      try {
        pauseMs = await tick();
      } catch (err) {
        console.error("Monitor step failed", err);
        await updateMonitor({ currentVisit: null });
        pauseMs = timing.errorPauseMs;
      }
      if (!(await loadMonitor()).running) break;
      const gap = pauseMs ?? randomBetween(timing.stepGapMinMs, timing.stepGapMaxMs);
      await updateMonitor({ nextRunAt: Date.now() + gap });
      if (timing.singleStep) break;
      await sleep(gap);
    }
  } finally {
    busy = false;
  }
}

/**
 * Called whenever the service worker starts (browser start, extension reload/update):
 * if monitoring was running, make sure the watchdog is there — it resumes the loop.
 */
export async function resumeIfRunning() {
  const monitor = await loadMonitor();
  if (!monitor.running) return;
  await setBadge("ON", "#1a7f37");
  if (!(await chrome.alarms.get(WATCHDOG_ALARM))) {
    await chrome.alarms.create(WATCHDOG_ALARM, { periodInMinutes: WATCHDOG_PERIOD_MIN });
  }
}

// --- one tick ------------------------------------------------------------------------

/**
 * One step of the continuous loop. Priorities:
 *   1. author profile for the scam check, right after the lead — at most PROFILE_CHECKS_IN_A_ROW,
 *      then one group, so a burst of leads does not stop the monitoring
 *   2. a group not checked for GROUP_TARGET_MS (2.5 min) — the oldest first (never visited first)
 *   3. author profile again, without that limit, when all groups are fresh
 *   4. otherwise the group checked longest ago — the loop never idles
 * Facebook notifications are used only if enabled (NOTIFICATIONS_INTERVAL_MS), off by default.
 * Returns the pause before the next step in ms, or undefined for the normal short pause.
 */
async function tick() {
  const monitor = await loadMonitor();
  if (!monitor.running) return undefined;
  const settings = await loadSettings();
  if (!settings.groupIds.length) {
    await stopMonitor({ kind: "error", message: "Список груп порожній.", at: Date.now() });
    return undefined;
  }

  const control = await getControl(settings);
  if (control.paused) {
    // /pause in Telegram: do not open Facebook, just check again later.
    await updateMonitor({ lastRun: { groupId: null, at: Date.now(), status: "paused", found: 0, sent: 0 } });
    return timing.pausedPollMs;
  }

  const now = Date.now();
  if (now - (monitor.lastNotificationsCheck ?? 0) >= timing.notificationsIntervalMs) {
    if (await checkNotifications(settings, monitor)) await drainQueue(settings);
    return undefined;
  }
  if ((monitor.notifyQueue ?? []).some((id) => settings.groupIds.includes(id))) {
    await drainQueue(settings);
    return undefined;
  }
  if (control.profileCheck && profileCheckAllowed(monitor.profileChecksInARow)) {
    await checkProfile(settings, monitor, control.profileCheck);
    return undefined;
  }
  const pick = (targetMs) => pickBackupGroup(
    settings.groupIds, monitor.groupLastVisit, now, targetMs, monitor.groupRetryAt,
  );
  // Overdue groups first (fast), then the catch-up of never visited ones (deep).
  const due = pickNextGroup(
    settings.groupIds, monitor.groupLastVisit, now, timing.groupTargetMs, monitor.groupRetryAt,
  );
  if (due) {
    await visitAndDeliver(settings, monitor, due);
    return undefined;
  }
  if (control.profileCheck) {
    await checkProfile(settings, monitor, control.profileCheck);
    return undefined;
  }
  const oldest = pick(0);
  if (oldest) {
    await visitAndDeliver(settings, monitor, oldest);
    return undefined;
  }
  return timing.errorPauseMs; // every group failed recently: wait a little
}

/**
 * Opens facebook.com/notifications and queues groups that got new posts.
 * Returns false if monitoring stopped (by the user or because of a checkpoint).
 */
async function checkNotifications(settings, monitor) {
  await updateMonitor({ currentVisit: { groupId: "сповіщення Facebook", startedAt: Date.now() }, nextRunAt: null });
  const visit = await visitNotifications(monitor.tabId);
  const current = await loadMonitor();
  if (!current.running) return false;

  if (STOP_STATES.has(visit.status)) {
    const alert = { kind: visit.status, message: STOP_MESSAGES[visit.status], at: Date.now() };
    await updateMonitor({ tabId: visit.tabId, currentVisit: null, lastNotificationsCheck: Date.now() });
    await sendAlert(settings, { kind: alert.kind, message: alert.message, stopped: true });
    await stopMonitor(alert);
    return false;
  }

  const items = visit.status === "ok" ? visit.items : [];
  const { queue, seen } = queueFromNotifications(
    items, settings.groupIds, current.notifyQueue, current.seenNotifications,
    SEEN_NOTIFICATIONS_LIMIT, current.groupAliases,
  );
  const queuedNow = queue.length - (current.notifyQueue ?? []).length;
  await updateMonitor({
    tabId: visit.tabId,
    currentVisit: null,
    lastNotificationsCheck: Date.now(),
    notifyQueue: queue,
    seenNotifications: seen,
    notificationsInfo: {
      at: Date.now(),
      status: visit.status,
      found: items.length,
      queued: queuedNow,
      error: visit.error ?? null,
    },
  });
  return true;
}

/**
 * Visits queued groups (new posts from notifications) one after another, without the long
 * pause — a few seconds between them, at most MAX_QUEUE_PER_TICK per step.
 */
async function drainQueue(settings) {
  for (let i = 0; i < timing.maxQueuePerTick; i += 1) {
    const monitor = await loadMonitor();
    if (!monitor.running) return;
    const groupId = (monitor.notifyQueue ?? []).find((id) => settings.groupIds.includes(id));
    if (!groupId) return;
    if (i > 0) await sleep(randomBetween(timing.queueGapMinMs, timing.queueGapMaxMs));
    await visitAndDeliver(settings, monitor, groupId);
  }
}

/** Visits one group, sends its posts to the server, updates the state (no scheduling). */
async function visitAndDeliver(settings, monitor, groupId) {
  // After a break (night, PC off) the first visit scrolls deeper to catch up.
  const deep = needsDeepScan(monitor.groupLastVisit?.[groupId]);
  await updateMonitor({
    currentVisit: { groupId, startedAt: Date.now(), deep }, nextRunAt: null, profileChecksInARow: 0,
  });
  // Catch-up: the group's share of 10 minutes minus the time to open the page.
  const budget = deep
    ? Math.max(timing.minParseBudgetMs, catchUpBudgetMs(settings.groupIds.length) - timing.pageOverheadMs)
    : null;
  const known = monitor.knownPosts?.[groupId] ?? [];
  const after = deep ? null : postedAfter(monitor.groupLastVisit?.[groupId], known.length);
  const visit = await visitGroup(
    groupId, monitor.tabId, deep ? DEEP_SCROLL_STEPS : NORMAL_SCROLL_STEPS, budget, known,
  );

  await reportLeftPage(settings, groupId, visit.leftPage);
  monitor = await loadMonitor();
  if (!monitor.running) return; // stopped by the user while we were visiting
  const queue = (monitor.notifyQueue ?? []).filter((id) => id !== groupId);

  if (STOP_STATES.has(visit.status)) {
    const alert = { kind: visit.status, message: STOP_MESSAGES[visit.status], at: Date.now() };
    await updateMonitor({ tabId: visit.tabId, currentVisit: null, lastRun: runInfo(groupId, visit) });
    await sendAlert(settings, { kind: alert.kind, message: alert.message, group_id: groupId, stopped: true });
    await stopMonitor(alert);
    return;
  }

  const failures = { ...monitor.groupFailures };
  const lastVisits = { ...monitor.groupLastVisit };
  const retryAt = { ...monitor.groupRetryAt };
  const aliases = { ...monitor.groupAliases };
  if (visit.status === "ok") {
    delete failures[groupId];
    delete retryAt[groupId];
    lastVisits[groupId] = Date.now();
    if (visit.numericGroupId && visit.numericGroupId !== groupId) aliases[visit.numericGroupId] = groupId;
  } else {
    failures[groupId] = (failures[groupId] ?? 0) + 1;
    retryAt[groupId] = Date.now() + timing.failedRetryMs; // not again and again right now
    // Alert on the first failure in a row (what, why, what to do), and once more if it keeps failing.
    const kind = visit.status === "no_feed" ? "no_feed" : "error";
    if (failures[groupId] === 1) {
      await sendAlert(settings, { kind, message: failureMessage(groupId, visit), group_id: groupId });
    } else if (failures[groupId] === REPEATED_FAILURES) {
      const message = repeatedFailureMessage(groupId, visit, failures[groupId], timing.failedRetryMs / 60000);
      await sendAlert(settings, { kind, message, group_id: groupId });
    }
  }

  // New posts were not there at the previous check: the server uses it when Facebook hides the time.
  if (after) visit.posts = (visit.posts ?? []).map((p) => ({ ...p, posted_after: after }));
  const delivery = await deliver(settings, visit.posts ?? []);
  const knownPosts = { ...monitor.knownPosts };
  if (delivery.sent > 0 || !(visit.posts ?? []).length) {
    knownPosts[groupId] = rememberPosts(knownPosts[groupId], visit.posts ?? []);
  }
  // Cut posts the server asked for: read on their own page (the "See more" of the feed failed).
  const full = await readFullTexts(settings, visit.tabId, groupId, delivery.fullText, visit.posts ?? []);
  if (full.stopped) return;
  if (full.posts.length) {
    const again = await deliver(settings, full.posts);
    delivery.sent += again.sent;
    // Read once in full: not again on every visit (even if Facebook still cuts a few words).
    const read = full.posts.map((p) => ({ ...p, text_truncated: false }));
    if (again.sent > 0) knownPosts[groupId] = rememberPosts(knownPosts[groupId], read);
  }
  await updateMonitor({
    tabId: full.tabId ?? visit.tabId,
    knownPosts,
    notifyQueue: queue,
    groupFailures: failures,
    groupLastVisit: lastVisits,
    groupRetryAt: retryAt,
    groupAliases: aliases,
    currentVisit: null,
    postsSent: monitor.postsSent + delivery.sent,
    lastRun: runInfo(groupId, visit, delivery),
  });
}

/**
 * Opens the pages of cut posts (at most FULL_TEXT_PER_VISIT) and reads their full text,
 * FULL_TEXT_ATTEMPTS tries each. A post that still fails: an alert to the tech support bot, and the
 * monitor goes on; the next visit of the group tries again (and alerts again) until it works.
 * Returns { posts: posts with the full text, tabId, stopped }.
 */
async function readFullTexts(settings, tabId, groupId, links = [], posts = []) {
  const byUrl = new Map(posts.map((p) => [p.post_url, p]));
  const todo = links.filter((url) => byUrl.has(url)).slice(0, FULL_TEXT_PER_VISIT); // this group's posts
  const done = [];
  for (const url of todo) {
    const cut = byUrl.get(url);
    let outcome = null;
    for (let attempt = 1; attempt <= FULL_TEXT_ATTEMPTS && !outcome?.ok; attempt += 1) {
      if (attempt > 1) await sleep(timing.hiccupRetryMs);
      const read = await readFullPost(tabId, url, cut.text);
      tabId = read.tabId ?? tabId;
      await reportLeftPage(settings, groupId, read.leftPage);
      if (STOP_STATES.has(read.status)) {
        const alert = { kind: read.status, message: STOP_MESSAGES[read.status], at: Date.now() };
        await updateMonitor({ tabId, currentVisit: null });
        await sendAlert(settings, { kind: alert.kind, message: alert.message, group_id: groupId, stopped: true });
        await stopMonitor(alert);
        return { posts: done, tabId, stopped: true };
      }
      outcome = fullTextOutcome(cut.text, read);
    }
    if (outcome.ok) {
      done.push({ ...cut, text: outcome.text, text_truncated: outcome.truncated });
    } else {
      const message = fullTextFailureMessage(groupId, url, outcome.reason, FULL_TEXT_ATTEMPTS);
      await sendAlert(settings, { kind: "error", message, group_id: groupId });
    }
  }
  return { posts: done, tabId, stopped: false };
}

/** Opens a post's own page and reads its full text. Returns the page's answer plus tabId. */
async function readFullPost(tabId, url, cutText) {
  let tab;
  try {
    tab = await ensureTab(tabId);
    await navigateAndWait(tab.id, url, '[role="main"]');
    await sleep(randomBetween(timing.renderWaitMinMs, timing.renderWaitMaxMs));
    const target = { tabId: tab.id };
    await chrome.scripting.executeScript({ target, files: CONTENT_SCRIPTS });
    const [{ result }] = await chrome.scripting.executeScript({
      target,
      args: [sampleLine(cutText)],
      func: async (sample) => {
        const state = globalThis.FLM.pageState();
        if (state !== "ok") return { status: state };
        return globalThis.FLM.readPostPage(sample);
      },
    });
    return { ...result, tabId: tab.id };
  } catch (err) {
    return { status: "error", reason: `сторінку поста не вдалося відкрити: ${err.message}`, tabId: tab?.id ?? null };
  }
}

/** Opens the author's profile, sends numbers/flags to the server (scam check). */
async function checkProfile(settings, monitor, check) {
  await updateMonitor({
    currentVisit: { groupId: "профіль автора", startedAt: Date.now() },
    nextRunAt: null,
    profileChecksInARow: (monitor.profileChecksInARow ?? 0) + 1,
  });
  const visit = await visitProfile(check.profile_url, monitor.tabId);

  if (!(await loadMonitor()).running) return; // stopped by the user meanwhile
  const lastRun = {
    groupId: null,
    groupName: "Перевірка автора",
    at: Date.now(),
    status: visit.status,
    found: 0,
    sent: 0,
    error: visit.error ?? null,
  };
  if (STOP_STATES.has(visit.status)) {
    const alert = { kind: visit.status, message: STOP_MESSAGES[visit.status], at: Date.now() };
    await updateMonitor({ tabId: visit.tabId, currentVisit: null, lastRun });
    await sendAlert(settings, { kind: alert.kind, message: alert.message, stopped: true });
    await stopMonitor(alert);
    return;
  }
  const profile = visit.status === "ok" ? visit.profile : { status: "error" };
  await sendProfileResult(settings, check.id, profile);
  await updateMonitor({ tabId: visit.tabId, currentVisit: null, lastRun });
}

function runInfo(groupId, visit, delivery = { sent: 0, error: null }) {
  return {
    groupId,
    groupName: visit.groupName ?? null,
    at: Date.now(),
    status: visit.status,
    found: visit.posts?.length ?? 0,
    sent: delivery.sent,
    error: visit.error ?? delivery.error,
  };
}

/** Puts posts into the outbox and tries to send the whole outbox. */
async function deliver(settings, posts) {
  const outbox = addToOutbox(await loadOutbox(), posts);
  if (!outbox.length) return { sent: 0, error: null, fullText: [] };
  try {
    const { fullText } = await sendPosts(settings, outbox);
    await saveOutbox([]);
    return { sent: outbox.length, error: null, fullText };
  } catch (err) {
    await saveOutbox(outbox); // retry on the next tick
    return { sent: 0, error: `Сервер недоступний: ${err.message}. У черзі: ${outbox.length}`, fullText: [] };
  }
}


// --- visiting a group --------------------------------------------------------------

/**
 * Opens the group in the monitor tab and parses it. Returns { status, tabId, posts?, error? }.
 * A short hiccup (Facebook showed another page, or reloaded the page mid-read) gets one more
 * visit a few seconds later instead of waiting 10 minutes for the next try.
 */
async function visitGroup(groupId, tabId, scrollSteps = NORMAL_SCROLL_STEPS, timeBudgetMs = null, knownUrls = []) {
  const visit = await visitGroupOnce(groupId, tabId, scrollSteps, timeBudgetMs, knownUrls);
  if (!isHiccup(visit)) return visit;
  await sleep(timing.hiccupRetryMs);
  const again = await visitGroupOnce(groupId, visit.tabId ?? tabId, scrollSteps, timeBudgetMs, knownUrls);
  return { ...again, leftPage: [...(visit.leftPage ?? []), ...(again.leftPage ?? [])] };
}

/**
 * A "See more" click that opened another page (e.g. a reel): written to the server log only
 * ("debug" never goes to Telegram), to find which button does it.
 */
async function reportLeftPage(settings, groupId, leftPage = []) {
  for (const click of leftPage) {
    const where = click.inText ? "у тексті поста" : "поза текстом поста";
    const message =
      `клік по кнопці "${click.button}" (${where}) відкрив ${click.page}; ` +
      `пост: ${click.post ?? "посилання не знайдено"}; бот повернувся в групу`;
    await sendAlert(settings, { kind: "debug", message: message.slice(0, 500), group_id: groupId });
  }
}

/** Failures that usually pass by themselves on the next opening of the page. */
function isHiccup(visit) {
  if (visit.status === "not_group") return true;
  return visit.status === "error" && /Frame with ID|was removed|не вдалося прочитати/i.test(visit.error ?? "");
}

async function visitGroupOnce(groupId, tabId, scrollSteps, timeBudgetMs, knownUrls) {
  let tab;
  try {
    tab = await ensureTab(tabId);
    await navigateAndWait(tab.id, groupFeedUrl(groupId), FEED_READY_SELECTOR);
    await sleep(randomBetween(timing.renderWaitMinMs, timing.renderWaitMaxMs));

    const leftPage = []; // clicks that opened another page, from every read of this visit
    const keep = (read) => {
      leftPage.push(...(read?.leftPage ?? []));
      return read;
    };
    let result = keep(await parseTab(tab.id, scrollSteps, timeBudgetMs, knownUrls));
    if (!result) {
      // the page reloaded or crashed while being read: one more try
      await sleep(timing.emptyFeedRetryMs);
      result = keep(await parseTab(tab.id, NORMAL_SCROLL_STEPS, null, knownUrls));
      if (!result) throw new Error("сторінку не вдалося прочитати (вкладка перезавантажилась)");
    }
    if (result.status === "ok" && result.posts.length === 0) {
      await sleep(timing.emptyFeedRetryMs); // feed may still be loading
      result = keep(await parseTab(tab.id, NORMAL_SCROLL_STEPS, null, knownUrls)) ?? result;
    }
    return { ...result, leftPage, tabId: tab.id };
  } catch (err) {
    return { status: "error", error: err.message, tabId: tab?.id ?? null };
  }
}

/** Opens the notifications page. Returns { status, tabId, items?, error? }. */
async function visitNotifications(tabId) {
  let tab;
  try {
    tab = await ensureTab(tabId);
    await navigateAndWait(tab.id, NOTIFICATIONS_URL);
    await sleep(randomBetween(timing.renderWaitMinMs, timing.renderWaitMaxMs));
    const target = { tabId: tab.id };
    await chrome.scripting.executeScript({ target, files: NOTIFICATIONS_SCRIPTS });
    const [{ result }] = await chrome.scripting.executeScript({
      target,
      func: () => {
        const state = globalThis.FLM.pageState();
        if (state !== "ok") return { status: state, items: [] };
        return globalThis.FLM.parseNotifications();
      },
    });
    return { ...result, tabId: tab.id };
  } catch (err) {
    return { status: "error", error: err.message, items: [], tabId: tab?.id ?? null };
  }
}

const PROFILE_READS = 3;

/** False while the header or the info block is not on the page yet (or the author hides it). */
function profileLoaded(profile) {
  if (profile.status === "unavailable") return true;
  const header = profile.friends != null || profile.followers != null;
  return header && (profile.is_page || profile.is_locked || profile.intro_items != null);
}

/** Opens a profile in the monitor tab. Returns { status, tabId, profile?, error? }. */
async function visitProfile(profileUrl, tabId) {
  let tab;
  try {
    tab = await ensureTab(tabId);
    // The name is enough to start: profiles full of videos report "complete" very late or never.
    await navigateAndWait(tab.id, profileUrl, "h1", timing.profileLoadTimeoutMs);
    await sleep(randomBetween(timing.renderWaitMinMs, timing.renderWaitMaxMs));
    const target = { tabId: tab.id };
    await chrome.scripting.executeScript({ target, files: PROFILE_SCRIPTS });
    let result;
    for (let attempt = 1; attempt <= PROFILE_READS; attempt += 1) {
      [{ result }] = await chrome.scripting.executeScript({
        target,
        func: () => {
          const state = globalThis.FLM.pageState();
          if (state !== "ok") return { status: state };
          return { status: "ok", profile: globalThis.FLM.parseProfile() };
        },
      });
      if (result.status !== "ok" || profileLoaded(result.profile)) break;
      if (attempt < PROFILE_READS) await sleep(timing.profileRetryMs);
    }
    return { ...result, tabId: tab.id };
  } catch (err) {
    return { status: "error", error: err.message, tabId: tab?.id ?? null };
  }
}

/** Reuses the monitor tab if it still exists, otherwise opens a new pinned background tab. */
async function ensureTab(tabId) {
  if (tabId !== null) {
    try {
      return await chrome.tabs.get(tabId);
    } catch {
      // the user closed it — open a new one
    }
  }
  return chrome.tabs.create({ url: "about:blank", active: false, pinned: true });
}

/**
 * Opens url and resolves as soon as the page is usable — it does not wait for the full load:
 * heavy pages (videos, big images) may never report "complete" in time.
 * Ready = Chrome says "complete", or the new page's DOM is parsed and readySelector is on it
 * (or it is a login/checkpoint page). At the timeout a parsed new page is still accepted.
 */
function navigateAndWait(tabId, url, readySelector = null, timeoutMs = timing.pageLoadTimeoutMs) {
  const since = Date.now();
  return new Promise((resolve, reject) => {
    let finished = false;
    const finish = (err) => {
      if (finished) return;
      finished = true;
      clearTimeout(timer);
      clearInterval(poll);
      chrome.tabs.onUpdated.removeListener(listener);
      if (err) reject(err);
      else resolve();
    };

    const timer = setTimeout(async () => {
      const parsed = await isPageReady(tabId, since, null);
      finish(parsed ? null : new Error(`сторінка не завантажилась за ${timeoutMs / 1000} с`));
    }, timeoutMs);

    // Without a selector (notifications) wait for "complete" as before.
    const poll = readySelector
      ? setInterval(async () => {
          if (await isPageReady(tabId, since, readySelector)) finish();
        }, timing.readyPollMs)
      : null;

    function listener(updatedId, changeInfo, tab) {
      if (updatedId !== tabId || changeInfo.status !== "complete") return;
      if (!tab.url || tab.url === "about:blank") return;
      finish();
    }

    chrome.tabs.onUpdated.addListener(listener); // before navigating, to not miss "complete"
    chrome.tabs.update(tabId, { url }).catch((err) => finish(err));
  });
}

/** True when the tab already shows the new page (opened after `since`) and it is usable. */
async function isPageReady(tabId, since, readySelector) {
  try {
    const [{ result }] = await chrome.scripting.executeScript({
      target: { tabId },
      args: [since, readySelector],
      func: pageReady,
    });
    return result === true;
  } catch {
    return false; // the page is still switching — not ready yet
  }
}

/** Runs inside the page. Named: tests recognise this probe by its name. */
function pageReady(since, selector) {
  if (performance.timeOrigin < since) return false; // still the previous page
  if (document.readyState === "loading") return false;
  if (!selector) return true;
  return Boolean(
    document.querySelector(selector) ||
      document.querySelector('input[type="password"], input[name="pass"]') ||
      location.pathname.includes("checkpoint"),
  );
}

async function parseTab(tabId, scrollSteps, timeBudgetMs = null, knownUrls = []) {
  const target = { tabId };
  await chrome.scripting.executeScript({ target, files: CONTENT_SCRIPTS });
  const [{ result }] = await chrome.scripting.executeScript({
    target,
    args: [scrollSteps, timeBudgetMs, knownUrls],
    func: async (steps, budget, known) => {
      const state = globalThis.FLM.pageState();
      if (state !== "ok") return { status: state, posts: [] };
      return globalThis.FLM.parseFeed({ scrollSteps: steps, timeBudgetMs: budget ?? undefined, knownUrls: known });
    },
  });
  return result;
}

async function setBadge(text, color) {
  await chrome.action.setBadgeText({ text });
  if (text) await chrome.action.setBadgeBackgroundColor({ color });
}
