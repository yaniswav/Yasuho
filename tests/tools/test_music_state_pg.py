"""Live PostgreSQL check of the music snapshot (skipped without a DSN).

``save_state`` swallows its errors, so a statement Postgres refuses would only show
as playback that no longer survives a restart.
"""

import os
import uuid
from pathlib import Path

import pytest

from tools import music_state

PG_DSN = os.environ.get("YASUHO_TEST_PG_DSN")
pytestmark = pytest.mark.skipif(PG_DSN is None, reason="YASUHO_TEST_PG_DSN not set")
SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema.sql"


@pytest.fixture
async def pool():
    import asyncpg

    schema = f"ms_test_{uuid.uuid4().hex}"
    admin = await asyncpg.connect(dsn=PG_DSN)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = await asyncpg.create_pool(
        dsn=PG_DSN, min_size=1, max_size=2, server_settings={"search_path": schema}
    )
    try:
        await pool.execute(SCHEMA_PATH.read_text(encoding="utf-8"))
        yield pool
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


def _state(**changes):
    return {
        "guild_id": 1, "voice_channel_id": 2, "home_channel_id": 3, "dj_id": 4,
        "volume": 80, "loop_mode": 1, "position_ms": 5000, "paused": True,
        "current_track": "enc", "queue": ["q1", "q2"], "controller_message_id": 9,
        "autoplay": False, "radio_genre": "phonk", "effect": "nightcore", **changes,
    }


async def test_a_snapshot_round_trips_whatever_the_title_holds(pool):
    await music_state.save_state(pool, **_state(title="a\x00b\ud800", author="x" * 999))
    (row,) = await music_state.load_all_states(pool)
    assert {key: row[key] for key in _state()} == _state()
    assert row["title"] == "ab" and row["author"] == "x" * music_state.MAX_TRACK_TEXT

    await music_state.save_state(pool, **_state(volume=50))
    (row,) = await music_state.load_all_states(pool)
    assert row["volume"] == 50 and row["title"] is None and row["author"] is None

    await music_state.clear_state(pool, 1)
    assert await music_state.load_all_states(pool) == []


async def test_the_columns_are_added_to_an_existing_table(pool):
    await pool.execute("ALTER TABLE music_state DROP COLUMN title, DROP COLUMN author")
    await pool.execute(SCHEMA_PATH.read_text(encoding="utf-8"))
    await music_state.save_state(pool, **_state(title="t", author="a"))
    (row,) = await music_state.load_all_states(pool)
    assert (row["title"], row["author"]) == ("t", "a")
