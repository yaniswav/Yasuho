"""A watched member the bot has not cached sends it nothing: load them."""

import types

import discord
import pytest

from cogs.config.twitch import Twitch
from tools import members


class _Top:
    def __gt__(self, _other):
        return True


LIVE = types.SimpleNamespace(
    id=5, name="Live", permissions=discord.Permissions.none(),
    managed=False, is_default=lambda: False,
)
STREAM = discord.Streaming(name="x", url="https://twitch.tv/x")


class _Member:
    def __init__(self, member_id, guild, *, streaming, has_role):
        self.id, self.guild = member_id, guild
        self.activities = (STREAM,) if streaming else ()
        self.client_status = object()
        self.status = discord.Status.offline
        self.roles = [LIVE] if has_role else []
        self.changes = []

    async def add_roles(self, role, reason=None):
        self.changes.append(("add", role.id))

    async def remove_roles(self, role, reason=None):
        self.changes.append(("remove", role.id))


class _Guild:
    id, unavailable = 1, False
    me = types.SimpleNamespace(top_role=_Top(), guild_permissions=discord.Permissions.all())

    def __init__(self, cached=()):
        self.cached, self.members, self.queries = set(cached), {}, []

    def get_role(self, role_id):
        return LIVE if role_id == LIVE.id else None

    def get_member(self, member_id):
        return self.members.get(member_id) if member_id in self.cached else None

    def get_channel(self, _channel_id):
        raise AssertionError("no alert is posted by this pass")

    async def query_members(self, *, user_ids, limit, cache, presences):
        assert cache and presences and limit >= len(user_ids)
        self.queries.append(list(user_ids))
        self.cached.update(i for i in user_ids if i in self.members)
        return [self.members[i] for i in user_ids if i in self.members]


def _setup(fake_pool, *, enabled=True, cached=()):
    guild = _Guild(cached)
    for member_id, streaming, has_role in (
        (1, True, False), (2, False, True), (3, True, True), (4, False, False),
    ):
        guild.members[member_id] = _Member(
            member_id, guild, streaming=streaming, has_role=has_role
        )
    fake_pool.fetch_return = [
        {"guild_id": 1, "user_ids": [1, 2, 3, 4, 9]},  # 9 has left
        {"guild_id": 2, "user_ids": [1]},  # the bot is not there any more
    ]
    cog = Twitch(types.SimpleNamespace(
        db_pool=fake_pool, get_guild=lambda gid: guild if gid == 1 else None,
        is_ready=lambda: True,
    ))

    async def config(_guild_id):
        return {"enabled": enabled, "role_id": LIVE.id, "channel_id": 8}

    cog.get_config = config
    return cog, guild


async def test_start_up_loads_the_watched_members_and_sets_the_role_right(fake_pool):
    cog, guild = _setup(fake_pool, cached=(1, 2, 3, 4))
    await cog.on_ready()
    assert guild.queries == [[1, 2, 3, 4, 9]]
    changes = {i: m.changes for i, m in guild.members.items()}
    assert changes == {1: [("add", 5)], 2: [("remove", 5)], 3: [], 4: []}


async def test_a_member_who_goes_live_during_the_pass_keeps_the_role(fake_pool):
    """Discord.py answers with a copy of a cached member, frozen at the question."""
    cog, guild = _setup(fake_pool, cached=(2, 4))
    cached = guild.members[4]
    cached.roles = [LIVE]
    frozen = _Member(4, guild, streaming=False, has_role=True)

    async def query(**_kwargs):
        return [guild.members[2], frozen]

    async def slow(_role, reason=None):
        cached.activities = (STREAM,)  # goes live while 2's role is removed

    guild.query_members, guild.members[2].remove_roles = query, slow
    await cog.on_ready()
    assert cached.changes == [] and frozen.changes == []


async def test_a_member_cached_without_presence_gets_it():
    guild = _Guild(cached=(1,))
    cached = guild.members[1] = _Member(1, guild, streaming=False, has_role=False)
    copy = _Member(1, guild, streaming=True, has_role=False)

    async def query(**_kwargs):
        return [copy]

    guild.query_members = query
    assert await members.load_presences(guild, [1]) == [cached]
    assert cached.activities == (STREAM,) and cached.client_status is copy.client_status

    # The stream ended right behind the answer: that event is the newer one.
    cached.activities, cached.status = (), discord.Status.online
    await members.load_presences(guild, [1])
    assert cached.activities == ()


async def test_alerts_turned_off_change_no_role(fake_pool):
    cog, guild = _setup(fake_pool, enabled=False)
    await cog.on_ready()
    assert guild.queries and not any(m.changes for m in guild.members.values())


async def test_the_regular_pass_only_asks_for_the_unknown_ones(fake_pool):
    cog, guild = _setup(fake_pool, cached=(1, 2, 4))
    await cog._load_new()
    assert guild.queries == [[3, 9]]
    assert not any(m.changes for m in guild.members.values())


async def test_an_unanswered_query_leaves_the_role_alone(fake_pool):
    cog, guild = _setup(fake_pool)

    async def silent(**_kwargs):
        raise TimeoutError

    guild.query_members = silent
    await cog.on_ready()
    assert not any(m.changes for m in guild.members.values())


@pytest.mark.parametrize("count, sizes", [(0, []), (100, [100]), (101, [100, 1])])
async def test_presences_are_asked_for_by_hundreds(count, sizes):
    guild = _Guild()
    await members.load_presences(guild, [*range(count), *range(count)])
    assert [len(q) for q in guild.queries] == sizes
