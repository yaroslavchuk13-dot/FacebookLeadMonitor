// Run: node --test tests/js/
// "See more" clicks on a fake page: only the post's own text is expanded, never a reel.
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

// --- a tiny fake DOM: elements know which of the parser's selectors they match ----------------

class El {
  constructor(tags = [], { text = "", onClick = null } = {}) {
    this.tags = new Set(tags);
    this.innerText = text;
    this.children = [];
    this.parentElement = null;
    this.onClick = onClick;
    this.clicks = 0;
  }
  add(...children) {
    for (const child of children) {
      child.parentElement = this;
      this.children.push(child);
    }
    return this;
  }
  matches(selector) {
    return selector.split(",").some((part) => this.tags.has(part.trim()));
  }
  closest(selector) {
    for (let el = this; el; el = el.parentElement) if (el.matches(selector)) return el;
    return null;
  }
  querySelectorAll(selector) {
    const found = [];
    const walk = (el) => {
      for (const child of el.children) {
        if (child.matches(selector)) found.push(child);
        walk(child);
      }
    };
    walk(this);
    return found;
  }
  querySelector(selector) {
    return this.querySelectorAll(selector)[0] ?? null;
  }
  click() {
    this.clicks += 1;
    this.onClick?.();
  }
}

const BUTTON = '[role="button"]';
const MESSAGE = '[data-ad-comet-preview="message"]';
const REEL = 'a[href*="/reel/"]';
const GROUP = "/groups/123/";

globalThis.location = { origin: "https://www.facebook.com", pathname: GROUP };
globalThis.history = { back: () => { location.pathname = GROUP; } };
globalThis.setTimeout = (fn) => { fn(); return 0; }; // no real waiting in tests

await import("../../extension/content/post_links.js");
await import("../../extension/content/feed_parser.js");
const { clickButtons, isTruncated } = globalThis.FLM.feedInternals;
const { isSeeMoreButton } = globalThis.FLM.postLinks;

beforeEach(() => {
  location.pathname = GROUP;
});

const seeMore = (onClick) => new El([BUTTON], { text: "See more", onClick });

test("'See more' of the post text is clicked, the one of a reel in the post is not", async () => {
  const textButton = seeMore();
  const reelButton = seeMore(() => { location.pathname = "/reel/1870261434102816/"; });
  const post = new El().add(
    new El([MESSAGE]).add(textButton),
    new El([REEL]).add(reelButton),
  );
  assert.equal(await clickButtons([post], isSeeMoreButton), 1);
  assert.equal(textButton.clicks, 1);
  assert.equal(reelButton.clicks, 0);
  assert.equal(location.pathname, GROUP);
});

test("a reel caption outside the text block does not make the post look cut", () => {
  const post = new El().add(new El([MESSAGE]), new El().add(seeMore()));
  assert.equal(isTruncated(post), false);
  const cut = new El().add(new El([MESSAGE]).add(seeMore()));
  assert.equal(isTruncated(cut), true);
});

test("a post without a text block: no click at all when it has a reel or a video", async () => {
  const button = seeMore();
  const withVideo = new El().add(button, new El(["video"]));
  assert.equal(await clickButtons([withVideo], isSeeMoreButton), 0);
  const plain = new El().add(seeMore());
  assert.equal(await clickButtons([plain], isSeeMoreButton), 1);
});

test("a click that still opens another page: back to the group, that post is not clicked again", async () => {
  const backs = [];
  globalThis.history.back = () => { backs.push(location.pathname); location.pathname = GROUP; };
  const sneaky = seeMore(() => { location.pathname = "/reel/42/"; });
  const post = new El().add(new El([MESSAGE]).add(sneaky));
  await clickButtons([post], isSeeMoreButton);
  assert.deepEqual(backs, ["/reel/42/"]);
  assert.equal(location.pathname, GROUP);
  assert.equal(await clickButtons([post], isSeeMoreButton), 0);
  assert.equal(isTruncated(post), false); // not read again and again
});

test("a click that opened another page is reported once: the button, the page, inside the text or not", async () => {
  globalThis.FLM_LEFT_PAGE.splice(0);
  globalThis.history.back = () => { location.pathname = GROUP; };
  const button = new El([BUTTON], { text: " More ", onClick: () => { location.pathname = "/reel/7/"; } });
  await clickButtons([new El().add(new El([MESSAGE]).add(button))], isSeeMoreButton);
  assert.deepEqual(globalThis.FLM_LEFT_PAGE, [
    { button: "More", page: `${location.origin}/reel/7/`, post: null, inText: true },
  ]);
});

test("'More' under a video post's text is clicked like 'See more'", async () => {
  const more = new El([BUTTON], { text: "More" });
  const post = new El().add(new El([MESSAGE]).add(more), new El(["video"]));
  assert.equal(isTruncated(post), true);
  assert.equal(await clickButtons([post], isSeeMoreButton), 1);
});
