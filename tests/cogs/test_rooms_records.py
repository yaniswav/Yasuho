"""Only a recorded room may be deleted: by the start-up sweep and by a hub removal.

Both used to treat every channel of a hub's category as a leftover temporary room,
so a restart deleted an empty permanent voice channel and a hub removal deleted the
text channels an admin had put there. The channels are subclasses of the real
discord.py classes so the ``isinstance`` dispatch is the real one, and the pool
holds the ``autoroom_rooms`` rows in memory (the SQL itself runs against PostgreSQL
in test_rooms_records_pg.py).

Typography rule: ASCII '-' and '...' only.
"""

from __future__ import annotations

import asyncio
import copy
import types
from unittest import mock

import discord
import pytest
from discord.components import _component_factory

from cogs.config import rooms

GUILD_ID = 100
BOT_ID = 1
OWNER_ID = 42
CATEGORY_ID = 444
OTHER_CATEGORY_ID = 445
TRIGGER_ID = 555
OTHER_TRIGGER_ID = 556
ROOM_ID = 666
PERMANENT_ID = 777
HUB_ID = "abc12345"


class _Pool:
    """The ``autoroom_rooms`` table, as ``{channel_id: (guild_id, hub_id)}``."""

    def __init__(self, rows=None, broken=False):
        self.rows = dict(rows or {})
        self.broken = broken  # True: always; a number: that many calls

    def _fail(self):
        if self.broken:
            if self.broken is not True:
                self.broken -= 1
            raise RuntimeError("db down")

    async def fetch(self, query, *args):
        self._fail()
        assert "FROM autoroom_rooms" in query
        return [
            {"channel_id": cid, "guild_id": gid, "hub_id": hub_id}
            for cid, (gid, hub_id) in self.rows.items()
            if not args or (gid, hub_id) == args
        ]

    async def execute(self, query, *args):
        self._fail()
        if query.startswith("INSERT INTO autoroom_rooms"):
            channel_id, guild_id, hub_id = args
            self.rows[channel_id] = (guild_id, hub_id)
        elif "WHERE channel_id = $1" in query:
            self.rows.pop(args[0], None)
        elif "WHERE guild_id = $1 AND hub_id = $2" in query:
            self.rows = {c: v for c, v in self.rows.items() if v != args}
        else:
            raise AssertionError(query)


def _grant(**kwargs):
    return discord.PermissionOverwrite(manage_channels=True, **kwargs)


def _user(user_id):
    return discord.Object(user_id, type=discord.Member)


class _Deleting:
    def __init__(self, channel_id, *, members=(), overwrites=None, refuse=False):
        self.id = channel_id
        self.name = "channel-%s" % channel_id
        self.guild = None
        self.deletes = 0
        self.purge_checks = []
        self._members = list(members)
        self._ows = dict(overwrites or {})
        self._refuse = refuse

    @property
    def members(self):
        return list(self._members)

    @property
    def overwrites(self):
        return dict(self._ows)

    async def delete(self):
        if self._refuse:
            raise discord.Forbidden(
                types.SimpleNamespace(status=403, reason="Forbidden"), "no"
            )
        self.deletes += 1

    async def purge(self, *, limit, check, bulk):
        self.purge_checks.append(check)


class _Voice(_Deleting, discord.VoiceChannel):
    pass


class _Text(_Deleting, discord.TextChannel):
    pass


class _Category(_Deleting, discord.CategoryChannel):
    def __init__(self, channel_id, children=(), **kwargs):
        super().__init__(channel_id, **kwargs)
        self.children = list(children)

    @property
    def channels(self):
        return list(self.children)

    @property
    def voice_channels(self):
        return [c for c in self.children if isinstance(c, _Voice)]


class _Guild:
    def __init__(self, *channels, unavailable=False):
        self.id = GUILD_ID
        self.unavailable = unavailable
        self.channels = list(channels)
        for channel in channels:
            channel.guild = self

    def get_channel(self, channel_id):
        return next((c for c in self.channels if c.id == channel_id), None)


def _hub(hub_id=HUB_ID, trigger_id=TRIGGER_ID, category_id=CATEGORY_ID):
    return {
        "id": hub_id,
        "label": "Ranked",
        "category_id": category_id,
        "hub_channel_id": trigger_id,
        "template": "{user}'s room",
        "user_limit": 0,
        "max_rooms": 20,
        "private": False,
    }


def _cog(guild, rows=None, hubs=None, broken=False):
    pool = _Pool(rows, broken=broken)
    bot = types.SimpleNamespace(
        db_pool=pool,
        user=types.SimpleNamespace(id=BOT_ID),
        get_guild=lambda gid: guild if gid == GUILD_ID else None,
        get_channel=guild.get_channel,
        wait_until_ready=mock.AsyncMock(),
    )
    cog = rooms.TemporaryRooms(bot)
    hubs = [_hub()] if hubs is None else hubs
    cog._index_guild(GUILD_ID, hubs)
    cog._load_hubs = mock.AsyncMock(return_value=hubs)
    cog._save_hubs = mock.AsyncMock()
    cog._post_room_controls = mock.AsyncMock()
    # The reaper is exercised on its own below; here only "was it armed" matters.
    cog.reap = cog._cleanup_room
    cog._cleanup_room = mock.AsyncMock()
    return cog


def _panels(cog):
    return [call.args[0].id for call in cog._post_room_controls.await_args_list]


# ---------------------------------------------------------------------------
# The start-up sweep
# ---------------------------------------------------------------------------


async def test_the_sweep_never_deletes_an_empty_channel_it_has_no_record_of():
    permanent = _Voice(PERMANENT_ID)
    category = _Category(CATEGORY_ID, [_Voice(TRIGGER_ID), permanent])
    cog = _cog(_Guild(category, *category.children))

    await cog.on_ready()

    assert permanent.deletes == 0
    assert _panels(cog) == []


async def test_the_sweep_never_deletes_another_hubs_trigger_in_the_same_category():
    """A second hub's trigger moved here, its own category gone, is not a room."""
    other = _Voice(OTHER_TRIGGER_ID, members=[_user(9)], overwrites={_user(9): _grant()})
    category = _Category(CATEGORY_ID, [_Voice(TRIGGER_ID), other])
    cog = _cog(
        _Guild(category, *category.children),
        hubs=[_hub(), _hub("other001", OTHER_TRIGGER_ID, OTHER_CATEGORY_ID)],
    )

    await cog.on_ready()

    assert other.deletes == 0
    assert _panels(cog) == []  # nor does it get a room panel


async def test_an_occupied_channel_without_a_record_gets_no_panel():
    """Its Claim button would give a member manage rights on a permanent channel.

    A member holding Manage Channels on it proves nothing: an admin can grant that
    on any channel. The start-up used to read it as a room's owner marker.
    """
    permanent = _Voice(
        PERMANENT_ID, members=[_user(9)], overwrites={_user(OWNER_ID): _grant()}
    )
    category = _Category(CATEGORY_ID, [_Voice(TRIGGER_ID), permanent])
    cog = _cog(_Guild(category, *category.children))

    await cog.on_ready()

    cog._cleanup_room.assert_not_called()
    assert _panels(cog) == []
    assert permanent.purge_checks == []  # its chat is not touched either
    assert cog._room_owners == {}


async def test_the_sweep_reaps_an_empty_recorded_room_and_drops_its_record():
    room = _Voice(ROOM_ID)
    category = _Category(CATEGORY_ID, [_Voice(TRIGGER_ID), room])
    cog = _cog(_Guild(category, *category.children), {ROOM_ID: (GUILD_ID, HUB_ID)})

    await cog.on_ready()

    assert room.deletes == 1
    assert cog.bot.db_pool.rows == {}


async def test_the_sweep_keeps_the_record_of_a_room_discord_refused_to_delete():
    room = _Voice(ROOM_ID, refuse=True)
    category = _Category(CATEGORY_ID, [_Voice(TRIGGER_ID), room])
    cog = _cog(_Guild(category, *category.children), {ROOM_ID: (GUILD_ID, HUB_ID)})

    await cog.on_ready()

    assert cog.bot.db_pool.rows == {ROOM_ID: (GUILD_ID, HUB_ID)}


async def test_the_sweep_re_arms_an_occupied_recorded_room():
    room = _Voice(
        ROOM_ID, members=[_user(OWNER_ID)], overwrites={_user(OWNER_ID): _grant()}
    )
    category = _Category(CATEGORY_ID, [_Voice(TRIGGER_ID), room])
    cog = _cog(_Guild(category, *category.children), {ROOM_ID: (GUILD_ID, HUB_ID)})

    await cog.on_ready()

    assert room.deletes == 0
    assert _panels(cog) == [ROOM_ID]
    assert cog._active[(GUILD_ID, HUB_ID)] == {ROOM_ID}
    cog._cleanup_room.assert_called_once_with(ROOM_ID, GUILD_ID, HUB_ID)


async def test_the_bots_own_grant_does_not_make_it_the_owner_of_a_room():
    room = _Voice(ROOM_ID, members=[_user(9)], overwrites={_user(BOT_ID): _grant()})
    category = _Category(CATEGORY_ID, [_Voice(TRIGGER_ID), room])
    cog = _cog(_Guild(category, *category.children), {ROOM_ID: (GUILD_ID, HUB_ID)})

    await cog.on_ready()

    assert _panels(cog) == [ROOM_ID]
    assert cog._room_owners == {}  # left unowned, so the panel offers Claim


async def test_the_sweep_finds_rooms_spawned_outside_a_missing_category():
    """The stored category is gone, so the hub spawned in the trigger's current one."""
    empty = _Voice(ROOM_ID)
    live = _Voice(667, members=[_user(OWNER_ID)])
    permanent = _Voice(PERMANENT_ID)
    current = _Category(OTHER_CATEGORY_ID, [_Voice(TRIGGER_ID), empty, live, permanent])
    cog = _cog(
        _Guild(current, *current.children),
        {ROOM_ID: (GUILD_ID, HUB_ID), 667: (GUILD_ID, HUB_ID)},
    )

    await cog.on_ready()

    assert (empty.deletes, live.deletes, permanent.deletes) == (1, 0, 0)
    assert _panels(cog) == [667]


@pytest.mark.parametrize("unavailable", [True, False])
async def test_a_missing_channel_only_drops_its_record_when_the_server_is_there(
    unavailable,
):
    guild = _Guild(unavailable=unavailable)
    cog = _cog(guild, {ROOM_ID: (GUILD_ID, HUB_ID), 9: (999, "gone")})

    await cog.on_ready()

    kept = {9: (999, "gone")}  # a server that is not in the cache proves nothing
    if unavailable:
        kept[ROOM_ID] = (GUILD_ID, HUB_ID)
    assert cog.bot.db_pool.rows == kept


async def test_the_sweep_leaves_a_room_this_process_just_spawned_alone():
    """Created while the sweep runs: recorded, still empty, owner on the way."""
    room = _Voice(ROOM_ID)
    category = _Category(CATEGORY_ID, [_Voice(TRIGGER_ID), room])
    cog = _cog(_Guild(category, *category.children), {ROOM_ID: (GUILD_ID, HUB_ID)})
    cog._active[(GUILD_ID, HUB_ID)].add(ROOM_ID)

    await cog.on_ready()

    assert room.deletes == 0


async def test_a_failed_read_is_tried_again_at_the_next_ready():
    room = _Voice(ROOM_ID)
    guild = _Guild(_Category(CATEGORY_ID, [room]), room)
    cog = _cog(guild, {ROOM_ID: (GUILD_ID, HUB_ID)}, broken=1)

    await cog.on_ready()
    assert room.deletes == 0
    await cog.on_ready()
    assert room.deletes == 1

    cog.bot.db_pool.fetch = mock.AsyncMock()
    await cog.on_ready()  # done: once is enough
    cog.bot.db_pool.fetch.assert_not_awaited()


async def test_an_unreadable_table_deletes_nothing():
    room = _Voice(ROOM_ID)
    category = _Category(CATEGORY_ID, [_Voice(TRIGGER_ID), room])
    cog = _cog(_Guild(category, *category.children), broken=True)

    await cog.on_ready()  # must not raise either

    assert room.deletes == 0


async def test_only_stale_panels_are_purged_from_a_room_chat():
    room = _Voice(
        ROOM_ID, members=[_user(OWNER_ID)], overwrites={_user(OWNER_ID): _grant()}
    )
    category = _Category(CATEGORY_ID, [_Voice(TRIGGER_ID), room])
    cog = _cog(_Guild(category, *category.children), {ROOM_ID: (GUILD_ID, HUB_ID)})
    await cog.on_ready()

    # The real panel, sent and read back the way discord.py parses a message.
    panel = rooms.RoomControlView(cog, 0).to_components()
    other = copy.deepcopy(panel)
    for row in other[0]["components"]:
        for button in row.get("components", ()):
            button["custom_id"] = "music:pause"

    def message(author_id, components):
        return types.SimpleNamespace(
            author=types.SimpleNamespace(id=author_id),
            components=[_component_factory(c) for c in components],
        )

    (check,) = room.purge_checks
    assert check(message(BOT_ID, panel)) is True
    assert not check(message(BOT_ID, other))
    assert not check(message(BOT_ID, []))
    assert not check(message(9, panel))


# ---------------------------------------------------------------------------
# Hub removal
# ---------------------------------------------------------------------------


async def test_removing_a_hub_keeps_every_channel_it_has_no_record_of():
    trigger, room = _Voice(TRIGGER_ID), _Voice(ROOM_ID, members=[_user(OWNER_ID)])
    rules, permanent = _Text(888), _Voice(PERMANENT_ID)
    category = _Category(CATEGORY_ID, [trigger, room, rules, permanent])
    cog = _cog(
        _Guild(category, *category.children),
        {ROOM_ID: (GUILD_ID, HUB_ID), 9: (GUILD_ID, "other001")},
    )

    outcome = await cog._remove_hub(cog.bot.get_guild(GUILD_ID), HUB_ID)

    assert (rules.deletes, permanent.deletes, category.deletes) == (0, 0, 0)
    assert (trigger.deletes, room.deletes) == (1, 1)
    assert set(outcome.deleted) == {TRIGGER_ID, ROOM_ID}
    assert outcome.failed == ()  # nothing was refused: this is a choice
    assert set(outcome.kept) == {888, PERMANENT_ID}
    assert "category was kept" in outcome.message and "2 channels" in outcome.message
    cog._save_hubs.assert_awaited_once_with(GUILD_ID, [])  # the hub is gone anyway
    assert cog.bot.db_pool.rows == {9: (GUILD_ID, "other001")}


async def test_removing_a_hub_deletes_the_category_when_only_its_rooms_were_there():
    category = _Category(CATEGORY_ID, [_Voice(TRIGGER_ID), _Voice(ROOM_ID)])
    cog = _cog(_Guild(category, *category.children), {ROOM_ID: (GUILD_ID, HUB_ID)})

    outcome = await cog._remove_hub(cog.bot.get_guild(GUILD_ID), HUB_ID)

    assert category.deletes == 1
    assert outcome.kept == ()
    assert outcome.message == "Removed the **Ranked** hub."


async def test_removing_a_hub_reaches_its_rooms_outside_a_missing_category():
    """The category the trigger was moved to is not the hub's: only rooms go."""
    trigger, room, permanent = _Voice(TRIGGER_ID), _Voice(ROOM_ID), _Voice(PERMANENT_ID)
    current = _Category(OTHER_CATEGORY_ID, [trigger, room, permanent])
    cog = _cog(_Guild(current, *current.children), {ROOM_ID: (GUILD_ID, HUB_ID)})

    outcome = await cog._remove_hub(cog.bot.get_guild(GUILD_ID), HUB_ID)

    assert (trigger.deletes, room.deletes) == (1, 1)
    assert (permanent.deletes, current.deletes) == (0, 0)
    assert outcome.kept == ()


async def test_removing_a_hub_also_deletes_the_room_being_created(monkeypatch):
    """A member joined the trigger just before: their room is not recorded yet."""
    monkeypatch.setattr(rooms.roomprefs, "load", mock.AsyncMock(return_value=None))
    trigger, room = _Voice(TRIGGER_ID), _Voice(ROOM_ID)
    category = _Category(CATEGORY_ID, [trigger])
    guild = _Guild(category, trigger)
    asked, answered = asyncio.Event(), asyncio.Event()

    async def create_voice_channel(_name, **_kwargs):
        asked.set()
        await answered.wait()
        room.guild = guild
        guild.channels.append(room)
        category.children.append(room)
        return room

    guild.create_voice_channel = create_voice_channel
    cog = _cog(guild)
    cog._grant_room_owner = mock.AsyncMock()
    member = types.SimpleNamespace(
        id=OWNER_ID, bot=False, display_name="Ann", guild=guild, move_to=mock.AsyncMock()
    )
    joined = types.SimpleNamespace(channel=trigger)

    creation = asyncio.create_task(cog.on_voice_state_update(member, None, joined))
    await asked.wait()
    removal = asyncio.create_task(cog._remove_hub(guild, HUB_ID))
    for _tick in range(20):
        await asyncio.sleep(0)
    answered.set()
    _none, outcome = await asyncio.wait_for(asyncio.gather(creation, removal), 5)

    assert (trigger.deletes, room.deletes, category.deletes) == (1, 1, 1)
    assert outcome.kept == ()
    assert outcome.message == "Removed the **Ranked** hub."
    assert cog.bot.db_pool.rows == {}


async def test_removing_a_hub_touches_nothing_when_the_records_cannot_be_read():
    category = _Category(CATEGORY_ID, [_Voice(TRIGGER_ID), _Voice(ROOM_ID)])
    cog = _cog(_Guild(category, *category.children), broken=True)

    with pytest.raises(RuntimeError):
        await cog._remove_hub(cog.bot.get_guild(GUILD_ID), HUB_ID)

    assert [c.deletes for c in category.children] == [0, 0]
    cog._save_hubs.assert_not_awaited()


# ---------------------------------------------------------------------------
# Creation and the empty-room reaper
# ---------------------------------------------------------------------------


async def test_a_new_room_is_recorded_before_anything_else_can_fail(monkeypatch):
    monkeypatch.setattr(rooms.roomprefs, "load", mock.AsyncMock(return_value=None))
    category = _Category(CATEGORY_ID, [_Voice(TRIGGER_ID)])
    guild = _Guild(category, *category.children)
    guild.create_voice_channel = mock.AsyncMock(return_value=_Voice(ROOM_ID))
    cog = _cog(guild)
    cog._grant_room_owner = mock.AsyncMock(side_effect=RuntimeError("boom"))
    member = types.SimpleNamespace(id=OWNER_ID, display_name="Ann", guild=guild)

    await cog._create_room(member, category.children[0], _hub())

    assert cog.bot.db_pool.rows == {ROOM_ID: (GUILD_ID, HUB_ID)}


@pytest.mark.parametrize("broken, rows", [(1, {ROOM_ID: (GUILD_ID, HUB_ID)}), (True, {})])
async def test_a_failed_record_does_not_cost_the_member_their_room(
    monkeypatch, broken, rows
):
    """It is tried twice: without a row the room would never be cleaned up."""
    monkeypatch.setattr(rooms.roomprefs, "load", mock.AsyncMock(return_value=None))
    category = _Category(CATEGORY_ID, [_Voice(TRIGGER_ID)])
    guild = _Guild(category, *category.children)
    room = _Voice(ROOM_ID)
    guild.create_voice_channel = mock.AsyncMock(return_value=room)
    cog = _cog(guild, broken=broken)
    cog._grant_room_owner = mock.AsyncMock()
    member = types.SimpleNamespace(
        id=OWNER_ID, display_name="Ann", guild=guild, move_to=mock.AsyncMock()
    )

    await cog._create_room(member, category.children[0], _hub())

    assert cog.bot.db_pool.rows == rows
    member.move_to.assert_awaited_once_with(room)
    cog._cleanup_room.assert_called_once_with(ROOM_ID, GUILD_ID, HUB_ID)


@pytest.mark.parametrize(
    "channels, unavailable, row_left",
    [
        ([_Voice(ROOM_ID)], False, False),  # empty: deleted
        ([_Voice(ROOM_ID, refuse=True)], False, True),  # still in the server
        ([], False, False),  # deleted by hand
        ([], True, True),  # outage: unknown
    ],
)
async def test_the_reaper_drops_the_record_only_when_the_room_is_gone(
    monkeypatch, channels, unavailable, row_left
):
    monkeypatch.setattr(rooms, "CLEANUP_INTERVAL_SECONDS", 0)
    cog = _cog(
        _Guild(*channels, unavailable=unavailable), {ROOM_ID: (GUILD_ID, HUB_ID)}
    )
    cog._active[(GUILD_ID, HUB_ID)].add(ROOM_ID)

    await asyncio.wait_for(cog.reap(ROOM_ID, GUILD_ID, HUB_ID), 5)

    assert (ROOM_ID in cog.bot.db_pool.rows) is row_left
    assert cog._active[(GUILD_ID, HUB_ID)] == set()
