"""Tests for the post processing pipeline."""

import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest

from lead_monitor.core.models import FacebookPost
from lead_monitor.filters.keywords import KeywordFile
from lead_monitor.pipeline import PostProcessor
from lead_monitor.storage.database import Database, StoredPost


def make_post(n: int, text: str, author: str = "a") -> FacebookPost:
    return FacebookPost(
        group_id="g1",
        post_url=f"https://www.facebook.com/groups/g1/posts/{n}/",
        author_name=author,
        author_profile_url=f"https://www.facebook.com/{author}",
        text=text,
    )


@pytest.fixture
def setup(tmp_path: Path) -> Iterator[tuple[PostProcessor, list[StoredPost], Path]]:
    keywords_path = tmp_path / "keywords.txt"
    keywords_path.write_text("[include]\nplumber\n[exclude]\nwe are hiring\n", encoding="utf-8")
    db = Database(tmp_path / "monitor.db")
    leads: list[StoredPost] = []

    async def collect(lead: StoredPost) -> None:
        leads.append(lead)

    yield PostProcessor(db, KeywordFile(keywords_path), [collect]), leads, keywords_path
    db.close()


def test_only_new_matching_posts_become_leads(setup) -> None:
    processor, leads, _ = setup
    posts = [
        make_post(1, "Need a plumber today"),
        make_post(2, "Selling a sofa"),
        make_post(3, "We are hiring a plumber"),
    ]
    new = asyncio.run(processor.handle_posts(posts))
    assert len(new) == 3
    assert [lead.post.post_url.split("/")[-2] for lead in leads] == ["1"]

    # The same batch again (next monitor cycle): nothing new, no repeated notifications.
    assert asyncio.run(processor.handle_posts(posts)) == []
    assert len(leads) == 1


def test_cross_post_does_not_notify_twice(setup) -> None:
    processor, leads, _ = setup
    asyncio.run(processor.handle_posts([make_post(1, "Need a plumber")]))
    asyncio.run(processor.handle_posts([make_post(2, "Need a  PLUMBER")]))
    assert len(leads) == 1


def test_post_cut_by_see_more_is_a_lead_once_its_full_text_arrives(setup) -> None:
    processor, leads, _ = setup
    cut = make_post(1, "Urgent! Starting Monday, long job…").model_copy(update={"text_truncated": True})
    full = make_post(1, "Urgent! Starting Monday, long job\nNeed a plumber in Croydon")

    assert len(asyncio.run(processor.handle_posts([cut]))) == 1
    assert leads == []  # "plumber" was hidden behind "See more"

    updated = asyncio.run(processor.handle_posts([full]))
    assert [p.is_update for p in updated] == [True]
    assert [lead.id for lead in leads] == [updated[0].id]  # same row, now a lead

    assert asyncio.run(processor.handle_posts([full])) == []  # next visit: nothing new
    assert len(leads) == 1


def test_failing_handler_does_not_break_others(tmp_path: Path) -> None:
    db = Database(tmp_path / "monitor.db")
    calls: list[int] = []

    async def broken(lead: StoredPost) -> None:
        raise RuntimeError("telegram is down")

    async def working(lead: StoredPost) -> None:
        calls.append(lead.id)

    processor = PostProcessor(db, KeywordFile(tmp_path / "missing.txt"), [broken, working])
    asyncio.run(processor.handle_posts([make_post(1, "anything")]))
    assert len(calls) == 1  # empty keyword file -> every post is a lead
    db.close()


# --- post date and age limit ---------------------------------------------------------------


def dated_post(n: int, posted_text: str | None) -> FacebookPost:
    return FacebookPost(
        group_id="g1",
        post_url=f"https://www.facebook.com/groups/g1/posts/{n}/",
        author_name=f"a{n}",
        author_profile_url=f"https://www.facebook.com/a{n}",
        text=f"Need a plumber {n}",
        posted_text=posted_text,
    )


def test_old_posts_are_saved_but_not_leads(tmp_path: Path) -> None:
    keywords_path = tmp_path / "keywords.txt"
    keywords_path.write_text("[include]\nplumber\n", encoding="utf-8")
    db = Database(tmp_path / "monitor.db")
    leads: list[StoredPost] = []

    async def collect(lead: StoredPost) -> None:
        leads.append(lead)

    processor = PostProcessor(db, KeywordFile(keywords_path), [collect], max_age_hours=24)
    new = asyncio.run(processor.handle_posts([
        dated_post(1, "3h"),            # fresh -> lead
        dated_post(2, "5 days ago"),    # too old -> saved, not a lead
        dated_post(3, None),            # unknown date -> lead (better not to miss)
        dated_post(4, "gibberish"),     # not understood -> lead
    ]))
    assert len(new) == 4
    assert sorted(lead.id for lead in leads) == [1, 3, 4]
    row = db.get_lead(1)
    assert row["posted_at"] is not None  # parsed date is stored
    db.close()


def test_low_pay_is_saved_but_not_a_lead(tmp_path: Path) -> None:
    keywords_path = tmp_path / "keywords.txt"
    keywords_path.write_text("[include]\nfire stopper\n", encoding="utf-8")
    db = Database(tmp_path / "monitor.db")
    leads: list[StoredPost] = []

    async def collect(lead: StoredPost) -> None:
        leads.append(lead)

    def post(n: int, text: str) -> FacebookPost:
        return FacebookPost(group_id="g1", post_url=f"https://www.facebook.com/groups/g1/posts/{n}/", text=text)

    processor = PostProcessor(db, KeywordFile(keywords_path), [collect], min_day_rate=150)
    new = asyncio.run(processor.handle_posts([
        post(1, "Fire stopper needed, £60 a day"),          # too low
        post(2, "Fire stopper needed, pay £70"),            # too low (no unit = day rate)
        post(3, "Fire stopper needed, £25 per hour"),       # £200 a day -> lead
        post(4, "Fire stopper needed, £220/day"),           # lead
        post(5, "Fire stopper needed, good rates, DM me"),  # pay not stated -> still a lead
    ]))
    assert len(new) == 5
    assert sorted(lead.post.post_url[-3:-1] for lead in leads) == ["/3", "/4", "/5"]
    db.close()


def test_cut_posts_about_the_trade_are_asked_in_full(tmp_path: Path) -> None:
    # real case (10.12.2026): "London" and "required" were hidden below "See more"
    path = tmp_path / "keywords.txt"
    path.write_text(
        "[trade]\nfire door*\n[offer]\nrequired\n[location]\nlondon\n[exclude]\nfor sale\n", encoding="utf-8"
    )
    db = Database(tmp_path / "monitor.db")
    processor = PostProcessor(db, KeywordFile(path))
    cut = "Fire door projects\nPaul from H and H Maintenance here.\nMy Client needs some fire doors works…"

    def post(n: int, text: str, truncated: bool = True, url: str | None = None) -> FacebookPost:
        return make_post(n, text).model_copy(
            update={"text_truncated": truncated, **({"post_url": url} if url else {})}
        )

    posts = [
        post(1, cut),  # the trade, nothing else yet: read in full
        post(2, cut, truncated=False),  # not cut: nothing more to read
        post(3, "Selling a sofa…"),  # cut, but not about the trade
        post(4, "Fire doors for sale…"),  # already excluded
        post(5, "Fire door fitter required in London…"),  # already a lead
        post(6, cut, url="https://www.facebook.com/groups/g1/?flm_post=abc"),  # no link to open
    ]
    assert processor.needs_full_text(posts) == [posts[0].post_url]
    db.close()
