"""Find members the bot has not seen yet (it starts without the member lists)."""

import asyncio
import logging

import discord
from discord.ext import commands

from tools.quotas import SlidingWindowQuota

log = logging.getLogger(__name__)

MEMBER_CHUNK = 100  # REQUEST_GUILD_MEMBERS accepts at most 100 ids

# Discord is asked about members on the same line as joining a voice channel, 110
# questions a minute for the whole bot: without limits of their own, names made up in
# commands and lists opened again and again keep everybody's music waiting.
_asked_by_member = SlidingWindowQuota(6, 30.0)
_names_for_all = SlidingWindowQuota(40, 60.0)
_lists_by_guild = SlidingWindowQuota(5, 60.0)
_lists_for_all = SlidingWindowQuota(30, 60.0)


# Loading the members of a server keeps about a kilobyte for each of them.
MAX_LOADED = 20_000
LOAD_SECONDS = 30


async def load_all(guild) -> bool:
    """Make sure every member of ``guild`` is known; False when that can't be done."""
    if guild.chunked:
        return True
    if (guild.member_count or 0) > MAX_LOADED:
        return False
    try:
        # discord.py waits for this with no limit, and an answer can be lost.
        await asyncio.wait_for(guild.chunk(), timeout=LOAD_SECONDS)
    except TimeoutError:
        return False
    return True


class MemberConverter(commands.MemberConverter):
    """discord.py's, which stops asking Discord past a limit: "member not found"."""

    _asker = None

    async def convert(self, ctx, argument):
        self._asker = ctx.author.id
        return await super().convert(ctx, argument)

    async def query_member_named(self, guild, argument):
        if not (_asked_by_member.hit(self._asker) and _names_for_all.hit(None)):
            return None
        return await super().query_member_named(guild, argument)

    async def query_member_by_id(self, bot, guild, user_id):
        # Not on that line: a moderator with the id always gets their answer.
        if not _asked_by_member.hit(self._asker):
            return None
        try:
            member = await guild.fetch_member(user_id)
        except discord.HTTPException:
            return None
        guild._add_member(member)  # as discord.py does: the next command knows them
        return member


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


async def load_presences(guild, user_ids):
    """Members of ``user_ids`` still in the guild, with what they are doing now.

    Never from the cache alone: Discord sends no presence update for a member the bot
    has not cached, and one cached by another lookup may lack their presence. A failed
    chunk is left out: "unknown" must not read as "doing nothing".

    The cached members are returned, which later events keep up to date. discord.py
    gives a copy that nothing updates for a member it had already.
    """
    ids, loaded = list(dict.fromkeys(user_ids)), []
    for start in range(0, len(ids), MEMBER_CHUNK):
        try:
            members = await guild.query_members(
                user_ids=ids[start : start + MEMBER_CHUNK],
                limit=MEMBER_CHUNK, cache=True, presences=True,
            )
        except Exception:
            log.warning("Presence query failed for guild %s", guild.id, exc_info=True)
            continue
        for member in members:
            cached = guild.get_member(member.id)
            if cached is None:  # left since
                continue
            # Offline is also what "never told" looks like; anything else is newer.
            if cached.status is discord.Status.offline:
                cached.activities = member.activities
                cached.client_status = member.client_status
            loaded.append(cached)
    return loaded


async def resolve_members(guild, user_ids):
    """id -> Member for the ids still in the guild, for a list a member opened.

    Only the members already known once lists were opened too often.
    """
    found = {uid: guild.get_member(uid) for uid in user_ids}
    if None in found.values() and _lists_by_guild.hit(guild.id) and _lists_for_all.hit(None):
        return (await lookup_members(guild, user_ids))[0]
    return {uid: member for uid, member in found.items() if member is not None}
