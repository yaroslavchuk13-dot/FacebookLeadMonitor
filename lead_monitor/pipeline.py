"""Post processing pipeline: post date -> keywords -> age limit -> database (dedup) -> lead handlers.

Lead handlers are async callbacks called for every new lead (log, scam check, Telegram).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from lead_monitor.core.models import FacebookPost
from lead_monitor.filters.keywords import KeywordFile, KeywordMatch
from lead_monitor.filters.pay import day_rate
from lead_monitor.filters.post_time import parse_posted_text
from lead_monitor.storage.database import Database, StoredPost

log = logging.getLogger(__name__)

LeadHandler = Callable[[StoredPost], Awaitable[None]]
FALLBACK_LINK_MARK = "flm_post="  # a group link made by the extension: the post itself has no link


async def log_lead(lead: StoredPost) -> None:
    post = lead.post
    keywords = ", ".join(lead.matched_keywords) or "(фільтр вимкнено)"
    preview = post.text[:100].replace("\n", " ")
    log.info(
        "LEAD #%d | %s | %s | keywords: %s | %s | %s",
        lead.id, post.group_name or post.group_id, post.author_name or "(анонімно)",
        keywords, post.post_url, preview,
    )


class PostProcessor:
    def __init__(
        self,
        database: Database,
        keywords: KeywordFile,
        lead_handlers: list[LeadHandler] | None = None,
        max_age_hours: float | None = None,
        min_day_rate: float = 0,
    ) -> None:
        self.database = database
        self.keywords = keywords
        self.lead_handlers = lead_handlers if lead_handlers is not None else [log_lead]
        self.max_age_hours = max_age_hours
        self.min_day_rate = min_day_rate

    async def handle_posts(self, posts: list[FacebookPost]) -> list[StoredPost]:
        """Saves new posts and calls lead handlers for new leads. Returns the new posts."""
        keyword_filter = self.keywords.get()
        now = datetime.now().astimezone()
        new_posts: list[StoredPost] = []
        too_old = 0
        low_pay = 0
        for post in posts:
            if post.posted_at is None and post.posted_text:
                posted_at = parse_posted_text(post.posted_text, now)
                if posted_at is not None:
                    post = post.model_copy(update={"posted_at": posted_at})
            match = keyword_filter.match(post.text)
            if match.is_lead and self._is_too_old(post, now):
                # Old post seen for the first time (e.g. deeper scrolling): keep it, do not notify.
                match = KeywordMatch(is_lead=False, matched=match.matched)
                too_old += 1
            if match.is_lead and self._pays_too_little(post.text):
                match = KeywordMatch(is_lead=False, matched=match.matched)
                low_pay += 1
            stored = await asyncio.to_thread(self.database.add_post, post, match)
            if stored is not None:
                new_posts.append(stored)

        leads = [p for p in new_posts if p.is_lead]
        if new_posts:
            updated = [p for p in new_posts if p.is_update]
            log.info(
                "Saved %d new posts (%d leads, %d duplicates, %d too old, %d pay too low), "
                "%d re-read with the full text (%d became leads), %d already known",
                len(new_posts) - len(updated), len(leads), sum(p.is_duplicate for p in new_posts),
                too_old, low_pay, len(updated), sum(p.is_lead for p in updated),
                len(posts) - len(new_posts),
            )
        cut = sum(p.text_truncated for p in posts)
        if cut:
            log.debug("%d post(s) still cut by \"See more\" — they will be read again on the next visit", cut)
        for lead in leads:
            for handler in self.lead_handlers:
                try:
                    await handler(lead)
                except Exception:  # one failing handler must not lose the others
                    log.exception("Lead handler %s failed for lead #%d", handler.__name__, lead.id)
        return new_posts

    def needs_full_text(self, posts: list[FacebookPost]) -> list[str]:
        """Links of posts cut by "See more" that are worth opening on their own page.

        Only posts that already name the trade (fire door, fire stopping…) but are not leads yet:
        the place or the offer may be in the hidden part (real case 10.12.2026: "London" and
        "required" were below "See more" and the lead came 3 hours late). Posts already excluded,
        or without a real link (the extension cannot open them), are skipped.
        """
        keyword_filter = self.keywords.get()
        if not keyword_filter.enabled:
            return []
        trade = next(iter(keyword_filter.groups))  # the first section: [trade]
        links: list[str] = []
        for post in posts:
            if not post.text_truncated or FALLBACK_LINK_MARK in post.post_url or post.post_url in links:
                continue
            match = keyword_filter.match(post.text)
            if not match.is_lead and not match.excluded_by and trade not in match.missing_groups:
                links.append(post.post_url)
        return links

    def _pays_too_little(self, text: str) -> bool:
        if not self.min_day_rate:
            return False
        rate = day_rate(text)
        return rate is not None and rate < self.min_day_rate  # no pay in the post: still a lead

    def _is_too_old(self, post: FacebookPost, now: datetime) -> bool:
        if self.max_age_hours is None or post.posted_at is None:
            return False  # unknown date: better to notify than to miss a job
        return now - post.posted_at > timedelta(hours=self.max_age_hours)
