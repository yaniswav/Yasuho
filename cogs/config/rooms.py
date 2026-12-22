"""Join-to-create voice hubs ("autorooms").

A guild can run up to five join-to-create voice hubs, one per game mode
(Ranked, Quickplay, Arcade, ...). Each hub owns a category, a trigger voice
channel and a room-name template. When a member joins a hub's trigger channel
we spin up a fresh temp room from the template, move them in, and delete the
room once it empties.

Configuration lives in the ``guild_settings`` JSONB (via ``tools/settings.py``)
under the ``autorooms`` key as a list of hub dicts. All shaping/validation is
delegated to the pure ``tools/autoroom.py`` helpers; this cog only performs the
Discord and DB side effects. On first load, any rows from the legacy
``auto_room`` table are migrated into default hubs and then ignored.

PREMIUM CAPS (M4a-3, .claude/plans/monetisation/4-plan-retenu.md). The FREE cap
stays exactly :data:`tools.autoroom.MAX_HUBS` (5) - every CREATE path below
instead reads the EFFECTIVE ``max_hubs`` from
``tools.premium.resolve_guild_limits(self.bot, guild_id).max_hubs``, so a
Yasuho+ guild gets more hubs without that constant ever drifting from the
free catalog entry (tests/tools/test_premium.py's drift guard). When the
effective cap drops below a guild's hub count - a subscription lapsed, was
refunded or was revoked - nothing is deleted: the excess hubs are ARCHIVED
(:mod:`tools.premium_archive`'s lazy, computed-at-use-time rule). An archived
hub stays listed (marked as such) and fully deletable, but spawns NO new room
when a member joins its trigger channel - SILENTLY, on purpose: "no message
spam" is the plan's own wording, and the member joining an archived hub sees
exactly what they would see if the hub did not exist (they simply stay in the
trigger channel). Rooms it already spawned before the downgrade are untouched
and still clean up normally; the GLOBAL per-hub room budget
(``max_rooms``/:data:`tools.autoroom.MAX_ROOMS`) is unrelated to this cap and
never changes with it.

The classification needs the guild's hubs in CREATION order. Rather than add
a stored ``created_at`` nobody needs for anything else, this reuses the hub
list's own append order (``_add_hub`` appends; ``_remove_hub`` filters, which
preserves the order of whatever remains) as the comparable "created_at"
:func:`tools.premium_archive.classify` wants - a hub's ordinal position in
that order. ``_hub_index[guild_id]`` (a ``{hub_channel_id: hub}`` dict built
by :func:`_hub_mapping` from that same list, and Python dicts preserve
insertion order) is exactly that order with NO extra DB read: the voice
listener already holds it on every join, so classifying costs one short
in-memory sort bounded by ``tools.premium.GUILD_CEILINGS["max_hubs"]`` (20)
and zero I/O - safe to run on every join-to-create event.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict

import discord
from discord.ext import commands

# The autoroom UI (hub-config panel and per-room voicemaster panel) lives in
# two sibling modules after a move-only split. They are re-imported here so that
# every existing ``cogs.config.rooms.<name>`` import keeps resolving. The cog
# instantiates ``AutoroomPanel`` and ``RoomControlView`` at runtime; the rest
# are pure re-exports flagged for the linter.
from .rooms_config import (
    DEFAULT_CATEGORY_NAME,  # noqa: F401
    DEFAULT_HUB_NAME,  # noqa: F401
    AddHubModal,  # noqa: F401
    AutoroomPanel,
    EditHubModal,  # noqa: F401
    _HubManageView,  # noqa: F401
    _make_limit_select,  # noqa: F401
    _parse_int,  # noqa: F401
    _RemoveSelect,  # noqa: F401
    _RenameChannelsModal,  # noqa: F401
)
from .rooms_panels import (
    _ACTION_BUMP,  # noqa: F401
    _ACTION_CLAIM,  # noqa: F401
    _ACTION_HIDE,  # noqa: F401
    _ACTION_KICK,  # noqa: F401
    _ACTION_LIMIT,  # noqa: F401
    _ACTION_LOCK,  # noqa: F401
    _ACTION_RENAME,  # noqa: F401
    _ACTION_TRANSFER,  # noqa: F401
    _ACTION_UNBLACKLIST,  # noqa: F401
    _CLAIM_CUSTOM_ID,
    _MEMBER_OPTION_CAP,  # noqa: F401
    RoomControlView,
    _MemberActionSelect,  # noqa: F401
    _PanelButton,  # noqa: F401
    _RoomRenameModal,  # noqa: F401
    _RoomSubView,  # noqa: F401
    _SlotSelect,  # noqa: F401
)
from tools import premium, roomprefs, roomrecords, settings
from tools.autoroom import (
    CHANNEL_NAME_LIMIT,
    CREATE_COOLDOWN_SECONDS,
    DEFAULT_LABEL,
    DEFAULT_MAX_ROOMS,
    GUILD_CHANNEL_BUDGET,
    HUB_OVERHEAD_CHANNELS,
    MAX_CATEGORIES,
    HubCreation,
    HubRemoval,
    HubRename,
    can_add_hub,
    default_hub,
    normalize_hubs,
    owner_from_overwrites,
    render_room_name,
    summarise_hub,
)
from tools.cooldowns import Cooldowns
from tools.i18n import _, ngettext
from tools.premium_archive import classify as classify_archival

log = logging.getLogger(__name__)

# How often the empty-room reaper wakes to check a tracked room.
CLEANUP_INTERVAL_SECONDS = 15
# How long a hub channel rename may take before it is reported as unconfirmed.
RENAME_TIMEOUT_SECONDS = 10


def _hub_mapping(hubs):
    """Derive one guild's ``{hub_channel_id: hub}`` lookup from its hub list.

    The single definition of what the derived index holds, shared by the
    per-guild ``_index_guild`` and the whole-index ``reload_hub_index`` so the
    two can never drift into indexing the same hubs differently. A hub with no
    ``hub_channel_id`` is unusable by the voice listener and is dropped.
    """
    return {hub["hub_channel_id"]: hub for hub in hubs if hub.get("hub_channel_id")}


def _copy_overwrite(overwrite):
    return discord.PermissionOverwrite.from_pair(*overwrite.pair())


def room_overwrites(guild, category, member, locked, hidden):
    """The explicit overwrites for a locked and/or hidden new room, or None.

    Passing ``overwrites`` to create_voice_channel REPLACES what the channel would
    inherit from its category, so this starts from a copy of the category's own
    overwrites (a staff-only category stays staff-only), then merges in the
    @everyone denies and the owner's grants, and ALWAYS grants the bot itself
    view / connect / manage / move: without that a hidden room is invisible to
    Yasuho (no cleanup, no room cap) and a locked room cannot receive its owner.
    """
    if not (locked or hidden):
        return None
    overwrites = {
        target: _copy_overwrite(ow)
        for target, ow in (category.overwrites.items() if category is not None else ())
    }

    def edit(target):
        return overwrites.setdefault(target, discord.PermissionOverwrite())

    everyone = edit(guild.default_role)
    if locked:
        everyone.connect = False
    if hidden:
        everyone.view_channel = False
    owner = edit(member)
    owner.connect = True
    owner.manage_channels = True
    owner.move_members = True
    if hidden:
        owner.view_channel = True
    me = edit(guild.me)
    me.view_channel = True
    me.connect = True
    me.manage_channels = True
    me.move_members = True
    return overwrites


def _is_room_panel(message):
    """True when ``message`` carries a room control panel (its Claim button)."""
    pending = list(message.components)
    while pending:
        component = pending.pop()
        if getattr(component, "custom_id", None) == _CLAIM_CUSTOM_ID:
            return True
        pending.extend(getattr(component, "children", ()))
    return False


def _rebuild_lock(cog):
    """The cog's whole-index rebuild lock, materialised on first use.

    A module-level function taking the owner, the shape
    ``cogs/system/dashboard_sync.py`` uses for ``_eager_cache_lock(bot)``, and
    for the same reason: ``reload_hub_index`` is reached from outside the cog by
    attribute lookup (``getattr(cog, "reload_hub_index", None)``) and is run
    unbound against stand-ins, so it must not assume the owner carries anything
    beyond ``bot`` and ``_hub_index`` - not a method of its own, and not an
    attribute only ``__init__`` installs. Materialising the lock lazily also
    keeps it created inside the loop that is about to await it.
    """
    lock = getattr(cog, "_hub_index_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        cog._hub_index_lock = lock
    return lock


class TemporaryRooms(commands.Cog):
    """Create and clean up temporary voice rooms from join-to-create hubs."""

    def __init__(self, bot):
        self.bot = bot
        # {guild_id: {hub_channel_id: hub}} - the fast negative-cached lookup
        # the voice event consults. A guild absent here has no hubs, so
        # unconfigured guilds cost zero work on every voice update.
        self._hub_index = {}
        # Serialises WHOLE-index rebuilds against each other (reload_hub_index).
        # Per-guild writers do not take it and do not need to - see that method.
        self._hub_index_lock = asyncio.Lock()
        # {(guild_id, hub_id): set(channel_id)} temp rooms alive per hub.
        self._active = defaultdict(set)
        # Per-(guild, user) anti-spam debounce that prunes itself (was an
        # unbounded dict of last-created timestamps).
        self._cooldowns = Cooldowns(CREATE_COOLDOWN_SECONDS)
        self._locks = defaultdict(asyncio.Lock)  # per-guild creation lock
        self._cleanup_tasks = set()  # outstanding empty-room reapers
        # {channel_id: owner_user_id} - a fast CACHE of room ownership. The
        # source of truth is the owner's manage_channels overwrite ON the
        # channel, so a restart re-seeds this map from the channels themselves
        # (see the on_ready re-adoption). Everything else (limit, name, lock,
        # hide, blacklist) is likewise channel-backed and survives a restart.
        # Dropped when the reaper deletes the room.
        self._room_owners = {}
        # {channel_id: RoomControlView} so the timeout=None panels can be
        # stopped when their room is reaped.
        self._room_views = {}
        # Guard so the once-per-process startup re-adoption (which survives the
        # restart) runs a single time even though on_ready can fire repeatedly.
        self._adopted = False

    # ------------------------------------------------------------------
    # Load / migration
    # ------------------------------------------------------------------

    async def cog_load(self):
        """Seed the hub index from settings, migrating legacy rows once.

        This is the ONLY place the read failure is swallowed, and it swallows it
        by giving up on BOTH halves: a failed read means we do not know which
        guilds are already configured, and ``_migrate_legacy`` would then read
        that empty set as "nobody is configured" and overwrite live hub lists
        with legacy defaults. Startup is never blocked - the index is simply
        empty until the next write, a rejoin or a resync rebuilds it, which is
        exactly where it already was before this ran.
        """
        try:
            configured = await self.reload_hub_index()
        except Exception:
            log.exception("Failed to load autoroom settings")
            return
        await self._migrate_legacy(configured)

    async def reload_hub_index(self):
        """Rebuild the WHOLE derived hub index from the authoritative rows.

        ``_hub_index`` is a DERIVED structure: nothing re-reads it from settings,
        it is only ever rewritten by ``_index_guild`` (after a bot-side write, on
        a guild rejoin, or here). So it cannot be "invalidated" like a cache -
        dropping it would leave every hub dead until the next restart, and
        rebuilding it one guild at a time only works when the changed guild ids
        are known.

        They are not, after the dashboard_sync LISTEN connection has been down:
        Postgres drops NOTIFY for an absent listener, so the ids written during
        the gap are exactly what was lost. Hence a whole-index rebuild from the
        one query cog_load already used - it also picks up a guild that gained
        its FIRST hub during the gap, which iterating over the current index by
        construction cannot.

        Built into a fresh map and swapped in a single assignment, so
        ``on_voice_state_update`` never observes a half-built index while the
        fetch is in flight. Returns the set of guild ids that carry an
        ``autorooms`` key (what cog_load's legacy migration needs).

        CONCURRENCY. This is the only writer that REBINDS ``_hub_index``; every
        other writer mutates the live map for ONE guild:

        * ``_index_guild`` (below) - after a bot-side write through
          ``_save_hubs``, on a guild rejoin (``cogs/system/events.py``), and from
          the dashboard's autorooms invalidator (``cogs/system/dashboard_sync.py``
          ``_invalidate_autorooms``);
        * ``tools/retention.py`` - pops a guild outright when its data is erased.

        All of them are SYNCHRONOUS, hence atomic against the event loop, so the
        only window in which one can be lost is this method's own ``await`` on
        the fetch: a write landing there used to be overwritten by the rebind of
        a map fetched BEFORE it. Such a write is always the newer truth (it
        follows a committed row write, or a fresh read of one), so the diff below
        carries it over - every guild whose live entry is no longer the object it
        was before the fetch is taken from the LIVE map rather than from the
        snapshot, and a guild a writer removed stays removed. Comparing object
        identity, not equality, is what makes that exact: ``_hub_mapping`` builds
        a brand-new dict on every write, so "not the same object" is precisely
        "somebody wrote this slot" (and nothing mutates an entry in place - every
        reader treats ``_hub_index[gid]`` as read-only). Grounding the guard here
        rather than at each write site is deliberate: it also covers the writer
        that never calls ``_index_guild`` at all (retention's direct ``pop``).

        The lock guards rebuild against REBUILD, which the diff alone cannot:
        two overlapping rebuilds (cog_load plus a dashboard resync) would each
        see the other's freshly built entries as "changed" and carry them over
        wholesale, so whichever rebound second would silently discard its own
        newer read. Held across the fetch AND the rebind, leaving one rebuild at
        a time as the only ordering. Per-guild writers do not take it - they
        cannot (``_index_guild`` is synchronous and is called synchronously from
        two other modules) and they do not need to.

        RAISES on a failed read, deliberately: this runs at RUNTIME now (the
        dashboard_sync resync calls it right after a listen connection dropped,
        i.e. precisely when the pool is most likely to be failing too). Catching
        the error here and assigning the empty map anyway would not be a cache
        miss, it would be a WRONG ANSWER - ``on_voice_state_update`` reads this
        index synchronously and treats an absent guild as "no hubs here", so a
        single DB blip would kill join-to-create in every guild until the next
        per-guild write or a restart. The live index is left untouched instead,
        and the caller decides what a failure means (cog_load logs and gives up;
        resync_all logs and reports the step as NOT done).
        """
        async with _rebuild_lock(self):
            before = dict(self._hub_index)
            rows = await self.bot.db_pool.fetch(
                "SELECT guild_id, settings FROM guild_settings"
            )
            index = {}
            configured = set()
            for row in rows:
                raw = row["settings"]
                try:
                    data = json.loads(raw) if isinstance(raw, str) else dict(raw)
                except (TypeError, ValueError):
                    continue
                if "autorooms" not in data:
                    continue
                configured.add(int(row["guild_id"]))
                mapping = _hub_mapping(
                    normalize_hubs(
                        data.get("autorooms"), max_hubs=premium.GUILD_CEILINGS["max_hubs"]
                    )
                )
                if mapping:
                    index[int(row["guild_id"])] = mapping

            # Carry over every per-guild write that landed while the fetch was in
            # flight (see the docstring). The live map is resolved AFTER the
            # fetch, never captured before it, so a writer that ran meanwhile is
            # visible here.
            live = self._hub_index
            for guild_id in set(before) | set(live):
                was = before.get(guild_id)
                now = live.get(guild_id)
                if was is now:
                    continue
                if now is None:
                    index.pop(guild_id, None)
                else:
                    index[guild_id] = now

            # A guild that gained its FIRST hub during the window is configured
            # even though the snapshot predates its row: without this, cog_load's
            # legacy migration would read it as un-migrated and write default
            # hubs over the list that writer just saved.
            configured.update(index)

            self._hub_index = index
            return configured

    async def _migrate_legacy(self, configured):
        """Fold old ``auto_room`` rows into default hubs (best-effort, once)."""
        try:
            rows = await self.bot.db_pool.fetch(
                "SELECT guild_id, channel_id FROM auto_room"
            )
        except Exception:
            return
        by_guild = defaultdict(list)
        for row in rows:
            by_guild[int(row["guild_id"])].append(int(row["channel_id"]))
        for guild_id, channel_ids in by_guild.items():
            if guild_id in configured:
                continue  # already migrated / configured on the JSONB store
            hubs = []
            for channel_id in channel_ids:
                if not can_add_hub(hubs):
                    break
                channel = self.bot.get_channel(channel_id)
                category = getattr(channel, "category", None)
                hubs.append(
                    default_hub(
                        hub_channel_id=channel_id,
                        category_id=category.id if category else None,
                    )
                )
            if not hubs:
                continue
            try:
                await self._save_hubs(guild_id, hubs)
            except Exception:
                log.exception("Failed to migrate legacy autorooms for %s", guild_id)

    def cog_unload(self):
        """Cancel outstanding reapers and stop any live room control panels."""
        for task in list(self._cleanup_tasks):
            task.cancel()
        for view in list(self._room_views.values()):
            view.stop()
        self._room_views.clear()
        self._room_owners.clear()

    def _forget_room(self, channel_id):
        """Drop a temp room's in-memory state and stop its control panel."""
        self._room_owners.pop(channel_id, None)
        view = self._room_views.pop(channel_id, None)
        if view is not None:
            view.stop()

    async def _unrecord_room(self, channel_id):
        """Drop the stored record of a room that is gone (best-effort).

        A row that outlives its channel is harmless: the next start-up drops it.
        """
        try:
            await roomrecords.forget(self.bot.db_pool, channel_id)
        except Exception:
            log.exception("Could not drop the record of temp room %s", channel_id)

    async def _grant_room_owner(self, channel, member):
        """Grant ``member`` owner-level perms on a temp room (best-effort).

        The ``manage_channels`` grant is doubly meaningful: it hands the member
        real control of their own room AND marks ownership on the channel itself,
        which is the source of truth that lets ownership survive a restart.
        Returns True when Discord accepted it.
        """
        try:
            overwrite = channel.overwrites_for(member)
            overwrite.manage_channels = True
            overwrite.move_members = True
            overwrite.connect = True
            await channel.set_permissions(member, overwrite=overwrite)
        except Exception:  # a transport failure is not a discord exception
            log.debug("Could not grant room owner perms", exc_info=True)
            return False
        return True

    async def _revoke_room_owner(self, channel, member):
        """Strip the ownership marker from ``member`` on a temp room (best-effort).

        Clears the ``manage_channels``/``move_members`` grant so the channel no
        longer reports ``member`` as its owner; ``connect`` is left untouched.
        """
        try:
            overwrite = channel.overwrites_for(member)
            overwrite.manage_channels = None
            overwrite.move_members = None
            if not isinstance(member, discord.Object):
                try:
                    await channel.set_permissions(member, overwrite=overwrite)
                    return
                except discord.HTTPException:
                    if isinstance(member, discord.Member):
                        raise
                    # A User who left the guild: Discord may refuse a member
                    # overwrite for a non-member, so try the rewrite below.
            # set_permissions rejects a bare Object, but edit(overwrites=...)
            # keys it by id like the channel does (last resort: it rewrites
            # every overwrite of the channel from the cached copy).
            overwrites = {
                target: ow
                for target, ow in channel.overwrites.items()
                if target.id != member.id
            }
            overwrites[member] = overwrite
            await channel.edit(overwrites=overwrites)
        except discord.HTTPException:
            log.debug("Could not revoke room owner perms", exc_info=True)

    def _owner_from_channel(self, channel):
        """Read the owner id off a room's channel overwrites, or ``None``.

        The channel-backed source of truth: whichever member holds an explicit
        ``manage_channels`` grant owns the room. Roles are ignored - only member
        overwrites can mark ownership. A member missing from the cache (e.g.
        after a restart) comes back as a ``discord.Object`` and still counts.
        The bot never does: a locked or hidden room grants it ``manage_channels``
        so it can keep managing the room (see ``room_overwrites``).
        """
        me = self.bot.user
        pairs = [
            (target.id, overwrite.manage_channels)
            for target, overwrite in channel.overwrites.items()
            if (me is None or target.id != me.id)
            and (
                isinstance(target, discord.Member)
                or (isinstance(target, discord.Object) and target.type is not discord.Role)
            )
        ]
        return owner_from_overwrites(pairs)

    def _owner_of(self, channel_id):
        """Resolve a room's owner: cache first, then the channel overwrite.

        The in-memory map is only a cache; the channel's ``manage_channels``
        overwrite is authoritative. When the cache misses (e.g. right after a
        restart) we read the channel and re-seed the cache so later lookups are
        cheap. Returns ``None`` when the room has no owner.
        """
        owner_id = self._room_owners.get(channel_id)
        if owner_id is not None:
            return owner_id
        channel = self.bot.get_channel(channel_id)
        if isinstance(channel, discord.VoiceChannel):
            owner_id = self._owner_from_channel(channel)
            if owner_id is not None:
                self._room_owners[channel_id] = owner_id
        return owner_id

    async def _previous_owner(self, guild, user_id):
        """The previous owner as something set_permissions takes, cached or not.

        After a restart (no chunking) they may be in neither cache: a User
        from the API still targets their overwrite on its own endpoint. Only a
        user the API no longer knows comes back as an Object, which
        _revoke_room_owner handles by rewriting the channel's overwrites.
        """
        found = guild.get_member(user_id) or self.bot.get_user(user_id)
        if found is not None:
            return found
        try:
            return await self.bot.fetch_user(user_id)
        except discord.HTTPException:
            return discord.Object(user_id, type=discord.Member)

    async def _transfer_room(self, channel, member):
        """Move room ownership to ``member`` on both the channel and the cache.

        Grants the ``manage_channels`` marker to ``member``, then revokes the
        previous owner's (so exactly one member owns the channel). Returns False,
        with the previous owner left in place, when Discord refused the grant.
        """
        prev_id = self._owner_of(channel.id)
        # Set before the first await: a second claim racing this one must see it
        # as the owner to revoke, or both members would keep the marker.
        self._room_owners[channel.id] = member.id
        if not await self._grant_room_owner(channel, member):
            if self._room_owners.get(channel.id) == member.id:
                if prev_id is None:
                    self._room_owners.pop(channel.id, None)
                else:
                    self._room_owners[channel.id] = prev_id
            return False
        if prev_id is not None and prev_id != member.id:
            await self._revoke_room_owner(
                channel, await self._previous_owner(channel.guild, prev_id)
            )
        return True

    async def _post_room_controls(self, channel, owner):
        """Post the per-room voicemaster control panel in the room's chat.

        A Components V2 ``LayoutView`` is sent with ``view=`` only (no embed, no
        content); the owner is read from ``_room_owners`` when the view builds
        its header, so ``owner`` is only needed to ensure the map is populated
        before the panel renders (the room-creation path already sets it).
        """
        try:
            view = RoomControlView(self, channel.id)
            message = await channel.send(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            view.message = message
            self._room_views[channel.id] = view
        except discord.HTTPException:
            log.debug("Could not post room control panel", exc_info=True)

    # ------------------------------------------------------------------
    # Config helpers (settings <-> index)
    # ------------------------------------------------------------------

    def _index_guild(self, guild_id, hubs):
        """Point the in-memory index at ``hubs`` for one guild.

        Stays SYNCHRONOUS (it is called synchronously from
        ``cogs/system/events.py`` and ``cogs/system/dashboard_sync.py``), which
        is also what makes it atomic against the event loop. Always installs a
        FRESH mapping object rather than editing the one already indexed: that is
        the signal :meth:`reload_hub_index` diffs on to keep this write when it
        races a whole-index rebuild.
        """
        mapping = _hub_mapping(hubs)
        if mapping:
            self._hub_index[guild_id] = mapping
        else:
            self._hub_index.pop(guild_id, None)

    async def _load_hubs(self, guild_id):
        """Return the guild's normalised hub list from settings.

        ``normalize_hubs`` is capped at the ABSOLUTE safety ceiling
        (``tools.premium.GUILD_CEILINGS["max_hubs"]``), not the FREE value -
        the FREE-vs-premium distinction is ``can_add_hub``'s/``classify_hubs``'s
        job (creation gate and archival), not this read's. Capping at the FREE
        value here would silently drop a Yasuho+ guild's 6th+ hub on every
        load (M4a-3).
        """
        blob = await settings.get_guild(self.bot.db_pool, guild_id, "autorooms", [])
        return normalize_hubs(blob, max_hubs=premium.GUILD_CEILINGS["max_hubs"])

    async def _fresh_hubs(self, guild_id):
        """The hub list as stored right now, past the settings cache.

        Every write below saves the WHOLE list, and the dashboard edits it from
        another process: the list is read here again just before it is changed
        and saved, or an edit made while Discord was creating or deleting
        channels would be reverted. The cache is dropped first because the
        notification of that edit may be late, or lost.
        """
        settings.invalidate_guild(guild_id)
        return await self._load_hubs(guild_id)

    async def _save_hubs(self, guild_id, hubs):
        """Persist ``hubs`` to settings and refresh the in-memory index.

        Same ABSOLUTE-ceiling reasoning as ``_load_hubs`` - normalizing at the
        FREE cap here would silently drop (not archive) a Yasuho+ guild's
        6th+ hub the moment it is saved, even though its Discord channels
        were already created (M4a-3).
        """
        hubs = normalize_hubs(hubs, max_hubs=premium.GUILD_CEILINGS["max_hubs"])
        await settings.set_guild(self.bot.db_pool, guild_id, "autorooms", hubs)
        self._index_guild(guild_id, hubs)
        return hubs

    def effective_max_hubs(self, guild_id):
        """This guild's EFFECTIVE hub cap (FREE unless it has Yasuho+).

        See the module docstring's "PREMIUM CAPS" section. Resolved
        defensively (:func:`tools.premium.resolve_guild_limits`): a missing
        ``self.bot`` (a ``__new__``-built test double), a missing or raising
        ``bot.premium``, all degrade to the FREE value, never to premium.
        """
        return premium.resolve_guild_limits(getattr(self, "bot", None), guild_id).max_hubs

    def classify_hubs(self, hubs_in_order, max_hubs):
        """Classify an ordered iterable of hub dicts against ``max_hubs``.

        ``hubs_in_order`` must already be in creation order (oldest first) -
        either the guild's stored hub LIST (``_load_hubs``'s own append/filter
        order) or ``_hub_index[guild_id].values()`` (the same order, see the
        module docstring). Each hub's ordinal POSITION in that order stands in
        for a ``created_at`` nobody stores - see the module docstring for why
        that is exact. Returns a :class:`tools.premium_archive.ArchivalResult`.
        """
        resources = [
            {"id": hub["id"], "created_at": index}
            for index, hub in enumerate(hubs_in_order)
        ]
        return classify_archival(resources, max_hubs)

    # ------------------------------------------------------------------
    # Add / edit / remove (called from the panel/modals and the dashboard
    # executors, which hold tools.autoroom.HUB_LOCKS[guild.id] around the call)
    # ------------------------------------------------------------------

    async def _add_hub(
        self,
        guild,
        *,
        label,
        category_name,
        hub_name,
        template,
        user_limit,
        max_rooms=DEFAULT_MAX_ROOMS,
        private=False,
    ):
        """Create the hub's category + trigger channel, then save the config.

        Returns a :class:`tools.autoroom.HubCreation` on EVERY path (a refusal
        included): ``.message`` is the translated sentence for the human, and
        ``.orphan_category_id`` names the empty category left in the guild when
        the rollback below could not remove it.

        A hub is two channels, created in two round trips. When the second one
        fails the first is rolled back, so a failed add normally leaves nothing
        behind: without it the caller reads "something went wrong" while an
        empty category it never asked for stays in the channel list. When the
        rollback ITSELF fails, that is said out loud rather than papered over.

        "Normally", because one case is not knowable from here: Discord may have
        COMMITTED the voice channel and then failed to answer (a 5xx or a
        timeout on the second call). The rollback then deletes the category -
        which in Discord does not delete its children - and a stray
        uncategorised voice channel survives that ``orphan_category_id=None``
        cannot report, because from this side that call simply failed.
        """
        hubs = await self._fresh_hubs(guild.id)
        max_hubs = self.effective_max_hubs(guild.id)
        if not can_add_hub(hubs, max_hubs):
            return HubCreation(
                message=_("You already have the maximum of {max_hubs} hubs.").format(
                    max_hubs=max_hubs
                ),
                cap_reached=True,
            )
        if len(guild.categories) >= MAX_CATEGORIES:
            return HubCreation(
                message=_(
                    "This server is at Discord's limit of {max} categories."
                ).format(max=MAX_CATEGORIES)
            )
        if len(guild.channels) + HUB_OVERHEAD_CHANNELS > GUILD_CHANNEL_BUDGET:
            return HubCreation(
                message=_(
                    "This server is too close to Discord's {budget}-channel limit "
                    "to add another hub."
                ).format(budget=GUILD_CHANNEL_BUDGET)
            )

        category = None
        try:
            category = await guild.create_category(category_name[:100])
            hub_channel = await guild.create_voice_channel(
                hub_name[:100], category=category
            )
        except Exception:
            # Deliberately broader than discord.HTTPException: these two calls
            # go out over aiohttp, whose transport failures (ClientError,
            # asyncio.TimeoutError) are NOT discord exceptions. Letting those
            # through would orphan the category AND propagate - the exact defect
            # this rollback exists to close, arriving by another exception class
            # - so the caller would be told "internal error" with no mention of
            # the empty category now sitting in the guild. CancelledError is a
            # BaseException and still passes through untouched.
            log.exception("Failed to create autoroom channels in guild %s", guild.id)
            # ``category`` is still None when it was the category call that
            # failed: there is nothing to undo then.
            if category is not None and not await self._delete_hub_channel(category):
                return HubCreation(
                    message=_(
                        "Something went wrong while creating the hub's channels, "
                        "and the empty category left behind could not be removed "
                        "- please delete it by hand."
                    ),
                    orphan_category_id=category.id,
                )
            return HubCreation(
                message=_("Something went wrong while creating the hub's channels.")
            )

        hub = default_hub(
            label=label,
            category_id=category.id,
            hub_channel_id=hub_channel.id,
            template=template,
            user_limit=user_limit,
            max_rooms=max_rooms,
            private=private,
        )
        hubs = await self._fresh_hubs(guild.id)
        hubs.append(hub)
        await self._save_hubs(guild.id, hubs)
        return HubCreation(
            message=_(
                "Created the **{label}** hub. Members can join {channel} now."
            ).format(label=hub["label"], channel=hub_channel.mention)
        )

    async def _edit_hub(
        self, guild, hub_id, *, label, template, user_limit, max_rooms, private
    ):
        """Update the editable fields of an existing hub."""
        hubs = await self._fresh_hubs(guild.id)
        hub = next((h for h in hubs if h["id"] == hub_id), None)
        if hub is None:
            return _("That hub no longer exists.")
        hub.update(
            label=label,
            template=template,
            user_limit=user_limit,
            max_rooms=max_rooms,
            private=private,
        )
        await self._save_hubs(guild.id, hubs)
        return _("Updated the **{label}** hub.").format(label=hub["label"])

    async def _delete_hub_channel(self, channel, *, log_traceback=True):
        """Delete one channel of a hub; return True when it is gone.

        The single place a hub's or a room's teardown touches Discord, shared by
        ``_remove_hub``, ``_add_hub``'s rollback and the empty-room cleanup so all
        of them classify a refusal the same way.

        ``NotFound`` counts as GONE: a 404 means the channel does not exist any
        more, which is exactly the end state the caller wanted (it is also what
        a re-delete of a channel still sitting in the local cache returns). A
        refusal - ``Forbidden`` above all - is something the user can SEE in
        their channel list, so it is reported to the caller (never swallowed
        into a claim that the hub is gone) and logged at WARNING with the
        channel id, not as debug noise.

        ``log_traceback=False`` demotes that record to DEBUG for the caller that
        will summarise the whole batch itself: a hub category holds up to
        ``tools.autoroom.CATEGORY_CHILD_LIMIT`` (50) children, so one refused
        teardown of a full hub would otherwise put ~51 warning-level tracebacks
        in the file log for a single click. ``_remove_hub`` keeps the traceback
        for the FIRST refusal and aggregates the rest into one line.

        The catch is deliberately broader than ``discord.HTTPException``: the
        delete goes out over aiohttp, and a transport failure there is not a
        discord exception. It leaves the channel exactly as visible to the user
        as a 403 does, so it is classified the same way instead of propagating.
        """
        try:
            await channel.delete()
        except discord.NotFound:
            return True
        except Exception:
            log.log(
                logging.WARNING if log_traceback else logging.DEBUG,
                "Could not delete autoroom channel %s in guild %s",
                channel.id,
                getattr(getattr(channel, "guild", None), "id", None),
                exc_info=True,
            )
            return False
        return True

    async def _remove_hub(self, guild, hub_id):
        """Delete a hub's trigger, recorded rooms and category; drop its config.

        Only channels proved to be the hub's are deleted: its trigger, the rooms
        recorded for it (wherever they sit) and its stored category. Anything
        else found in that category - a channel an admin put there, another hub's
        trigger, a room older than the records - is left alone, and the category
        is then kept too (``kept``): deleting it would only strip those channels
        of it.

        Returns a :class:`tools.autoroom.HubRemoval`. The Discord teardown stays
        BEST-EFFORT and the config is dropped whatever Discord answers - a hub
        stuck in the settings because a delete was refused would be worse - but
        the answer now says which channels are really gone (``deleted``) and
        which Discord refused and are still in the guild (``failed``), so
        neither caller can report an unqualified success over a category the
        user can still see.

        The log side is bounded the same way: one traceback for the first
        refusal, then a single aggregate WARNING naming every refused id, rather
        than one traceback per channel of a category that can hold fifty.
        """
        hubs = await self._fresh_hubs(guild.id)
        hub = next((h for h in hubs if h["id"] == hub_id), None)
        if hub is None:
            return HubRemoval(message=_("That hub no longer exists."), removed=False)

        # Read before anything is deleted: without the records nothing here can
        # tell a room from a permanent channel, so a failed read aborts.
        room_ids = await roomrecords.load_hub(self.bot.db_pool, guild.id, hub_id)

        # The trigger channel first, then the hub's rooms, then the category.
        category = guild.get_channel(hub["category_id"]) if hub.get("category_id") else None
        hub_channel = (
            guild.get_channel(hub["hub_channel_id"]) if hub.get("hub_channel_id") else None
        )
        targets = []
        if hub_channel is not None:
            targets.append(hub_channel)
        for room_id in room_ids:
            self._forget_room(room_id)
            room = guild.get_channel(room_id)
            if room is not None:
                targets.append(room)
        ours = {channel.id for channel in targets}

        deleted = []
        failed = []
        kept = []

        async def tear_down(channel):
            # One traceback per teardown, not per channel: a full hub category
            # holds up to tools.autoroom.CATEGORY_CHILD_LIMIT (50) children, so a
            # guild that revoked manage_channels would put ~51 warning-level
            # tracebacks in the file log for a single click. The FIRST refusal
            # carries the traceback (the cause is the same for all of them -
            # almost always one missing permission), the rest are summarised in
            # one line below.
            if await self._delete_hub_channel(channel, log_traceback=not failed):
                deleted.append(channel.id)
            else:
                failed.append(channel.id)

        for channel in targets:
            await tear_down(channel)
        if isinstance(category, discord.CategoryChannel):
            # Compared by id, not by "what is left": a deleted channel only leaves
            # the local cache when the gateway says so. Read now, so a channel that
            # appeared during the deletions above counts too.
            kept = [child.id for child in category.channels if child.id not in ours]
            if not kept:
                await tear_down(category)

        if len(failed) > 1:
            # Only past the first: a lone refusal is already fully described by
            # its own WARNING above, and repeating it here would say the same
            # thing twice.
            log.warning(
                "Could not delete %s autoroom channels %s of hub %s in guild %s",
                len(failed),
                failed,
                hub_id,
                guild.id,
            )

        self._active.pop((guild.id, hub_id), None)
        remaining = [
            h for h in await self._fresh_hubs(guild.id) if h["id"] != hub_id
        ]
        await self._save_hubs(guild.id, remaining)
        # The hub is gone, so what it could not delete is the admin's to decide:
        # no later start-up may delete it from a leftover row.
        try:
            await roomrecords.forget_hub(self.bot.db_pool, guild.id, hub_id)
        except Exception:
            log.exception("Could not drop the room records of hub %s", hub_id)
        label = hub.get("label") or DEFAULT_LABEL
        if failed:
            # BOTH forms carry {count}, never a hardcoded "1" in the singular.
            # A catalog is free to map every n onto msgstr[0] (ja ships exactly
            # that), so a singular that spells its own number would state "1"
            # for three refused channels - a false count in the one sentence
            # whose whole job is telling the truth about that count.
            message = ngettext(
                "Removed the **{label}** hub from the settings, but {count} of "
                "its channels could not be deleted - please remove it by hand.",
                "Removed the **{label}** hub from the settings, but {count} of "
                "its channels could not be deleted - please remove them by hand.",
                len(failed),
            ).format(label=label, count=len(failed))
        else:
            message = _("Removed the **{label}** hub.").format(label=label)
        if kept:
            message += " " + ngettext(
                "Its category was kept: it still holds {count} channel that is not "
                "recorded as one of its temporary rooms.",
                "Its category was kept: it still holds {count} channels that are not "
                "recorded as its temporary rooms.",
                len(kept),
            ).format(count=len(kept))
        return HubRemoval(
            message=message,
            deleted=tuple(deleted),
            failed=tuple(failed),
            kept=tuple(kept),
        )

    async def _rename_hub_channels(self, guild, hub_id, *, category_name, hub_name):
        """Rename a hub's category and join-to-create channel (best-effort).

        Returns a :class:`tools.autoroom.HubRename`. Only the Discord channels are
        touched; the hub's stored config is unchanged, so no hub lock is needed.
        Blank fields are skipped.
        """
        hubs = await self._load_hubs(guild.id)
        hub = next((h for h in hubs if h["id"] == hub_id), None)
        if hub is None:
            return HubRename(message=_("That hub no longer exists."), found=False)

        # Together, so the caller waits for one RENAME_TIMEOUT_SECONDS at most.
        category, trigger = await asyncio.gather(
            self._rename_channel(
                guild, hub.get("category_id"), discord.CategoryChannel, category_name
            ),
            self._rename_channel(
                guild, hub.get("hub_channel_id"), discord.VoiceChannel, hub_name
            ),
        )

        names = ((category, _("category")), (trigger, _("join-to-create channel")))
        lines = []
        for status, sentence in (
            ("renamed", _("Renamed the {targets}.")),
            ("unchanged", _("Already had that name: {targets}.")),
            ("missing", _("Not found in this server: {targets}.")),
            ("failed", _("Could not rename: {targets}.")),
            (
                "unconfirmed",
                _(
                    "Discord did not answer in time, so the name may be unchanged: "
                    "{targets}. A channel can only be renamed twice every ten "
                    "minutes: try again later."
                ),
            ),
        ):
            targets = " & ".join(name for got, name in names if got == status)
            if targets:
                lines.append(sentence.format(targets=targets))
        return HubRename(
            message=" ".join(lines) or _("Give at least one new name."),
            category=category,
            trigger=trigger,
        )

    async def _rename_channel(self, guild, channel_id, kind, name):
        """Rename one hub channel; returns a ``HubRename`` status, or None if blank.

        The wait is bounded: past two renames in ten minutes Discord answers with a
        rate limit that discord.py sleeps out inside the request, for minutes.
        """
        name = (name or "")[:CHANNEL_NAME_LIMIT]
        if not name:
            return None
        channel = guild.get_channel(channel_id) if channel_id else None
        if not isinstance(channel, kind):
            return "missing"
        if channel.name == name:
            return "unchanged"
        try:
            await asyncio.wait_for(channel.edit(name=name), RENAME_TIMEOUT_SECONDS)
        except discord.NotFound:
            return "missing"
        except discord.HTTPException:
            log.debug("Could not rename hub channel %s", channel_id, exc_info=True)
            return "failed"
        except Exception:
            # The timeout above gave the request up (nothing is left pending), or the
            # transport failed. Usually the name is unchanged, but it may have landed.
            log.debug("Rename of hub channel %s unconfirmed", channel_id, exc_info=True)
            return "unconfirmed"
        return "renamed"

    # ------------------------------------------------------------------
    # Room creation + cleanup
    # ------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if member.bot or not after.channel:
            return
        hubs = self._hub_index.get(member.guild.id)
        if not hubs:
            return
        hub = hubs.get(after.channel.id)
        if hub is None:
            return

        # Archived (M4a-3): this hub is past the guild's CURRENT effective
        # max_hubs (a downgrade left it over the cap). No new room, and
        # deliberately SILENT - the plan's own "no message spam" rule: the
        # member joining sees exactly what they would see if the hub did not
        # exist. Classified from ``hubs`` (this guild's already-loaded
        # {hub_channel_id: hub} map - zero extra I/O, see the module
        # docstring) against the resolver's synchronous lookup, so this costs
        # no await beyond what the listener already pays.
        max_hubs = self.effective_max_hubs(member.guild.id)
        if not self.classify_hubs(hubs.values(), max_hubs).is_active(hub["id"]):
            log.debug(
                "autoroom: hub %s in guild %s is archived (over %s); no room "
                "spawned for %s",
                hub["id"],
                member.guild.id,
                max_hubs,
                member.id,
            )
            return

        # Per-user cooldown to kill join/leave spam.
        key = (member.guild.id, member.id)
        if self._cooldowns.is_active(key):
            return
        self._cooldowns.touch(key)

        async with self._locks[member.guild.id]:
            await self._create_room(member, after.channel, hub)

    async def _create_room(self, member, hub_channel, hub):
        """Provision one temp room for ``member`` from ``hub``'s template."""
        try:
            guild = member.guild
            category = None
            if hub.get("category_id"):
                category = guild.get_channel(hub["category_id"])
            if not isinstance(category, discord.CategoryChannel):
                category = hub_channel.category
            if category is None:
                return

            # Enforce the hub's max_rooms cap, pruning any rooms already gone.
            active = {
                cid
                for cid in self._active[(guild.id, hub["id"])]
                if self.bot.get_channel(cid) is not None
            }
            self._active[(guild.id, hub["id"])] = active
            if len(active) >= hub["max_rooms"]:
                return  # at capacity: refuse quietly

            # The member's remembered settings: ONE primary-key read, only when a
            # room is actually being created (a step that already costs several
            # REST calls); a failure just means the hub defaults.
            try:
                prefs = await roomprefs.load(
                    self.bot.db_pool, guild.id, member.id, hub_channel.id
                )
            except Exception:
                log.exception("Could not load remembered room settings")
                prefs = None
            name, user_limit, locked, hidden = roomprefs.plan_room(
                prefs,
                render_room_name(hub["template"], member.display_name, len(active) + 1),
                hub["user_limit"],
                hub["private"],
            )
            kwargs = {"category": category}
            if user_limit > 0:
                kwargs["user_limit"] = user_limit
            overwrites = room_overwrites(guild, category, member, locked, hidden)
            if overwrites is not None:
                kwargs["overwrites"] = overwrites

            new_channel = await guild.create_voice_channel(name, **kwargs)
            active.add(new_channel.id)
            # Recorded before anything else can fail: without a row, neither the
            # next start-up nor a hub removal may ever delete this channel.
            try:
                await roomrecords.record(
                    self.bot.db_pool, guild.id, hub["id"], new_channel.id
                )
            except Exception:
                log.exception("Could not record temp room %s", new_channel.id)
            # Cache the owner in memory (fast path) AND stamp a manage_channels
            # overwrite on the channel itself: that overwrite is the source of
            # truth, so ownership survives a restart that wipes this map.
            self._room_owners[new_channel.id] = member.id
            await self._grant_room_owner(new_channel, member)
            try:
                await member.move_to(new_channel)
            except discord.HTTPException:
                log.debug("Could not move member into new room", exc_info=True)

            await self._post_room_controls(new_channel, member)

            task = asyncio.create_task(
                self._cleanup_room(new_channel.id, guild.id, hub["id"])
            )
            self._cleanup_tasks.add(task)
            task.add_done_callback(self._cleanup_tasks.discard)
        except Exception:
            log.exception("Failed to create an autoroom temp room")

    def _hub_channel_of_room(self, guild_id, channel_id):
        """The trigger channel id of the hub a live room came from, or None."""
        for hub_channel_id, hub in (self._hub_index.get(guild_id) or {}).items():
            if channel_id in self._active.get((guild_id, hub["id"]), ()):
                return hub_channel_id
        return None

    async def remember_room(self, guild_id, user_id, channel_id, **fields):
        """Save one changed room setting for its owner (best-effort, never raises)."""
        hub_channel_id = self._hub_channel_of_room(guild_id, channel_id)
        if hub_channel_id is None:
            return
        try:
            await roomprefs.save(
                self.bot.db_pool, guild_id, user_id, hub_channel_id, **fields
            )
        except Exception:
            log.exception("Could not save remembered room settings")

    async def _cleanup_room(self, channel_id, guild_id, hub_id):
        """Delete the temp room once it empties, then forget it."""
        await self.bot.wait_until_ready()
        while True:
            await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
            try:
                channel = self.bot.get_channel(channel_id)
                if channel is None:
                    self._active[(guild_id, hub_id)].discard(channel_id)
                    self._forget_room(channel_id)
                    # A server missing from the cache (outage, reconnect) says
                    # nothing about its channels: keep the row for the next start.
                    guild = self.bot.get_guild(guild_id)
                    if guild is not None and not guild.unavailable:
                        await self._unrecord_room(channel_id)
                    return
                if len(channel.members) == 0:
                    # A refused delete keeps the row: the next start-up retries it.
                    gone = await self._delete_hub_channel(channel, log_traceback=False)
                    self._active[(guild_id, hub_id)].discard(channel_id)
                    self._forget_room(channel_id)
                    if gone:
                        await self._unrecord_room(channel_id)
                    return
            except Exception:
                log.exception("Failed to clean up temp room %s", channel_id)
                return

    # ------------------------------------------------------------------
    # Startup re-adoption (survive a restart)
    # ------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_ready(self):
        """Re-adopt temp rooms left behind by a restart, exactly once.

        This is the guaranteed survive-restart mechanism: it needs no persistent
        views, only the rooms recorded in ``autoroom_rooms`` when they were
        created. ``on_ready`` can fire repeatedly on
        reconnects, so a flag keeps the sweep to a single run. It must never
        crash startup, hence the broad guard.
        """
        if self._adopted:
            return
        self._adopted = True
        try:
            await self._adopt_existing_rooms()
        except Exception:
            log.exception("Autoroom startup re-adoption failed")

    async def _adopt_existing_rooms(self):
        """Reap or re-arm every recorded room, then give older ones their panel.

        Only a recorded room can be deleted here. A channel of a hub's category
        without a record may be a permanent one an admin put there.
        """
        rows = await roomrecords.load_all(self.bot.db_pool)
        for row in rows:
            try:
                await self._adopt_recorded_room(
                    row["guild_id"], row["hub_id"], row["channel_id"]
                )
            except Exception:
                log.exception("Failed to re-adopt temp room %s", row["channel_id"])

        recorded = {row["channel_id"] for row in rows}
        for guild_id, hub_map in list(self._hub_index.items()):
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue
            try:
                await self._restore_unrecorded_panels(guild, hub_map, recorded)
            except Exception:
                log.exception("Failed to restore room panels in guild %s", guild_id)

    async def _adopt_recorded_room(self, guild_id, hub_id, channel_id):
        """Re-adopt one recorded room, wherever it sits in its server.

        Driven by the record and not by the hub's category, so it also covers a
        room spawned in the trigger's current category (the stored one was gone)
        and a room whose hub no longer exists.
        """
        guild = self.bot.get_guild(guild_id)
        if guild is None or guild.unavailable:
            return  # says nothing about the channel: keep the record
        if channel_id in self._active.get((guild_id, hub_id), ()):
            return  # spawned by this process a moment ago, maybe still empty
        channel = guild.get_channel(channel_id)
        if channel is None:
            await self._unrecord_room(channel_id)
            return
        await self._adopt_room(channel, guild, hub_id)

    async def _adopt_room(self, channel, guild, hub_id):
        """Reap an empty recorded room, or re-arm a live one after a restart.

        Live rooms: re-seed ownership from the channel's ``manage_channels``
        overwrite (may be absent -> left unowned so the panel offers Claim),
        purge the stale inert control panel, post a fresh one, and re-arm the
        empty-room reaper. All Discord calls are best-effort.
        """
        if len(channel.members) == 0:
            if await self._delete_hub_channel(channel):
                await self._unrecord_room(channel.id)
            self._forget_room(channel.id)
            return

        self._active[(guild.id, hub_id)].add(channel.id)
        await self._restore_panel(channel, self._owner_from_channel(channel))

        task = asyncio.create_task(self._cleanup_room(channel.id, guild.id, hub_id))
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    async def _restore_unrecorded_panels(self, guild, hub_map, recorded):
        """Give occupied rooms that predate the records their panel back.

        Nothing proves such a channel is a temporary room, so it is never deleted
        and gets no reaper: only an owner marker on an occupied voice channel of
        the hub's own category brings its (inert since the restart) panel back.
        """
        seen = set(recorded)
        for hub in list(hub_map.values()):
            category = (
                guild.get_channel(hub["category_id"]) if hub.get("category_id") else None
            )
            if not isinstance(category, discord.CategoryChannel):
                continue
            for channel in list(category.voice_channels):
                if channel.id in seen or channel.id in hub_map:
                    continue
                seen.add(channel.id)
                if self._hub_channel_of_room(guild.id, channel.id) is not None:
                    continue  # spawned by this process since the records were read
                owner_id = self._owner_from_channel(channel)
                if owner_id is None or len(channel.members) == 0:
                    continue
                await self._restore_panel(channel, owner_id)

    async def _restore_panel(self, channel, owner_id):
        """Re-seed a room's owner and replace its inert panel with a live one."""
        if owner_id is not None:
            self._room_owners[channel.id] = owner_id
        await self._purge_stale_panels(channel)
        await self._post_room_controls(channel, None)

    async def _purge_stale_panels(self, channel):
        """Delete the bot's stale control panels in a room's voice text chat.

        After a restart the old control panel is inert (its view is dead), so it
        is cleared before a fresh one is posted. Only panels go: the bot may have
        posted something else in there. Deleted one by one (not bulk) so it works
        regardless of message age and needs no manage_messages permission for the
        bot's own messages. Best-effort.
        """
        me = self.bot.user
        if me is None:
            return
        try:
            await channel.purge(
                limit=10,
                check=lambda message: message.author.id == me.id
                and _is_room_panel(message),
                bulk=False,
            )
        except (discord.HTTPException, AttributeError):
            log.debug("Could not purge stale room panels", exc_info=True)

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    @commands.hybrid_group(
        name="autoroom",
        aliases=["auto_room", "autorooms", "auto_rooms", "room", "rooms"],
        fallback="panel",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_permissions(manage_channels=True)
    @commands.bot_has_permissions(manage_channels=True)
    async def autoroom(self, ctx):
        """Open the autoroom hub setup panel."""
        await self._send_panel(ctx)

    async def _send_panel(self, ctx):
        hubs = await self._load_hubs(ctx.guild.id)
        view = AutoroomPanel(
            self,
            ctx.author.id,
            ctx.guild.id,
            hubs,
            used_channels=len(ctx.guild.channels),
        )
        message = await ctx.send(
            view=view, allowed_mentions=discord.AllowedMentions.none()
        )
        view.message = message

    @autoroom.command(name="list", aliases=["ls"])
    @commands.guild_only()
    # manage_channels repeated from the group on purpose: a hybrid group's own
    # checks never run for a subcommand (invoke_without_command is forced True,
    # and the slash path only reads the subcommand's own checks), so without
    # this any member could enumerate the guild's autoroom hub configuration.
    @commands.has_permissions(manage_channels=True)
    async def list_autorooms(self, ctx):
        """List the configured autoroom hubs in this server."""
        hubs = await self._load_hubs(ctx.guild.id)
        if not hubs:
            await ctx.send(_("There are no autoroom hubs set up in this server."))
            return

        # Archived marking (M4a-3): classified from these SAME rows - already
        # in creation order (see the module docstring) - so no second query.
        max_hubs = self.effective_max_hubs(ctx.guild.id)
        archival = self.classify_hubs(hubs, max_hubs)

        embed = discord.Embed(
            title=_("Autoroom hubs"), colour=discord.Colour.blurple()
        )
        for hub in hubs:
            channel = ctx.guild.get_channel(hub.get("hub_channel_id"))
            location = channel.mention if channel else _("channel missing")
            name = hub.get("label") or DEFAULT_LABEL
            if archival.is_archived(hub["id"]):
                # Marked, not hushed - stays listed and deletable, but no
                # member joining it gets a new room until the cap rises again.
                name += " " + _("(archived)")
            embed.add_field(
                name=name,
                value=_("{location}\n{summary}").format(
                    location=location, summary=summarise_hub(hub)
                ),
                inline=False,
            )
        await ctx.send(embed=embed)

    # -- remembered room settings (per member, see tools/roomprefs.py) -------

    @autoroom.command(name="mine", aliases=["show"])
    @commands.guild_only()
    async def autoroom_mine(self, ctx):
        """Show the room settings remembered for you in this server."""
        await ctx.defer(ephemeral=True)
        rows = await roomprefs.load_all(self.bot.db_pool, ctx.guild.id, ctx.author.id)
        lines = []
        if await roomprefs.is_opted_out(self.bot.db_pool, ctx.guild.id, ctx.author.id):
            lines.append(_("Saving is turned off for your rooms in this server."))
        for row in rows:
            parts = []
            if row["name"] is not None:
                parts.append(_("Name: {name}").format(name=discord.utils.escape_markdown(row["name"])))
            if row["user_limit"] is not None:
                parts.append(_("User limit: {n}").format(n=row["user_limit"]))
            if row["locked"] is not None:
                parts.append(_("Locked: {state}").format(state=_("yes") if row["locked"] else _("no")))
            if row["hidden"] is not None:
                parts.append(_("Hidden: {state}").format(state=_("yes") if row["hidden"] else _("no")))
            lines.append("<#%d>: %s" % (row["hub_channel_id"], ", ".join(parts)))
        if not lines:
            return await ctx.send(
                _("Nothing is remembered for your rooms in this server."), ephemeral=True
            )
        await ctx.send(
            "\n".join(lines), ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    @autoroom.command(name="forget")
    @commands.guild_only()
    async def autoroom_forget(self, ctx):
        """Forget the room settings remembered for you in this server."""
        await ctx.defer(ephemeral=True)
        await roomprefs.forget(self.bot.db_pool, ctx.guild.id, ctx.author.id)
        await ctx.send(_("Forgotten. Your next room starts from the defaults."), ephemeral=True)

    @autoroom.command(name="remember")
    @commands.guild_only()
    @discord.app_commands.describe(enabled="Save the changes you make to your rooms.")
    async def autoroom_remember(self, ctx, enabled: bool):
        """Turn the saving of your room settings on or off (off also forgets them)."""
        await ctx.defer(ephemeral=True)
        await roomprefs.set_remember(self.bot.db_pool, ctx.guild.id, ctx.author.id, enabled)
        await ctx.send(
            _("Your room settings will be remembered.")
            if enabled
            else _("Your room settings are forgotten and will not be saved."),
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(TemporaryRooms(bot))
