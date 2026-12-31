"""Dashboard -> bot action queue: the configuration steps only the live bot can do.

Companion module to ``cogs/system/dashboard_actions.py`` (which owns the queue, the
claim and the result write-back), merged into its single kind table like
``dashboard_announcement_actions``.

Handler contract: ``async handler(bot, guild_id, payload, actor) -> dict``. The queue
has already checked that the actor has Manage Server
(``dashboard_actions._REQUIRED_PERMISSIONS``, refused as ``actor_missing_manage_guild``).
``guild_id`` is authoritative (the claimed row); every payload value is re-validated.
Snowflakes travel as strings, both ways.

* ``ticket_panel_post``: ``{"channel_id"}``. Posts the ticket panel of ``/ticket
  setup`` (stored panel message, server language), then stores the channel, which is
  what turns tickets on. If the channel cannot be stored, the panel is taken down.
  Success: ``{"ok": true, "channel_id", "message_id"}``. Errors: ``bad_channel_id``,
  ``channel_not_found``, ``not_text_channel``, ``missing_permissions``,
  ``actor_cannot_post`` (the person may not write there), ``send_failed``.
  Replay: posts a second panel; both work.
* ``ticket_disable``: ``{}``. Does what ``/ticket disable`` does: forgets the panel
  channel and nothing else, so the support role, the log channel and the panel
  message are kept. Posted panels stay and say tickets are not set up.
  Success: ``{"ok": true}``, also when tickets were already off. It does not need
  the cog: turning a feature off must always work.
  Replay: changes nothing more, unless tickets were turned back on in between.
* ``youtube_follow_add``: ``{"channel", "post_channel_id"}``, with the rules of
  ``/youtube add``: ``channel`` is a youtube.com link, an @handle or a channel id.
  Success: ``{"ok": true, "status": "new" | "updated", "yt_channel_id", "title"}``;
  ``title`` is empty when YouTube did not give the feed yet. Errors:
  ``bad_youtube_channel``, ``bad_channel_id``, ``channel_not_found``,
  ``not_text_channel``, ``missing_permissions``, ``actor_cannot_post`` (the person may
  not write there), ``cooldown`` (one try per server every 20 seconds, shared with
  the command), ``youtube_channel_not_found``, ``youtube_unreachable``, ``limit_reached`` (free 3 / Yasuho+ 25).
  Replay: finds the follow already there and answers ``updated``.
* ``birthday_role_strip``: ``{}``. Takes the SAVED birthday role off its holders. Save
  another role, or turn birthdays off, only once this action is DONE, and check that
  ``role_id`` is the role being replaced. A role id in the payload is ignored: it
  would let the caller empty any role.
  Success: ``{"ok": true, "role_id": str | null, "failed": int}``: ``null`` when
  birthdays are off, have no role, or the role is gone; ``failed`` counts the members
  who may still have it: Discord refused the removal, or could not look them up.
  Replay: takes the role off whoever still has it. Any run after the save, first or
  not, strips the NEW role instead: today's members do not get it back, and the old
  role stays on its holders.

Every kind can also answer ``guild_unavailable``, ``engine_unavailable`` (the cog is
not loaded; never from ``ticket_disable``) and the queue's own ``internal_error``.

Typography rule: ASCII '-' and '...' only.
"""

import logging

import discord

from cogs.config import youtube
from cogs.config.tickets import guild_config, preflight
from cogs.config.tickets.panel import send_panel
from tools import channel_access, premium, settings
from tools.snowflake import coerce_id
from tools.youtube import parse_channel_input

log = logging.getLogger(__name__)


def _error(code):
    return {"ok": False, "error": code}


def _text_channel(bot, guild_id, raw):
    """``(guild, channel, None)`` for a text channel of the server, or the refusal."""

    channel_id = coerce_id(raw)
    if channel_id is None:
        return None, None, _error("bad_channel_id")
    guild = bot.get_guild(guild_id)
    if guild is None or guild.me is None:
        return None, None, _error("guild_unavailable")
    channel = guild.get_channel(channel_id)
    if channel is None:
        return None, None, _error("channel_not_found")
    if not isinstance(channel, discord.TextChannel):
        return None, None, _error("not_text_channel")
    return guild, channel, None


async def _exec_ticket_panel_post(bot, guild_id, payload, actor):
    guild, channel, refusal = _text_channel(bot, guild_id, payload.get("channel_id"))
    if refusal is not None:
        return refusal
    # Without the cog nothing answers the button.
    if bot.get_cog("Tickets") is None:
        return _error("engine_unavailable")
    if preflight.missing_permissions(
        channel.permissions_for(guild.me), preflight.SETUP_PERMISSIONS
    ):
        return _error("missing_permissions")
    if not channel_access.can_write(channel, actor):
        return _error("actor_cannot_post")

    # The save this panel follows may not have been notified yet.
    settings.invalidate_guild(guild_id)
    blurb = await guild_config.panel_message(bot.db_pool, guild_id)
    try:
        message = await send_panel(bot, guild, channel, blurb)
    except discord.HTTPException:
        log.warning("dashboard_config_actions: ticket panel send failed in %s", channel.id)
        return _error("send_failed")
    try:
        await guild_config.set_key(
            bot.db_pool, guild_id, guild_config.KEY_PANEL_CHANNEL, channel.id
        )
    except Exception:
        # Tickets are not on there: do not leave a button that only refuses.
        try:
            await message.delete()
        except Exception:
            log.warning(
                "dashboard_config_actions: unusable ticket panel left in %s", channel.id
            )
        raise
    return {"ok": True, "channel_id": str(channel.id), "message_id": str(message.id)}


async def _exec_ticket_disable(bot, guild_id, payload, actor):
    await guild_config.set_key(
        bot.db_pool, guild_id, guild_config.KEY_PANEL_CHANNEL, None
    )
    return {"ok": True}


# What YouTubeAlerts.resolve_new refuses, in the words of the contract.
_YOUTUBE_REFUSALS = {
    "cooldown": "cooldown",
    "not_found": "youtube_channel_not_found",
    "unreachable": "youtube_unreachable",
}


async def _exec_youtube_follow_add(bot, guild_id, payload, actor):
    text = payload.get("channel")
    # Only what this parser accepts may ever reach the network.
    parsed = parse_channel_input(text) if isinstance(text, str) else None
    if parsed is None:
        return _error("bad_youtube_channel")
    guild, channel, refusal = _text_channel(bot, guild_id, payload.get("post_channel_id"))
    if refusal is not None:
        return refusal
    cog = bot.get_cog("YouTubeAlerts")
    if cog is None:
        return _error("engine_unavailable")
    if not channel.permissions_for(guild.me).send_messages:
        return _error("missing_permissions")
    if not channel_access.can_write(channel, actor):
        return _error("actor_cannot_post")

    problem, yt_channel_id, feed = await cog.resolve_new(guild_id, parsed)
    if problem is not None:
        return _error(_YOUTUBE_REFUSALS[problem])
    limit = premium.resolve_guild_limits(bot, guild_id).max_youtube_follows
    status = await youtube.add_follow(
        bot.db_pool, guild_id, yt_channel_id, channel.id, limit, feed
    )
    if status == "limit":
        return _error("limit_reached")
    return {
        "ok": True,
        "status": status,
        "yt_channel_id": yt_channel_id,
        "title": feed.title if feed is not None else "",
    }


async def _exec_birthday_role_strip(bot, guild_id, payload, actor):
    guild = bot.get_guild(guild_id)
    if guild is None:
        return _error("guild_unavailable")
    cog = bot.get_cog("Birthdays")
    if cog is None:
        return _error("engine_unavailable")
    # The role comes from the saved config only, never from the payload.
    settings.invalidate_guild(guild_id)
    config = await cog.config_for(guild_id)
    role_id = config["role_id"] if config["enabled"] else None
    if role_id is None or guild.get_role(role_id) is None:
        return {"ok": True, "role_id": None, "failed": 0}
    failed = await cog.strip_role(guild, role_id, config)
    return {"ok": True, "role_id": str(role_id), "failed": failed}


# Merged into ``dashboard_actions._EXECUTORS`` at import time.
EXECUTORS = {
    "ticket_panel_post": _exec_ticket_panel_post,
    "ticket_disable": _exec_ticket_disable,
    "youtube_follow_add": _exec_youtube_follow_add,
    "birthday_role_strip": _exec_birthday_role_strip,
}
