"""Live PostgreSQL check of the seen-chapters clean-up (skipped without a DSN)."""

import types

from tests.cogs.test_birthdays_pg import pool, pytestmark  # noqa: F401

from cogs.anilist.chapters import SEEN_PRUNE_DAYS, AniListChapters


async def test_the_highest_chapters_outlive_the_cleanup(pool):  # noqa: F811
    cog = types.SimpleNamespace(bot=types.SimpleNamespace(db_pool=pool))
    old = [f"ch:{n}" for n in range(1, 101)] + ["ch:99.5", "ch:Extra: 1", "id:x"]
    await pool.executemany(
        "INSERT INTO mangadex_seen_chapters (mangadex_id, chapter_key, first_seen_at)"
        " VALUES ($1, $2, now() - ($3 || ' days')::interval)",
        [("m", key, str(SEEN_PRUNE_DAYS + 1)) for key in old]
        + [("m", "ch:7.5", "1"), ("other", "ch:3", str(SEEN_PRUNE_DAYS + 1))],
    )

    await AniListChapters._prune_seen(cog, "m")

    rows = await pool.fetch("SELECT mangadex_id, chapter_key FROM mangadex_seen_chapters")
    assert {tuple(row) for row in rows} == {
        *(("m", f"ch:{n}") for n in (97, 98, 99, 99.5, 100)),
        ("m", "ch:7.5"),
        ("other", "ch:3"),
    }
