"""A hub write must not revert, or lose, another one made at the same time.

All the hubs of a server live in one JSONB value that the bot saves whole. Adding or
removing a hub makes Discord calls in between, during which the dashboard (another
process) can save an edit of another hub, and the Discord panel or a second queued
action can change the list too. The settings cache under test is the REAL one, over a
pool that keeps the stored row: a re-read served from the cache would miss the
dashboard's write exactly like the old code did.

Typography rule: ASCII '-' and '...' only.
"""

from __future__ import annotations

import asyncio
import json
import types
from unittest import mock

import discord
import pytest

from cogs.config import rooms, rooms_config
from cogs.system import dashboard_actions
from tools import autoroom, settings

GUILD_ID = 100


class _Pool:
    """One ``guild_settings`` row; ``autoroom_rooms`` stays empty."""

    def __init__(self, hubs):
        self.blob = {"autorooms": hubs}

    async def fetchval(self, query, *args):
        assert "FROM guild_settings" in query
        await asyncio.sleep(0)
        return json.dumps(self.blob)

    async def fetch(self, query, *args):
        return []

    async def execute(self, query, *args):
        await asyncio.sleep(0)
        if "guild_settings" in query:
            _guild_id, key, value = args
            self.blob[key] = json.loads(value)

    def dashboard_edits(self, hub_id, **fields):
        """The dashboard's own write: straight to the row, bot cache untouched."""
        for hub in self.blob["autorooms"]:
            if hub["id"] == hub_id:
                hub.update(fields)

    def labels(self):
        return {hub["id"]: hub["label"] for hub in self.blob["autorooms"]}


class _Voice(discord.VoiceChannel):
    def __init__(self, channel_id, on_delete=None):
        self.id = channel_id
        self.guild = None
        self._on_delete = on_delete

    async def delete(self):
        await asyncio.sleep(0)
        if self._on_delete is not None:
            self._on_delete()


class _Guild:
    """Creates channels one round trip at a time, calling ``during`` in between."""

    def __init__(self, *channels, during=None):
        self.id = GUILD_ID
        self.preferred_locale = "en"
        self.categories = []
        self.channels = list(channels)
        self.me = types.SimpleNamespace(guild_permissions=discord.Permissions.all())
        self._during = during
        self._next_id = 9000

    def get_channel(self, channel_id):
        return next((c for c in self.channels if c.id == channel_id), None)

    async def create_category(self, name):
        self._next_id += 1
        category = types.SimpleNamespace(id=self._next_id)
        for _tick in range(20):  # slower than the reads of a rival add
            await asyncio.sleep(0)
        return category

    async def create_voice_channel(self, name, category=None):
        self._next_id += 1
        channel_id = self._next_id
        await asyncio.sleep(0)
        if self._during is not None:
            self._during()
        return types.SimpleNamespace(id=channel_id, mention="<#%s>" % channel_id)


def _hub(hub_id, trigger_id, label="Before"):
    return autoroom.default_hub(id=hub_id, hub_channel_id=trigger_id, label=label)


@pytest.fixture(autouse=True)
def _fresh_module_state():
    settings._cache.clear()
    autoroom.HUB_LOCKS.clear()
    yield
    settings._cache.clear()
    autoroom.HUB_LOCKS.clear()


def _cog(pool, guild=None):
    cogs = {}
    bot = types.SimpleNamespace(
        db_pool=pool,
        premium=None,
        get_guild=lambda gid: guild,
        get_cog=cogs.get,
    )
    cogs["TemporaryRooms"] = cog = rooms.TemporaryRooms(bot)
    return cog


_NEW = {
    "label": "New",
    "category_name": "NEW",
    "hub_name": "Join to create",
    "template": "{user}'s room",
    "user_limit": 0,
}


async def test_adding_a_hub_keeps_a_dashboard_edit_made_meanwhile():
    pool = _Pool([_hub("aaaa", 501)])
    guild = _Guild(during=lambda: pool.dashboard_edits("aaaa", label="After"))

    await _cog(pool)._add_hub(guild, **_NEW)

    labels = pool.labels()
    assert labels.pop("aaaa") == "After"
    assert list(labels.values()) == ["New"]


async def test_removing_a_hub_keeps_a_dashboard_edit_made_meanwhile():
    pool = _Pool([_hub("aaaa", 501), _hub("bbbb", 502)])
    trigger = _Voice(501, on_delete=lambda: pool.dashboard_edits("bbbb", label="After"))

    await _cog(pool)._remove_hub(_Guild(trigger), "aaaa")

    assert pool.labels() == {"bbbb": "After"}


async def test_editing_a_hub_keeps_a_dashboard_edit_the_cache_missed():
    pool = _Pool([_hub("aaaa", 501), _hub("bbbb", 502)])
    cog = _cog(pool)
    await cog._load_hubs(GUILD_ID)  # cached before the dashboard writes
    pool.dashboard_edits("bbbb", label="After")

    await cog._edit_hub(
        _Guild(), "aaaa", label="Mine", template="{user}", user_limit=0,
        max_rooms=5, private=False,
    )

    assert pool.labels() == {"aaaa": "Mine", "bbbb": "After"}


# ---------------------------------------------------------------------------
# One lock for the panel and the executors
# ---------------------------------------------------------------------------


def _interaction(guild):
    return types.SimpleNamespace(
        guild=guild,
        response=types.SimpleNamespace(defer=mock.AsyncMock()),
        followup=types.SimpleNamespace(send=mock.AsyncMock()),
    )


def _text(value):
    return types.SimpleNamespace(value=value)


def _panel_add(cog, guild, label):
    modal = types.SimpleNamespace(
        cog=cog,
        panel=types.SimpleNamespace(_rerender=mock.AsyncMock()),
        label_input=_text(label),
        category_input=_text("CAT"),
        hub_input=_text("Join"),
        template_input=_text("{user}"),
        limit_select=types.SimpleNamespace(values=["0"]),
    )
    return rooms_config.AddHubModal.on_submit(modal, _interaction(guild))


def _panel_edit(cog, guild, hub_id, label):
    modal = types.SimpleNamespace(
        cog=cog,
        panel=types.SimpleNamespace(_rerender=mock.AsyncMock()),
        hub_id=hub_id,
        label_input=_text(label),
        template_input=_text("{user}"),
        limit_select=types.SimpleNamespace(values=["0"]),
        rooms_input=_text("5"),
        private_radio=_text("public"),
    )
    return rooms_config.EditHubModal.on_submit(modal, _interaction(guild))


def _panel_remove(cog, guild, hub_id):
    panel = types.SimpleNamespace(cog=cog, _rerender=mock.AsyncMock())
    return rooms_config.AutoroomPanel._on_remove(panel, _interaction(guild), hub_id)


async def test_the_last_free_slot_is_not_filled_twice_from_two_surfaces():
    """Four hubs, a cap of five, a panel add and a dashboard add at once."""
    pool = _Pool([_hub("h%d" % i, 500 + i) for i in range(autoroom.MAX_HUBS - 1)])
    guild = _Guild()
    cog = _cog(pool, guild)

    await asyncio.gather(
        _panel_add(cog, guild, "From Discord"),
        dashboard_actions._exec_autoroom_hub_create(
            cog.bot, GUILD_ID, dict(_NEW), guild.me
        ),
    )

    assert len(pool.blob["autorooms"]) == autoroom.MAX_HUBS
    # The loser was refused before it created anything: one category, one trigger.
    assert guild._next_id == 9002


@pytest.mark.parametrize(
    "act",
    [
        lambda cog, guild: _panel_add(cog, guild, "New"),
        lambda cog, guild: _panel_edit(cog, guild, "aaaa", "Mine"),
        lambda cog, guild: _panel_remove(cog, guild, "aaaa"),
    ],
)
async def test_every_panel_write_waits_for_the_guilds_lock(act):
    pool = _Pool([_hub("aaaa", 501)])
    guild = _Guild()
    before = json.dumps(pool.blob)

    async with autoroom.HUB_LOCKS[GUILD_ID]:
        task = asyncio.create_task(act(_cog(pool, guild), guild))
        for _tick in range(50):
            await asyncio.sleep(0)
        assert json.dumps(pool.blob) == before
    await task

    assert json.dumps(pool.blob) != before
