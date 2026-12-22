"""Dashboard -> bot action queue: the role pinged for a tracked anime.

Companion module to ``cogs/system/dashboard_actions.py`` (which owns the queue, the
claim and the result write-back), merged into its single kind table like
``dashboard_music_actions``. It goes through the bot rather than a direct table write
because the rule depends on who asks: the bot must not end up pinging a role that
person could not ping. Same rules, same storage and same cap as
``/anilist pingrole set|remove`` (``cogs/anilist/airing_roles.py``).

``anilist_pingrole_set`` payload: ``{"media_id", "role_id"}``. ``media_id`` is an
AniList anime id (number or string), ``role_id`` a snowflake string, or null to stop
pinging. A mapping belongs to the server and the title, not to one feed.

Success: ``{"ok": true, "media_id": <int>, "role_id": "..." | null}``. Clearing a title
that has no role is a success, and so is clearing one that is no longer tracked.

Error codes (under ``error``): ``actor_missing_manage_guild``, ``guild_unavailable``,
``bad_payload`` (an unusable media id, or ``role_id`` absent: only an explicit null
clears), ``title_not_tracked`` (no feed of this server tracks that anime),
``role_not_found``, ``role_not_mentionable`` (@everyone, or a role that is not
mentionable while the actor or Yasuho lacks Mention Everyone), ``limit_reached`` with
``limit`` (free 1 / Yasuho+ 100, archived ones count; changing the role of a title that
already has one is always allowed).

Typography rule: ASCII '-' and '...' only.
"""

from cogs.anilist import airing_roles
from tools import premium
from tools.snowflake import coerce_id

_MAX_MEDIA_ID = 2**31 - 1  # the column is an INTEGER


def _error(code, **extra):
    return {"ok": False, "error": code, **extra}


async def _exec_pingrole_set(bot, guild_id, payload, actor):
    if not actor.guild_permissions.manage_guild:
        return _error("actor_missing_manage_guild")
    media_id = coerce_id(payload.get("media_id"))
    if media_id is None or media_id > _MAX_MEDIA_ID or "role_id" not in payload:
        return _error("bad_payload")

    if payload["role_id"] is None:
        await airing_roles.clear_role(bot.db_pool, guild_id, media_id)
        return {"ok": True, "media_id": media_id, "role_id": None}

    guild = bot.get_guild(guild_id)
    if guild is None or guild.me is None:
        return _error("guild_unavailable")
    title = await airing_roles.tracked_title(bot.db_pool, guild_id, media_id)
    if title is None:
        return _error("title_not_tracked")
    role = guild.get_role(coerce_id(payload["role_id"]) or 0)
    if role is None:
        return _error("role_not_found")
    if not airing_roles.role_pingable_by_manager(
        role,
        actor.guild_permissions.mention_everyone,
        guild.me.guild_permissions.mention_everyone,
    ):
        return _error("role_not_mentionable")
    limit = premium.resolve_guild_limits(bot, guild_id).max_airing_roles
    if not await airing_roles.set_role(
        bot.db_pool, guild_id, media_id, role.id, title, limit
    ):
        return _error("limit_reached", limit=limit)
    return {"ok": True, "media_id": media_id, "role_id": str(role.id)}


# Merged into ``dashboard_actions._EXECUTORS`` at import time.
EXECUTORS = {"anilist_pingrole_set": _exec_pingrole_set}

# It makes the bot ping a role on the word of the person who asked: see
# ``dashboard_actions._ACTOR_KINDS``.
ACTOR_KINDS = frozenset(EXECUTORS)
