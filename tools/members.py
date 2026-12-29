"""Find members the bot has not seen yet (it starts without the member lists)."""

import logging

log = logging.getLogger(__name__)

MEMBER_CHUNK = 100  # REQUEST_GUILD_MEMBERS accepts at most 100 ids


async def lookup_members(guild, user_ids):
    """``(id -> Member, ids Discord could not tell us about)``: cache first, then
    gateway queries.

    The bot runs with chunk_guilds_at_startup=False, so get_member only sees cached
    members. ``limit`` must be passed with user_ids (the default of 5 would truncate
    a chunk). Members who left are in neither; a failed chunk is skipped, and its ids
    are in the second.
    """
    found, missing, unknown = {}, [], []
    for uid in dict.fromkeys(user_ids):
        member = guild.get_member(uid)
        if member is not None:
            found[uid] = member
        else:
            missing.append(uid)
    for start in range(0, len(missing), MEMBER_CHUNK):
        chunk = missing[start : start + MEMBER_CHUNK]
        try:
            members = await guild.query_members(user_ids=chunk, limit=MEMBER_CHUNK, cache=True)
        except Exception:
            log.warning("Member query failed for guild %s", guild.id, exc_info=True)
            unknown += chunk
            continue
        found.update({m.id: m for m in members})
    return found, unknown


async def resolve_members(guild, user_ids):
    """id -> Member for the ids still in the guild, as far as Discord answered."""
    return (await lookup_members(guild, user_ids))[0]
