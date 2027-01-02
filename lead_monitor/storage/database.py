"""SQLite database with posts. Synchronous API; call it via asyncio.to_thread from async code.

Duplicates:
  * the same post_url is stored only once (add_post returns None for it). Exception: a post that
    is not a lead and comes again with a longer text (the first read was cut by "See more") is
    checked again with the full text and may become a lead;
  * the same author + same text seen before (e.g. cross-posted to several groups)
    is stored with is_duplicate=1; it is not a lead again only if that text was already
    sent as a lead in the last REPEAT_LEAD_DAYS days.
"""

import hashlib
import json
import re
import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lead_monitor.core.models import FacebookPost
from lead_monitor.filters.keywords import KeywordMatch

REPEAT_LEAD_DAYS = 7  # the same job text is sent again only after this many days
JOB_KEY_CHARS = 200  # letters (without spaces) compared to recognise the same post
MIN_JOB_KEY_CHARS = 40  # shorter texts are too generic to call them the same post

# Each item upgrades the schema by one version (PRAGMA user_version). Append only — never edit.
MIGRATIONS: list[str] = [
    """
    CREATE TABLE posts (
        id                 INTEGER PRIMARY KEY,
        post_url           TEXT NOT NULL UNIQUE,
        group_id           TEXT NOT NULL,
        group_name         TEXT,
        author_name        TEXT,
        author_profile_url TEXT,
        text               TEXT NOT NULL,
        content_hash       TEXT NOT NULL,
        posted_at          TEXT,
        collected_at       TEXT NOT NULL,
        saved_at           TEXT NOT NULL,
        is_duplicate       INTEGER NOT NULL DEFAULT 0,
        is_lead            INTEGER NOT NULL DEFAULT 0,
        matched_keywords   TEXT NOT NULL DEFAULT '[]'
    );
    CREATE INDEX idx_posts_content_hash ON posts(content_hash);
    CREATE INDEX idx_posts_saved_at ON posts(saved_at);
    """,
    # 2: Telegram delivery — leads with notified_at IS NULL are (re)sent by the notifier.
    """
    ALTER TABLE posts ADD COLUMN notified_at TEXT;
    ALTER TABLE posts ADD COLUMN telegram_message_id INTEGER;
    -- Leads saved before Telegram existed must not be sent as a burst of old messages.
    UPDATE posts SET notified_at = saved_at WHERE is_lead = 1;
    CREATE INDEX idx_posts_pending ON posts(is_lead, notified_at);
    """,
    # 3: scam check of the author. Only the verdict and human-readable signs are stored.
    """
    ALTER TABLE posts ADD COLUMN scam_level TEXT;          -- pending | green | yellow | red
    ALTER TABLE posts ADD COLUMN scam_red TEXT NOT NULL DEFAULT '[]';
    ALTER TABLE posts ADD COLUMN scam_green TEXT NOT NULL DEFAULT '[]';
    ALTER TABLE posts ADD COLUMN scam_checked_at TEXT;
    -- Profiles the extension has to open (one per monitor cycle).
    CREATE TABLE profile_checks (
        id           INTEGER PRIMARY KEY,
        post_id      INTEGER NOT NULL REFERENCES posts(id),
        profile_url  TEXT NOT NULL,
        requested_at TEXT NOT NULL,
        status       TEXT NOT NULL DEFAULT 'pending',      -- pending | done | failed | expired
        completed_at TEXT
    );
    CREATE INDEX idx_profile_checks_status ON profile_checks(status, id);
    -- Profile signs per author, reused for some days so the same profile is not reopened.
    CREATE TABLE author_profiles (
        profile_url TEXT PRIMARY KEY,
        red         TEXT NOT NULL DEFAULT '[]',
        green       TEXT NOT NULL DEFAULT '[]',
        checked_at  TEXT NOT NULL
    );
    """,
    # 4: profile parsing was fixed (new "Personal details" layout) — re-check cached authors.
    """
    DELETE FROM author_profiles;
    """,
    # 5: Facebook's default avatar was counted as a real photo — re-check cached authors.
    """
    DELETE FROM author_profiles;
    """,
    # 6: Facebook hides the time of some posts: the previous check of the group bounds it.
    """
    ALTER TABLE posts ADD COLUMN posted_after TEXT;
    """,
    # 7: the profile was read outside its header (bot's own avatar, no followers / details)
    # — re-check cached authors.
    """
    DELETE FROM author_profiles;
    """,
    # 8: the cache keeps what was read from the profile (numbers and flags), not ready signs, so new
    # rules apply at once; a profile that did not open is tried again (attempts).
    """
    DROP TABLE author_profiles;
    CREATE TABLE author_profiles (
        profile_url TEXT PRIMARY KEY,
        signals     TEXT NOT NULL,
        checked_at  TEXT NOT NULL
    );
    ALTER TABLE profile_checks ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;
    """,
    # 9: what the customer decided about the lead (buttons under the message).
    """
    ALTER TABLE posts ADD COLUMN mark TEXT;  -- contacted | skipped | scam
    """,
]

# Columns returned for a lead (Telegram notifier, statistics).
LEAD_COLUMNS = (
    "id, saved_at, group_id, group_name, author_name, author_profile_url, post_url, text, "
    "matched_keywords, telegram_message_id, scam_level, scam_red, scam_green, posted_at, "
    "posted_after, mark"
)


@dataclass(frozen=True)
class StoredPost:
    id: int
    post: FacebookPost
    is_duplicate: bool
    is_lead: bool
    matched_keywords: list[str]
    is_update: bool = False  # a saved post read again with its full text (it was cut by "See more")


def _letters(text: str) -> int:
    return len(re.sub(r"\s+", "", text))


def has_more_text(new: str, old: str) -> bool:
    """True if `new` holds more of the post than `old`: the old read was cut by "See more"."""
    return _letters(new) > _letters(old)


def content_hash(post: FacebookPost) -> str:
    """Same author + same text (ignoring case and spacing) -> same hash.

    All whitespace is dropped: Facebook sometimes loses the line breaks ("requiredMust have"),
    and the same post must still be recognised.
    """
    author = post.author_profile_url or post.author_name or ""
    text = re.sub(r"\s+", "", post.text).lower()
    return hashlib.sha256(f"{author}\n{text}".encode()).hexdigest()


def _job_key(text: str) -> str:
    # A text cut by "See more" ends with "… See more": everything from "…" on is not the post.
    key = re.sub(r"\s+", "", text.split("…")[0]).lower()
    return key.removeprefix("facebook")[:JOB_KEY_CHARS]  # hidden "Facebook" label glued to the text


def same_job(text: str, other: str) -> bool:
    """True if two texts are the same post: equal beginnings (one may be cut by "See more")."""
    a, b = _job_key(text), _job_key(other)
    n = min(len(a), len(b))
    return n >= MIN_JOB_KEY_CHARS and a[:n] == b[:n]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")  # safe for a reader (dashboard) + writer
        self._migrate()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @property
    def schema_version(self) -> int:
        return self._conn.execute("PRAGMA user_version").fetchone()[0]

    def _migrate(self) -> None:
        with self._lock:
            version = self.schema_version
            for number, sql in enumerate(MIGRATIONS[version:], start=version + 1):
                with self._conn:
                    self._conn.executescript(sql)
                    self._conn.execute(f"PRAGMA user_version = {number}")

    # --- writing ----------------------------------------------------------------------

    def add_post(self, post: FacebookPost, match: KeywordMatch) -> StoredPost | None:
        """Saves a new post. Returns None if this post_url was already saved.

        A saved post that is not a lead and now comes with a longer text (the first read was cut
        by "See more", so the keywords further down were not seen) is updated and checked again:
        then the result has is_update=True and may be a lead.
        """
        digest = content_hash(post)
        with self._lock, self._conn:
            seen = self._conn.execute(
                "SELECT id, text, is_lead, saved_at FROM posts WHERE post_url = ?", (post.post_url,)
            ).fetchone()
            if seen and (seen["is_lead"] or not has_more_text(post.text, seen["text"])):
                return None
            is_duplicate = (
                self._conn.execute(
                    "SELECT 1 FROM posts WHERE content_hash = ? AND id != ? LIMIT 1",
                    (digest, seen["id"] if seen else -1),
                ).fetchone()
                is not None
            )
            # Not a lead again only if the same text was already a lead recently. A copy that was
            # never sent (too old, cut by "See more") must not block a fresh repost forever.
            since = (datetime.now(UTC) - timedelta(days=REPEAT_LEAD_DAYS)).isoformat(timespec="seconds")
            # The same job comes in different shapes: cut by "See more" or full, with or without
            # the post link, from the author's page or anonymously -> compare the start of the text.
            sent_recently = match.is_lead and any(
                row[1] == digest or same_job(post.text, row[0])
                for row in self._conn.execute(
                    "SELECT text, content_hash FROM posts WHERE is_lead = 1 AND saved_at >= ?", (since,)
                )
            )
            is_lead = match.is_lead and not sent_recently
            if seen:
                # Full text of a post that was cut: keep its first-seen data (posted_after is the
                # check before it appeared), take the new text and verdict. A lead found only now
                # counts as found now (saved_at), so it is sent and the message shows the real time.
                post_id = seen["id"]
                self._conn.execute(
                    """
                    UPDATE posts SET text = ?, content_hash = ?, posted_at = COALESCE(posted_at, ?),
                                     saved_at = ?, is_duplicate = ?, is_lead = ?, matched_keywords = ?
                    WHERE id = ?
                    """,
                    (
                        post.text,
                        digest,
                        post.posted_at.isoformat() if post.posted_at else None,
                        _now() if is_lead else seen["saved_at"],
                        int(is_duplicate),
                        int(is_lead),
                        json.dumps(match.matched, ensure_ascii=False),
                        post_id,
                    ),
                )
            else:
                cursor = self._conn.execute(
                    """
                    INSERT INTO posts (post_url, group_id, group_name, author_name, author_profile_url,
                                       text, content_hash, posted_at, collected_at, saved_at,
                                       is_duplicate, is_lead, matched_keywords, posted_after)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        post.post_url,
                        post.group_id,
                        post.group_name,
                        post.author_name,
                        post.author_profile_url,
                        post.text,
                        digest,
                        post.posted_at.isoformat() if post.posted_at else None,
                        post.collected_at.isoformat(),
                        _now(),
                        int(is_duplicate),
                        int(is_lead),
                        json.dumps(match.matched, ensure_ascii=False),
                        post.posted_after.isoformat() if post.posted_after else None,
                    ),
                )
                post_id = cursor.lastrowid
        return StoredPost(
            id=post_id,
            post=post,
            is_duplicate=is_duplicate,
            is_lead=is_lead,
            matched_keywords=list(match.matched),
            is_update=seen is not None,
        )

    # --- reading ----------------------------------------------------------------------

    def stats(self) -> dict[str, int]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*)                         AS total,
                       COALESCE(SUM(is_lead), 0)        AS leads,
                       COALESCE(SUM(is_duplicate), 0)   AS duplicates,
                       COUNT(DISTINCT group_id)         AS groups
                FROM posts
                """
            ).fetchone()
        return dict(row)

    def recent_leads(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {LEAD_COLUMNS} FROM posts WHERE is_lead = 1 ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [_lead_row(r) for r in rows]

    # --- Telegram delivery ------------------------------------------------------------

    def pending_leads(
        self, max_age_hours: int = 48, limit: int = 20, scam_grace_seconds: int = 120
    ) -> list[dict[str, Any]]:
        """Leads not yet sent to Telegram (oldest first). Older ones are not worth sending.

        A lead waits until the scam check has started (scam_level is set), so the first message
        already says "checking the author..."; after scam_grace_seconds it is sent anyway.
        """
        now = datetime.now(UTC)
        since = (now - timedelta(hours=max_age_hours)).isoformat(timespec="seconds")
        grace = (now - timedelta(seconds=scam_grace_seconds)).isoformat(timespec="seconds")
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT {LEAD_COLUMNS} FROM posts
                WHERE is_lead = 1 AND notified_at IS NULL AND saved_at >= ?
                  AND (scam_level IS NOT NULL OR saved_at < ?)
                ORDER BY id LIMIT ?
                """,
                (since, grace, limit),
            ).fetchall()
        return [_lead_row(r) for r in rows]

    def mark_notified(self, post_id: int, message_id: int | None) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE posts SET notified_at = ?, telegram_message_id = ? WHERE id = ?",
                (_now(), message_id, post_id),
            )

    def toggle_mark(self, post_id: int, mark: str) -> str | None:
        """Sets the customer's mark of a lead; the same mark again removes it. Returns the new mark."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE posts SET mark = CASE WHEN mark = ? THEN NULL ELSE ? END WHERE id = ?",
                (mark, mark, post_id),
            )
            row = self._conn.execute("SELECT mark FROM posts WHERE id = ?", (post_id,)).fetchone()
        return row["mark"] if row else None

    # --- scam check -----------------------------------------------------------------------

    def get_lead(self, post_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(f"SELECT {LEAD_COLUMNS} FROM posts WHERE id = ?", (post_id,)).fetchone()
        return _lead_row(row) if row else None

    def set_scam_result(self, post_id: int, level: str, red: list[str], green: list[str]) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE posts SET scam_level = ?, scam_red = ?, scam_green = ?, scam_checked_at = ? "
                "WHERE id = ?",
                (level, _json(red), _json(green), _now(), post_id),
            )

    def add_profile_check(self, post_id: int, profile_url: str) -> int:
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "INSERT INTO profile_checks (post_id, profile_url, requested_at) VALUES (?, ?, ?)",
                (post_id, profile_url, _now()),
            )
        return cursor.lastrowid

    def next_profile_check(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                # Leads still without any verdict go first, then the ones to be made more exact.
                "SELECT c.id, c.post_id, c.profile_url FROM profile_checks c JOIN posts p ON p.id = c.post_id "
                "WHERE c.status = 'pending' ORDER BY p.scam_level = 'pending' DESC, c.attempts, c.id LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def count_failed_attempt(self, profile_url: str) -> int:
        """The profile did not open: returns how many times that happened for the pending checks."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE profile_checks SET attempts = attempts + 1 WHERE profile_url = ? AND status = 'pending'",
                (profile_url,),
            )
            row = self._conn.execute(
                "SELECT MAX(attempts) AS n FROM profile_checks WHERE profile_url = ? AND status = 'pending'",
                (profile_url,),
            ).fetchone()
        return row["n"] or 0

    def get_profile_check(self, check_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, post_id, profile_url, status FROM profile_checks WHERE id = ?", (check_id,)
            ).fetchone()
        return dict(row) if row else None

    def finish_profile_checks(self, profile_url: str, status: str) -> list[int]:
        """Closes all pending checks of this profile; returns their post ids."""
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT post_id FROM profile_checks WHERE profile_url = ? AND status = 'pending'",
                (profile_url,),
            ).fetchall()
            self._conn.execute(
                "UPDATE profile_checks SET status = ?, completed_at = ? "
                "WHERE profile_url = ? AND status = 'pending'",
                (status, _now(), profile_url),
            )
        return [r["post_id"] for r in rows]

    def leads_waiting_for_verdict(self, older_than_seconds: int) -> list[int]:
        """Leads without any verdict for too long; their profile checks stay in the queue."""
        since = (datetime.now(UTC) - timedelta(seconds=older_than_seconds)).isoformat(timespec="seconds")
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT p.id FROM posts p JOIN profile_checks c ON c.post_id = p.id "
                "WHERE c.status = 'pending' AND p.scam_level = 'pending' AND c.requested_at <= ?",
                (since,),
            ).fetchall()
        return [r["id"] for r in rows]

    def expire_profile_checks(self, older_than_minutes: int) -> list[int]:
        """Pending checks the extension did not do in time; returns their post ids."""
        since = (datetime.now(UTC) - timedelta(minutes=older_than_minutes)).isoformat(timespec="seconds")
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT id, post_id FROM profile_checks WHERE status = 'pending' AND requested_at < ?",
                (since,),
            ).fetchall()
            self._conn.executemany(
                "UPDATE profile_checks SET status = 'expired', completed_at = ? WHERE id = ?",
                [(_now(), r["id"]) for r in rows],
            )
        return [r["post_id"] for r in rows]

    def get_author_profile(self, profile_url: str, max_age_days: int) -> dict[str, Any] | None:
        since = (datetime.now(UTC) - timedelta(days=max_age_days)).isoformat(timespec="seconds")
        with self._lock:
            row = self._conn.execute(
                "SELECT signals FROM author_profiles WHERE profile_url = ? AND checked_at >= ?",
                (profile_url, since),
            ).fetchone()
        return json.loads(row["signals"]) if row else None

    def save_author_profile(self, profile_url: str, signals: dict[str, Any]) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO author_profiles (profile_url, signals, checked_at) VALUES (?, ?, ?) "
                "ON CONFLICT(profile_url) DO UPDATE SET signals = excluded.signals, "
                "checked_at = excluded.checked_at",
                (profile_url, json.dumps(signals), _now()),
            )


def _json(items: list[str]) -> str:
    return json.dumps(items, ensure_ascii=False)


def _lead_row(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    for key in ("matched_keywords", "scam_red", "scam_green"):
        if key in data:
            data[key] = json.loads(data[key] or "[]")
    return data
