// Plain-language Telegram alerts for a failed group visit: what happened, why, what to do.
// Pure functions, no chrome.* API (unit-tested in Node).

/** Failures in a row after which a second, "it keeps failing" alert is sent. */
export const REPEATED_FAILURES = 3;

const MAX_URL = 120;

/** Path of the page Facebook opened instead of the group: "/home.php", "/login/", "/". */
function pagePath(pageUrl) {
  try {
    return new URL(pageUrl).pathname.toLowerCase();
  } catch {
    return "";
  }
}

const shortUrl = (url) => (url.length > MAX_URL ? `${url.slice(0, MAX_URL)}…` : url);

/** { what, why, todo } for one failed visit. */
export function explainFailure(visit) {
  const error = String(visit?.error ?? "");
  if (visit?.status === "no_feed") {
    return {
      what: "не видно стрічки постів",
      why: "акаунт не в цій групі, групу закрили, або Facebook змінив сторінку",
      todo: "перевірте у віддаленому екрані, що ви в цій групі",
    };
  }
  if (visit?.status === "not_group") {
    const url = visit.pageUrl ? shortUrl(visit.pageUrl) : "невідома сторінка";
    const path = pagePath(visit.pageUrl ?? "");
    if (path.includes("login") || path.includes("recover")) {
      return {
        what: `Facebook відкрив сторінку входу (${url})`,
        why: "акаунт вийшов із Facebook",
        todo: "увійдіть у Facebook через віддалений екран",
      };
    }
    if (path.includes("checkpoint")) {
      return {
        what: `Facebook відкрив перевірку безпеки (${url})`,
        why: "Facebook підозрює автоматизацію",
        todo: "пройдіть перевірку через віддалений екран",
      };
    }
    if (path === "/" || path === "/home.php" || path === "") {
      return {
        what: `замість групи Facebook відкрив головну сторінку (${url})`,
        why: "Facebook обмежує часті переходи, або група недоступна",
        todo: "нічого, програма повторить сама; якщо повторюється — відкрийте групу вручну у віддаленому екрані",
      };
    }
    return {
      what: `замість групи відкрилась інша сторінка (${url})`,
      why: "Facebook перенаправив з групи",
      todo: "нічого, програма повторить сама; якщо повторюється — надішліть цю адресу розробнику",
    };
  }
  if (/не завантажилась/.test(error)) {
    return {
      what: "Facebook не відкрив сторінку групи за 45 с",
      why: "сервер перевантажений або Facebook гальмує",
      todo: "нічого, програма повторить сама; якщо таке часто — сервер заслабкий",
    };
  }
  if (/Frame with ID|was removed|не вдалося прочитати/i.test(error)) {
    return {
      what: "сторінка перезавантажилась під час читання",
      why: "Facebook оновив сторінку сам",
      todo: "нічого, програма повторить сама",
    };
  }
  if (/No tab with id|tab was closed/i.test(error)) {
    return {
      what: "вкладку моніторингу закрито",
      why: "вкладку закрили вручну або Chromium перезапустився",
      todo: "нічого, програма відкриє нову вкладку сама",
    };
  }
  return {
    what: `технічна помилка: ${error || visit?.status || "невідомо"}`,
    why: "невідома",
    todo: "нічого, програма повторить сама; якщо повторюється — надішліть це повідомлення розробнику",
  };
}

/** Alert text for the first failure in a row. */
export function failureMessage(groupId, visit) {
  const { what, why, todo } = explainFailure(visit);
  return `Група ${groupId}: ${what}.\nПричина: ${why}.\nЩо робити: ${todo}.`;
}

/** Alert text when the same group keeps failing. */
export function repeatedFailureMessage(groupId, visit, failures, retryMinutes) {
  const { what } = explainFailure(visit);
  const minutes = Math.max(1, Math.round((failures - 1) * retryMinutes));
  return (
    `Група ${groupId} не відкривається вже ${failures} рази поспіль (~${minutes} хв).\n` +
    `Остання помилка: ${what}.\n` +
    "Що робити: відкрийте цю групу у віддаленому екрані й перевірте, що вона працює."
  );
}
