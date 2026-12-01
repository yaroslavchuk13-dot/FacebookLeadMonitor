// Run: node --test tests/js/
import assert from "node:assert/strict";
import { test } from "node:test";

import { explainFailure, failureMessage, repeatedFailureMessage } from "../../extension/lib/failures.js";

const notGroup = (pageUrl) => ({ status: "not_group", pageUrl });
const error = (message) => ({ status: "error", error: message });

test("every failure type gets its own plain explanation", () => {
  const cases = [
    [error("сторінка не завантажилась за 45 с"), /за 45 с/],
    [error("Frame with ID 0 was removed."), /перезавантажилась під час читання/],
    [error("сторінку не вдалося прочитати (вкладка перезавантажилась)"), /перезавантажилась під час читання/],
    [error("No tab with id: 12."), /вкладку моніторингу закрито/],
    [{ status: "no_feed" }, /не видно стрічки/],
    [notGroup("https://www.facebook.com/home.php"), /головну сторінку/],
    [notGroup("https://www.facebook.com/"), /головну сторінку/],
    [notGroup("https://www.facebook.com/login/?next=x"), /сторінку входу/],
    [notGroup("https://www.facebook.com/checkpoint/123/"), /перевірку безпеки/],
    [notGroup("https://www.facebook.com/watch/"), /інша сторінка \(https:\/\/www\.facebook\.com\/watch\/\)/],
    [error("something new"), /технічна помилка: something new/],
  ];
  for (const [visit, expected] of cases) {
    const { what, why, todo } = explainFailure(visit);
    assert.match(what, expected, JSON.stringify(visit));
    assert.ok(why && todo, "cause and action are always filled");
  }
});

test("alert text: group id, what happened, cause, what to do; fits the 500-char limit", () => {
  const long = notGroup(`https://www.facebook.com/${"x".repeat(400)}`);
  const message = failureMessage("955655986195899", long);
  assert.match(message, /^Група 955655986195899: .+\.\nПричина: .+\.\nЩо робити: .+\.$/);
  assert.ok(message.length <= 500, `${message.length} chars`);
});

test("repeated failure alert says how long the group has been failing", () => {
  const message = repeatedFailureMessage("g1", error("сторінка не завантажилась за 45 с"), 3, 10);
  assert.match(message, /^Група g1 не відкривається вже 3 рази поспіль \(~20 хв\)\./);
  assert.match(message, /Остання помилка: Facebook не відкрив сторінку групи за 45 с/);
});
