"""Members typed in a command: Discord is not asked without end for unknown ones."""

import types

import discord
import pytest
from discord.ext import commands

import core

from tools import members
from tools.quotas import SlidingWindowQuota


class _Guild:
    shard_id = None
    _state = types.SimpleNamespace(member_cache_flags=types.SimpleNamespace(joined=True))

    def __init__(self):
        self.asked, self.fetched, self.id = [], 0, 7

    def get_member_named(self, _name):
        return None

    get_member = get_member_named

    async def fetch_member(self, _user_id):
        self.fetched += 1
        raise discord.NotFound(types.SimpleNamespace(status=404, reason=""), "no")

    async def query_members(self, name=None, *, user_ids=None, **_options):
        self.asked.append(name or user_ids[0])
        return []


def _ctx(guild, author=1):
    line = types.SimpleNamespace(is_ratelimited=lambda: False)
    return types.SimpleNamespace(
        guild=guild, author=types.SimpleNamespace(id=author),
        message=types.SimpleNamespace(mentions=[]),
        bot=types.SimpleNamespace(_get_websocket=lambda **_shard: line),
    )


@pytest.fixture(autouse=True)
def quotas(monkeypatch):
    monkeypatch.setattr(members, "_asked_by_member", SlidingWindowQuota(2, 30.0))
    monkeypatch.setattr(members, "_names_for_all", SlidingWindowQuota(3, 60.0))
    monkeypatch.setattr(members, "_lists_by_guild", SlidingWindowQuota(2, 60.0))
    monkeypatch.setattr(members, "_lists_for_all", SlidingWindowQuota(3, 60.0))


async def _look_for(guild, name, author=1):
    with pytest.raises(commands.MemberNotFound):
        await members.MemberConverter().convert(_ctx(guild, author), name)


async def test_one_member_stops_asking_discord():
    guild = _Guild()
    for name in ("a", "b", "c"):
        await _look_for(guild, name)
    assert len(guild.asked) == 2
    await _look_for(guild, "d", author=2)
    assert len(guild.asked) == 3
    await _look_for(guild, "e", author=3)  # the whole bot's limit
    assert len(guild.asked) == 3


async def test_a_member_the_bot_knows_is_always_found():
    guild, known = _Guild(), discord.Member.__new__(discord.Member)
    guild.get_member_named = lambda _name: known
    for _again in range(5):
        assert await members.MemberConverter().convert(_ctx(guild), "a") is known
    assert guild.asked == []


async def test_the_commands_use_it():
    core.Yasuho(None)
    assert commands.converter.CONVERTER_MAPPING[discord.Member] is members.MemberConverter


async def test_an_id_is_not_asked_on_the_line_of_the_voice():
    guild = _Guild()
    for number in range(3):
        await _look_for(guild, str(10**17 + number))
    assert guild.asked == [] and guild.fetched == 2


async def test_a_member_found_by_id_is_known_from_then_on():
    guild, member, known = _Guild(), types.SimpleNamespace(id=10**17), {}

    async def fetch_member(_user_id):
        return member

    guild.fetch_member = fetch_member
    guild._add_member = lambda found: known.update({found.id: found})
    assert await members.MemberConverter().convert(_ctx(guild), str(10**17)) is member
    assert known == {10**17: member}


async def test_a_list_opened_again_and_again_shows_the_members_already_known():
    guild, known = _Guild(), types.SimpleNamespace(id=5)
    guild.get_member = lambda uid: known if uid == 5 else None
    for _again in range(4):
        assert await members.resolve_members(guild, [5, 6]) == {5: known}
    assert len(guild.asked) == 2
    other = _Guild()
    other.id = 8
    for _again in range(2):
        assert await members.resolve_members(other, [6]) == {}
    assert len(other.asked) == 1  # the whole bot's limit


async def test_a_list_with_nobody_missing_costs_nothing():
    guild, known = _Guild(), types.SimpleNamespace(id=5)
    guild.get_member = lambda uid: known
    for _again in range(5):
        assert await members.resolve_members(guild, [5]) == {5: known}
    assert guild.asked == []
