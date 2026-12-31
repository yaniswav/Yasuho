"""Dashboard -> bot action queue: the "Send a test" executors.

Companion module to ``cogs/system/dashboard_actions.py`` (which owns the queue, the
claim and the result write-back), merged into its single kind table like
``dashboard_music_actions``. Each kind posts ONE real message in a channel the server
already configured, so an admin sees what members will see and learns why nothing
would arrive. ``guild_id`` is authoritative (the claimed row) and the ``actor`` (the
Member behind ``requested_by``) must still have Manage Server.

Payloads (snowflakes as strings):

* ``welcome_test``: ``{}``. Posts the SAVED greeting with the actor as the new member,
  even while greetings are off. Only the actor can be pinged by it, and only when the
  greeting pings.
* ``goodbye_test``: ``{}``. Posts the SAVED goodbye with the actor as the member who
  left, even while goodbyes are off, with a line saying that nobody did. It pings
  nobody.
* ``anilist_feed_test``: ``{"channel_id"}``, the channel or thread of one of this
  server's feeds. Posts a static sample card that says it is a test: no AniList
  request, no ping, no button. An archived thread is reopened, as for a real post.

Success: ``{"ok": true, "channel_id", "message_id", "warnings": [...]}``.
``warnings`` is empty or ``["card_failed"]`` (``welcome_test`` only): the card could
not be drawn, so the greeting went out without it, as a real one would have.

Error codes (under ``error``):

* ``actor_missing_manage_guild``, ``guild_unavailable``;
* ``engine_unavailable``: the Welcome or Goodbye cog is not loaded (``welcome_test``,
  ``goodbye_test``);
* ``no_channel``: no channel is configured for it (``welcome_test``, ``goodbye_test``);
* ``bad_channel_id``, ``feed_not_found`` (``anilist_feed_test``);
* ``channel_missing``: Yasuho does not see the channel (deleted or hidden from her);
* ``wrong_type``: nobody can post directly in it (a forum, a category);
* ``forbidden``, always with ``missing``: the permission names Yasuho lacks there,
  empty when Discord refused without one of them being missing;
* ``actor_cannot_post``: the person may not write in that channel themselves;
* ``cooldown``: one test per server (``welcome_test``, ``goodbye_test``) or per feed
  (``anilist_feed_test``) every :data:`COOLDOWN_SECONDS`, counted from the last test
  that got past every check above;
* ``greeting_rejected`` (``welcome_test``), ``goodbye_rejected`` (``goodbye_test``):
  Discord refused the content (an embed over 6000 characters, an unusable image
  address);
* ``discord_error``: any other error from Discord.

A test still waiting after 5 minutes, because the bot was off, is not posted: the
queue fails it with its own ``expired``.

Typography rule: ASCII '-' and '...' only.
"""

import logging

import discord

from cogs.anilist.airing import sample_airing_card
from cogs.anilist.helpers import find_channel, reopen
from cogs.config import arrivals, welcome
from tools import channel_access, i18n, settings
from tools.cooldowns import Cooldowns
from tools.i18n import _
from tools.snowflake import coerce_id

log = logging.getLogger(__name__)

COOLDOWN_SECONDS = 30
_cooldown = Cooldowns(COOLDOWN_SECONDS)


def _error(code, **extra):
    return {"ok": False, "error": code, **extra}


def _channel_refusal(channel, me, needed, actor):
    """Why Yasuho may not post in ``channel`` for ``actor``, as an error, or None."""

    if channel is None:
        return _error("channel_missing")
    # The rule of the real posts: whatever can be sent to, not a list of types.
    if not hasattr(channel, "send"):
        return _error("wrong_type")
    perms = channel.permissions_for(me)
    missing = [name for name in needed if not getattr(perms, name)]
    if missing:
        return _error("forbidden", missing=missing)
    return None if channel_access.can_write(channel, actor) else _error("actor_cannot_post")


def _claim_cooldown(key):
    """Take the slot of ``key``; False while a recent test still holds it."""

    if _cooldown.is_active(key):
        return False
    _cooldown.touch(key)
    return True


async def _post(channel, *, rejected, warnings=(), **kwargs):
    """Send the test; the answer Discord gives becomes the action's result."""

    try:
        message = await channel.send(**kwargs)
    except discord.Forbidden:
        return _error("forbidden", missing=[])
    except discord.NotFound:
        return _error("channel_missing")
    except discord.HTTPException as exc:
        log.warning(
            "dashboard_test_actions: test in channel %s failed (HTTP %s)",
            channel.id,
            exc.status,
        )
        return _error(rejected if exc.status == 400 else "discord_error")
    return {
        "ok": True,
        "channel_id": str(channel.id),
        "message_id": str(message.id),
        "warnings": list(warnings),
    }


async def _exec_welcome_test(bot, guild_id, payload, actor):
    if not actor.guild_permissions.manage_guild:
        return _error("actor_missing_manage_guild")
    guild = bot.get_guild(guild_id)
    if guild is None or guild.me is None:
        return _error("guild_unavailable")
    cog = bot.get_cog("Welcome")
    if cog is None:
        return _error("engine_unavailable")

    # The save this test follows may not have been notified yet.
    settings.invalidate_guild(guild_id)
    config = await cog.get_config(guild_id)
    if not config["channel_id"]:
        return _error("no_channel")
    channel = guild.get_channel(config["channel_id"])
    needed = ["view_channel", "send_messages"]
    if config["mode"] == welcome.MODE_EMBED:
        needed.append("embed_links")
    if welcome.wants_card(config):
        needed.append("attach_files")
    refusal = _channel_refusal(channel, guild.me, needed, actor)
    if refusal is not None:
        return refusal
    if not _claim_cooldown(("welcome", guild_id)):
        return _error("cooldown")

    greeting = await cog.build_greeting(config, actor)
    card_failed = welcome.wants_card(config) and "file" not in greeting
    return await _post(
        channel,
        rejected="greeting_rejected",
        warnings=["card_failed"] if card_failed else [],
        **greeting,
    )


async def _exec_goodbye_test(bot, guild_id, payload, actor):
    if not actor.guild_permissions.manage_guild:
        return _error("actor_missing_manage_guild")
    guild = bot.get_guild(guild_id)
    if guild is None or guild.me is None:
        return _error("guild_unavailable")
    cog = bot.get_cog("Goodbye")
    if cog is None:
        return _error("engine_unavailable")

    # The save this test follows may not have been notified yet.
    settings.invalidate_guild(guild_id)
    config = await cog.get_config(guild_id)
    if not config["channel_id"]:
        return _error("no_channel")
    channel = guild.get_channel(config["channel_id"])
    needed = ["view_channel", "send_messages"]
    if config["mode"] == arrivals.MODE_EMBED:
        needed.append("embed_links")
    refusal = _channel_refusal(channel, guild.me, needed, actor)
    if refusal is not None:
        return refusal
    if not _claim_cooldown(("goodbye", guild_id)):
        return _error("cooldown")

    message = await cog.build(config, actor, guild)
    # The members who read it would take it for true.
    with i18n.locale(await i18n.resolve_guild_locale(bot, guild)):
        note = "-# " + _("This is a test sent from the dashboard: nobody left.")
    text = message.get("content", "")[: arrivals.MAX_CONTENT - len(note) - 1]
    message["content"] = f"{text}\n{note}".strip()
    return await _post(channel, rejected="goodbye_rejected", **message)


async def _exec_anilist_feed_test(bot, guild_id, payload, actor):
    if not actor.guild_permissions.manage_guild:
        return _error("actor_missing_manage_guild")
    channel_id = coerce_id(payload.get("channel_id"))
    if channel_id is None or channel_id >= 2**63:
        return _error("bad_channel_id")
    guild = bot.get_guild(guild_id)
    if guild is None or guild.me is None:
        return _error("guild_unavailable")
    if not await bot.db_pool.fetchval(
        "SELECT TRUE FROM anilist_feeds WHERE guild_id = $1 AND channel_id = $2;",
        guild_id,
        channel_id,
    ):
        return _error("feed_not_found")

    channel = await find_channel(bot, channel_id)
    if channel is not None and getattr(channel, "guild", None) != guild:
        return _error("channel_missing")
    needed = ["view_channel", "send_messages"]
    if isinstance(channel, discord.Thread):
        needed[1] = "send_messages_in_threads"
        if channel.archived and channel.locked:
            needed.append("manage_threads")
    refusal = _channel_refusal(channel, guild.me, needed, actor)
    if refusal is not None:
        return refusal
    if not _claim_cooldown(("anilist", guild_id, channel_id)):
        return _error("cooldown")
    await reopen(channel)

    with i18n.locale(await i18n.resolve_guild_locale(bot, guild)):
        view = sample_airing_card()
    return await _post(
        channel,
        rejected="discord_error",
        view=view,
        allowed_mentions=discord.AllowedMentions.none(),
    )


# Merged into ``dashboard_actions._EXECUTORS`` at import time.
EXECUTORS = {
    "welcome_test": _exec_welcome_test,
    "goodbye_test": _exec_goodbye_test,
    "anilist_feed_test": _exec_anilist_feed_test,
}

# They post in public on the word of the person who asked: see
# ``dashboard_actions._ACTOR_KINDS``.
ACTOR_KINDS = frozenset(EXECUTORS)
