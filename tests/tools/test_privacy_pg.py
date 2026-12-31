"""The export and the erasure on a real PostgreSQL (skipped without a DSN)."""

import datetime
import json
import types

from tests.cogs.test_room_prefs_pg import pool, pytestmark  # noqa: F401

from cogs.config import rooms
from tools import privacy

ME, OTHER = 2, 3
LATER = datetime.datetime(2030, 1, 1, tzinfo=datetime.timezone.utc)


async def _timer(pool, event, **extra):  # noqa: F811
    await pool.execute(
        "INSERT INTO timers (event, expires, extra) VALUES ($1, $2, $3::jsonb)",
        event, LATER, json.dumps(extra),
    )


async def test_what_names_the_member_is_exported_without_the_other_party(pool):  # noqa: F811
    await pool.execute("INSERT INTO anilist_feeds (guild_id, channel_id) VALUES (1, 9)")
    for user in (ME, OTHER):
        await pool.execute("INSERT INTO mutedmembers VALUES (1, $1)", user)
        await pool.execute(
            "INSERT INTO twitch_alert (guild_id, user_id, channel_id) VALUES (1, $1, 9)", user
        )
        await pool.execute(
            "INSERT INTO anilist_follows (guild_id, channel_id, anilist_user_id, "
            "anilist_username, added_by) VALUES (1, 9, $1::bigint::int, 'somebody', $1)", user
        )
        await pool.execute(
            "INSERT INTO anilist_channel_subs (guild_id, channel_id, media_id, media_type, "
            "title, added_by) VALUES (1, 9, $1::bigint::int, 'ANIME', 'Title', $1)", user
        )
        await _timer(pool, "tempban", guild_id=1, user_id=user)
        await _timer(pool, "vote_reminder", user_id=user, voted_at="x")
    ticket = (
        "INSERT INTO tickets (guild_id, ticket_number, thread_id, opener_id, status, "
        "claimed_by, closed_by, closed_at) VALUES (1, $1, $1::int, $2, 'closed', $3, $4, $5)"
    )
    await pool.execute(ticket, 1, OTHER, ME, OTHER, LATER)
    await pool.execute(ticket, 2, OTHER, None, ME, LATER)
    await pool.execute(ticket, 3, ME, OTHER, OTHER, LATER)

    data, _avatars = await privacy.collect_user_export(pool, ME)

    assert data["muted_in_servers"] == [{"guild_id": 1}]
    assert data["twitch_watch_lists"] == [{"guild_id": 1, "channel_id": 9}]
    [follow] = data["anilist_feed_follows_added"]
    assert set(follow) == {"guild_id", "channel_id", "added_at"}
    [title] = data["anilist_feed_titles_added"]
    assert title["media_id"] == ME
    assert [(each["event"], each["extra"]["user_id"]) for each in data["pending_actions"]] == [
        ("tempban", ME), ("vote_reminder", ME)
    ]
    assert data["tickets_handled"] == [
        {"guild_id": 1, "ticket_number": 1, "claimed": True, "closed": False, "closed_at": None},
        {"guild_id": 1, "ticket_number": 2, "claimed": False, "closed": True, "closed_at": LATER},
    ]


async def test_the_erasure_takes_the_vote_reminder_and_nothing_else(pool):  # noqa: F811
    await _timer(pool, "tempban", guild_id=1, user_id=ME)
    for user in (ME, OTHER):
        await _timer(pool, "vote_reminder", user_id=user)
    await privacy.delete_user_data(pool, ME)
    left = await pool.fetch("SELECT event, extra->>'user_id' AS who FROM timers ORDER BY id")
    assert [tuple(row) for row in left] == [("tempban", str(ME)), ("vote_reminder", str(OTHER))]


async def test_the_hubs_are_read_without_the_other_settings(pool):  # noqa: F811
    hub = {"id": "h1", "label": "Rooms", "hub_channel_id": 5, "category_id": 6}
    for guild, blob in ((1, {"autorooms": [hub], "locale": "fr"}), (2, {"locale": "fr"}),
                        (3, {"autorooms": None})):
        await pool.execute(
            "INSERT INTO guild_settings VALUES ($1, $2::jsonb)", guild, json.dumps(blob)
        )
    cog = types.SimpleNamespace(bot=types.SimpleNamespace(db_pool=pool), _hub_index={})
    await rooms.TemporaryRooms.reload_hub_index(cog)
    assert set(cog._hub_index) == {1} and 5 in cog._hub_index[1]
