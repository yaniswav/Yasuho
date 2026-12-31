"""Construction smoke test for the autoroom control components.

This file also covers the room-control ownership re-check: the ephemeral
sub-pickers (``_SlotSelect``, ``_MemberActionSelect`` via
``_handle_member_action``) and the rename modal (``_RoomRenameModal``) outlive
the moment ``RoomControlView.interaction_check`` let them open - up to 60s for
a sub-picker, the full 15-minute interaction token for a modal. A claim or
transfer can move ownership elsewhere in that window; every action they can
still trigger must re-resolve ``self.cog._owner_of(channel_id)`` before doing
anything, the same source of truth the root view's own gate uses.

Regression guard for a production crash: the per-room control sub-components set
a reference to their owning view in __init__. It was named ``self.parent``, but
``discord.ui.Item.parent`` is a READ-ONLY property in Components V2, so building
any of them raised "AttributeError: property 'parent' ... has no setter" and
every room-control action failed. import-smoke only imports the module (the class
bodies); it does not instantiate, so it could not catch this. These tests build
the components and would fail again if a reserved discord.ui attribute name
(parent / view) were assigned in an __init__.

The second half of the file covers a different concern entirely: the derived
``_hub_index`` and the concurrency between its whole-index rebuild and the
per-guild writers that mutate it from three other modules.
"""

import asyncio
import types
from unittest import mock

import discord
import pytest

from cogs.config import rooms


class _FakeOwner:
    """Stand-in for the RoomControlView the components reference."""


def test_slot_select_constructs():
    rooms._SlotSelect(_FakeOwner())


def test_member_action_select_constructs():
    rooms._MemberActionSelect(_FakeOwner(), [], "kick")


def test_room_sub_view_wraps_a_child():
    rooms._RoomSubView(rooms._SlotSelect(_FakeOwner()))


class _RaisingPool:
    """Pool whose only read fails, the way a restarting Postgres does."""

    async def fetch(self, *args):
        raise RuntimeError("connection reset")


class _Bot:
    def __init__(self, pool):
        self.db_pool = pool


async def test_cog_load_gives_up_on_both_halves_when_the_read_fails():
    """A failed settings read must not run the legacy migration.

    ``reload_hub_index`` returns the set of guilds that already carry an
    ``autorooms`` key, and ``_migrate_legacy`` treats every guild OUTSIDE that
    set as un-migrated - it writes default hubs over them. So handing the
    migration an empty set because the read failed would let one DB blip
    overwrite live hub lists with legacy defaults. cog_load returns instead, and
    the index stays exactly where it was (empty, at load).
    """
    cog = rooms.TemporaryRooms.__new__(rooms.TemporaryRooms)
    cog.bot = _Bot(_RaisingPool())
    cog._hub_index = {}
    migrated = []

    async def _never(configured):
        migrated.append(configured)

    cog._migrate_legacy = _never

    await rooms.TemporaryRooms.cog_load(cog)  # must not raise

    assert migrated == []
    assert cog._hub_index == {}


async def test_the_hub_rebuild_raises_rather_than_installing_an_empty_index():
    """The seam the dashboard resync depends on: a failed read is not an answer.

    ``on_voice_state_update`` reads ``_hub_index`` synchronously and an absent
    guild MEANS "no hubs here", so swallowing the error and assigning {} would
    kill join-to-create in every guild until a restart.
    """
    cog = rooms.TemporaryRooms.__new__(rooms.TemporaryRooms)
    cog.bot = _Bot(_RaisingPool())
    live = {100: {1111: {"hub_channel_id": 1111}}}
    cog._hub_index = live

    with pytest.raises(RuntimeError):
        await cog.reload_hub_index()

    assert cog._hub_index is live


# ---------------------------------------------------------------------------
# The whole-index rebuild vs the per-guild writers.
#
# ``reload_hub_index`` REBINDS ``_hub_index`` from a snapshot fetched moments
# earlier, while ``_index_guild`` (bot-side write, guild rejoin, dashboard
# autorooms invalidator) and ``tools/retention.py`` write the LIVE map for one
# guild. A per-guild write that landed between the fetch and the rebind used to
# be silently discarded, leaving the voice listener spinning up rooms from the
# config that write had just replaced.
# ---------------------------------------------------------------------------


def _hub(channel_id):
    """A hub dict shaped the way normalize_hubs leaves it."""
    return {
        "id": f"h{channel_id}",
        "label": "Ranked",
        "hub_channel_id": channel_id,
        "category_id": 42,
        "template": "{user}'s room",
        "user_limit": 0,
    }


def _row(guild_id, hubs):
    return {"guild_id": guild_id, "hubs": hubs}


class _GatedPool:
    """Pool whose fetch parks mid-flight so a writer can interleave with it.

    ``started`` fires once the rebuild is inside its await (its snapshot of the
    live index is already taken); nothing comes back until ``release`` is set.
    """

    def __init__(self, rows, started, release):
        self.rows = rows
        self.started = started
        self.release = release

    async def fetch(self, *args):
        self.started.set()
        await self.release.wait()
        return self.rows


def _rebuilding_cog(pool):
    cog = rooms.TemporaryRooms.__new__(rooms.TemporaryRooms)
    cog.bot = _Bot(pool)
    cog._hub_index = {}
    return cog


async def test_a_hub_write_during_a_rebuild_is_not_lost():
    """Order the two: the write lands while the rebuild's fetch is in flight.

    The snapshot the rebuild is holding still says guild 100 points at hub 1111.
    The dashboard retargets it to 2222 (``_invalidate_autorooms`` re-reads the
    row, then calls ``_index_guild``) while the fetch is parked. The rebind must
    keep 2222 - it is strictly newer than anything the fetch could have seen.
    """
    started, release = asyncio.Event(), asyncio.Event()
    cog = _rebuilding_cog(_GatedPool([_row(100, [_hub(1111)])], started, release))
    cog._hub_index = {100: {1111: _hub(1111)}}

    task = asyncio.create_task(cog.reload_hub_index())
    await started.wait()

    cog._index_guild(100, [_hub(2222)])  # the concurrent per-guild write

    release.set()
    await task

    assert set(cog._hub_index[100]) == {2222}


async def test_a_hub_removal_during_a_rebuild_is_not_resurrected():
    """Same window, the other direction - and through a writer that is not
    ``_index_guild`` at all: ``tools/retention.py`` pops the guild straight off
    the map when its data is erased. A rebind from a snapshot taken before the
    erasure would put the hubs back.
    """
    started, release = asyncio.Event(), asyncio.Event()
    cog = _rebuilding_cog(_GatedPool([_row(100, [_hub(1111)])], started, release))
    cog._hub_index = {100: {1111: _hub(1111)}}

    task = asyncio.create_task(cog.reload_hub_index())
    await started.wait()

    cog._hub_index.pop(100, None)  # retention, mutating the live map directly

    release.set()
    await task

    assert 100 not in cog._hub_index


async def test_the_rebuild_still_rebuilds_every_untouched_guild():
    """The carry-over must not shrink to "keep whatever was live" - guilds no
    writer touched still come from the authoritative rows, including one that
    only exists there.
    """
    started, release = asyncio.Event(), asyncio.Event()
    rows = [_row(100, [_hub(1111)]), _row(200, [_hub(3333)])]
    cog = _rebuilding_cog(_GatedPool(rows, started, release))
    cog._hub_index = {100: {9999: _hub(9999)}}

    task = asyncio.create_task(cog.reload_hub_index())
    await started.wait()
    release.set()
    configured = await task

    assert set(cog._hub_index) == {100, 200}
    assert set(cog._hub_index[100]) == {1111}  # the stale 9999 is gone
    assert set(cog._hub_index[200]) == {3333}
    assert configured == {100, 200}


async def test_a_guild_configured_mid_rebuild_counts_as_configured():
    """``configured`` drives cog_load's legacy migration, which OVERWRITES every
    guild outside the set. A guild that gained its first hub while the fetch was
    parked is not in the snapshot, so it has to be added from the merged index.
    """
    started, release = asyncio.Event(), asyncio.Event()
    cog = _rebuilding_cog(_GatedPool([], started, release))

    task = asyncio.create_task(cog.reload_hub_index())
    await started.wait()

    cog._index_guild(300, [_hub(4444)])  # on_guild_join, mid-rebuild

    release.set()
    configured = await task

    assert set(cog._hub_index[300]) == {4444}
    assert 300 in configured


class _SequencedPool:
    """Pool handing each successive fetch the next (newer) database state."""

    def __init__(self, states):
        self.states = list(states)
        self.fetches = 0

    async def fetch(self, *args):
        self.fetches += 1
        await asyncio.sleep(0)  # a real round trip yields
        return self.states.pop(0)


async def test_two_overlapping_rebuilds_do_not_discard_the_newer_read():
    """What the lock buys on top of the diff.

    Unserialised, both rebuilds fetch at once, the first rebinds, and the second
    sees ALL of the first's freshly built entries as "changed" - it carries them
    over wholesale and throws away its own newer read. Held across fetch AND
    rebind, the second starts from the first's result and its read wins.
    """
    states = [[_row(100, [_hub(1111)])], [_row(100, [_hub(2222)])]]
    cog = _rebuilding_cog(_SequencedPool(states))

    await asyncio.gather(cog.reload_hub_index(), cog.reload_hub_index())

    assert cog.bot.db_pool.fetches == 2
    assert set(cog._hub_index[100]) == {2222}


# ---------------------------------------------------------------------------
# Ownership re-check at ACTION time (stale ephemeral sub-pickers / modal).
# ---------------------------------------------------------------------------

OWNER_A = 111
NEW_OWNER_B = 222
TARGET_MEMBER = 333


class _FakeChannel:
    """A voice channel stand-in recording every side-effecting call."""

    def __init__(self, name="room"):
        self.name = name
        self.edited = []
        self.permissions_set = []
        self._overwrites = {}
        self.category = None
        self.guild = types.SimpleNamespace(get_member=self._get_member)

    async def _move_to(self, _channel):
        return None

    def _get_member(self, uid):
        member = types.SimpleNamespace(id=uid, display_name=f"member-{uid}")
        member.move_to = self._move_to
        member.voice = types.SimpleNamespace(channel=self)
        return member

    async def edit(self, **kwargs):
        self.edited.append(kwargs)

    async def set_permissions(self, target, overwrite=None):
        self.permissions_set.append((target, overwrite))

    def overwrites_for(self, target):
        return self._overwrites.get(target.id, types.SimpleNamespace(connect=None))


class _FakeRoomsCog:
    """Stand-in for ``TemporaryRooms``: a configurable live owner, and a
    recorder for the one write that actually moves ownership."""

    def __init__(self, owner_id):
        self.owner_id = owner_id
        self.transfers = []
        self.remembered = []
        self.bot = types.SimpleNamespace(get_channel=lambda cid: None)

    def _owner_of(self, channel_id):
        return self.owner_id

    async def remember_room(self, guild_id, user_id, channel_id, **fields):
        self.remembered.append((guild_id, user_id, fields))

    async def _transfer_room(self, channel, member):
        self.transfers.append((channel, member.id))
        return True


class _FakeResponse:
    """Stand-in for ``interaction.response``: records edit/send calls and
    tracks ``is_done`` the way ``tools.interactions.reply`` depends on."""

    def __init__(self):
        self.edited = []
        self.sent = []
        self._done = False

    def is_done(self):
        return self._done

    async def defer(self, **kwargs):
        self._done = True

    async def edit_message(self, **kwargs):
        self._done = True
        self.edited.append(kwargs)

    async def send_message(self, *args, **kwargs):
        self._done = True
        self.sent.append((args, kwargs))


class _FakeFollowup:
    def __init__(self):
        self.sent = []

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))


class _FakeInteraction:
    def __init__(self, user_id):
        self.user = types.SimpleNamespace(id=user_id)
        self.guild_id = 1
        self.response = _FakeResponse()
        self.followup = _FakeFollowup()


def _control_view(cog, channel):
    """A ``RoomControlView`` wired to a fake cog/channel, skipping the real
    ``__init__`` (which would build the live Components V2 layout)."""
    view = rooms.RoomControlView.__new__(rooms.RoomControlView)
    view.cog = cog
    view.channel_id = 999
    view.message = None
    view._channel = lambda: channel
    return view


def _refused(interaction):
    """True when the interaction only got an ephemeral refusal, nothing else."""
    if interaction.response.edited:
        return "room owner" in interaction.response.edited[0].get("content", "")
    if interaction.response.sent:
        return "room owner" in interaction.response.sent[0][0][0]
    if interaction.followup.sent:
        return "room owner" in interaction.followup.sent[0][0][0]
    return False


# -- _SlotSelect -------------------------------------------------------------


async def test_slot_select_refuses_when_ownership_changed_mid_pick():
    """A picked by A; B claims the room before A submits the slot value."""
    channel = _FakeChannel()
    cog = _FakeRoomsCog(owner_id=NEW_OWNER_B)  # B is the live owner now
    view = _control_view(cog, channel)
    select = rooms._SlotSelect(view)
    select._values = ["5"]
    interaction = _FakeInteraction(OWNER_A)

    await select.callback(interaction)

    assert channel.edited == []
    assert _refused(interaction)


async def test_slot_select_still_works_for_the_still_current_owner():
    channel = _FakeChannel()
    cog = _FakeRoomsCog(owner_id=OWNER_A)
    view = _control_view(cog, channel)
    select = rooms._SlotSelect(view)
    select._values = ["5"]
    interaction = _FakeInteraction(OWNER_A)

    await select.callback(interaction)

    assert channel.edited == [{"user_limit": 5}]


# -- _handle_member_action (kick / unblacklist / transfer) ------------------


async def test_transfer_is_refused_when_ownership_changed_mid_pick():
    """THE LEAK: A opens Transfer, leaves, B claims the room, A submits."""
    channel = _FakeChannel()
    cog = _FakeRoomsCog(owner_id=NEW_OWNER_B)
    view = _control_view(cog, channel)
    interaction = _FakeInteraction(OWNER_A)

    await view._handle_member_action(interaction, rooms._ACTION_TRANSFER, TARGET_MEMBER)

    assert cog.transfers == []
    assert _refused(interaction)


async def test_transfer_still_works_for_the_still_current_owner():
    channel = _FakeChannel()
    cog = _FakeRoomsCog(owner_id=OWNER_A)
    view = _control_view(cog, channel)
    interaction = _FakeInteraction(OWNER_A)

    await view._handle_member_action(interaction, rooms._ACTION_TRANSFER, TARGET_MEMBER)

    assert cog.transfers == [(channel, TARGET_MEMBER)]


async def test_kick_and_blacklist_is_refused_when_ownership_changed_mid_pick():
    channel = _FakeChannel()
    cog = _FakeRoomsCog(owner_id=NEW_OWNER_B)
    view = _control_view(cog, channel)
    interaction = _FakeInteraction(OWNER_A)

    await view._handle_member_action(interaction, rooms._ACTION_KICK, TARGET_MEMBER)

    assert channel.permissions_set == []
    assert _refused(interaction)


async def test_kick_and_blacklist_still_works_for_the_still_current_owner():
    channel = _FakeChannel()
    cog = _FakeRoomsCog(owner_id=OWNER_A)
    view = _control_view(cog, channel)
    interaction = _FakeInteraction(OWNER_A)

    await view._handle_member_action(interaction, rooms._ACTION_KICK, TARGET_MEMBER)

    assert len(channel.permissions_set) == 1


async def test_unblacklist_is_refused_when_ownership_changed_mid_pick():
    channel = _FakeChannel()
    cog = _FakeRoomsCog(owner_id=NEW_OWNER_B)
    view = _control_view(cog, channel)
    interaction = _FakeInteraction(OWNER_A)

    await view._handle_member_action(interaction, rooms._ACTION_UNBLACKLIST, TARGET_MEMBER)

    assert channel.permissions_set == []
    assert _refused(interaction)


# -- _RoomRenameModal ---------------------------------------------------------


async def test_rename_modal_refuses_when_ownership_changed_mid_fill():
    """A opens Rename, leaves, B claims the room, A submits the modal - whose
    interaction token outlives the 60s sub-picker window entirely (15 min)."""
    channel = _FakeChannel(name="old-name")
    cog = _FakeRoomsCog(owner_id=NEW_OWNER_B)
    view = _control_view(cog, channel)
    modal = rooms._RoomRenameModal(view, channel.name)
    modal.name_input._value = "new-name"
    interaction = _FakeInteraction(OWNER_A)

    await modal.on_submit(interaction)

    assert channel.edited == []
    assert _refused(interaction)


async def test_rename_modal_still_works_for_the_still_current_owner():
    channel = _FakeChannel(name="old-name")
    cog = _FakeRoomsCog(owner_id=OWNER_A)
    view = _control_view(cog, channel)
    modal = rooms._RoomRenameModal(view, channel.name)
    modal.name_input._value = "new-name"
    interaction = _FakeInteraction(OWNER_A)

    await modal.on_submit(interaction)

    assert channel.edited == [{"name": "new-name"}]




async def test_the_panel_actions_remember_the_owner_choices():
    channel = _FakeChannel(name="old-name")
    cog = _FakeRoomsCog(owner_id=OWNER_A)
    view = _control_view(cog, channel)

    select = rooms._SlotSelect(view)
    select._values = ["5"]
    await select.callback(_FakeInteraction(OWNER_A))

    modal = rooms._RoomRenameModal(view, channel.name)
    modal.name_input._value = "new-name"
    await modal.on_submit(_FakeInteraction(OWNER_A))

    assert cog.remembered == [
        (1, OWNER_A, {"user_limit": 5}),
        (1, OWNER_A, {"name": "new-name"}),
    ]


async def test_a_refused_owner_saves_nothing():
    channel = _FakeChannel(name="old-name")
    cog = _FakeRoomsCog(owner_id=NEW_OWNER_B)
    view = _control_view(cog, channel)
    select = rooms._SlotSelect(view)
    select._values = ["5"]
    await select.callback(_FakeInteraction(OWNER_A))
    assert cog.remembered == []


# ---------------------------------------------------------------------------
# Ownership transfer when the previous owner is not in the member cache.
#
# After a restart (no guild chunking) an owner who already left the room is not
# cached, so ``channel.overwrites`` keys their grant by a ``discord.Object``.
# The owner lookup used to skip those targets and the transfer only revoked a
# cached ``discord.Member``, leaving two ``manage_channels`` holders.
# ---------------------------------------------------------------------------

OLD_OWNER = 501
CLAIMER = 502
BOT_ID = 503


class _CachedMember(discord.Member):
    def __init__(self, user_id):
        self._user = types.SimpleNamespace(id=user_id)

    def __hash__(self):
        return hash(self.id)


class _OwnedChannel(discord.VoiceChannel):
    """A room whose overwrites are keyed the way discord.py 2.x keys them."""

    def __init__(self, overwrites, cached=()):
        self.id = 77
        self.category_id = None
        self._ows = dict(overwrites)
        self.permissions_set = []
        self.edited = []
        members = {m.id: m for m in cached}
        self.guild = types.SimpleNamespace(
            get_member=members.get, default_role=types.SimpleNamespace(id=1),
            get_channel=lambda _cid: None,
        )

    @property
    def overwrites(self):
        return dict(self._ows)

    def overwrites_for(self, target):
        for key, ow in self._ows.items():
            if key.id == target.id:
                return discord.PermissionOverwrite(**dict(ow))
        return discord.PermissionOverwrite()

    async def set_permissions(self, target, overwrite=None):
        if not isinstance(target, (discord.Member, discord.User, discord.Role)):
            raise ValueError("target parameter must be either Member or Role")
        self.permissions_set.append((target.id, overwrite))
        self._ows = {k: v for k, v in self._ows.items() if k.id != target.id}
        self._ows[target] = overwrite

    async def edit(self, *, overwrites):
        self.edited.append(overwrites)
        self._ows = dict(overwrites)


def _owner_grant():
    return discord.PermissionOverwrite(connect=True, manage_channels=True, move_members=True)


class _FetchedUser(discord.User):
    def __init__(self, user_id):
        self.id = user_id

    def __hash__(self):
        return hash(self.id)


def _rooms_cog(channel, fetchable=()):
    cog = rooms.TemporaryRooms.__new__(rooms.TemporaryRooms)
    cog._room_owners = {}

    async def fetch_user(user_id):
        if user_id in fetchable:
            return _FetchedUser(user_id)
        raise discord.NotFound(types.SimpleNamespace(status=404, reason="Not Found"), "")

    cog.bot = types.SimpleNamespace(
        user=types.SimpleNamespace(id=BOT_ID),
        get_channel={channel.id: channel}.get,
        get_user=lambda _id: None,
        fetch_user=fetch_user,
    )
    return cog


def _owners(channel):
    return sorted(
        target.id for target, ow in channel.overwrites.items() if ow.manage_channels is True
    )


async def test_transfer_revokes_a_cached_previous_owner():
    old = _CachedMember(OLD_OWNER)
    channel = _OwnedChannel({old: _owner_grant()}, cached=[old])
    cog = _rooms_cog(channel)
    cog._room_owners[channel.id] = OLD_OWNER

    await cog._transfer_room(channel, _CachedMember(CLAIMER))

    assert _owners(channel) == [CLAIMER]
    assert channel.overwrites_for(old).connect is True
    assert channel.edited == []


def test_owner_lookup_sees_an_uncached_member_overwrite():
    role = discord.Object(9, type=discord.Role)
    channel = _OwnedChannel(
        {
            role: discord.PermissionOverwrite(manage_channels=True),
            discord.Object(OLD_OWNER, type=discord.User): _owner_grant(),
        }
    )
    assert _rooms_cog(channel)._owner_from_channel(channel) == OLD_OWNER


async def test_transfer_revokes_an_uncached_owner_through_their_own_overwrite():
    everyone = discord.Object(1, type=discord.Role)
    old = discord.Object(OLD_OWNER, type=discord.User)
    channel = _OwnedChannel(
        {everyone: discord.PermissionOverwrite(connect=False), old: _owner_grant()}
    )
    cog = _rooms_cog(channel, fetchable={OLD_OWNER})

    await cog._transfer_room(channel, _CachedMember(CLAIMER))

    # Fetched from the API: per-target endpoint, no whole-channel rewrite.
    assert channel.edited == []
    assert _owners(channel) == [CLAIMER]
    assert channel.overwrites_for(old).connect is True
    assert channel.overwrites_for(everyone).connect is False


async def test_transfer_revokes_an_unresolvable_previous_owner():
    everyone = discord.Object(1, type=discord.Role)
    old = discord.Object(OLD_OWNER, type=discord.User)
    channel = _OwnedChannel(
        {everyone: discord.PermissionOverwrite(connect=False), old: _owner_grant()}
    )
    cog = _rooms_cog(channel)  # empty cache: owner read off the channel

    await cog._transfer_room(channel, _CachedMember(CLAIMER))

    assert _owners(channel) == [CLAIMER]
    assert channel.overwrites_for(old).connect is True
    assert channel.overwrites_for(everyone).connect is False
    assert cog._owner_from_channel(channel) == CLAIMER


async def test_transfer_without_a_previous_owner_only_grants():
    channel = _OwnedChannel({})
    cog = _rooms_cog(channel)

    await cog._transfer_room(channel, _CachedMember(CLAIMER))

    assert _owners(channel) == [CLAIMER]
    assert [target_id for target_id, _ in channel.permissions_set] == [CLAIMER]
    assert channel.edited == []


class _RefusingChannel(_OwnedChannel):
    async def set_permissions(self, target, overwrite=None):
        if isinstance(target, discord.User) and not isinstance(target, discord.Member):
            raise discord.HTTPException(
                types.SimpleNamespace(status=400, reason="Bad Request"), "not a member"
            )
        await super().set_permissions(target, overwrite=overwrite)


async def test_a_refused_overwrite_for_a_departed_owner_falls_back_to_a_rewrite():
    old = discord.Object(OLD_OWNER, type=discord.User)
    channel = _RefusingChannel({old: _owner_grant()})
    cog = _rooms_cog(channel, fetchable={OLD_OWNER})

    await cog._transfer_room(channel, _CachedMember(CLAIMER))

    assert len(channel.edited) == 1
    assert _owners(channel) == [CLAIMER]


# ---------------------------------------------------------------------------
# A locked or hidden room grants manage_channels to the bot too (room_overwrites).
# Read back as the owner after a restart, it let any occupant claim the room while
# the real owner was inside, and the claim then stripped the bot's own grant.
# ---------------------------------------------------------------------------


def _bot_grant():
    return discord.PermissionOverwrite(
        view_channel=True, connect=True, manage_channels=True, move_members=True
    )


def test_the_bot_is_never_read_as_the_owner_of_a_locked_room():
    bot = _CachedMember(BOT_ID)
    owner = discord.Object(OLD_OWNER, type=discord.Member)
    channel = _OwnedChannel({bot: _bot_grant(), owner: _owner_grant()})
    assert _rooms_cog(channel)._owner_of(channel.id) == OLD_OWNER

    ownerless = _OwnedChannel({bot: _bot_grant()})
    assert _rooms_cog(ownerless)._owner_of(ownerless.id) is None


async def test_a_claim_leaves_the_bots_own_grant_alone():
    bot = _CachedMember(BOT_ID)
    channel = _OwnedChannel({bot: _bot_grant()}, cached=[bot])
    cog = _rooms_cog(channel)

    assert await cog._transfer_room(channel, _CachedMember(CLAIMER)) is True

    assert dict(channel.overwrites_for(bot)) == dict(_bot_grant())
    assert channel.overwrites_for(_CachedMember(CLAIMER)).manage_channels is True


class _GrantRefusingChannel(_OwnedChannel):
    def __init__(self, *args, error, **kwargs):
        super().__init__(*args, **kwargs)
        self.error = error

    async def set_permissions(self, target, overwrite=None):
        raise self.error


@pytest.mark.parametrize(
    "error",
    [
        discord.Forbidden(types.SimpleNamespace(status=403, reason="Forbidden"), "no"),
        asyncio.TimeoutError(),
    ],
)
@pytest.mark.parametrize("previous", [None, OLD_OWNER])
async def test_a_refused_grant_leaves_the_ownership_as_it_was(error, previous):
    old = _CachedMember(OLD_OWNER)
    channel = _GrantRefusingChannel(
        {old: _owner_grant()} if previous else {}, cached=[old], error=error
    )
    cog = _rooms_cog(channel)

    assert await cog._transfer_room(channel, _CachedMember(CLAIMER)) is False

    assert cog._owner_of(channel.id) == previous
    assert channel.edited == []  # the previous owner was not revoked


async def test_two_racing_claims_leave_a_single_owner():
    channel = _OwnedChannel({})
    grant = channel.set_permissions

    async def slow_grant(target, overwrite=None):
        await asyncio.sleep(0)  # the round trip
        await grant(target, overwrite=overwrite)

    channel.set_permissions = slow_grant
    first, second = _CachedMember(OLD_OWNER), _CachedMember(CLAIMER)
    channel.guild.get_member = {OLD_OWNER: first, CLAIMER: second}.get
    cog = _rooms_cog(channel)

    await asyncio.gather(
        cog._transfer_room(channel, first), cog._transfer_room(channel, second)
    )

    assert _owners(channel) == [CLAIMER]
    assert cog._owner_of(channel.id) == CLAIMER


async def test_a_transfer_discord_refused_is_not_announced_as_done():
    cog = _FakeRoomsCog(owner_id=OWNER_A)

    async def refused(_channel, _member):
        return False

    cog._transfer_room = refused
    view = _control_view(cog, _FakeChannel())
    interaction = _FakeInteraction(OWNER_A)

    await view._handle_member_action(interaction, rooms._ACTION_TRANSFER, TARGET_MEMBER)

    (edit,) = interaction.response.edited
    assert "Transferred" not in edit["content"]
    assert "Manage Roles" in edit["content"]


# -- Lock and Hide keep the bot and the owner in -----------------------------


def _open_room(*, bot_can_move=True):
    owner, me = _CachedMember(OWNER_A), _CachedMember(500)
    everyone = mock.MagicMock(spec=discord.Role)
    everyone.id = 1
    channel = _OwnedChannel({owner: _owner_grant()}, cached=(owner, me))
    channel.guild.me = me
    channel.guild.default_role = everyone
    channel.permissions_for = lambda _me: discord.Permissions(move_members=bot_can_move)
    return channel, owner


@pytest.mark.parametrize("bot_can_move", [True, False])
@pytest.mark.parametrize("action, bit", [("lock", "connect"), ("hide", "view_channel")])
async def test_the_bot_can_still_manage_a_room_it_closes(action, bit, bot_can_move):
    channel, owner = _open_room(bot_can_move=bot_can_move)
    view = _control_view(_FakeRoomsCog(owner_id=OWNER_A), channel)
    view._rerender = mock.AsyncMock()
    interaction = _FakeInteraction(OWNER_A)
    interaction.user = owner

    await getattr(view, f"_do_{action}")(interaction)

    # @everyone last: once denied, Discord refuses the grants.
    assert [target for target, _ow in channel.permissions_set] == [500, OWNER_A, 1]
    grants = dict(channel.permissions_set)
    assert grants[500].manage_channels and grants[500].view_channel and grants[500].connect
    assert grants[500].move_members is (True if bot_can_move else None)
    assert grants[OWNER_A].view_channel and grants[OWNER_A].manage_channels
    assert getattr(grants[1], bit) is False

    channel.permissions_set.clear()
    await getattr(view, f"_do_{action}")(interaction)
    assert [target for target, _ow in channel.permissions_set] == [1]
    assert getattr(channel.permissions_set[0][1], bit) is None


async def test_a_refused_grant_closes_nothing():
    channel, owner = _open_room()
    channel.set_permissions = mock.AsyncMock(
        side_effect=discord.Forbidden(types.SimpleNamespace(status=403, reason="no"), "no")
    )
    view = _control_view(_FakeRoomsCog(owner_id=OWNER_A), channel)
    interaction = _FakeInteraction(OWNER_A)
    interaction.user = owner
    await view._do_hide(interaction)
    assert channel.set_permissions.await_count == 1
    assert "visibility" in interaction.followup.sent[0][0][0]


@pytest.mark.parametrize("action", ["_do_lock", "_do_hide"])
async def test_the_click_is_acknowledged_before_the_requests(action):
    channel, owner = _open_room()
    interaction = _FakeInteraction(OWNER_A)
    interaction.user = owner
    acknowledged = []

    async def set_permissions(*args, **kwargs):
        acknowledged.append(interaction.response.is_done())

    channel.set_permissions = set_permissions
    view = _control_view(_FakeRoomsCog(owner_id=OWNER_A), channel)
    await getattr(view, action)(interaction)
    assert acknowledged and all(acknowledged)


@pytest.mark.parametrize("hidden", [True, False])
async def test_the_new_owner_of_a_hidden_room_can_see_it(hidden):
    channel, _owner = _open_room()
    if hidden:
        channel._ows[channel.guild.default_role] = discord.PermissionOverwrite(
            view_channel=False
        )
    new = _CachedMember(NEW_OWNER_B)
    assert await rooms.TemporaryRooms._grant_room_owner(None, channel, new)
    assert channel.permissions_set[-1][1].view_channel is (True if hidden else None)


# -- What an admin closed on the category stays closed ------------------------


def _in_category(channel, target, **rule):
    """Put ``channel`` in a category with this rule for ``target``."""
    rules = {target.id: discord.PermissionOverwrite(**rule)}
    category = types.SimpleNamespace(
        overwrites_for=lambda who: rules.get(who.id, discord.PermissionOverwrite())
    )
    channel.category_id = 5
    channel.guild.get_channel = lambda _cid: category


def _owner_click(channel, owner):
    cog = _FakeRoomsCog(owner_id=OWNER_A)
    view = _control_view(cog, channel)
    view._rerender = mock.AsyncMock()
    interaction = _FakeInteraction(OWNER_A)
    interaction.user = owner
    return cog, view, interaction


@pytest.mark.parametrize("action, bit", [("lock", "connect"), ("hide", "view_channel")])
async def test_the_owner_cannot_reopen_what_the_category_closes(action, bit):
    channel, owner = _open_room()
    everyone = channel.guild.default_role
    _in_category(channel, everyone, **{bit: False})
    channel._ows[everyone] = discord.PermissionOverwrite(**{bit: False})
    cog, view, interaction = _owner_click(channel, owner)
    await getattr(view, f"_do_{action}")(interaction)
    assert channel.permissions_set == [] and cog.remembered == []
    assert "category" in interaction.response.sent[0][0][0]


@pytest.mark.parametrize("action, bit", [("lock", "connect"), ("hide", "view_channel")])
async def test_reopening_gives_back_the_rule_of_the_category(action, bit):
    channel, owner = _open_room()
    everyone = channel.guild.default_role
    _in_category(channel, everyone, **{bit: True})
    channel._ows[everyone] = discord.PermissionOverwrite(**{bit: False})
    _cog, view, interaction = _owner_click(channel, owner)
    await getattr(view, f"_do_{action}")(interaction)
    assert getattr(channel.permissions_set[-1][1], bit) is True


@pytest.mark.parametrize("barred", [True, False])
async def test_the_owner_cannot_let_in_somebody_the_category_bars(barred):
    channel, owner = _open_room()
    member = _CachedMember(TARGET_MEMBER)
    member.nick = "x"
    channel.guild.get_member = {TARGET_MEMBER: member, OWNER_A: owner}.get
    channel._ows[member] = discord.PermissionOverwrite(connect=False)
    if barred:
        _in_category(channel, member, connect=False)
    _cog, view, interaction = _owner_click(channel, owner)
    await view._handle_member_action(interaction, rooms._ACTION_UNBLACKLIST, TARGET_MEMBER)
    assert bool(channel.permissions_set) is not barred
    assert ("category" in interaction.response.edited[0]["content"]) is barred


@pytest.mark.parametrize("here", [True, False])
async def test_a_kick_leaves_alone_who_is_in_another_channel(here):
    channel = _FakeChannel()
    moved = []

    async def move_to(where):
        moved.append(where)

    member = types.SimpleNamespace(
        id=TARGET_MEMBER, display_name="x", move_to=move_to,
        voice=types.SimpleNamespace(channel=channel if here else object()),
    )
    channel.guild.get_member = lambda _uid: member
    view = _control_view(_FakeRoomsCog(owner_id=OWNER_A), channel)
    await view._handle_member_action(
        _FakeInteraction(OWNER_A), rooms._ACTION_KICK, TARGET_MEMBER
    )
    assert moved == ([None] if here else []) and len(channel.permissions_set) == 1
