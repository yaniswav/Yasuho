"""The voice rooms Yasuho spawned from a join-to-create hub, one row per live room.

Discord does not say who created a channel, and a hub's category can also hold
channels an admin put there. This table is the only proof that a channel is a
temporary room: after a restart, or when a hub is removed, a channel without a row
is never deleted. No user id is stored, only channel, server and hub.

Typography rule: ASCII '-' and '...' only.
"""


async def record(pool, guild_id, hub_id, channel_id):
    """Note a room that was just created."""

    await pool.execute(
        "INSERT INTO autoroom_rooms (channel_id, guild_id, hub_id) VALUES ($1, $2, $3) "
        "ON CONFLICT (channel_id) DO NOTHING",
        channel_id,
        guild_id,
        hub_id,
    )


async def load_all(pool):
    """Every recorded room, for the start-up sweep."""

    return await pool.fetch(
        "SELECT channel_id, guild_id, hub_id FROM autoroom_rooms ORDER BY channel_id"
    )


async def load_hub(pool, guild_id, hub_id):
    """The channel ids of the rooms recorded for one hub."""

    rows = await pool.fetch(
        "SELECT channel_id FROM autoroom_rooms WHERE guild_id = $1 AND hub_id = $2 "
        "ORDER BY channel_id",
        guild_id,
        hub_id,
    )
    return [row["channel_id"] for row in rows]


async def forget(pool, channel_id):
    """Drop the row of a room that no longer exists."""

    await pool.execute("DELETE FROM autoroom_rooms WHERE channel_id = $1", channel_id)


async def forget_hub(pool, guild_id, hub_id):
    """Drop every row of a hub that was removed."""

    await pool.execute(
        "DELETE FROM autoroom_rooms WHERE guild_id = $1 AND hub_id = $2", guild_id, hub_id
    )
