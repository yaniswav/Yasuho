"""``tools.modchecks.outside_reader``: who reads a log but not what is copied there.

Real discord.py roles, channels and threads: the permissions are worked out by the
library, not by a stand-in.
"""

from unittest import mock

import discord
import pytest

from tools.modchecks import outside_reader

GUILD, LOG, SOURCE, THREAD = 1, 50, 60, 70
MODS, ADMINS, BOT, STAFF = 11, 12, 13, 14
P = discord.Permissions


def _guild():
    def role(rid, name, perms=P.none(), **extra):
        return {"id": rid, "name": name, "permissions": str(perms.value), "position": rid, **extra}

    data = {
        "id": GUILD,
        "name": "Server",
        "owner_id": 9,
        "roles": [
            role(GUILD, "@everyone", P(view_channel=True, connect=True)),
            role(MODS, "Mods"),
            role(ADMINS, "Admins", P(administrator=True)),
            role(BOT, "Yasuho", tags={"bot_id": "5"}),
            role(STAFF, "Staff"),
        ],
    }
    return discord.Guild(data=data, state=mock.MagicMock())


def _channel(guild, cid, cls=discord.TextChannel, **rules):
    """``rules``: role name -> (allow, deny)."""
    ids = {"everyone": GUILD, "mods": MODS, "bot": BOT, "staff": STAFF}
    overwrites = [
        {"id": ids[name], "type": 0, "allow": str(allow.value), "deny": str(deny.value)}
        for name, (allow, deny) in rules.items()
    ]
    data = {
        "id": cid,
        "name": "c",
        "type": 0,
        "position": 0,
        "permission_overwrites": overwrites,
        "bitrate": 64000,
        "user_limit": 0,
    }
    channel = cls(state=guild._state, guild=guild, data=data)
    guild._add_channel(channel)
    return channel


SEE = (P(view_channel=True), P.none())
HIDE = (P.none(), P(view_channel=True))


def _thread(guild, kind):
    _channel(guild, SOURCE)
    data = {
        "id": THREAD,
        "parent_id": SOURCE,
        "owner_id": 9,
        "name": "t",
        "type": kind,
        "message_count": 0,
        "member_count": 1,
        "rate_limit_per_user": 0,
        "thread_metadata": {
            "archived": False,
            "auto_archive_duration": 60,
            "archive_timestamp": "2026-12-31T00:00:00+00:00",
        },
    }
    return discord.Thread(guild=guild, state=guild._state, data=data)


@pytest.mark.parametrize(
    "source, expected",
    [
        ({}, None),  # everybody reads it
        ({"everyone": HIDE, "mods": SEE}, None),
        ({"everyone": HIDE}, "Mods"),
        ({"everyone": HIDE, "staff": SEE}, "Mods"),
        ({"mods": HIDE}, "Mods"),
    ],
)
def test_each_role_of_the_log_must_read_the_source(source, expected):
    guild = _guild()
    log = _channel(guild, LOG, everyone=HIDE, mods=SEE)
    assert outside_reader(log, _channel(guild, SOURCE, **source)) == expected


def test_a_log_only_administrators_read_takes_everything():
    guild = _guild()
    log = _channel(guild, LOG, everyone=HIDE)
    assert outside_reader(log, _channel(guild, SOURCE, everyone=HIDE)) is None


def test_the_role_of_a_bot_is_not_a_reader():
    guild = _guild()
    log = _channel(guild, LOG, everyone=HIDE, bot=SEE)
    assert outside_reader(log, _channel(guild, SOURCE, everyone=HIDE)) is None


@pytest.mark.parametrize("kind, expected", [(11, None), (12, "Mods")])
def test_a_private_thread_takes_manage_threads(kind, expected):
    guild = _guild()
    log = _channel(guild, LOG, everyone=HIDE, mods=SEE)
    thread = _thread(guild, kind)
    assert outside_reader(log, thread) == expected
    guild.get_role(MODS)._permissions = P(manage_threads=True).value
    assert outside_reader(log, thread) is None


def test_the_channel_of_the_tickets_is_asked_like_its_private_threads():
    guild = _guild()
    log = _channel(guild, LOG, everyone=HIDE, mods=SEE)
    source = _channel(guild, SOURCE)
    assert outside_reader(log, source, private=True) == "Mods"
    assert outside_reader(log, source, private=True, team=(STAFF,)) == "Mods"
    assert outside_reader(log, source, private=True, team=(MODS,)) is None


def test_the_chat_of_a_locked_voice_room_takes_connect():
    guild = _guild()
    log = _channel(guild, LOG, everyone=HIDE, mods=SEE)
    locked = (P.none(), P(connect=True))
    room = _channel(guild, SOURCE, discord.VoiceChannel, everyone=locked)
    assert outside_reader(log, room) == "Mods"


def test_the_chat_of_a_stage_takes_connect_too():
    guild = _guild()
    log = _channel(guild, LOG, everyone=HIDE, mods=SEE)
    locked = (P.none(), P(connect=True))
    stage = _channel(guild, SOURCE, discord.StageChannel, everyone=locked)
    assert outside_reader(log, stage) == "Mods"


def test_what_cannot_be_checked_is_told_apart():
    guild = _guild()
    log = _channel(guild, LOG, everyone=HIDE, mods=SEE)
    thread = _thread(guild, 11)
    guild._channels.pop(SOURCE)  # its parent is not known
    assert outside_reader(log, thread) == ""
    assert outside_reader(object(), log) == ""


def test_a_thread_that_is_not_cached_hides_nothing_from_administrators():
    """A partial channel refuses everybody, administrators included."""
    guild = _guild()
    source = discord.PartialMessageable(state=guild._state, id=THREAD, guild_id=GUILD)
    assert outside_reader(_channel(guild, LOG, everyone=HIDE), source) is None
    assert outside_reader(_channel(guild, LOG, everyone=HIDE, mods=SEE), source) == ""
