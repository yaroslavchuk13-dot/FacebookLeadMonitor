// Reads an author's profile page and returns numbers/flags only (no names, no text, no photos).
// Classic content script; exposes FLM.extractProfileSignals (pure, unit-tested) and FLM.parseProfile.
(() => {
  const UNAVAILABLE_RE =
    /this content isn't available|this page isn't available|content isn.t available right now|цей вміст (?:зараз )?недоступний|ця сторінка недоступна|этот контент сейчас недоступен|страница недоступна/i;
  const LOCKED_RE =
    /locked (?:his|her|their) profile|profile is locked|заблокував(?:ла)? свій профіль|закрив(?:ла)? свій профіль|закрыл(?:а)? свой профиль/i;
  const PAGE_RE = /(?:^|\n)\s*(?:Page|Сторінка|Страница)\s*·/i;
  // "350 friends" (not "12 mutual friends": a word between number and "friends" does not match)
  const FRIENDS_RE = /(\d[\d,.]*\s?[KkКк]?)\s*(?:friends|друз(?:ів|і|я|ей))(?![\w])/i;
  const FOLLOWERS_RE = /(\d[\d,.]*\s?[KkКкMм]?)\s*(?:followers|підписник\w*|подписчик\w*)/i;
  const JOINED_RE =
    /(?:joined facebook in|joined|member since|приєднал\w* до facebook|на facebook з|присоединил\w* к facebook)[^\d\n]{0,20}((?:19|20)\d{2})/i;
  // The profile info block: "Intro" (old layout) or "Personal details" / "Education" / "Work" (new).
  const INTRO_HEADING_RE =
    /(?:^|\n)\s*(?:Intro|Personal details|Education|Work|Інформація|Коротко|Особисті дані|Особисті відомості|Освіта|Робота|Информация|Личные данные|Образование|Работа)\s*(?:\n|$)/i;
  const INTRO_LINE_RE =
    /^(?:lives in|from|works at|worked at|studied at|studies at|went to|goes to|married|in a relationship|single|engaged|живе в|з міста|родом з|працює|працював|навча\w*|живет в|из города|работает|работал|учил\w*|учится)\b/i;
  // "Education" lists schools as plain lines: count the line right after the heading as an item.
  const EDUCATION_HEADING_RE = /^(?:Education|Освіта|Образование)$/i;

  /** "1.2K" -> 1200, "1,234" -> 1234, "350" -> 350. */
  function parseCount(raw) {
    const text = String(raw).trim().toLowerCase().replace(/\s/g, "");
    const multiplier = /[kк]$/.test(text) ? 1000 : /[mм]$/.test(text) ? 1000000 : 1;
    const number = text.replace(/[kкmм]$/, "");
    const value = multiplier === 1 ? Number(number.replace(/[,.]/g, "")) : Number(number.replace(",", "."));
    return Number.isFinite(value) ? Math.round(value * multiplier) : null;
  }

  /** avatarHref: URL of the main profile picture, if found. */
  function hasRealPhoto(avatarHref) {
    if (!avatarHref) return null;
    if (/rsrc\.php|\/static\.|default|silhouette/i.test(avatarHref)) return false;
    // Facebook's grey default avatar is served from scontent too, with this asset type.
    if (/\/t1\.30497-1\//.test(avatarHref)) return false;
    if (/scontent|fbcdn\.net\/v\//i.test(avatarHref)) return true;
    return null;
  }

  function extractProfileSignals(text, avatarHref) {
    const body = String(text ?? "");
    if (!body.trim() || UNAVAILABLE_RE.test(body)) return { status: "unavailable" };

    const friends = body.match(FRIENDS_RE);
    const followers = body.match(FOLLOWERS_RE);
    const joined = body.match(JOINED_RE);
    let introItems = null;
    if (INTRO_HEADING_RE.test(body)) {
      const lines = body.split("\n").map((line) => line.trim()).filter(Boolean);
      introItems = lines.filter((line) => INTRO_LINE_RE.test(line)).length;
      const educationAt = lines.findIndex((line) => EDUCATION_HEADING_RE.test(line));
      if (educationAt >= 0 && lines[educationAt + 1] && !INTRO_LINE_RE.test(lines[educationAt + 1])) {
        introItems += 1; // a school listed under "Education"
      }
    }
    return {
      status: "ok",
      has_photo: hasRealPhoto(avatarHref),
      friends: friends ? parseCount(friends[1]) : null,
      followers: followers ? parseCount(followers[1]) : null,
      joined_year: joined ? Number(joined[1]) : null,
      intro_items: introItems,
      is_locked: LOCKED_RE.test(body),
      is_page: PAGE_RE.test(body),
    };
  }

  // Top bar, chat sidebar, menus: never the profile (the bot's own avatar lives there).
  const NOT_PROFILE = '[role="banner"], [role="navigation"], [role="complementary"], [role="dialog"]';
  const MAX_CLIMB = 30;

  /**
   * The part of the page with the profile: the smallest block around the name (h1) that also
   * holds the info section ("Personal details" / "Intro"), or at least the friend/follower count.
   * `[role="main"]` alone is not enough: Facebook may put the header outside of it.
   */
  function profileRoot(doc = document) {
    const heading = [...doc.querySelectorAll("h1")].find((h) => !h.closest(NOT_PROFILE) && h.innerText?.trim());
    if (!heading) return doc.querySelector('[role="main"]') ?? doc.body;
    let withCounts = null;
    let el = heading;
    for (let i = 0; i < MAX_CLIMB && el.parentElement && el !== doc.body; i += 1) {
      el = el.parentElement;
      const text = el.innerText ?? "";
      if (INTRO_HEADING_RE.test(text)) return el;
      if (!withCounts && (FRIENDS_RE.test(text) || FOLLOWERS_RE.test(text))) withCounts = el;
    }
    return withCounts ?? doc.querySelector('[role="main"]') ?? doc.body;
  }

  /** Displayed size of an <svg> picture: its layout box, else its width attribute. */
  function pictureSize(image) {
    const svg = image.closest("svg") ?? image;
    const box = svg.getBoundingClientRect?.();
    if (box && box.width > 0) return box.width;
    return Number(svg.getAttribute?.("width")) || 0;
  }

  /**
   * The main profile picture: the biggest round <svg><image> of the profile (about 170 px);
   * authors' avatars in posts are 40 px, the bot's own avatar in the top bar is excluded.
   */
  function findAvatarHref(root) {
    const ownImages = (selector) => [...root.querySelectorAll(selector)].filter((i) => !i.closest(NOT_PROFILE));
    const labelled = ownImages('[aria-label*="profile picture" i] image, [aria-label*="фото профілю" i] image');
    const images = labelled.length ? labelled : ownImages("svg image");
    const biggest = images.reduce((best, image) => (!best || pictureSize(image) > pictureSize(best) ? image : best), null);
    return biggest?.getAttribute("xlink:href") ?? biggest?.getAttribute("href") ?? null;
  }

  function parseProfile() {
    const root = profileRoot();
    const avatarHref = findAvatarHref(root);
    const signals = extractProfileSignals(root.innerText, avatarHref);
    // For the popup test only: the image asset type ("t39.30808-1" photo, "t1.30497-1" default).
    signals.avatar_kind = avatarHref ? (avatarHref.match(/\/v\/(t[\d.-]+)\//)?.[1] ?? "other") : "not found";
    return signals;
  }

  globalThis.FLM = Object.assign(globalThis.FLM ?? {}, {
    extractProfileSignals,
    parseProfile,
    profileInternals: { profileRoot, findAvatarHref }, // unit tests only
  });
})();
