"""Playback engine core for the music cog.

The lowest layer of the music package: the :class:`Player` (a sonolink player
enriched with the DJ, home channel and controller handles), its YouTube-seed
autoplay handler, the search-result normalisers and the voice-channel resolver
it leans on. The cog, its commands and listeners live in music.py; the
interactive Discord UI lives in views.py; the pure genre / mix logic lives in
vibes.py. This module imports nothing from music.py, so the layering stays
acyclic - music.py imports from here.
"""


import asyncio
import itertools
import logging
import time
import typing

import discord
import sonolink
import sonolink.models
from sonolink.rest.enums import TrackSourceType

from cogs.music import stage, urlguard, vibes
from tools import music_health, music_usage
from tools.i18n import N_, _

# sonolink's autoplay builds its discovery query from the seed track's raw
# identifier, which only resolves for a YouTube seed (see
# _YouTubeSeedAutoPlayHandler). We subclass its private handler to repair a
# non-YouTube seed first. The import is guarded so cogs still import under the
# stub sonolink on the 3.10 dev box, where these internals are absent.
try:
    from sonolink.gateway.player.handlers._autoplay import (
        AutoPlayHandler as _SonoAutoPlayHandler,
    )
except Exception:  # pragma: no cover - stub sonolink lacks the internals
    _SonoAutoPlayHandler = None

if typing.TYPE_CHECKING:
    from cogs.music.views import MusicController

log = logging.getLogger(__name__)

_numbers = itertools.count(1)  # one count for all rooms: no two songs share a number


# Default search source for plain (non-URL) queries. Full URLs are still resolved
# directly by Lavalink regardless of this value.
SEARCH_SOURCE = TrackSourceType.YOUTUBE


# Per-player history cap (sonolink defaults to unbounded): enough for
# Back-stepping, autoplay seeding and LOOP_ALL restore, hard-bounded memory.
# This is the FREE value (M4a-1, .claude/plans/monetisation/4-plan-retenu.md) -
# tests/tools/test_premium.py's drift guard asserts premium.FREE_HISTORY_MAX_ITEMS
# equals this constant, so it must stay a plain restatement of today's default,
# never the effective (possibly premium) cap. The effective cap a given player
# actually gets is resolved by :func:`_resolve_history_max_items` below.
HISTORY_MAX_ITEMS = 100


def _resolve_history_max_items(args: typing.Tuple[typing.Any, ...]) -> int:
    """The effective per-player history cap for the guild a fresh connect is
    for, or :data:`HISTORY_MAX_ITEMS` (the free value) when it cannot be
    resolved.

    READ ONCE, AT CONNECT TIME. ``discord.py``'s class-pass connect form
    (``channel.connect(cls=Player)``, this module's ``connect_player`` - the
    ONE seam every session is born at) instantiates ``Player(client,
    channel)`` positionally (confirmed against the installed sonolink's
    ``DpyPlayer.__init__`` - see its own docstring's "class-pass" paragraph),
    so ``args`` is ``(client, channel)`` on every real connect. ``client`` is
    the running bot itself (the same object ``core.py``'s ``Yasuho.__init__``
    sets ``self.premium`` on), and ``channel.guild.id`` is the guild this
    player is about to serve - both read BEFORE ``super().__init__`` runs, so
    the cap is baked into the ``HistorySettings`` that construction needs.

    An IN-FLIGHT player keeps whatever cap it was born with for its whole
    session: sonolink's history is a fixed-``maxlen`` deque sized once at
    construction (``HistorySettings``), not a live setting this module
    re-reads later. A guild that upgrades or downgrades mid-session only sees
    the new cap the NEXT time a player is created for it (the next
    ``/play``, after an idle disconnect or a restart) - simpler than
    resizing a live deque, and safe: the history is a convenience (Back,
    autoplay seeding, LOOP_ALL restore), never a billed quantity, so a
    session riding out its old cap for a while costs nothing.

    Every miss degrades to :data:`HISTORY_MAX_ITEMS`, never raises: the
    instance-pass connect form (a pre-built ``Player(...)`` handed to
    ``connect()``, unused anywhere in this repo today - see ``DpyPlayer``'s
    own docstring for the distinction) has no client/channel at ``__init__``
    time at all; a bot with no ``premium`` attribute (a test double, a
    script) or a channel with no resolvable guild id are the same "nothing
    to resolve" case. A voice connect must never fail because the premium
    resolver had a bad day - the free cap is always a safe fallback, exactly
    like every other premium lookup in this codebase.
    """
    if len(args) < 2:
        return HISTORY_MAX_ITEMS
    client, channel = args[0], args[1]
    resolver = getattr(client, "premium", None)
    guild = getattr(channel, "guild", None)
    guild_id = getattr(guild, "id", None)
    if resolver is None or guild_id is None:
        return HISTORY_MAX_ITEMS
    try:
        return resolver.for_guild(guild_id).history_max_items
    except Exception:
        log.exception(
            "Failed to resolve the premium history cap; using the free default"
        )
        return HISTORY_MAX_ITEMS


def home_is_free(player: typing.Any) -> bool:
    """Whether nobody has chosen where this session speaks yet.

    A session the bot opened by itself (24/7) needs SOME output channel for its
    controller, but that default must not lock the members out of ``/play`` in
    their music channel, so it counts as free until somebody uses the player.
    """
    return getattr(player, "home", None) is None or getattr(
        player, "home_provisional", False
    )


def claim_home(player: typing.Any, channel: typing.Any) -> bool:
    """Make ``channel`` the session's output channel if it is still free.

    Returns True when the session speaks in ``channel`` afterwards, False when it
    already speaks somewhere else by a member's choice (nothing is changed).
    """
    if not home_is_free(player) and player.home != channel:
        return False
    player.home = channel
    player.home_provisional = False
    return True


class Player(sonolink.Player):
    """A sonolink player that also tracks the DJ, home text channel, and controller.

    sonolink connects players via the discord.py class-pass form
    (``channel.connect(cls=Player)``), so these extras are populated by the cog
    immediately after the connection is established rather than in ``__init__``.
    """

    _numbered: typing.Any = None  # the song that got _number, see playback
    _number = 0

    def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        # Scale guard: sonolink's history deque is UNBOUNDED by default
        # (HistorySettings.max_items=None), so a marathon session would grow one
        # Playable per track forever. 100 covers Back-stepping, autoplay seeding
        # and LOOP_ALL restore in practice while hard-bounding memory per player.
        # Guarded so a stub sonolink (no HistorySettings) keeps working.
        if "history_settings" not in kwargs:
            history_cls = getattr(
                getattr(sonolink, "models", None), "HistorySettings", None
            )
            if history_cls is not None:
                kwargs["history_settings"] = history_cls(
                    enabled=True, max_items=_resolve_history_max_items(args)
                )
        super().__init__(*args, **kwargs)
        self.dj: typing.Optional[discord.Member] = None
        # Id of the DJ who left the room empty: they are the DJ again when they come
        # back. None in a session nobody started, or once someone took over.
        self.absent_dj_id: typing.Optional[int] = None
        # Ids of the members kept out of the music: see cogs/music/blocks.py.
        self.blocked: typing.Set[int] = set()
        self.home: typing.Optional[discord.abc.MessageableChannel] = None
        # True while ``home`` is only a default nobody chose (a 24/7 join): see
        # :func:`claim_home`.
        self.home_provisional = False
        self.controller: typing.Optional["MusicController"] = None
        # Gets the bot out of a Stage channel's audience (cogs/music/stage.py).
        self.stage = stage.StageEntry(self)
        # Monotonic timestamp of when this player first became idle, or None
        # while it is active. Maintained by the cog's idle-timeout loop.
        self.idle_since: typing.Optional[float] = None
        # Monotonic timestamp of when a 24/7 (Yasuho+ M4b) player was last
        # seen with a non-bot member in its voice channel while actually
        # playing, or None while a listener is present (or nothing is
        # playing to listen to). Maintained by the cog's idle-timeout loop -
        # see Music._apply_no_listener_stop. Deliberately a SEPARATE clock
        # from idle_since: idle_since is unconditionally reset to None for
        # every 24/7 player (24/7 never times out for idleness), so it
        # cannot also carry this duration without losing the ability to
        # un-mask it the moment entitlement lapses mid-session.
        self.no_listener_since: typing.Optional[float] = None
        # The wait before leaving an empty room that is running now, or None
        # (Music.on_voice_state_update).
        self.leaving: typing.Optional[object] = None
        # Radio-mode session state. ``radio_genre`` is the active station's genre
        # key (None outside radio mode); every genre pick sets it and playing an
        # explicit query clears it. ``played_ids`` is the bounded set the refill
        # excludes so a station never loops the same tracks. The two private
        # counters guard the refill (one in-flight at a time) and the anti-mix
        # auto-skip streak.
        self.radio_genre: typing.Optional[str] = None
        self.played_ids = vibes.PlayedTracks()
        self._radio_refilling = False
        self._automix_skips = 0
        # Songs in a row that failed to load (Music.on_sonolink_track_end).
        self.load_failures = 0
        # Music._stop_endless_failures: running now, already announced, and the
        # songs a restart must not bring back.
        self.failures_stopping = False
        self.failures_told = False
        self.dead_tracks: typing.Set[str] = set()
        # Active audio-effect preset key (None = no effect). Set by the effects
        # seam, read by the controller and the snapshot; restored on cold restart.
        self.effect_preset: typing.Optional[str] = None
        # Who last changed the playback, and how (cogs/music/actions.py).
        self.last_action: typing.Optional[tuple] = None
        # Picture addresses Discord refused: the panel goes without them.
        self.refused_covers: typing.Set[str] = set()
        # The server's choice for the panel, read again at each song.
        self.large_cover: bool = True
        self.player_page: bool = False
        # The server's saved default effect is applied ONCE per player (first
        # track start); a cold restore sets this so the row's own effect wins.
        self.default_effect_done = False
        # The song play() is asking Lavalink for, until it is the current one.
        self.starting: typing.Optional[sonolink.models.Playable] = None
        # 24/7 playlist (Yasuho+ V3a, see Music._radio247_refill): the /stop
        # hold, the one-refill-in-flight flag and the empty-batch backoff
        # deadline (time.monotonic()). A new Player starts with none of them.
        self.radio247_hold = False
        self._radio247_refilling = False
        self.radio247_retry_at = 0.0
        # How the member's request that opened this session can still end
        # (tools/music_usage.py). Empty for a session nobody asked for.
        self.start_endings: typing.Tuple[str, ...] = ()
        # Repair autoplay for non-YouTube seeds: swap sonolink's stock autoplay
        # handler for our subclass, reusing the SAME settings object so the
        # player.autoplay getter/setter (and _set_autoplay) keep operating on it.
        # Guarded so a stub sonolink (no internals) leaves the base handler as-is.
        if _YouTubeSeedAutoPlayHandler is not None:
            self._autoplay_handler = _YouTubeSeedAutoPlayHandler(
                self, settings=self._autoplay_handler._settings
            )

    @property
    def playback(self) -> int:
        """The number of the song playing now: another one as soon as the song changes."""
        if self._numbered is not self.current:
            self._numbered, self._number = self.current, next(_numbers)
        return self._number

    @property
    def choosing(self) -> bool:
        """Autoplay is finding the next song: ``current`` is still the one that ended."""
        lock = getattr(getattr(self, "_autoplay_handler", None), "_lock", None)
        return lock is not None and lock.locked()

    async def play(
        self, track: sonolink.models.Playable, /, **options: typing.Any
    ) -> sonolink.models.Playable:
        """Play ``track``, known as :attr:`starting` until Lavalink has answered.

        Its start event comes before that answer, while ``current`` is still the song
        before it, and sonolink has already dropped its own note of what was asked.
        """
        self.starting = track
        self._start_from_zero()
        try:
            return await super().play(track, **options)
        finally:
            if self.starting is track:
                self.starting = None

    def _start_from_zero(self) -> None:
        """Forget the place in the song that ends: sonolink keeps it until Lavalink has
        answered, and the new song would show it meanwhile."""
        self._last_position, self._last_update = 0, 0.0

    async def skip(self, **options: typing.Any) -> typing.Any:
        self._start_from_zero()
        return await super().skip(**options)

    async def previous(self) -> sonolink.models.Playable:
        self._start_from_zero()
        return await super().previous()

    async def resume(self) -> None:
        """Resume, without counting the time spent on pause as played."""
        was_paused = self._paused
        await super().resume()
        if was_paused and self._last_update:
            self._last_update = time.monotonic()

    async def on_voice_state_update(self, data: typing.Any) -> None:
        """Follow a server-initiated move by syncing the discord.py channel ref.

        THE fix for the "bot snaps back when dragged" bug. sonolink's ``DpyPlayer``
        forwards the new channel to Lavalink on a move (so the audio follows) but
        NEVER updates the inherited ``discord.VoiceProtocol`` ``channel`` attribute
        - it only writes its private ``_connection.channel_id`` (see sonolink
        ``handlers/_events.py::on_voice_state_update``). discord.py, in turn, hands
        a custom VoiceProtocol its own voice-state events verbatim and never
        touches ``channel`` (``state.py::parse_voice_state_update``). So after a
        drag ``player.channel`` stays pinned to the ORIGINAL room, and everything
        that reads it misbehaves: the same-voice gates refuse the people actually
        with the bot, the DJ handoff / empty-channel auto-leave / idle check read
        the wrong room, the snapshot persists the wrong ``voice_channel_id``, and -
        worst - the websocket-close self-heal ``connect()``s back to the stale
        channel, literally dragging the bot to its old room.

        We delegate to sonolink first (audio + its connection channel_id), then
        point ``self.channel`` at the new channel so all of the above sees the room
        the bot is really in. This is a subclass-level seam (no module
        monkeypatching). A None channel_id (a real disconnect / kick) is left to
        sonolink and discord.py cleanup, which remove the voice client entirely.
        Best-effort: a resolution hiccup never propagates into the gateway.

        Every arrival of the bot in a channel passes here too, so this is also
        where it asks to speak in a Stage (see :mod:`cogs.music.stage`), after
        sonolink so the voice handshake never waits for it.
        """
        arrival = self.stage.arrive(data)
        await super().on_voice_state_update(data)
        try:
            channel_id = data.get("channel_id") if isinstance(data, dict) else None
            new_channel = resolve_voice_channel(getattr(self, "_guild", None), channel_id)
            if new_channel is not None and new_channel != getattr(
                self, "channel", None
            ):
                self.channel = new_channel
        except Exception:
            log.exception("Failed to sync player channel after a voice-state update")
        if arrival is not None:
            await self.stage.speak(arrival)


class VoiceConnectFailed(Exception):
    """A fresh voice connect that did not happen, carrying its member-facing reason.

    ``message`` is already translated and already the whole answer: a caller
    catches this and says it, on whatever surface it owns (``ctx.send``, an
    ephemeral followup), instead of re-deciding what went wrong. ``outcome`` is
    how tools/music_usage.py counts it.
    """

    def __init__(
        self, message: str, outcome: str = music_usage.JOIN_FAILED
    ) -> None:
        super().__init__(message)
        self.message = message
        self.outcome = outcome


NO_SPEAK = "no-speak"

_REFUSALS = {
    music_health.ACCESS: N_(
        "I can't join {channel}: I need the View Channel and Connect permissions "
        "there."
    ),
    music_health.FULL: N_(
        "I can't join {channel}: it is full. Make room for me, or give me the "
        "Move Members permission there."
    ),
    NO_SPEAK: N_("I can't play in {channel}: I need the Speak permission there."),
}


def join_refusal(channel: typing.Any, *, ahead: int = 0) -> typing.Optional[str]:
    """Why the bot could not play in ``channel`` (a key of ``_REFUSALS``), or None.

    ``ahead`` is how many people will join before it.
    A join goes over the gateway, which never answers "forbidden": it only times
    out. What cannot be read is no refusal, the join itself then decides.
    """
    try:
        refusal = music_health.join_refusal(channel, ahead=ahead)
        # A Stage has its own way to speak, see cogs/music/stage.py.
        if (
            refusal is None
            and not isinstance(channel, discord.StageChannel)
            and not channel.permissions_for(channel.guild.me).speak
        ):
            refusal = NO_SPEAK
    except Exception:
        log.debug("Could not read whether a voice channel is open", exc_info=True)
        return None
    return refusal


# How long a voice join may take before the member is told it failed. Discord
# never answers "refused": a join that cannot work only times out, so this is
# what the member waits. A healthy one takes about a second; discord.py's own
# default is 30.
VOICE_JOIN_TIMEOUT = 15.0

# The same for a session restored after a restart: nobody is waiting, Lavalink
# may still be warming up, and giving up loses the saved queue.
RESTORE_JOIN_TIMEOUT = 30.0


async def connect_player(
    channel: typing.Any, *, timeout: float = VOICE_JOIN_TIMEOUT
) -> "Player":
    """``channel.connect(cls=Player)`` - the ONE seam every session is born at.

    THE INCIDENT (production, 2026-08-20 12:27:35). A member ran ``/play`` 35
    seconds after a restart, while Lavalink was still loading its plugins, and
    got a raw traceback: sonolink's ``Player._ensure_node`` asks
    ``Client.get_best_node``, which raises ``RuntimeError("No nodes are
    currently connected.")``. The cog's pre-check does not catch that window -
    ``Music._nodes_available`` only asks whether a node was REGISTERED, and
    ``create_node()`` registers one at startup long before its websocket is up
    (that exact distinction is why ``_nodes_connected`` exists next to it). So
    for the tens of seconds a restart takes, every entry point that starts a
    session answered with an error report.

    Pre-checking harder would not have been enough either: the node can drop
    between the check and the connect, and every entry point would have to
    remember the same two-step. Catching it HERE means every fresh connect -
    ``/play`` and its picker, the vibe card's search modal and genre picks,
    ``/music search``, the server-playlist and favourites play paths, the cold
    restore - answers the same way, and a future entry point inherits it by
    calling this function instead of ``channel.connect``.

    A join the server would refuse is not even tried (:func:`join_refusal`), and
    one that times out is answered the same way.
    """

    channel_id = getattr(channel, "id", None)
    guild_id = getattr(getattr(channel, "guild", None), "id", None)
    refusal = join_refusal(channel)
    if refusal is not None:
        log.info(
            "Voice join not tried in channel %s of guild %s: %s",
            channel_id,
            guild_id,
            refusal,
        )
        raise VoiceConnectFailed(
            _(_REFUSALS[refusal]).format(channel=channel.mention),
            music_usage.JOIN_REFUSED,
        )

    started = time.monotonic()
    try:
        player = await channel.connect(cls=Player, timeout=timeout)
    except discord.ClientException as exc:
        log.exception("Failed to connect to the voice channel")
        raise VoiceConnectFailed(
            _("I was unable to join your voice channel. Please try again.")
        ) from exc
    except RuntimeError as exc:
        # Every RuntimeError sonolink raises on this path means the same thing:
        # there is no node to attach a player to (no connected node, no client
        # bound). That is a STATE, not a bug, so it is logged as a warning and
        # answered as one - the member is told to try again, not handed an
        # error report for something a few seconds will fix.
        log.warning("Voice connect refused, no Lavalink node is ready: %s", exc)
        raise VoiceConnectFailed(
            _("I am still starting up - try again in a moment.")
        ) from exc
    except ConnectionError as exc:
        # sonolink reports a cancelled join with this same error: give the
        # cancel back to whoever asked for it.
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise asyncio.CancelledError from exc
        # The voice handshake timed out, and sonolink has cleaned up. Counted, so
        # the owner hears about it (cogs/system/ops_alerts.py).
        log.exception(
            "Voice join failed after %.1f s in channel %s of guild %s",
            time.monotonic() - started,
            channel_id,
            guild_id,
        )
        music_health.record_connect_failure(channel)
        raise VoiceConnectFailed(
            _(
                "I could not connect to the voice channel. The problem is on my "
                "side - please try again in a few minutes."
            )
        ) from exc
    # Real numbers, to keep VOICE_JOIN_TIMEOUT honest.
    log.info(
        "Joined voice channel %s of guild %s in %.2f s",
        channel_id,
        guild_id,
        time.monotonic() - started,
    )
    return player


# A song takes about 270 characters; one with a long signed address, a few thousand. The
# title of a file has no limit of its own, and each song waiting is kept in memory and
# written again with every save of the queue.
MAX_ENCODED = 8_000


def fits(track: typing.Any) -> bool:
    """Whether a track is light enough to be queued or saved."""
    return len(getattr(track, "encoded", None) or "") <= MAX_ENCODED


def _first_track(
    result: typing.Optional[typing.Any],
) -> typing.Optional[sonolink.models.Playable]:
    """Return the first usable :class:`Playable` from a search result, or None.

    Normalises the three shapes ``search_track`` can hand back (a Playlist, a
    list of tracks, or a single track) into one track ready to be queued.
    """
    if result is None or result.is_error() or result.is_empty() or result.result is None:
        return None
    data = result.result
    if isinstance(data, sonolink.models.Playlist):
        # A song's link can name the list it comes from: that song, not the first one.
        chosen = data.selected if 0 <= data.selected < len(data.tracks) else 0
        track = data.tracks[chosen] if data.tracks else None
    elif isinstance(data, list):
        track = data[0] if data else None
    else:
        track = data
    return track if fits(track) else None


def _normalize_result_tracks(
    result: typing.Optional[typing.Any],
) -> typing.List[sonolink.models.Playable]:
    """Flatten a search result's Playlist / list / single-track shapes to a list.

    Returns the raw candidate tracks (no filtering) or ``[]`` when the result is
    absent, errored or empty. Pure - the shared normaliser behind
    :func:`select_playable` and the genre ladder.
    """
    if (
        result is None
        or result.is_error()
        or result.is_empty()
        or result.result is None
    ):
        return []
    data = result.result
    if isinstance(data, sonolink.models.Playlist):
        return list(data.tracks)
    if isinstance(data, list):
        return list(data)
    return [data]


def youtube_seed_query(reference: typing.Any) -> str:
    """Build a ``"{author} {title}"`` YouTube search query from a seed track.

    Used to find a YouTube equivalent of a non-YouTube autoplay seed. Returns ``""``
    when the track carries neither author nor title (nothing to search on), or when
    they make a link: a file says what it likes, and Lavalink would open it. Pure and
    None-safe, so the query shape is unit-tested without a node.
    """
    author = (getattr(reference, "author", "") or "").strip()
    title = (getattr(reference, "title", "") or "").strip()
    query = " ".join(part for part in (author, title) if part)
    return "" if urlguard.is_url_shaped(query) else query


def _is_youtube_seed_source(source_name: typing.Any) -> bool:
    """Whether a track's ``source_name`` is YouTube (its id already seeds a Radio mix)."""
    return (source_name or "").strip().lower() == "youtube"


def _is_youtube_radio_provider(provider: typing.Any) -> bool:
    """Whether the autoplay provider is the YouTube Radio URL (needs a YouTube id)."""
    return "youtube.com" in str(provider or "").lower()


def seed_needs_youtube_resolution(reference: typing.Any, provider: typing.Any) -> bool:
    """Whether an autoplay seed must be re-resolved to a YouTube track first.

    sonolink formats the seed's raw ``identifier`` into the YouTube Radio URL, which
    only loads when the seed came from YouTube. Returns True only when there IS a
    usable seed, the discovery provider is that YouTube Radio URL, and the seed is
    NOT a YouTube track (e.g. a Spotify/LavaSrc seed whose 22-char id YouTube rejects
    with "AllClientsFailedException"). A YouTube seed, a missing seed, or a
    non-YouTube provider (Spotify/Deezer recommendations accept their own ids) all
    return False so sonolink's native flow runs unchanged. Pure, so the decision is
    unit-tested without a node or a live player.
    """
    if reference is None or not getattr(reference, "identifier", None):
        return False
    if not _is_youtube_radio_provider(provider):
        return False
    return not _is_youtube_seed_source(getattr(reference, "source_name", None))


if _SonoAutoPlayHandler is not None:

    class _YouTubeSeedAutoPlayHandler(_SonoAutoPlayHandler):
        """AutoPlay handler that repairs a non-YouTube seed before discovery.

        sonolink's ``AutoPlayHandler`` builds its discovery query by formatting the
        seed track's raw ``identifier`` into the YouTube Radio URL
        (``watch?v={identifier}&list=RD{identifier}``). That only works for a YouTube
        seed: a LavaSrc seed (e.g. Spotify) carries a 22-char provider id that
        YouTube rejects ("AllClientsFailedException"), so autoplay silently yields
        nothing once a Spotify playlist ends.

        The YouTube-seeded path is left EXACTLY as sonolink ships it (delegated to
        ``super()._fill_auto_queue``), so live-verified YouTube autoplay never
        changes. For a non-YouTube seed we first resolve a YouTube equivalent via
        ``ytsearch:{author} {title}`` and seed the Radio mix off THAT track's id.
        Every failure path (no query, no node, empty search, node error) degrades to
        "no autoplay this cycle" by returning None: playback has already ended, so
        the skip path stops cleanly instead of crashing mid-nothing. Whatever this
        produces is still vetted by the anti-mix guard in on_sonolink_track_start.

        Instance-level only (no monkeypatching): the Player swaps this in for the
        stock handler in ``__init__``. The private sonolink internals it leans on
        are pinned by ``test_autoplay_handler_pins_sonolink_internals`` so a
        sonolink refactor fails loudly rather than silently disabling the repair.
        """

        __slots__ = ()

        async def _fill_auto_queue(self):
            # Compared to None, never by truthiness: sonolink's Playable has
            # no __bool__ and falls back to __len__ (the track length), so a
            # zero-length current track would be falsy here and wrongly lose
            # to the history fallback.
            current = self._player.current
            reference = (
                current
                if current is not None
                else (
                    self._player.queue.history[-1]
                    if self._player.queue.history
                    else None
                )
            )
            if not seed_needs_youtube_resolution(
                reference, self._settings.provider
            ):
                # Missing seed (super() raises AutoPlaySeedMissing, preserved) or a
                # seed the provider already handles (YouTube): sonolink's own flow
                # is correct, so run it verbatim and never break YouTube autoplay.
                return await super()._fill_auto_queue()

            shadow = await self._resolve_youtube_seed(reference)
            if shadow is None or not shadow.identifier:
                # No YouTube equivalent found: skip autoplay this cycle rather than
                # firing a query doomed to fail. Playback has already ended.
                log.info(
                    "AutoPlay: no YouTube seed for %r by %r (source=%s), "
                    "skipping this cycle",
                    getattr(reference, "title", ""),
                    getattr(reference, "author", ""),
                    getattr(reference, "source_name", ""),
                )
                return None
            return await self._fill_from_seed(shadow.identifier)

        async def _resolve_youtube_seed(self, reference):
            """Find a YouTube track equivalent to a non-YouTube seed, or None.

            Runs a single ``ytsearch:{author} {title}`` on the player's node and
            returns the first candidate. The search is naturally spaced (at most one
            per autoplay cycle, already serialised by ``auto_play``'s lock) and any
            failure degrades to None so the caller skips autoplay this cycle.
            """
            query = youtube_seed_query(reference)
            if not query:
                return None
            try:
                search = await self._player.node.search_track(
                    query, source=SEARCH_SOURCE
                )
            except Exception:
                log.exception("AutoPlay: YouTube seed search failed")
                return None
            return _first_track(search)

        async def _fill_from_seed(self, identifier):
            """Discover a Radio mix seeded by ``identifier`` (a YouTube video id).

            Mirrors the tail of sonolink's ``_fill_auto_queue`` (seed bookkeeping,
            the Radio query, de-dup against prior seeds) but seeds off the id we
            resolved, then hands the winners to sonolink's own ``_apply_discovery``
            so queueing / autoplay flagging / play stay identical. The resolved id is
            added to ``_seeds`` so the seed video itself is filtered out of its own
            Radio mix, exactly as the native path does. Any failure degrades to None.
            """
            if len(self._seeds) > self._settings.max_seeds:
                self._seeds.clear()
            self._seeds.add(identifier)
            query = str(self._settings.provider).format(identifier=identifier)
            # Wrap the search AND _apply_discovery together, exactly as sonolink's
            # own _fill_auto_queue does: _apply_discovery calls player.play(), and
            # a Lavalink REST hiccup there must degrade to "no autoplay this cycle"
            # (return None -> skip() stops cleanly) rather than propagate out of
            # skip() past the QueueEmpty/AutoPlaySeedMissing its callers expect.
            try:
                search = await self._player.node.search_track(query)
                discovery = [
                    track
                    for track in _normalize_result_tracks(search)
                    if track.identifier not in self._seeds
                ]
                if not discovery:
                    return None
                # Mirror sonolink 1.4.0's own handler (_autoplay.py): remember the
                # discovered identifiers so the same recommendations are not
                # re-queued every cycle. Without this, filtering against
                # self._seeds above is a no-op across cycles, since nothing ever
                # grows the set.
                self._seeds.update(track.identifier for track in discovery)
                return await self._apply_discovery(discovery)
            except Exception:
                log.exception("AutoPlay: Radio discovery failed for resolved seed")
                return None

else:  # pragma: no cover - stub sonolink on the 3.10 dev box has no internals
    _YouTubeSeedAutoPlayHandler = None


def resolve_voice_channel(guild: typing.Any, channel_id: typing.Any) -> typing.Any:
    """Resolve a voice-state payload's ``channel_id`` to a channel via ``guild``.

    Returns the channel object or None (a falsy id - a disconnect - or a missing
    guild / unknown channel). Pure over the guild's ``get_channel`` seam so the
    move-follow channel sync in :meth:`Player.on_voice_state_update` is unit tested
    without a real gateway player.
    """
    if not channel_id or guild is None:
        return None
    return guild.get_channel(int(channel_id))
