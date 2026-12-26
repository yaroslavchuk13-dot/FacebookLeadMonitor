"""Scam check workflow.

1. New lead -> signs from the post text and author name are computed at once.
2. Anonymous author or a scam text -> verdict right away. Author checked recently -> cached profile signs.
3. Otherwise a profile check is queued; the extension opens the profile on its next cycle
   and sends back numbers/flags (POST /api/profile_result). A profile that did not open is tried
   again, up to MAX_PROFILE_ATTEMPTS times.
4. Verdict is saved and handlers are notified (Telegram edits the lead message).
5. No profile within verdict_deadline_seconds -> a verdict from the text is shown meanwhile, and
   the profile, once opened, makes it more exact.
6. Checks not done within check_timeout_minutes get a verdict without the profile.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from lead_monitor.core.models import ScamLevel
from lead_monitor.scam.rules import (
    ProfileSignals,
    ScamRules,
    Signs,
    author_signs,
    is_anonymous_author,
    profile_signs,
    text_signs,
    verdict,
)
from lead_monitor.storage.database import Database, StoredPost

log = logging.getLogger(__name__)

VerdictHandler = Callable[[int], Awaitable[None]]

NOTE_PREFIX = "ℹ️ "  # informational line stored with red signs, shown as is, not counted
NOTE_PROFILE_NOT_CHECKED = NOTE_PREFIX + "Профіль автора не перевірено"
NOTE_PROFILE_FAILED = NOTE_PREFIX + "Профіль автора не вдалося відкрити"
NOTE_NO_PROFILE_LINK = NOTE_PREFIX + "Не вдалося прочитати посилання на профіль автора"
MAX_PROFILE_ATTEMPTS = 3
NOTE_PROFILE_LATER = NOTE_PREFIX + "Профіль автора ще не перевірено — висновок лише за текстом, уточню"
EXPIRY_CHECK_SECONDS = 10


class ScamChecker:
    def __init__(
        self,
        database: Database,
        rules: ScamRules,
        verdict_handlers: list[VerdictHandler] | None = None,
    ) -> None:
        self.database = database
        self.rules = rules
        self.verdict_handlers = verdict_handlers if verdict_handlers is not None else []
        self._lock = asyncio.Lock()  # a late "text only" verdict must not overwrite the full one

    # --- pipeline -----------------------------------------------------------------------------

    async def on_new_lead(self, lead: StoredPost) -> None:
        """Lead handler: must run before the Telegram notifier, so a ready verdict is sent at once."""
        post = lead.post
        base = self._base_signs(post.text, post.author_name, post.author_profile_url)
        if not post.author_profile_url or verdict(base, self.rules, False) is ScamLevel.RED:
            # Nothing to open, or no profile can change it: asking for money is scam from anyone.
            await self._finish(lead.id, base, profile_checked=False)
            return
        cached = await asyncio.to_thread(
            self.database.get_author_profile, post.author_profile_url, self.rules.cache_days
        )
        if cached is not None:
            await self._finish(lead.id, base + profile_signs(ProfileSignals(**cached), self.rules), profile_checked=True)
            return
        await asyncio.to_thread(
            self.database.set_scam_result, lead.id, ScamLevel.PENDING.value, base.red, base.green
        )
        await asyncio.to_thread(self.database.add_profile_check, lead.id, post.author_profile_url)
        log.info("Lead #%d: author profile queued for the scam check", lead.id)

    # --- extension ------------------------------------------------------------------------------

    async def next_task(self) -> dict[str, Any] | None:
        """The next profile for the extension to open: {"id", "profile_url"} or None."""
        check = await asyncio.to_thread(self.database.next_profile_check)
        return {"id": check["id"], "profile_url": check["profile_url"]} if check else None

    async def complete(self, check_id: int, profile: ProfileSignals) -> bool:
        """Result from the extension. Returns False for an unknown or already closed check."""
        async with self._lock:
            return await self._complete(check_id, profile)

    async def _complete(self, check_id: int, profile: ProfileSignals) -> bool:
        check = await asyncio.to_thread(self.database.get_profile_check, check_id)
        if check is None or check["status"] != "pending":
            return False
        url = check["profile_url"]
        # The numbers behind the verdict: without them a wrong verdict cannot be explained later.
        log.info("Profile check #%d read: %s", check_id, profile.model_dump(exclude_none=True))
        if profile.status == "error" or not profile.is_readable:
            attempts = await asyncio.to_thread(self.database.count_failed_attempt, url)
            if attempts < MAX_PROFILE_ATTEMPTS:
                return True  # stays in the queue, after the profiles not tried yet
            post_ids = await asyncio.to_thread(self.database.finish_profile_checks, url, "failed")
            for post_id in post_ids:
                await self._finish_from_db(post_id, Signs(red=[NOTE_PROFILE_FAILED]), profile_checked=False)
            return True

        signs = profile_signs(profile, self.rules)
        if profile.is_complete:  # a half-read page must not decide for the next days
            await asyncio.to_thread(self.database.save_author_profile, url, profile.model_dump())
        post_ids = await asyncio.to_thread(self.database.finish_profile_checks, url, "done")
        for post_id in post_ids:
            await self._finish_from_db(post_id, signs, profile_checked=True)
        log.info("Profile check #%d done for %d lead(s)", check_id, len(post_ids))
        return True

    async def expire(self) -> int:
        async with self._lock:
            return await self._expire()

    async def _expire(self) -> int:
        post_ids = await asyncio.to_thread(
            self.database.expire_profile_checks, self.rules.check_timeout_minutes
        )
        for post_id in post_ids:
            await self._finish_from_db(post_id, Signs(red=[NOTE_PROFILE_NOT_CHECKED]), profile_checked=False)
        if post_ids:
            log.info("%d profile check(s) expired — verdict without the profile", len(post_ids))
        waiting = await asyncio.to_thread(
            self.database.leads_waiting_for_verdict, self.rules.verdict_deadline_seconds
        )
        for post_id in waiting:
            await self._finish_from_db(post_id, Signs(red=[NOTE_PROFILE_LATER]), profile_checked=False)
        return len(post_ids)

    async def run_expiry(self) -> None:
        while True:
            await self.expire()
            await asyncio.sleep(EXPIRY_CHECK_SECONDS)

    # --- verdict ---------------------------------------------------------------------------------

    def _base_signs(self, text: str, author_name: str | None, profile_url: str | None) -> Signs:
        signs = text_signs(text, self.rules) + author_signs(author_name, profile_url)
        if not profile_url and not is_anonymous_author(author_name, profile_url):
            signs.red.append(NOTE_NO_PROFILE_LINK)
        return signs

    async def _finish_from_db(self, post_id: int, extra: Signs, profile_checked: bool) -> None:
        lead = await asyncio.to_thread(self.database.get_lead, post_id)
        if lead is None:
            return
        base = self._base_signs(lead["text"], lead["author_name"], lead["author_profile_url"])
        await self._finish(post_id, base + extra, profile_checked)

    async def _finish(self, post_id: int, signs: Signs, profile_checked: bool) -> None:
        counted = replace(signs, red=[s for s in signs.red if not s.startswith(NOTE_PREFIX)])
        level = verdict(counted, self.rules, profile_checked)
        await asyncio.to_thread(self.database.set_scam_result, post_id, level.value, signs.red, signs.green)
        log.info("Lead #%d: scam check %s %s", post_id, level.emoji, "; ".join(signs.red) or "no red signs")
        for handler in self.verdict_handlers:
            try:
                await handler(post_id)
            except Exception:
                log.exception("Verdict handler failed for lead #%d", post_id)
