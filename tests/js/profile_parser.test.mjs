// Run: node --test tests/js/
import assert from "node:assert/strict";
import { test } from "node:test";

import "../../extension/content/profile_parser.js"; // classic script: fills globalThis.FLM

const { extractProfileSignals } = globalThis.FLM;
const PHOTO = "https://scontent-lhr8-1.xx.fbcdn.net/v/t39.30808-1/photo.jpg";
const DEFAULT = "https://static.xx.fbcdn.net/rsrc.php/v3/yo/r/default.png";

test("normal person profile", () => {
  const text = [
    "Ivan Petrenko",
    "1.2K friends",
    "Intro",
    "Works at Fire Protection Ltd",
    "Lives in London, United Kingdom",
    "From Kyiv, Ukraine",
    "Joined Facebook in 2013",
  ].join("\n");
  assert.deepEqual(extractProfileSignals(text, PHOTO), {
    status: "ok",
    has_photo: true,
    friends: 1200,
    followers: null,
    joined_year: 2013,
    intro_items: 3,
    is_locked: false,
    is_page: false,
  });
});

test("suspicious profile: default avatar, few friends, empty intro", () => {
  const s = extractProfileSignals("Jobs London UK\n7 friends\nIntro\nNo intro to show", DEFAULT);
  assert.equal(s.has_photo, false);
  assert.equal(s.friends, 7);
  assert.equal(s.intro_items, 0);
});

test("mutual friends are not the friend count", () => {
  assert.equal(extractProfileSignals("12 mutual friends", PHOTO).friends, null);
  assert.equal(extractProfileSignals("350 friends • 12 mutual", PHOTO).friends, 350);
  assert.equal(extractProfileSignals("1,234 друзів", PHOTO).friends, 1234);
});

test("no Intro section -> intro unknown (not 'empty')", () => {
  assert.equal(extractProfileSignals("Ivan\n300 friends", PHOTO).intro_items, null);
});

test("unavailable, locked, business page", () => {
  assert.deepEqual(extractProfileSignals("This content isn't available right now", null), { status: "unavailable" });
  assert.deepEqual(extractProfileSignals("", null), { status: "error" });
  assert.equal(extractProfileSignals("Ivan locked his profile", PHOTO).is_locked, true);
  const page = extractProfileSignals("DBS Fire Ltd\nPage · Construction company\n2.5K followers", PHOTO);
  assert.equal(page.is_page, true);
  assert.equal(page.followers, 2500);
});

test("unknown avatar url -> photo unknown", () => {
  assert.equal(extractProfileSignals("Ivan\n300 friends", null).has_photo, null);
  assert.equal(extractProfileSignals("Ivan\n300 friends", "https://example.com/x.png").has_photo, null);
});

test("new layout: 'Personal details' and 'Education' (real profile from 24.11.2026)", () => {
  const text = [
    "Cristina Iza",
    "1.5K friends",
    "London · C.N.E.T. - Colegiul Național",
    "All", "About", "Friends", "Photos", "Reels", "More",
    "Personal details",
    "Lives in London, United Kingdom",
    "From Târgu Jiu",
    "Education",
    "C.N.E.T. - Colegiul Național \"Ecaterina Teodoroiu\" Târgu Jiu",
    "Posts",
  ].join("\n");
  const s = extractProfileSignals(text, PHOTO);
  assert.equal(s.friends, 1500);
  assert.equal(s.intro_items, 3);
  assert.equal(s.has_photo, true);
});

test("Facebook's grey default avatar is not a real photo", () => {
  const defaultAvatar =
    "https://scontent-lhr6-1.xx.fbcdn.net/v/t1.30497-1/453178253_471506465671661_2781666950760530985_n.png?stp=dst-png_s200x200&_nc_cat=1";
  assert.equal(extractProfileSignals("Тьома Крутой\nGroup posts", defaultAvatar).has_photo, false);
});

test("header with followers and 'Personal details' (real profile from 05.12.2026)", () => {
  const text = [
    "Nicolae Ion",
    "34K followers • 1K following",
    "Digital creator · Râmnicu Vâlcea",
    "All", "About", "Reels", "Photos", "Friends", "More",
    "Personal details",
    "Lives in Râmnicu Vâlcea",
    "From Râmnicu Vâlcea",
    "Family",
  ].join("\n");
  const p = extractProfileSignals(text, PHOTO);
  assert.equal(p.followers, 34000);
  assert.equal(p.friends, null);
  assert.equal(p.intro_items, 2);
  assert.equal(p.has_photo, true);
});

test("a shared deleted post does not make the profile unavailable", () => {
  const s = extractProfileSignals("Ivan\n500 friends\nPosts\nThis content isn't available right now", PHOTO);
  assert.equal(s.status, "ok");
  assert.equal(s.friends, 500);
});

test("Ukrainian interface", () => {
  const text = "Іван\n1 234 друзі\nКоротко\nЖиве в Лондоні\nПрацює в Fire Ltd\nПриєднався до Facebook у 2013";
  const s = extractProfileSignals(text, PHOTO);
  assert.equal(s.friends, 1234);
  assert.equal(s.intro_items, 2);
  assert.equal(s.joined_year, 2013);
  assert.equal(extractProfileSignals("Іван\n1,2 тис. друзів", PHOTO).friends, 1200);
});

test("friends in common and friend requests are not the friend count", () => {
  assert.equal(extractProfileSignals("5 friends in common", PHOTO).friends, null);
  assert.equal(extractProfileSignals("15 friends in common", PHOTO).friends, null);
  assert.equal(extractProfileSignals("3 friend requests", PHOTO).friends, null);
  assert.equal(extractProfileSignals("Ivan\n1 friend", PHOTO).friends, 1);
});

test("intro: posts are not counted, unknown lines are not 'empty'", () => {
  const intro = (...lines) => extractProfileSignals(["Ivan", "20 friends", "Intro", ...lines].join("\n"), PHOTO).intro_items;
  assert.equal(intro("No intro to show", "Posts", "From Monday we need 2 men", "Single"), 0);
  assert.equal(intro("Owner at DBS Fire", "Lives in London", "Posts"), 2);
  assert.equal(intro("Dad of three, fire doors all day", "Posts"), null);
});

// --- which part of the page is read: a tiny fake DOM ----------------------------------------

class Node {
  constructor(tag, { text = "", attrs = {}, role = null, width = 0 } = {}) {
    Object.assign(this, { tag, ownText: text, attrs, role, width, children: [], parentElement: null });
  }
  add(...kids) {
    for (const kid of kids) {
      kid.parentElement = this;
      this.children.push(kid);
    }
    return this;
  }
  get innerText() {
    return [this.ownText, ...this.children.map((c) => c.innerText)].filter(Boolean).join("\n");
  }
  matches(selector) {
    return selector.split(",").some((part) => {
      const sel = part.trim();
      const role = sel.match(/^\[role="(\w+)"\]$/);
      if (role) return this.role === role[1];
      if (sel === "svg image") return this.tag === "image" && Boolean(this.closest("svg"));
      return sel === this.tag;
    });
  }
  closest(selector) {
    for (let el = this; el; el = el.parentElement) if (el.matches(selector)) return el;
    return null;
  }
  querySelectorAll(selector) {
    const found = [];
    const walk = (el) => el.children.forEach((c) => { if (c.matches(selector)) found.push(c); walk(c); });
    walk(this);
    return found;
  }
  querySelector(selector) {
    return this.querySelectorAll(selector)[0] ?? null;
  }
  getAttribute(name) {
    return this.attrs[name] ?? null;
  }
  getBoundingClientRect() {
    return { width: this.width };
  }
}

const picture = (href, width) => new Node("svg", { width }).add(new Node("image", { attrs: { "xlink:href": href } }));
const BOT_AVATAR = "https://scontent.xx.fbcdn.net/v/t1.30497-1/default.jpg";

function profilePage() {
  const body = new Node("body");
  const header = new Node("div").add(
    picture(PHOTO, 168),
    new Node("h1", { text: "Nicolae Ion" }),
    new Node("div", { text: "34K followers • 1K following" }),
  );
  const details = new Node("div").add(
    new Node("div", { text: "Personal details" }),
    new Node("div", { text: "Lives in Râmnicu Vâlcea" }),
    new Node("div", { text: "From Râmnicu Vâlcea" }),
  );
  const posts = new Node("div").add(picture("https://scontent.xx.fbcdn.net/v/t39.30808-1/small.jpg", 40));
  body.add(
    new Node("div", { role: "banner" }).add(picture(BOT_AVATAR, 40)), // the bot's own avatar
    new Node("div", { role: "main" }).add(new Node("div", { text: "Posts" })), // main without the profile
    new Node("div").add(header, new Node("div").add(details, posts)),
  );
  return body;
}

test("the profile is read around its name, not from [role=main] or the top bar", () => {
  const body = profilePage();
  const { profileRoot, findAvatarHref } = globalThis.FLM.profileInternals;
  const root = profileRoot({ body, querySelectorAll: (s) => body.querySelectorAll(s), querySelector: (s) => body.querySelector(s) });
  const p = extractProfileSignals(root.innerText, findAvatarHref(root));
  assert.equal(p.has_photo, true); // the 168 px picture, not the bot's grey avatar
  assert.equal(p.followers, 34000);
  assert.equal(p.intro_items, 2);
});
