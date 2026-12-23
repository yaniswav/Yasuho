"""Live PostgreSQL checks of the action queue (skipped without a DSN)."""

import asyncio
import json
import os
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cogs.config import youtube
from cogs.system import dashboard_actions
from tools import i18n, premium, retention, settings
from tools import youtube as yt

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


async def test_the_configuration_kinds_run_from_the_row_to_the_tables(pool, monkeypatch):
    """Payload, writes and result through the real queue, SQL and settings cache."""

    from tests.cogs import test_dashboard_config_actions as fakes

    settings.invalidate_all()
    monkeypatch.setattr(i18n, "resolve_guild_locale", AsyncMock(return_value="en"))
    monkeypatch.setattr(
        youtube, "fetch_feed", AsyncMock(return_value=yt.Feed("Chan", ()))
    )
    monkeypatch.setattr(youtube, "get_session", lambda bot: None)
    monkeypatch.setattr(
        premium, "resolve_guild_limits", lambda bot, gid: premium.GUILD_FREE
    )
    role = fakes._Role()
    guild = fakes._Guild(fakes._Channel(), roles=[role])
    holder = fakes._Member(1, role)
    guild.get_member = lambda uid: (
        holder
        if uid == 1
        else SimpleNamespace(guild_permissions=SimpleNamespace(manage_guild=True))
    )
    bot = fakes._Bot(guild, pool)

    async def run(kind, payload):
        action_id = await pool.fetchval(
            "INSERT INTO dashboard_actions (guild_id, kind, payload, requested_by) "
            "VALUES ($1, $2, $3::jsonb, 9) RETURNING id",
            fakes.GID,
            kind,
            json.dumps(payload),
        )
        await dashboard_actions.handle_action(bot, action_id)
        return json.loads(
            await pool.fetchval("SELECT result FROM dashboard_actions WHERE id = $1", action_id)
        )

    channel_id = str(fakes.CID)
    posted = await run("ticket_panel_post", {"channel_id": channel_id})
    assert posted["ok"] is True and posted["channel_id"] == channel_id
    assert await pool.fetchval(
        "SELECT settings->'tickets_panel_channel' FROM guild_settings"
    ) == channel_id

    follow = {"channel": fakes.UC_A, "post_channel_id": channel_id}
    assert (await run("youtube_follow_add", follow))["status"] == "new"
    assert await run("youtube_follow_add", follow) == {"ok": False, "error": "cooldown"}
    row = await pool.fetchrow("SELECT post_channel, title, baselined FROM youtube_follows")
    assert tuple(row) == (fakes.CID, "Chan", True)

    # Written behind the cache the panel above filled, as the dashboard does.
    await pool.execute(
        "UPDATE guild_settings SET settings = settings || $1::jsonb",
        json.dumps({"birthdays": fakes.SAVED}),
    )
    assert await run("birthday_role_strip", {}) == {
        "ok": True,
        "role_id": str(fakes.ROLE),
        "failed": 0,
    }
    assert holder.roles == []
    settings.invalidate_all()


async def test_only_finished_rows_older_than_thirty_days_are_pruned(pool):
    async def row(scope, status, days):
        return await pool.fetchval(
            f"INSERT INTO dashboard_actions ({scope}, kind, status, created_at, updated_at) "
            "VALUES (1, 'k', $1, now() - INTERVAL '90 days', now() - $2 * INTERVAL '1 day') "
            "RETURNING id",
            status,
            days,
        )

    for scope in ("guild_id", "user_id"):
        for status in ("done", "failed"):
            await row(scope, status, 31)
    kept = {
        await row(scope, status, days)
        for scope in ("guild_id", "user_id")
        for status, days in (("done", 29), ("failed", 29), ("pending", 31), ("running", 31))
    }

    assert await retention.prune_finished_actions(pool) == 4
    assert {r["id"] for r in await pool.fetch("SELECT id FROM dashboard_actions")} == kept


async def test_an_action_cut_by_a_quick_restart_is_finished_soon_after_boot(pool, monkeypatch):
    ran = []

    async def _exec(_bot, _guild_id, payload):
        ran.append(payload["tag"])
        return {"ok": True}

    monkeypatch.setitem(dashboard_actions._EXECUTORS, "cut_kind", _exec)
    monkeypatch.setattr(dashboard_actions, "_ORPHAN_RESET_SECONDS", 1)
    monkeypatch.setattr(dashboard_actions, "_LATE_SWEEP_SECONDS", 1.5)
    for status in ("running", "done", "failed"):
        await pool.execute(
            "INSERT INTO dashboard_actions (guild_id, kind, payload, status) "
            "VALUES (1, 'cut_kind', $1::jsonb, $2)",
            json.dumps({"tag": status}),
            status,
        )

    cog = object.__new__(dashboard_actions.DashboardActions)
    cog.bot = SimpleNamespace(db_pool=pool, loop=asyncio.get_running_loop())
    cog._reconciled, cog._reconcile_task, cog._handlers = False, None, set()
    cog._maybe_reconcile()
    late = [task for task in cog._handlers if task is not cog._reconcile_task]
    await cog._reconcile_task
    assert ran == []  # the claim is seconds old: it could belong to a live process
    await asyncio.gather(*late)

    assert ran == ["running"]  # finished rows never run again
    rows = await pool.fetch("SELECT status FROM dashboard_actions ORDER BY id")
    assert [row["status"] for row in rows] == ["done", "done", "failed"]
