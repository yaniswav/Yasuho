"""Live PostgreSQL checks of the action reconcile sweep (skipped without a DSN)."""

import json
import os
import uuid
from pathlib import Path

import pytest

from cogs.system import dashboard_actions

PG_DSN = os.environ.get("YASUHO_TEST_PG_DSN")
pytestmark = pytest.mark.skipif(PG_DSN is None, reason="YASUHO_TEST_PG_DSN not set")
SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema.sql"
TESTS = ("welcome_test", "goodbye_test", "anilist_feed_test")


@pytest.fixture
async def pool():
    import asyncpg

    schema = f"da_test_{uuid.uuid4().hex}"
    admin = await asyncpg.connect(dsn=PG_DSN)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = await asyncpg.create_pool(
        dsn=PG_DSN, min_size=1, max_size=4, server_settings={"search_path": schema}
    )
    try:
        await pool.execute(SCHEMA_PATH.read_text(encoding="utf-8"))
        yield pool
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


async def _queue(pool, kind, minutes, status="pending"):
    return await pool.fetchval(
        "INSERT INTO dashboard_actions (guild_id, kind, status, created_at) "
        "VALUES (1, $1, $2, now() - $3 * INTERVAL '1 minute') RETURNING id",
        kind,
        status,
        minutes,
    )


async def test_a_test_post_expires_long_before_any_other_action(pool, monkeypatch):
    late = [await _queue(pool, kind, 6) for kind in TESTS]
    late.append(await _queue(pool, "welcome_test", 6, "running"))
    late.append(await _queue(pool, "settings_reload", 61))
    recent = [await _queue(pool, kind, 4) for kind in TESTS]
    recent.append(await _queue(pool, "settings_reload", 59))
    working = await _queue(pool, "welcome_test", 6, "running")
    monkeypatch.setattr(dashboard_actions, "_INFLIGHT_ACTIONS", {working})
    driven = []

    async def _handle(_bot, action_id):
        driven.append(action_id)

    monkeypatch.setattr(dashboard_actions, "handle_action", _handle)

    await dashboard_actions.reconcile(type("Bot", (), {"db_pool": pool}))

    assert driven == recent
    rows = {
        row["id"]: (row["status"], row["result"])
        for row in await pool.fetch("SELECT id, status, result FROM dashboard_actions")
    }
    for action_id in late:
        status, result = rows[action_id]
        assert status == "failed"
        assert json.loads(result) == {"ok": False, "error": "expired"}
    assert rows[working] == ("running", None)
