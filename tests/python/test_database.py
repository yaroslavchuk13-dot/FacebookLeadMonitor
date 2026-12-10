"""Tests for the SQLite storage."""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lead_monitor.core.models import FacebookPost
from lead_monitor.filters.keywords import KeywordMatch
from lead_monitor.storage.database import MIGRATIONS, Database, content_hash

LEAD = KeywordMatch(is_lead=True, matched=["plumber"])
NOT_LEAD = KeywordMatch(is_lead=False)


def make_post(n: int = 1, **overrides: object) -> FacebookPost:
    data: dict[str, object] = {
        "group_id": "g1",
        "group_name": "Group 1",
        "post_url": f"https://www.facebook.com/groups/g1/posts/{n}/",
        "author_name": "Ivan",
        "author_profile_url": "https://www.facebook.com/profile.php?id=7",
        "text": f"Need a plumber #{n}",
    }
    data.update(overrides)
    return FacebookPost(**data)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "sub" / "monitor.db")
    yield database
    database.close()


def test_schema_created(db: Database) -> None:
    assert db.path.exists()
    assert db.schema_version == len(MIGRATIONS)
    assert db.stats() == {"total": 0, "leads": 0, "duplicates": 0, "groups": 0}


def test_new_post_saved(db: Database) -> None:
    stored = db.add_post(make_post(), LEAD)
    assert stored is not None
    assert stored.is_lead and not stored.is_duplicate
    assert stored.matched_keywords == ["plumber"]
    assert db.stats()["total"] == 1


def test_same_url_saved_once(db: Database) -> None:
    assert db.add_post(make_post(1), LEAD) is not None
    assert db.add_post(make_post(1), LEAD) is None
    assert db.stats()["total"] == 1


def test_cross_post_is_duplicate_and_not_a_lead(db: Database) -> None:
    db.add_post(make_post(1, text="Need a plumber"), LEAD)
    other_group = make_post(
        2, group_id="g2", post_url="https://www.facebook.com/groups/g2/posts/2/",
        text="  NEED a   plumber ",
    )
    stored = db.add_post(other_group, LEAD)
    assert stored is not None
    assert stored.is_duplicate and not stored.is_lead
    assert db.stats() == {"total": 2, "leads": 1, "duplicates": 1, "groups": 2}


def test_same_text_from_other_author_is_not_duplicate(db: Database) -> None:
    db.add_post(make_post(1, text="Need a plumber"), LEAD)
    stored = db.add_post(
        make_post(2, text="Need a plumber", author_profile_url="https://www.facebook.com/someone"),
        LEAD,
    )
    assert stored is not None and stored.is_lead and not stored.is_duplicate


def test_not_matching_post_is_saved_but_not_a_lead(db: Database) -> None:
    stored = db.add_post(make_post(), NOT_LEAD)
    assert stored is not None and not stored.is_lead
    assert db.recent_leads() == []


def test_recent_leads_newest_first(db: Database) -> None:
    for n in range(1, 4):
        db.add_post(make_post(n), LEAD)
    leads = db.recent_leads(limit=2)
    assert [lead["post_url"].split("/")[-2] for lead in leads] == ["3", "2"]
    assert leads[0]["matched_keywords"] == ["plumber"]


def test_data_survives_reopen(tmp_path: Path) -> None:
    path = tmp_path / "monitor.db"
    first = Database(path)
    first.add_post(make_post(), LEAD)
    first.close()
    second = Database(path)  # migrations must not run again or wipe data
    assert second.stats()["total"] == 1
    assert second.add_post(make_post(), LEAD) is None
    second.close()


def test_content_hash_ignores_case_and_spacing() -> None:
    assert content_hash(make_post(text="Need  a\nPlumber")) == content_hash(make_post(text="need a plumber"))
    assert content_hash(make_post(text="a")) != content_hash(make_post(text="b"))


def test_content_hash_survives_lost_line_breaks() -> None:
    # Facebook sometimes glues blocks: "required\nMust" arrives as "requiredMust".
    assert content_hash(make_post(text="Fixer required\nMust have")) == content_hash(
        make_post(text="Fixer requiredMust have")
    )


def test_copy_that_was_never_sent_does_not_block_a_repost(db: Database) -> None:
    from lead_monitor.filters.keywords import KeywordMatch

    not_sent = KeywordMatch(is_lead=False)  # e.g. too old to notify, or cut by "See more"
    db.add_post(make_post(post_url="https://www.facebook.com/groups/g/posts/1/"), not_sent)
    repost = db.add_post(make_post(post_url="https://www.facebook.com/groups/g/posts/2/"), LEAD)
    assert repost is not None and repost.is_duplicate and repost.is_lead


def test_text_already_sent_recently_is_not_a_lead_again(db: Database) -> None:
    db.add_post(make_post(post_url="https://www.facebook.com/groups/g/posts/1/"), LEAD)
    again = db.add_post(make_post(post_url="https://www.facebook.com/groups/g/posts/2/"), LEAD)
    assert again is not None and again.is_duplicate and not again.is_lead


# --- Telegram delivery columns (migration 2) ---------------------------------------------


def test_pending_and_mark_notified(db: Database) -> None:
    db.add_post(make_post(1), LEAD)
    db.add_post(make_post(2), NOT_LEAD)
    assert db.pending_leads() == []  # waits for the scam check to start
    db.set_scam_result(1, "pending", [], [])
    pending = db.pending_leads()
    assert [p["id"] for p in pending] == [1]
    db.mark_notified(1, 555)
    assert db.pending_leads() == []


def test_lead_without_scam_check_is_sent_after_grace_period(db: Database) -> None:
    db.add_post(make_post(1), LEAD)
    assert db.pending_leads(scam_grace_seconds=120) == []
    assert [p["id"] for p in db.pending_leads(scam_grace_seconds=-1)] == [1]


def test_migration_2_does_not_resend_old_leads(tmp_path: Path) -> None:
    """Leads saved before Telegram existed must not arrive as a burst of old messages."""
    import sqlite3

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(MIGRATIONS[0])
    conn.execute("PRAGMA user_version = 1")
    conn.execute(
        "INSERT INTO posts (post_url, group_id, text, content_hash, collected_at, saved_at, is_lead) "
        "VALUES ('https://www.facebook.com/groups/g/posts/1/', 'g', 't', 'h', '2026-01-01', "
        "'2099-01-01T00:00:00+00:00', 1)"
    )
    conn.commit()
    conn.close()

    upgraded = Database(path)
    assert upgraded.schema_version == len(MIGRATIONS)
    assert upgraded.pending_leads() == []
    upgraded.close()


def test_same_job_from_another_author_or_cut_by_see_more_is_not_sent_again(db: Database) -> None:
    full = "JOIN OUR FIRE STOPPING TEAM - WORK AVAILABLE NOW! We are seeking an experienced Fire Stopping Operative in London. Call 07000"
    cut = "JOIN OUR FIRE STOPPING TEAM - WORK AVAILABLE NOW!\nWe are seeking an experienced Fire… See more"
    db.add_post(make_post(post_url="https://www.facebook.com/groups/g/posts/1/", text=full), LEAD)
    again = db.add_post(
        make_post(post_url="https://www.facebook.com/groups/g/?flm_post=1", text=cut, author_profile_url=None),
        LEAD,
    )
    assert again is not None and not again.is_lead


def test_different_jobs_with_a_common_short_start_are_both_sent(db: Database) -> None:
    db.add_post(make_post(post_url="https://www.facebook.com/groups/g/posts/1/", text="Fire stopper needed in Croydon £200"), LEAD)
    other = db.add_post(make_post(post_url="https://www.facebook.com/groups/g/posts/2/", text="Fire stopper needed in Stratford £220"), LEAD)
    assert other is not None and other.is_lead


def test_one_post_in_four_shapes_is_sent_once(db: Database) -> None:
    # real case (01.12.2026): the same post came 4 times in different shapes
    shapes = [
        "WE'RE HIRING – PASSIVE FIRE PROTECTION\nQuantity Surveyor / Commercial Project Manager Essex / London",
        "Facebook\nWE'RE HIRING – PASSIVE FIRE PROTECTIONQuantity Surveyor / Commercial Project Manager Essex",
        "FacebookWE'RE HIRING – PASSIVE FIRE PROTECTION Quantity Surveyor / Commercial Project Ma… See more",
        "WE'RE HIRING – PASSIVE FIRE PROTECTIONQuantity Surveyor / Commercial Project Manager Essex / London / South East",
    ]
    sent = []
    for n, text in enumerate(shapes):
        author = None if n % 2 else "https://www.facebook.com/tommy"
        stored = db.add_post(
            make_post(post_url=f"https://www.facebook.com/groups/g/?flm_post={n}", text=text, author_profile_url=author),
            LEAD,
        )
        sent.append(stored is not None and stored.is_lead)
    assert sent == [True, False, False, False]


# --- a post cut by "See more", read again with its full text ------------------------------------

CUT = "Fire stoppers wanted, start Monday…"
FULL = "Fire stoppers wanted, start Monday\nSite in Canary Wharf, £220 a day, CSCS needed"


def test_cut_post_becomes_a_lead_when_its_full_text_arrives(db: Database) -> None:
    db.add_post(make_post(1, text=CUT, text_truncated=True), NOT_LEAD)  # keywords were further down
    stored = db.add_post(make_post(1, text=FULL), LEAD)
    assert stored is not None and stored.is_update and stored.is_lead
    assert db.stats() == {"total": 1, "leads": 1, "duplicates": 0, "groups": 1}
    lead = db.get_lead(stored.id)
    assert lead["text"] == FULL and lead["matched_keywords"] == ["plumber"]


def test_full_text_keeps_the_time_bound_of_the_first_read(db: Database) -> None:
    after = datetime(2026, 12, 1, 17, 45, tzinfo=UTC)
    first = db.add_post(make_post(1, text=CUT, posted_after=after), NOT_LEAD)
    later = datetime(2026, 12, 1, 17, 50, tzinfo=UTC)  # the re-read has a later bound: not true
    db.add_post(make_post(1, text=FULL, posted_after=later), LEAD)
    assert db.get_lead(first.id)["posted_after"] == after.isoformat()


def test_full_text_keeps_the_publication_time_of_the_first_read(db: Database) -> None:
    # real case (10.12.2026): read at 12:31 as "3m" (12:28); the full text came at 15:25, when
    # Facebook showed only "2h" -> the lead said "published 13:25", an hour too late
    first_time = datetime(2026, 12, 10, 12, 28, tzinfo=UTC)
    first = db.add_post(make_post(1, text=CUT, posted_at=first_time, text_truncated=True), NOT_LEAD)
    coarse = datetime(2026, 12, 10, 13, 25, tzinfo=UTC)
    db.add_post(make_post(1, text=FULL, posted_at=coarse), LEAD)
    assert db.get_lead(first.id)["posted_at"] == first_time.isoformat()


def test_a_lead_is_never_sent_again_when_more_text_arrives(db: Database) -> None:
    db.add_post(make_post(1, text=CUT), LEAD)  # the cut text already matched: sent
    assert db.add_post(make_post(1, text=FULL), LEAD) is None


def test_same_or_shorter_text_of_a_known_post_is_ignored(db: Database) -> None:
    db.add_post(make_post(1, text=FULL), NOT_LEAD)
    assert db.add_post(make_post(1, text=FULL), LEAD) is None
    assert db.add_post(make_post(1, text=CUT), LEAD) is None


def test_full_text_that_still_is_not_a_lead_is_saved_quietly(db: Database) -> None:
    db.add_post(make_post(1, text=CUT), NOT_LEAD)
    stored = db.add_post(make_post(1, text=FULL), NOT_LEAD)
    assert stored is not None and stored.is_update and not stored.is_lead
    assert db.get_lead(stored.id)["text"] == FULL
    assert db.stats()["leads"] == 0


def test_full_text_of_a_job_sent_recently_is_not_sent_again(db: Database) -> None:
    db.add_post(make_post(1, text=FULL), LEAD)  # the same job, posted in another group
    db.add_post(make_post(2, group_id="g2", post_url="https://www.facebook.com/groups/g2/posts/2/", text=CUT), NOT_LEAD)
    again = db.add_post(make_post(2, group_id="g2", post_url="https://www.facebook.com/groups/g2/posts/2/", text=FULL), LEAD)
    assert again is not None and again.is_update and again.is_duplicate and not again.is_lead


def test_posted_after_is_kept_for_the_message(db: Database) -> None:
    after = datetime(2026, 12, 1, 17, 45, tzinfo=UTC)
    db.add_post(make_post(posted_after=after), LEAD)
    assert db.recent_leads()[0]["posted_after"] == after.isoformat()
