// Background service worker: wires Chrome events to the monitor.
import {
  ALARM_NAME,
  resumeIfRunning,
  runTick,
  startMonitor,
  stopByUser,
  watchdog,
  WATCHDOG_ALARM,
} from "./monitor.js";
import { mergeServerConfig, SERVER_CONFIG_FILE, shouldAutostart } from "../lib/server_config.js";
import { loadMonitor, loadSettings, saveSettings } from "../lib/storage.js";

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === ALARM_NAME) runTick();
  if (alarm.name === WATCHDOG_ALARM) watchdog();
});

// Every service worker start (browser start, extension reload or update):
// apply the server settings file (if any), then make sure a running monitor keeps going.
boot().catch((err) => console.error("Start-up failed", err));

async function boot() {
  const config = await readServerConfig();
  if (config) {
    await saveSettings(mergeServerConfig(await loadSettings(), config));
    if (shouldAutostart(config, await loadMonitor())) {
      await startMonitor();
      return;
    }
  }
  await resumeIfRunning();
}

/** extension/server_config.json written by the server container; null on a normal PC. */
async function readServerConfig() {
  try {
    const response = await fetch(chrome.runtime.getURL(SERVER_CONFIG_FILE));
    return response.ok ? await response.json() : null;
  } catch {
    return null;
  }
}
// These listeners make Chrome start the service worker on browser start / extension
// update even if no alarm survived; the call above then does the work.
chrome.runtime.onStartup.addListener(() => {});
chrome.runtime.onInstalled.addListener(() => {});

// Messages from the popup: { type: "monitor:start" | "monitor:stop" }.
chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (sender.id !== chrome.runtime.id) return false;
  const handlers = {
    "monitor:start": () => startMonitor(),
    "monitor:stop": () => stopByUser().then(() => ({ ok: true })),
  };
  const handler = handlers[message?.type];
  if (!handler) return false;
  handler()
    .then(sendResponse)
    .catch((err) => sendResponse({ ok: false, error: err.message }));
  return true; // async response
});
