// Settings and monitor state in chrome.storage.local, shared by popup and background.

export const DEFAULT_SETTINGS = { token: "", port: 8765, groupIds: [] };

export const DEFAULT_MONITOR = {
  running: false,
  lastIndex: -1, // index of the last visited group
  tabId: null, // the tab the monitor uses for Facebook
  nextRunAt: null, // ms timestamp of the next visit
  lastRun: null, // { groupId, at, status, found, sent, error }
  postsSent: 0,
  groupFailures: {}, // groupId -> consecutive failures (to avoid repeated alerts)
  groupLastVisit: {}, // groupId -> ms of the last successful visit (deep scan after a break)
  groupRetryAt: {}, // groupId -> ms: a failed group is not retried before this time
  groupAliases: {}, // numeric group id -> group id from the settings (when saved by name)
  knownPosts: {}, // groupId -> post links already sent (the parser skips them)
  lastProfileCheckAt: null, // ms: profile checks go before overdue groups at most once a minute
  notifyQueue: [], // groups with a new post seen in Facebook notifications, visited first
  seenNotifications: [], // keys of notifications already handled
  lastNotificationsCheck: null, // ms
  notificationsInfo: null, // { at, found, queued, status } for the popup
  alert: null, // { kind, message, at } — shown in the popup until the next start
  stoppedByUser: false, // "Stop" pressed: the server autostart must not start it again
};

export async function loadSettings() {
  const { settings } = await chrome.storage.local.get("settings");
  return { ...DEFAULT_SETTINGS, ...settings };
}

export async function saveSettings(settings) {
  await chrome.storage.local.set({ settings });
}

export async function loadMonitor() {
  const { monitor } = await chrome.storage.local.get("monitor");
  return { ...DEFAULT_MONITOR, ...monitor };
}

/** Merges `patch` into the stored monitor state and returns the new state. */
export async function updateMonitor(patch) {
  const monitor = { ...(await loadMonitor()), ...patch };
  await chrome.storage.local.set({ monitor });
  return monitor;
}

export async function loadOutbox() {
  const { outbox } = await chrome.storage.local.get("outbox");
  return outbox ?? [];
}

export async function saveOutbox(outbox) {
  await chrome.storage.local.set({ outbox });
}
