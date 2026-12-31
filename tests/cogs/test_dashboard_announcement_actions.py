"""Dashboard announcement executors: every write goes through the bot's store,
and every payload value is re-validated against the live guild."""

import datetime
import types

import discord
import pytest

from cogs.community.announcements_store import can_post_embeds
from cogs.system import dashboard_announcement_actions as actions


class _Store:
    role_id = None

    def __init__(self):
        self.calls = []

    async def create(self, guild_id, channel_id, author_id, **kwargs):
        self.calls.append(("create", guild_id, channel_id, author_id, kwargs))
        return {"id": 7, "next_run_at": datetime.datetime(2030, 1, 1, tzinfo=datetime.timezone.utc)}

    async def get(self, _guild_id, announcement_id):
        return None if announcement_id == 404 else {
            "id": announcement_id, "channel_id": 9, "role_id": self.role_id
        }

    async def update(self, guild_id, announcement_id, **changes):
        self.calls.append(("update", guild_id, announcement_id, changes))
        return None if announcement_id == 404 else {"id": announcement_id, "next_run_at": None}

    async def set_enabled(self, guild_id, announcement_id, enabled):
        raise ValueError("One-shot time must be in the future")

    async def delete(self, guild_id, announcement_id):
        self.calls.append(("delete", guild_id, announcement_id))
        return announcement_id != 404


class _Channel(discord.TextChannel):
    def __init__(self, perms):
        self.id = 9
        self._perms = perms

    def permissions_for(self, _member):
        return self._perms


def _world(*, perms=None, mentionable=True, actor_can_mention=False):
    store = _Store()
    channel = _Channel(perms or discord.Permissions(view_channel=True, send_messages=True, embed_links=True))
    role = types.SimpleNamespace(id=5, mentionable=mentionable, is_default=lambda: False)
    guild = types.SimpleNamespace(
        id=3, me=object(),
        get_channel=lambda cid: channel if cid == 9 else None,
        get_role=lambda rid: role if rid == 5 else None,
    )
    engine = types.SimpleNamespace(store=store)
    bot = types.SimpleNamespace(get_guild=lambda gid: guild if gid == 3 else None,
                                get_cog=lambda name: engine)
    actor = types.SimpleNamespace(
        id=42, guild_permissions=discord.Permissions(mention_everyone=actor_can_mention)
    )
    return bot, store, actor


PAYLOAD = {"channel_id": "9", "local_time": "2030-01-06T21:00", "timezone": "Europe/Paris",
           "recurrence": "weekly", "embed": {"title": "Movie night"}, "role_id": "5"}


async def test_create_goes_through_the_store_with_the_actor_as_author():
    bot, store, actor = _world()
    result = await actions._exec_create(bot, 3, dict(PAYLOAD), actor)
    assert result == {"ok": True, "announcement_id": "7", "next_run_at": "2030-01-01T00:00:00+00:00"}
    (_kind, guild_id, channel_id, author_id, kwargs), = store.calls
    assert (guild_id, channel_id, author_id) == (3, 9, 42)
    assert kwargs["local_time"] == datetime.datetime(2030, 1, 6, 21, 0)
    assert kwargs["role_id"] == 5 and kwargs["recurrence"] == "weekly"


async def test_an_unmentionable_role_needs_an_actor_who_could_ping_it():
    bot, store, actor = _world(mentionable=False)
    assert (await actions._exec_create(bot, 3, dict(PAYLOAD), actor))["error"] == "role_not_mentionable"
    assert store.calls == []
    bot, store, actor = _world(mentionable=False, actor_can_mention=True)
    assert (await actions._exec_create(bot, 3, dict(PAYLOAD), actor))["ok"] is True


async def test_payload_values_are_revalidated():
    bot, _store, actor = _world()
    cases = {
        "channel_not_found": {**PAYLOAD, "channel_id": "123"},
        "role_not_found": {**PAYLOAD, "role_id": "6"},
        "bad_payload": {**PAYLOAD, "local_time": "tomorrow"},
    }
    for code, payload in cases.items():
        assert (await actions._exec_create(bot, 3, payload, actor))["error"] == code
    no_send = _world(perms=discord.Permissions(view_channel=True))[0]
    assert (await actions._exec_create(no_send, 3, dict(PAYLOAD), actor))["error"] == "missing_permissions"


async def test_update_delete_and_enable_map_store_answers_to_codes():
    bot, store, actor = _world()
    assert (await actions._exec_update(bot, 3, {"announcement_id": "404"}, actor))["error"] == "not_found"
    assert (await actions._exec_delete(bot, 3, {"announcement_id": "404"}, actor))["error"] == "not_found"
    assert (await actions._exec_delete(bot, 3, {"announcement_id": "8"}, actor))["ok"] is True
    enable = await actions._exec_set_enabled(bot, 3, {"announcement_id": "8", "enabled": True}, actor)
    assert enable["error"] == "invalid_announcement"
    assert (await actions._exec_set_enabled(bot, 3, {"announcement_id": "8", "enabled": "yes"}, actor))["error"] == "bad_payload"


CAN_POST = discord.Permissions(view_channel=True, send_messages=True, embed_links=True)


def _split_world(actor_perms, *, channel_id=9):
    """A world where the bot can post in the channel and the actor has ``actor_perms``."""
    bot, store, actor = _world()
    guild = bot.get_guild(3)
    channel = _Channel(None)
    channel.id = channel_id
    channel.permissions_for = lambda member: actor_perms if member is actor else CAN_POST
    guild.get_channel = lambda cid: channel if cid == channel_id else None
    return bot, store, actor


@pytest.mark.parametrize("missing", ["view_channel", "send_messages", "embed_links"])
async def test_create_needs_an_actor_who_can_post_there(missing):
    perms = discord.Permissions(CAN_POST.value)
    setattr(perms, missing, False)
    bot, store, actor = _split_world(perms)
    result = await actions._exec_create(bot, 3, dict(PAYLOAD), actor)
    assert result == {"ok": False, "error": "actor_cannot_post"}
    assert store.calls == []


async def test_any_update_needs_an_actor_who_can_post_there():
    # Announcement 8 already posts in channel 9.
    bot, store, actor = _split_world(discord.Permissions.none(), channel_id=10)
    moved = {"announcement_id": "8", "channel_id": "10"}
    assert (await actions._exec_update(bot, 3, moved, actor))["error"] == "actor_cannot_post"

    bot, store, actor = _split_world(discord.Permissions.none())
    kept = {"announcement_id": "8", "channel_id": "9", "content": "new"}
    without = {"announcement_id": "8", "content": "new"}
    for payload in (kept, without):
        result = await actions._exec_update(bot, 3, payload, actor)
        assert result["error"] == "actor_cannot_post"
    assert store.calls == []
    assert (await actions._exec_delete(bot, 3, {"announcement_id": "8"}, actor))["ok"] is True

    gone = {"announcement_id": "404", "channel_id": "9"}
    assert (await actions._exec_update(bot, 3, gone, actor))["error"] == "not_found"

    bot, store, actor = _split_world(CAN_POST, channel_id=10)
    assert (await actions._exec_update(bot, 3, moved, actor))["ok"] is True


async def test_the_stored_role_is_checked_again_and_only_what_was_sent_is_written():
    new_text = {"announcement_id": "8", "content": "new"}
    bot, store, actor = _world(mentionable=False)
    store.role_id = 5
    result = await actions._exec_update(bot, 3, new_text, actor)
    assert result["error"] == "role_not_mentionable" and store.calls == []
    # Without that ping, or by somebody who may ping: accepted.
    assert (await actions._exec_update(bot, 3, {**new_text, "role_id": None}, actor))["ok"]
    bot, store, actor = _world(mentionable=False, actor_can_mention=True)
    store.role_id = 5
    assert (await actions._exec_update(bot, 3, new_text, actor))["ok"]
    assert store.calls == [("update", 3, 8, {"content": "new"})]
    # A role deleted since then does not lock the text.
    store.role_id = 6
    assert (await actions._exec_update(bot, 3, new_text, actor))["ok"]


async def test_resuming_needs_the_same_rights_and_pausing_none():
    def switch(enabled):
        return {"announcement_id": "8", "enabled": enabled}

    bot, _store, actor = _split_world(discord.Permissions.none())
    assert (await actions._exec_set_enabled(bot, 3, switch(True), actor))["error"] == "actor_cannot_post"
    # The store answers: the pause got through to it.
    assert (await actions._exec_set_enabled(bot, 3, switch(False), actor))["error"] == "invalid_announcement"
    bot, store, actor = _world(mentionable=False)
    store.role_id = 5
    assert (await actions._exec_set_enabled(bot, 3, switch(True), actor))["error"] == "role_not_mentionable"


def test_owner_and_administrators_can_post_anywhere():
    """discord.py's own resolution, on a channel that denies everything to everyone."""
    everyone = types.SimpleNamespace(id=3, _permissions=0, permissions=discord.Permissions.none())
    admin = discord.Permissions(administrator=True)
    admin_role = types.SimpleNamespace(id=6, _permissions=admin.value, permissions=admin)
    guild = types.SimpleNamespace(
        id=3, owner_id=1, default_role=everyone,
        get_role=lambda rid: {3: everyone, 6: admin_role}.get(rid),
    )
    channel = object.__new__(discord.TextChannel)
    channel.id, channel.guild = 9, guild
    channel._overwrites = [
        discord.abc._Overwrites({"id": 3, "type": 0, "allow": 0, "deny": CAN_POST.value})
    ]

    def member(user_id, *roles):
        return types.SimpleNamespace(id=user_id, _roles=list(roles), is_timed_out=lambda: False)

    assert can_post_embeds(channel, member(1))
    assert can_post_embeds(channel, member(2, 6))
    assert not can_post_embeds(channel, member(2))
