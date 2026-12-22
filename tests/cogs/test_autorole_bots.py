"""``autorole_skip_bots``: a server can keep its auto-role from bots.

Off by default, honoured where the role is granted (``on_member_join``), dropped from
the settings cache by the dashboard's ``autorole`` notification, shown by
``/autorole info``.
"""

import json
import types

import discord
import pytest

from cogs.config import settings as settings_cog
from cogs.system import dashboard_sync, events
from tools import settings

GID = 4242


class _Pool:
    def __init__(self, blob=None, *, error=None, role_id=None):
        self.blob = blob
        self.error = error
        self.role_id = role_id
        self.settings_reads = 0

    async def fetchval(self, query, *args):
        if "guild_settings" in query:
            self.settings_reads += 1
            if self.error:
                raise self.error
            return None if self.blob is None else json.dumps(self.blob)
        if "FROM autorole" in query:
            return self.role_id
        assert "mutedmembers" in query
        return args[1]


class _Member:
    def __init__(self, *, bot, roles):
        self.id = 7
        self.bot = bot
        self.guild = types.SimpleNamespace(id=GID, get_role=roles.get)
        self.added = []

    async def add_roles(self, role, reason=None):
        self.added.append(role.id)


@pytest.fixture(autouse=True)
def _cold_settings():
    settings.invalidate_guild(GID)
    yield
    settings.invalidate_guild(GID)


def _role(role_id):
    return types.SimpleNamespace(
        id=role_id, name="Member", permissions=discord.Permissions.none()
    )


async def _join(pool, *, bot, muted=False):
    cog = object.__new__(events.Events)
    cog.bot = types.SimpleNamespace(
        db_pool=pool,
        blacklist=set(),
        autoroles={GID: 99},
        muteroles={GID: 66} if muted else {},
    )
    member = _Member(bot=bot, roles={99: _role(99), 66: _role(66)})
    await cog.on_member_join(member)
    return member.added


async def test_a_bot_is_skipped_only_when_the_setting_is_on():
    assert await _join(_Pool({"autorole_skip_bots": True}), bot=True) == []


@pytest.mark.parametrize(
    "blob", [None, {}, {"autorole_skip_bots": False}, {"autorole_skip_bots": "true"}]
)
async def test_bots_receive_the_role_by_default(blob):
    assert await _join(_Pool(blob), bot=True) == [99]


async def test_a_person_gets_the_role_without_a_settings_read():
    pool = _Pool({"autorole_skip_bots": True})
    assert await _join(pool, bot=False) == [99]
    assert pool.settings_reads == 0


async def test_an_unreadable_setting_is_the_default_and_keeps_the_re_mute():
    pool = _Pool(error=OSError("db down"))
    assert await _join(pool, bot=True, muted=True) == [99, 66]


async def test_the_dashboard_notification_applies_the_setting_at_once():
    pool = _Pool({}, role_id=99)
    assert await _join(pool, bot=True) == [99]
    pool.blob = {"autorole_skip_bots": True}
    bot = types.SimpleNamespace(db_pool=pool, autoroles={})
    payload = json.dumps({"kind": "autorole", "guildId": str(GID)})
    assert await dashboard_sync.dispatch(bot, payload) == "autorole"
    assert bot.autoroles == {GID: 99}
    assert await _join(pool, bot=True) == []


@pytest.mark.parametrize(
    "blob, shown", [({}, "Receive it too"), ({"autorole_skip_bots": True}, "Never receive it")]
)
async def test_autorole_info_shows_it(blob, shown):
    sent = []

    async def _send(*, embed):
        sent.append(embed)

    ctx = types.SimpleNamespace(guild=types.SimpleNamespace(id=GID), send=_send)
    cog = settings_cog.Settings(types.SimpleNamespace(db_pool=_Pool(blob, role_id=99)))
    await settings_cog.Settings.autorole_info.callback(cog, ctx)
    assert [(f.name, f.value) for f in sent[0].fields] == [
        ("Current auto-role", "<@&99>"),
        ("Bots", shown),
    ]
