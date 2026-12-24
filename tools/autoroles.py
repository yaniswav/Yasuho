"""The roles a server gives to every member who joins, in order.

The web dashboard reads and writes the same two places, so the shape is a
contract with it:

* ``autorole.role_id`` is the first role. No row means the feature is off,
  whatever the key below holds.
* ``guild_settings.settings->'autorole_more'`` is the ordered JSON list of the
  other roles, ids as strings. A missing key and an empty list are the same.

Only the first ``GuildLimits.max_autoroles`` of them are given. The others stay
stored: a server that loses Yasuho+ loses nothing, and gets them back with it.
"""

import json

from tools import settings
from tools.snowflake import coerce_id, coerce_ids

AUTOROLE_MORE_KEY = "autorole_more"

_SELECT = (
    f"SELECT guild_id, role_id, settings->'{AUTOROLE_MORE_KEY}' AS more "
    "FROM autorole LEFT JOIN guild_settings USING (guild_id)"
)
LOAD_ALL = _SELECT + ";"


def role_ids(first, more):
    """The ordered ids behind the two stored values, without repeats or junk."""
    first = coerce_id(first)
    if first is None:
        return ()
    if isinstance(more, str):  # asyncpg hands jsonb over as text
        more = json.loads(more)
    return tuple(dict.fromkeys([first, *coerce_ids(more)]))


async def load_all(pool):
    """``{guild_id: role ids}`` for every server that has an auto-role."""
    rows = await pool.fetch(LOAD_ALL)
    return {row["guild_id"]: role_ids(row["role_id"], row["more"]) for row in rows}


async def load_one(pool, guild_id):
    """One server's role ids, or None when it has no auto-role."""
    row = await pool.fetchrow(_SELECT + " WHERE guild_id = $1;", guild_id)
    return role_ids(row["role_id"], row["more"]) if row is not None else None


async def update(pool, guild_id, change):
    """Store ``change(current ids)``; return the ids before and after."""
    async with pool.acquire() as conn, conn.transaction():
        # guild_settings is locked first, as the dashboard does: the other order
        # could deadlock with a save made there at the same moment.
        await conn.execute(
            "INSERT INTO guild_settings (guild_id) VALUES ($1) "
            "ON CONFLICT (guild_id) DO NOTHING",
            guild_id,
        )
        more = await conn.fetchval(
            f"SELECT settings->'{AUTOROLE_MORE_KEY}' FROM guild_settings "
            "WHERE guild_id = $1 FOR UPDATE",
            guild_id,
        )
        first = await conn.fetchval(
            "SELECT role_id FROM autorole WHERE guild_id = $1 FOR UPDATE", guild_id
        )
        before = role_ids(first, more)
        after = tuple(change(before))
        # An empty result is always written: a program that only knows the first
        # role may have left a list behind.
        if after and after == before:
            return before, after
        if after:
            await conn.execute(
                "INSERT INTO autorole (guild_id, role_id) VALUES ($1, $2) "
                "ON CONFLICT (guild_id) DO UPDATE SET role_id = EXCLUDED.role_id",
                guild_id,
                after[0],
            )
        else:
            await conn.execute("DELETE FROM autorole WHERE guild_id = $1", guild_id)
        await conn.execute(
            "UPDATE guild_settings SET settings = "
            f"jsonb_set(settings, '{{{AUTOROLE_MORE_KEY}}}', $2::jsonb) "
            "WHERE guild_id = $1",
            guild_id,
            json.dumps([str(role_id) for role_id in after[1:]]),
        )
    settings.invalidate_guild(guild_id)
    return before, after
