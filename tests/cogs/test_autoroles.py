"""The auto-roles: what a new member receives, and the commands that choose it.

Storage against a real database is in test_autoroles_pg.py. ``autorole_skip_bots``
has no command: it is written by the web dashboard, served from the settings
cache and shown by ``/autorole info``.
"""

import asyncio
import json
import types

import discord
import pytest

from cogs.config import settings as settings_cog
from cogs.system import dashboard_sync, events
from tools import autoroles, premium, settings

GID = 4242
FREE = premium.FREE_MAX_AUTOROLES


class _Role:
    def __init__(self, role_id, *, position=1, permissions=None):
        self.id = role_id
        self.name = "Member"
        self.mention = f"<@&{role_id}>"
        self.position = position
        self.managed = False
        self.permissions = permissions or discord.Permissions.none()

    def is_default(self):
        return False

    def __lt__(self, other):
        return self.position < other.position

    def __ge__(self, other):
        return self.position >= other.position


def _guild(*roles, manage_roles=True):
    by_id = {role.id: role for role in roles}
    me = types.SimpleNamespace(
        top_role=_Role(1, position=50),
        guild_permissions=discord.Permissions(manage_roles=manage_roles),
    )
    return types.SimpleNamespace(id=GID, owner_id=1, me=me, get_role=by_id.get)


class _Pool:
    def __init__(self, blob=None, *, error=None, row=None):
        self.blob = blob
        self.error = error
        self.row = row
        self.settings_reads = 0

    async def fetchrow(self, query, *args):
        assert "FROM autorole" in query
        return self.row

    async def fetchval(self, query, *args):
        if "guild_settings" in query:
            self.settings_reads += 1
            if self.error:
                raise self.error
            return None if self.blob is None else json.dumps(self.blob)
        assert "mutedmembers" in query
        if self.error:
            raise self.error
        return args[1]


class _Member:
    def __init__(self, guild, *, bot, refuse=None):
        self.id = 7
        self.bot = bot
        self.guild = guild
        self.refuse = refuse or {}
        self.tried = []
        self.added = []

    async def add_roles(self, *roles, reason=None):
        (role,) = roles  # one call per role
        self.tried.append(role.id)
        if role.id in self.refuse:
            raise self.refuse[role.id]
        self.added.append(role.id)


@pytest.fixture(autouse=True)
def _cold_settings():
    settings.invalidate_guild(GID)
    yield
    settings.invalidate_guild(GID)


def _http(kind, status, code):
    response = types.SimpleNamespace(status=status, reason="")
    return kind(response, {"code": code, "message": ""})


def _yasuho_plus(limits=premium.GUILD_PREMIUM):
    return types.SimpleNamespace(for_guild=lambda _guild_id: limits)


async def _join(
    pool=None, *, stored=(99,), guild=None, bot=False, muted=False, refuse=None, plus=None
):
    cog = object.__new__(events.Events)
    cog.bot = types.SimpleNamespace(
        db_pool=pool or _Pool(),
        blacklist=set(),
        autoroles={GID: stored},
        muteroles={GID: 66} if muted else {},
        premium=plus,
    )
    guild = guild or _guild(_Role(66), *(_Role(r) for r in stored))
    member = _Member(guild, bot=bot, refuse=refuse)
    await cog.on_member_join(member)
    return member


# --- What is stored ---------------------------------------------------------


@pytest.mark.parametrize(
    "first, more, expected",
    [
        (1, None, (1,)),
        (1, "[]", (1,)),
        (1, '["2", "3"]', (1, 2, 3)),
        (1, ["3", 2], (1, 3, 2)),
        (1, '["2", "1", "2"]', (1, 2)),
        (1, '["x", null, true, "", "2"]', (1, 2)),
        (1, '{"2": 3}', (1,)),
        (1, '"234"', (1,)),
        (1, "null", (1,)),
        (None, '["2"]', ()),
    ],
)
def test_the_stored_values_are_read_in_order_without_junk(first, more, expected):
    assert autoroles.role_ids(first, more) == expected


# --- A member joins ---------------------------------------------------------


async def test_every_role_is_given_in_order():
    assert (await _join(stored=(3, 1, 2))).added == [3, 1, 2]


async def test_only_the_roles_within_the_limit_are_given():
    stored = tuple(range(1, FREE + 3))
    assert (await _join(stored=stored)).added == list(stored[:FREE])


async def test_yasuho_plus_gives_ten():
    stored = tuple(range(1, 13))
    member = await _join(stored=stored, plus=_yasuho_plus())
    assert member.added == list(range(1, 11))


async def test_a_role_that_cannot_be_given_keeps_its_place_and_costs_nobody_else():
    """The first N are counted as stored: the dashboard counts the same way."""
    guild = _guild(
        _Role(2, position=60),  # above the bot
        _Role(3, permissions=discord.Permissions(ban_members=True)),
        _Role(4),
        _Role(5),
    )
    assert (await _join(stored=(1, 4), guild=guild)).tried == [4]
    assert (await _join(stored=(2, 3, 4, 5), guild=guild)).tried == [4]


@pytest.mark.parametrize(
    "error",
    [
        _http(discord.Forbidden, 403, 50013),
        _http(discord.NotFound, 404, 10011),
        ConnectionResetError("dropped"),
    ],
)
async def test_a_refused_role_does_not_cost_the_next_ones(error):
    member = await _join(stored=(1, 2, 3), refuse={1: error})
    assert member.added == [2, 3]


async def test_a_member_who_left_is_not_tried_again():
    gone = _http(discord.NotFound, 404, events.UNKNOWN_MEMBER)
    assert (await _join(stored=(1, 2, 3), refuse={1: gone})).tried == [1]


async def test_a_role_that_became_dangerous_meanwhile_is_not_given():
    late = _Role(2)

    class _Slow(_Member):
        async def add_roles(self, *roles, reason=None):
            await super().add_roles(*roles, reason=reason)
            late.permissions = discord.Permissions(administrator=True)

    cog = object.__new__(events.Events)
    cog.bot = types.SimpleNamespace(autoroles={GID: (1, 2)}, premium=None)
    member = _Slow(_guild(_Role(1), late), bot=False)
    await cog._give_autoroles(member)
    assert member.added == [1]


async def test_nothing_is_tried_without_the_permission():
    guild = _guild(_Role(99), manage_roles=False)
    assert (await _join(guild=guild)).tried == []


async def test_a_muted_member_is_muted_before_receiving_the_roles():
    assert (await _join(stored=(1, 2), muted=True)).added == [66, 1, 2]


async def test_an_unreadable_mute_does_not_cost_the_roles():
    member = await _join(_Pool(error=OSError("db down")), muted=True)
    assert member.added == [99]


# --- Bots -------------------------------------------------------------------


async def test_a_bot_is_skipped_only_when_the_setting_is_on():
    pool = _Pool({"autorole_skip_bots": True})
    assert (await _join(pool, stored=(1, 2), bot=True)).added == []


@pytest.mark.parametrize(
    "blob", [None, {}, {"autorole_skip_bots": False}, {"autorole_skip_bots": "true"}]
)
async def test_bots_receive_the_roles_by_default(blob):
    assert (await _join(_Pool(blob), stored=(1, 2), bot=True)).added == [1, 2]


async def test_a_person_gets_the_roles_without_a_settings_read():
    pool = _Pool({"autorole_skip_bots": True})
    assert (await _join(pool)).added == [99]
    assert pool.settings_reads == 0


async def test_an_unreadable_setting_is_the_default():
    assert (await _join(_Pool(error=OSError("db down")), bot=True)).added == [99]


async def test_the_dashboard_notification_applies_both_values_at_once():
    pool = _Pool({}, row={"role_id": 99, "more": '["98"]'})
    assert (await _join(pool, bot=True)).added == [99]
    pool.blob = {"autorole_skip_bots": True}
    bot = types.SimpleNamespace(db_pool=pool, autoroles={})
    payload = json.dumps({"kind": "autorole", "guildId": str(GID)})
    assert await dashboard_sync.dispatch(bot, payload) == "autorole"
    assert bot.autoroles == {GID: (99, 98)}
    assert (await _join(pool, bot=True)).added == []


# --- Commands ---------------------------------------------------------------


class _Commands:
    """The /autorole commands over an in-memory store."""

    def __init__(self, monkeypatch, stored=(), roles=(), blob=None, plus=None):
        self.stored = tuple(stored)
        self.sent = []
        self.refused = []
        bot = types.SimpleNamespace(
            db_pool=_Pool(blob, row=self._row()),
            eager_cache_lock=asyncio.Lock(),
            premium=plus,
            autoroles={GID: self.stored} if stored else {},
        )
        self.bot = bot
        self.cog = settings_cog.Settings(bot)
        author = types.SimpleNamespace(
            id=1, top_role=_Role(5, position=40),
            guild_permissions=discord.Permissions(manage_roles=True),
        )
        self.ctx = types.SimpleNamespace(
            guild=_guild(*roles), author=author, send=self._send, defer=self._defer
        )

        async def update(_pool, guild_id, change):
            assert guild_id == GID
            # Or a reload of every server could overwrite this change.
            assert bot.eager_cache_lock.locked()
            before, self.stored = self.stored, tuple(change(self.stored))
            return before, self.stored

        async def refuse(_bot, _ctx, text, *, limit_key, benefit):
            self.refused.append((text, limit_key, benefit))

        monkeypatch.setattr(autoroles, "update", update)
        monkeypatch.setattr(settings_cog.premium_upsell, "refuse_in_context", refuse)

    def _row(self):
        if not self.stored:
            return None
        return {
            "role_id": self.stored[0],
            "more": json.dumps([str(r) for r in self.stored[1:]]),
        }

    async def _defer(self):
        pass

    async def _send(self, content=None, *, embed=None):
        self.sent.append(content if embed is None else embed)

    async def run(self, name, *args, **kwargs):
        command = getattr(settings_cog.Settings, name)
        await command.callback(self.cog, self.ctx, *args, **kwargs)
        # The map read on every join always says what is stored.
        assert self.bot.autoroles.get(GID, ()) == self.stored
        return self.sent[-1] if self.sent else None


def _shown(embed):
    return embed.fields[0].value.split("\n")


async def test_add_appends_the_role(monkeypatch):
    c = _Commands(monkeypatch, stored=(1,), roles=[_Role(1), _Role(2)])
    embed = await c.run("autorole_add", role=_Role(2))
    assert c.stored == (1, 2)
    assert _shown(embed) == ["<@&1>", "<@&2>"]


async def test_add_says_when_the_role_is_already_there(monkeypatch):
    c = _Commands(monkeypatch, stored=(1,), roles=[_Role(1)])
    embed = await c.run("autorole_add", role=_Role(1))
    assert c.stored == (1,)
    assert "already" in embed.description


async def test_add_stops_at_the_limit_and_names_the_paid_one(monkeypatch):
    stored = tuple(range(1, FREE + 1))
    c = _Commands(monkeypatch, stored=stored, roles=[_Role(r) for r in stored])
    await c.run("autorole_add", role=_Role(77))
    assert c.stored == stored
    ((text, key, benefit),) = c.refused
    assert str(FREE) in text and key == "max_autoroles" and benefit == "10"
    assert c.sent == []


async def test_a_deleted_role_leaves_its_place_to_a_new_one(monkeypatch):
    stored = tuple(range(1, FREE + 1))
    c = _Commands(monkeypatch, stored=stored, roles=[_Role(r) for r in stored[1:]])
    await c.run("autorole_add", role=_Role(77))
    assert c.stored == (*stored[1:], 77)


async def test_a_server_over_the_limit_can_drop_a_deleted_role(monkeypatch):
    """Yasuho+ ended: the deleted role would hold a place others wait for."""
    alive = tuple(range(2, FREE + 3))
    c = _Commands(monkeypatch, stored=(1, *alive), roles=[_Role(r) for r in alive])
    await c.run("autorole_add", role=_Role(alive[-1]))
    assert c.stored == alive
    c.stored = (1, *alive)
    await c.run("autorole_add", role=_Role(77))
    assert c.stored == alive and len(c.refused) == 1


async def test_over_the_limit_a_removal_brings_a_paused_role_back(monkeypatch):
    stored = tuple(range(1, FREE + 2))
    c = _Commands(monkeypatch, stored=stored, roles=[_Role(r) for r in stored])
    embed = await c.run("autorole_rm", role=_Role(1))
    assert c.stored == stored[1:]
    assert "paused" not in embed.fields[0].value


async def test_yasuho_plus_may_add_up_to_ten(monkeypatch):
    stored = tuple(range(1, 10))
    c = _Commands(
        monkeypatch, stored, [_Role(r) for r in range(1, 12)], plus=_yasuho_plus()
    )
    embed = await c.run("autorole_add", role=_Role(10))
    assert c.stored == (*stored, 10) and "paused" not in embed.fields[0].value
    await c.run("autorole_add", role=_Role(11))
    assert c.stored == (*stored, 10) and len(c.refused) == 1


async def test_add_refuses_a_role_with_powerful_permissions(monkeypatch):
    c = _Commands(monkeypatch, stored=(1,), roles=[_Role(1)])
    risky = _Role(2, permissions=discord.Permissions(manage_guild=True))
    assert "powerful permissions" in await c.run("autorole_add", role=risky)
    assert c.stored == (1,)


async def test_set_replaces_the_list_and_names_what_it_dropped(monkeypatch):
    c = _Commands(monkeypatch, stored=(1, 2, 3), roles=[_Role(r) for r in (1, 2, 3)])
    embed = await c.run("autorole_set", role=_Role(2))
    assert c.stored == (2,)
    assert "<@&1> <@&3>" in embed.description and "<@&2>" not in embed.description


async def test_remove_takes_one_role_or_all(monkeypatch):
    c = _Commands(monkeypatch, stored=(1, 2, 3), roles=[_Role(r) for r in (1, 2, 3)])
    embed = await c.run("autorole_rm", role=_Role(1))
    assert c.stored == (2, 3)
    assert _shown(embed) == ["<@&2>", "<@&3>"]
    assert "not in the list" in (await c.run("autorole_rm", role=_Role(9))).description
    assert c.stored == (2, 3)
    assert "no longer" in (await c.run("autorole_rm")).description
    assert c.stored == ()
    assert GID not in c.bot.autoroles
    assert (await c.run("autorole_rm")).description is None


def test_a_misspelt_role_never_means_all_of_them():
    """Optional[Role] would swallow the conversion error and pass None."""
    param = settings_cog.Settings.autorole_rm.clean_params["role"]
    assert param.converter is discord.Role
    assert param.default is None


@pytest.mark.parametrize(
    "blob, shown",
    [({}, "Receive them too"), ({"autorole_skip_bots": True}, "Never receive them")],
)
async def test_info_shows_the_paused_the_deleted_and_the_bots(monkeypatch, blob, shown):
    stored = tuple(range(1, FREE + 2))
    c = _Commands(
        monkeypatch, stored=stored, roles=[_Role(r) for r in stored[1:]], blob=blob
    )
    embed = await c.run("autorole_info")
    lines = _shown(embed)
    assert lines[0] == "Deleted role (`1`)"
    assert lines[1:FREE] == [f"<@&{r}>" for r in stored[1:FREE]]
    assert lines[FREE] == f"<@&{stored[FREE]}> - paused (over the limit)"
    assert (embed.fields[1].name, embed.fields[1].value) == ("Bots", shown)


async def test_info_marks_a_role_the_bot_cannot_give(monkeypatch):
    roles = [
        _Role(1),
        _Role(2, position=60),
        _Role(3, permissions=discord.Permissions(ban_members=True)),
    ]
    embed = await _Commands(monkeypatch, (1, 2, 3), roles).run("autorole_info")
    assert ["can't give" in line for line in _shown(embed)] == [False, True, True]


async def test_info_without_any_role(monkeypatch):
    embed = await _Commands(monkeypatch).run("autorole_info")
    assert [f.value for f in embed.fields] == ["No role"]


async def test_the_config_panel_shows_the_given_roles_and_counts_the_paused():
    bot = types.SimpleNamespace(
        db_pool=None, prefixes={}, default_prefix="?", get_cog=lambda _name: None,
        autoroles={GID: tuple(range(1, FREE + 3))},
    )
    guild = types.SimpleNamespace(name="G", id=GID, icon=None)
    cog = settings_cog.Settings(bot)
    state = await cog._config_state(guild)
    panel = settings_cog.ConfigPanel(cog, 9, guild, state)
    text = "\n".join(
        c.content for c in panel.walk_children() if isinstance(c, discord.ui.TextDisplay)
    )
    assert "<@&1> <@&2> <@&3> · 2 paused" in text
