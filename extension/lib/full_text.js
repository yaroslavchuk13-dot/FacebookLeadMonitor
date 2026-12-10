// Full text of a post cut by "See more": the extension opens the post's own page and reads it there.
// Pure helpers, unit-tested in Node (tests/js/full_text.test.mjs).

export const FULL_TEXT_PER_VISIT = 1; // post pages opened after one group visit (account load)
export const FULL_TEXT_ATTEMPTS = 2; // tries to read one post page before the alert
const SAMPLE_CHARS = 60;

const letters = (text) => String(text ?? "").replace(/\s+/g, "").length;

/**
 * A piece of the cut text to recognise the post on its own page: its longest line, without the
 * "…" Facebook puts where it cut the text.
 */
export function sampleLine(text) {
  const lines = String(text ?? "")
    .split("\n")
    .map((line) => line.replace(/(?:…|\.\.\.)\s*$/, "").trim())
    .filter(Boolean);
  const longest = lines.reduce((best, line) => (line.length > best.length ? line : best), "");
  return longest.slice(0, SAMPLE_CHARS);
}

const STATUS_REASONS = {
  login_required: "Facebook просить увійти в акаунт",
  checkpoint: "Facebook показав перевірку акаунта (checkpoint)",
};

/**
 * What reading the post page gave: { ok: true, text, truncated } when the text is longer than the
 * cut one, otherwise { ok: false, reason } (in plain words, for the alert).
 */
export function fullTextOutcome(cutText, read) {
  if (!read || read.status !== "ok") {
    const reason = STATUS_REASONS[read?.status] ?? read?.reason ?? "сторінку поста не вдалося прочитати";
    return { ok: false, reason };
  }
  if (letters(read.text) > letters(cutText)) return { ok: true, text: read.text, truncated: Boolean(read.truncated) };
  if (read.button) {
    const where = read.button.inText ? "у тексті поста" : "поза блоком тексту поста";
    return { ok: false, reason: `кнопка «${read.button.label}» є (${where}), але після кліку текст не розгорнувся` };
  }
  return { ok: false, reason: "на сторінці поста текст не довший, ніж у стрічці групи" };
}

/** Alert for the tech support bot: what, why, what to do. The server caps it at 500 chars. */
export function fullTextFailureMessage(groupId, postUrl, reason, attempts) {
  return (
    `Група ${groupId}: не вдалося прочитати повний текст поста (${attempts} спроби).\n` +
    `Пост: ${postUrl}\n` +
    `Причина: ${reason}.\n` +
    "Що робити: відкрийте пост і перевірте «See more». Бот іде далі і спробує знову " +
    "при наступній перевірці групи; поки текст не прочитано, лід із цього поста може не прийти."
  ).slice(0, 500);
}
