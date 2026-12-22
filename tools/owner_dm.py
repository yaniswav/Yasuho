"""Send a plain-text DM to the bot owner(s), shared by the cogs that need to.

Team-aware: a Team-owned application has several owners, and each gets the
message. Nothing here raises (a cancellation aside), so a caller can run it as a
background task and only look at the returned bool.

``log`` and ``prefix`` belong to the caller: its lines keep its own logger name
and stay greppable as ``<prefix> kind=...`` / ``<prefix>-FAILED reason=...``.
"""

from __future__ import annotations

import discord


async def resolve_owner_ids(bot):
    """Every id this bot currently resolves as an owner - mirrors
    ``discord.ext.commands.Bot.is_owner`` exactly (``discord/ext/
    commands/bot.py``): the bot owner alone, or every admin/developer
    Team member if the application is Team-owned, with no ``user`` to
    check against since this is resolving the SET, not answering "is
    this one person an owner". Caches onto ``bot.owner_id``/
    ``bot.owner_ids`` exactly like ``is_owner`` itself does (the same
    attributes, the same shape), so this - or any later owner check -
    never re-fetches ``application_info`` once either is set.
    """
    owner_id = getattr(bot, "owner_id", None)
    if owner_id:
        return {owner_id}
    owner_ids = getattr(bot, "owner_ids", None)
    if owner_ids:
        return set(owner_ids)
    application_info = getattr(bot, "application_info", None)
    if application_info is None:
        return set()
    app = await application_info()
    if app.team:
        ids = {
            member.id
            for member in app.team.members
            if member.role
            in (discord.TeamMemberRole.admin, discord.TeamMemberRole.developer)
        }
        bot.owner_ids = ids
        return ids
    bot.owner_id = app.owner.id
    return {app.owner.id}


async def _send_one(bot, owner_id, text, *, kind, prefix, log):
    try:
        user = bot.get_user(owner_id)
        if user is None:
            user = await bot.fetch_user(owner_id)
        await user.send(text)
    except discord.Forbidden:
        log.warning("%s-FAILED reason=forbidden owner=%s", prefix, owner_id)
        return False
    except discord.HTTPException as error:
        log.warning(
            "%s-FAILED reason=http-%s owner=%s", prefix, error.status, owner_id
        )
        return False
    except Exception:
        log.exception("%s-FAILED reason=unexpected owner=%s", prefix, owner_id)
        return False
    log.info("%s kind=%s", prefix, kind)
    return True


async def deliver_owner_dm(bot, text, *, kind, prefix, log):
    """Resolve the owner(s), then send ``text`` to each, one failure never
    stopping delivery to the others. True if at least one received it."""
    try:
        owner_ids = await resolve_owner_ids(bot)
    except Exception:
        log.exception("%s-FAILED reason=owner-resolve-error", prefix)
        return False
    if not owner_ids:
        log.warning("%s-FAILED reason=no-owner-resolved", prefix)
        return False
    delivered = False
    for owner_id in owner_ids:
        if await _send_one(bot, owner_id, text, kind=kind, prefix=prefix, log=log):
            delivered = True
    return delivered
