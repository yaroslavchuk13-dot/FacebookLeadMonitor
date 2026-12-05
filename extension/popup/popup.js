// Popup: monitor control and status, settings, parsing test.
import { parseGroupId, parseGroupList } from "../lib/groups.js";
import { catchUpBudgetMs, catchUpProgress } from "../lib/scheduler.js";
import { loadMonitor, loadOutbox, loadSettings, saveSettings } from "../lib/storage.js";

const TEST_SCRIPTS = ["content/post_links.js", "content/feed_parser.js"];
const REQUEST_TIMEOUT_MS = 3000;

const STATUS_TEXT = {
  ok: "ok",
  no_feed: "стрічку не знайдено",
  not_group: "це не сторінка групи",
  checkpoint: "checkpoint",
  login_required: "потрібен вхід",
  error: "помилка",
};

const $ = (id) => document.getElementById(id);

function showMessage(id, text, kind = "") {
  const el = $(id);
  el.textContent = text;
  el.className = `message ${kind}`;
}

const formatTime = (ms) => new Date(ms).toLocaleTimeString("uk-UA");

// --- monitor ---------------------------------------------------------------------------

let currentMonitor = null;
let outboxSize = 0;
let currentGroupIds = [];
// A new post must reach Telegram within 3 minutes.
const TARGET_SEC = 180;

function renderMonitor() {
  const m = currentMonitor;
  if (!m) return;
  const state = $("monitor-state");
  state.textContent = m.running ? "● Працює" : "○ Зупинено";
  state.className = `state ${m.running ? "running" : "stopped"}`;
  $("start").disabled = m.running;
  $("stop").disabled = !m.running;

  const lines = [];
  if (m.lastRun?.status === "paused") {
    lines.push(`⏸ Пауза: нічна (00:00–06:00) або /pause у Telegram (о ${formatTime(m.lastRun.at)}).`);
  } else if (m.lastRun) {
    const r = m.lastRun;
    lines.push(`Остання перевірка: ${r.groupName ?? r.groupId} о ${formatTime(r.at)}`);
    lines.push(`Результат: ${STATUS_TEXT[r.status] ?? r.status}, знайдено ${r.found}, надіслано ${r.sent}`);
    if (r.error) lines.push(`⚠ ${r.error}`);
  }
  if (m.running) {
    if (m.currentVisit) {
      const sec = Math.round((Date.now() - m.currentVisit.startedAt) / 1000);
      const special = {
        "профіль автора": "профіль автора (перевірка на скам)",
        "сповіщення Facebook": "сповіщення Facebook",
      };
      const what = special[m.currentVisit.groupId]
        ?? `групу ${m.currentVisit.groupId}${m.currentVisit.deep ? " (глибоко, після перерви)" : ""}`;
      lines.push(`⏳ Перевіряю ${what}… (${sec} с)`);
    } else if (m.nextRunAt) {
      const sec = Math.max(0, Math.round((m.nextRunAt - Date.now()) / 1000));
      lines.push(`Наступна перевірка через ${sec} с`);
    } else {
      lines.push("Відновлюю цикл… (до 1 хв)");
    }
  }
  // Only fresh data: notifications are off by default, an old line would only confuse.
  if (m.running && m.notificationsInfo && Date.now() - m.notificationsInfo.at < 10 * 60 * 1000) {
    const n = m.notificationsInfo;
    const problem = n.status === "ok" ? "" : ` ⚠ ${n.error ?? n.status}`;
    lines.push(
      `🔔 Сповіщення: о ${formatTime(n.at)}, груп у сповіщеннях: ${n.found}, ` +
        `нових: ${n.queued}, у черзі: ${(m.notifyQueue ?? []).length}${problem}`,
    );
  }
  if (m.running && currentGroupIds.length) {
    const { done, total } = catchUpProgress(currentGroupIds, m.groupLastVisit);
    if (done < total) {
      const perGroupSec = catchUpBudgetMs(total) / 1000 + 3; // + pause between groups
      const minutes = Math.ceil(((total - done) * perGroupSec) / 60);
      lines.push(
        `🔄 Наздоганяю пропущене: ${done} з ${total} груп (≈ ${minutes} хв). ` +
          "Далі — перевірка кожної групи щонайменше раз на 2,5 хв",
      );
    } else {
      // Freshness guarantee: how long ago the least recently checked group was checked.
      const visits = currentGroupIds.map((id) => m.groupLastVisit?.[id] ?? 0);
      const oldestSec = Math.round((Date.now() - Math.min(...visits)) / 1000);
      const ok = oldestSec <= TARGET_SEC;
      lines.push(
        `${ok ? "✅" : "⚠"} Усі ${total} груп перевірені за останні ${oldestSec} с ` +
          `(ціль — до ${TARGET_SEC} с)`,
      );
    }
  }
  lines.push(`Усього надіслано: ${m.postsSent}`);
  if (outboxSize) lines.push(`Чекають відправки (сервер недоступний): ${outboxSize}`);
  $("monitor-details").textContent = lines.join("\n");

  $("monitor-alert").textContent = m.alert
    ? `⛔ ${m.alert.message}\n(${formatTime(m.alert.at)})`
    : "";
}

async function refreshMonitor() {
  currentMonitor = await loadMonitor();
  outboxSize = (await loadOutbox()).length;
  renderMonitor();
}

async function sendCommand(type) {
  showMessage("monitor-message", "");
  const response = await chrome.runtime.sendMessage({ type });
  if (!response?.ok) showMessage("monitor-message", response?.error ?? "Невідома помилка", "error");
}

// --- settings --------------------------------------------------------------------------

function readForm() {
  const token = $("token").value.trim();
  const port = Number($("port").value);
  const { groupIds, invalidLines } = parseGroupList($("groups").value);

  const errors = [];
  if (!token) errors.push("Вкажіть токен.");
  if (!Number.isInteger(port) || port < 1024 || port > 65535) {
    errors.push("Порт має бути числом від 1024 до 65535.");
  }
  if (invalidLines.length) {
    errors.push("Не схоже на посилання на групу:\n" + invalidLines.join("\n"));
  }
  return { settings: { token, port, groupIds }, errors };
}

function fillForm(settings) {
  $("token").value = settings.token;
  $("port").value = settings.port;
  $("groups").value = settings.groupIds.map((id) => `https://www.facebook.com/groups/${id}/`).join("\n");
}

async function onSave() {
  const { settings, errors } = readForm();
  if (errors.length) return showMessage("status", errors.join("\n"), "error");
  await saveSettings(settings);
  fillForm(settings); // show the normalized list
  currentGroupIds = settings.groupIds;
  showMessage("status", `Збережено. Груп: ${settings.groupIds.length}.`, "ok");
}

async function onCheck() {
  const { settings, errors } = readForm();
  if (errors.length) return showMessage("status", errors.join("\n"), "error");
  const base = `http://127.0.0.1:${settings.port}`;
  showMessage("status", "Перевіряю…");
  try {
    const health = await fetch(`${base}/health`, { signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS) });
    if (!health.ok) throw new Error(`HTTP ${health.status}`);

    // An empty batch checks the token without sending any data.
    const auth = await fetch(`${base}/api/posts`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Extension-Token": settings.token },
      body: JSON.stringify({ posts: [] }),
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    });
    if (auth.status === 401) return showMessage("status", "Сервер працює, але токен невірний.", "error");
    if (!auth.ok) throw new Error(`HTTP ${auth.status}`);
    showMessage("status", "З'єднання є, токен правильний ✓", "ok");
  } catch (err) {
    showMessage("status", `Сервер недоступний (${err.message}).\nЗапустіть: python -m lead_monitor.server`, "error");
  }
}

// --- parsing test ----------------------------------------------------------------------

async function onParseTab() {
  const preview = $("preview");
  preview.textContent = "";
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab?.url || parseGroupId(tab.url) === null) {
    return showMessage("status", "Відкрийте сторінку Facebook-групи в поточній вкладці.", "error");
  }
  preview.textContent = "Розбираю сторінку…";
  try {
    const target = { tabId: tab.id };
    await chrome.scripting.executeScript({ target, files: TEST_SCRIPTS });
    const [{ result }] = await chrome.scripting.executeScript({
      target,
      func: () => globalThis.FLM.parseFeed(),
    });
    if (result.status !== "ok") {
      preview.textContent = `Стрічку не знайдено (${result.status}). Прокрутіть сторінку і спробуйте ще.`;
      return;
    }
    const withLink = result.posts.filter((p) => p.link_found).length;
    const header =
      `Група: ${result.groupName ?? result.groupId}\n` +
      `Дописів: ${result.posts.length} (з посиланням на допис: ${withLink})`;
    // Full text exactly as it will be sent to the server, with its length.
    const posts = result.posts.map((p, i) => {
      const author = p.author_name ?? "(анонімно)";
      const profile = p.author_profile_url ? "" : " [без профілю]";
      const link = p.link_found ? p.post_url : `${p.post_url}\n   (посилання на допис не знайдено — веде на групу)`;
      const when = p.posted_text ?? "час не знайдено";
      return `── ${i + 1}. 👤 ${author}${profile} · 🕒 ${when} (${p.text.length} символів) ──\n${p.text}\n🔗 ${link}`;
    });
    preview.textContent = [header, ...posts].join("\n\n");
  } catch (err) {
    preview.textContent = `Помилка розбору: ${err.message}`;
  }
}

const yesNo = (value) => (value === true ? "так" : value === false ? "ні" : "невідомо");

/** Shows what the scam check reads from the open author profile. */
async function onParseProfile() {
  const preview = $("preview");
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab?.url || !/^https:\/\/www\.facebook\.com\//.test(tab.url) || parseGroupId(tab.url) !== null) {
    preview.textContent = "Відкрийте профіль автора у Facebook (не групу) і натисніть ще раз.";
    return;
  }
  try {
    const target = { tabId: tab.id };
    await chrome.scripting.executeScript({ target, files: ["content/profile_parser.js"] });
    const [{ result: p }] = await chrome.scripting.executeScript({
      target,
      func: () => globalThis.FLM.parseProfile(),
    });
    if (p.status !== "ok") {
      preview.textContent = "Профіль недоступний або сторінка ще не завантажилась.";
      return;
    }
    preview.textContent = [
      "Що бачить перевірка на скам:",
      `Фото профілю: ${yesNo(p.has_photo)} (тип зображення: ${p.avatar_kind ?? "?"})`,
      `Друзів: ${p.friends ?? "невідомо"}`,
      `Підписників: ${p.followers ?? "невідомо"}`,
      `Рік реєстрації: ${p.joined_year ?? "невідомо"}`,
      `Пунктів у «Personal details»: ${p.intro_items ?? "невідомо"}`,
      `Профіль закритий: ${yesNo(p.is_locked)}`,
      `Бізнес-сторінка: ${yesNo(p.is_page)}`,
    ].join("\n");
  } catch (err) {
    preview.textContent = `Помилка: ${err.message}`;
  }
}

/** Shows which watched groups appear on the open facebook.com/notifications page. */
async function onParseNotifications() {
  const preview = $("preview");
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab?.url || !tab.url.startsWith("https://www.facebook.com/notifications")) {
    preview.textContent = "Відкрийте https://www.facebook.com/notifications і натисніть ще раз.";
    return;
  }
  try {
    const target = { tabId: tab.id };
    await chrome.scripting.executeScript({ target, files: ["content/notifications_parser.js"] });
    const [{ result }] = await chrome.scripting.executeScript({
      target,
      func: () => globalThis.FLM.parseNotifications(),
    });
    const watched = new Set(currentGroupIds);
    const aliases = currentMonitor?.groupAliases ?? {};
    const byGroup = new Map();
    for (const item of result.items) byGroup.set(item.groupId, (byGroup.get(item.groupId) ?? 0) + 1);
    const lines = [...byGroup].map(([id, n]) => {
      const known = watched.has(id) || watched.has(aliases[id]);
      const name = aliases[id] ? ` (${aliases[id]})` : "";
      return `${known ? "✅" : "▫️"} ${id}${name}: ${n}`;
    });
    preview.textContent = [
      `Посилань на групи: ${result.links}, сповіщень про групи: ${result.items.length}`,
      "✅ — група є у вашому списку, ▫️ — ні:",
      ...(lines.length ? lines : ["(жодного — увімкніть у групах Notifications → All posts)"]),
    ].join("\n");
  } catch (err) {
    preview.textContent = `Помилка: ${err.message}`;
  }
}

/** Copies a structure-only report of the open group page (no names / post text). */
async function onDiagnoseTab() {
  const preview = $("preview");
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab?.url || parseGroupId(tab.url) === null) {
    preview.textContent = "Відкрийте сторінку Facebook-групи в поточній вкладці.";
    return;
  }
  try {
    const target = { tabId: tab.id };
    await chrome.scripting.executeScript({ target, files: TEST_SCRIPTS });
    const [{ result }] = await chrome.scripting.executeScript({
      target,
      func: () => globalThis.FLM.diagnoseFeed(),
    });
    await navigator.clipboard.writeText(result);
    preview.textContent = `✓ Скопійовано в буфер обміну — вставте в чат (Ctrl+V).\n\n${result}`;
  } catch (err) {
    preview.textContent = `Помилка діагностики: ${err.message}`;
  }
}

// --- init ------------------------------------------------------------------------------

document.addEventListener("DOMContentLoaded", async () => {
  const settings = await loadSettings();
  fillForm(settings);
  currentGroupIds = settings.groupIds;
  // Open settings automatically until the extension is configured.
  $("settings-section").open = !settings.token || !settings.groupIds.length;

  $("start").addEventListener("click", () => sendCommand("monitor:start"));
  $("stop").addEventListener("click", () => sendCommand("monitor:stop"));
  $("save").addEventListener("click", onSave);
  $("check").addEventListener("click", onCheck);
  $("parse-tab").addEventListener("click", onParseTab);
  $("diagnose-tab").addEventListener("click", onDiagnoseTab);
  $("parse-profile").addEventListener("click", onParseProfile);
  $("parse-notifications").addEventListener("click", onParseNotifications);

  await refreshMonitor();
  chrome.storage.onChanged.addListener((changes, area) => {
    if (area === "local" && (changes.monitor || changes.outbox)) refreshMonitor();
  });
  setInterval(renderMonitor, 1000); // countdown to the next visit
});
