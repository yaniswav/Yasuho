import asyncio
import contextlib
import copy
import logging
import math
import time
import types
import typing
from datetime import datetime, timezone

import discord
import sonolink
import sonolink.models
from discord import app_commands
from discord.ext import commands, tasks
from sonolink.rest.enums import TrackSourceType

from cogs.music import (
    actions,
    always_on,
    bar,
    blocks,
    effects,
    failures,
    fairqueue,
    guild_config,
    links,
    lyrics,
    playerinfo,
    safetext,
    sponsorblock,
    urlguard,
    vibes,
    voteskip,
)
from cogs.music.player import (
    RESTORE_JOIN_TIMEOUT,
    SEARCH_SOURCE,
    Player,
    VoiceConnectFailed,
    _first_track,
    _normalize_result_tracks,
    _YouTubeSeedAutoPlayHandler,  # noqa: F401
    claim_home,
    connect_player,
    fits,
    home_is_free,
    join_refusal,
    resolve_voice_channel,  # noqa: F401
    seed_needs_youtube_resolution,  # noqa: F401
    youtube_seed_query,  # noqa: F401
)
from cogs.music.playlist_sync import PlaylistSyncMixin
from cogs.music.playlists_shared import (
    NO_PINGS,
    ServerPlaylistMixin,
    account_decoded,
    decode_blobs,
    echo_name,
    normalize_name,
)

# The playback engine core (Player, its YouTube-seed autoplay handler, the
# search-result normalisers and the voice-channel resolver) lives in player.py,
# the package's lowest layer. The cog uses SEARCH_SOURCE / Player / _first_track
# / _normalize_result_tracks directly; the rest are re-bound into this module's
# namespace so the test suite (which references them as cogs.music.music.<name>)
# and every runtime consumer keep working with no edit.
from cogs.music.requests import RequestButton, RequestPanelMixin
from tools import (
    channel_access,
    i18n,
    music_health,
    music_state,
    music_usage,
    premium,
    premium_upsell,
    settings,
)
from tools.i18n import N_, _, ngettext
from tools.premium import resolve_guild_limits
from tools.premium_archive import ArchivalResult
from tools.premium_archive import classify as classify_archival
from tools.quotas import QuotaRegistry

log = logging.getLogger(__name__)


# How long (in seconds) a player may stay idle before it is disconnected to free
# resources. A player counts as idle when it is paused, has nothing playing and
# an empty queue, or is alone in its voice channel. See the idle-timeout loop.
IDLE_TIMEOUT = 300

# How long (in seconds) a 24/7 (Yasuho+ M4b) player may keep STREAMING to an
# empty voice channel before it is paused to stop paying for an audience of
# nobody - see _apply_no_listener_stop. 24/7 never disconnects for an empty
# channel (that is the whole feature), but a player left actively playing -
# a long queue, autoplay radio - still has Lavalink decoding and Discord
# carrying audio the whole time, which is the feature's real resource cost
# (CPU, and roughly 31 GB/month of egress per continuously-streamed session).
#
# 15 minutes, three times IDLE_TIMEOUT: a 24/7 guild explicitly opted into
# "stay connected, do not act like a normal idle session", so the bar for
# this one intervention is deliberately higher than the free-tier timeout -
# long enough that stepping out of the room for a bathroom break or a round
# of a game never triggers it, short enough that a room left empty overnight
# (the common 24/7 case: nobody turned it off before logging off) stops
# costing real bandwidth well before morning.
NO_LISTENER_STOP_SECONDS = 15 * 60
# How long Yasuho waits, alone in a room, before she leaves it: the time to reload
# Discord or to get a connection back.
EMPTY_ROOM_SECONDS = 60
# How long "added to the queue" stays under a panel that says it too.
ADDED_SECONDS = 10.0

# Only resume a persisted player younger than this (seconds). Scopes the
# survive-restart behaviour to a quick restart, so the bot never rejoins a
# channel and starts blasting music after a long downtime.
RESTORE_MAX_AGE = 600

# How many players to restore in parallel on startup. Bounded so a large fleet
# never fires a burst of voice reconnects at Discord's rate limits at once - a
# few hundred active players then restore in seconds instead of minutes, with no
# thundering herd.
RESTORE_CONCURRENCY = 5

# How many now-playing panels the idle tick may refresh at once. The refreshes
# are Discord edits, so awaiting them one after another made a tick as long as
# the sum of its HTTP round-trips (a fleet with hundreds of players could push
# the 60s loop past its own period); fanning them out bounded keeps the tick
# roughly constant-time while never bursting a whole fleet at the rate limiter.
PROGRESS_REFRESH_CONCURRENCY = 10

# How many persisted player snapshots the idle tick may write at once. Same shape
# as the panel refreshes above: every playing player gets its music_state row
# refreshed each tick (volume / loop / pause / position drift between the
# event-driven snapshots), and awaiting those upserts one after another made the
# 60s tick grow linearly with the fleet - hundreds of players meant hundreds of
# serial round trips inside one period. Deliberately much lower than the panel
# ceiling: these all land on the ONE asyncpg pool the whole bot shares
# (max_size=30 in core.py), so the bound is about never letting a background tick
# monopolise the connections every command needs, not about a rate limiter.
SNAPSHOT_CONCURRENCY = 5

# Hard ceiling on how many tracks ONE guild may keep waiting in its player queue,
# counted over BOTH lanes (the user lane and the hidden autoplay lane).
#
# Arbitration: 500 is deliberately generous - at a ~4 minute average that is over
# a full day of continuous music, past any real session - but it is FINITE, and
# that is the whole point. Nothing in the package bounded the queue before, so a
# scripted /play loop, or a handful of 200-track playlist loads, could grow one
# guild's in-memory queue (and the JSONB snapshot written from it) without limit;
# at 1000+ guilds that is a per-guild memory leak with no ceiling. The check is a
# len() over the two lanes, so it costs no await and no query on any path.
MAX_QUEUE_TRACKS = 500

# Cap a user's saved favourites so the table cannot grow without bound.
#
# PREMIUM CAP (M4c, .claude/plans/monetisation/4-plan-retenu.md). This stays
# the FREE value - tools.premium restates it (FREE_MAX_FAVOURITES) and
# tests/tools/test_premium.py's drift guard checks the two against each
# other. Every call site below instead reads the EFFECTIVE cap from
# ``tools.premium.resolve_user_limits(bot, user_id).max_favourites`` (Pack
# Confort raises it; a missing/raising resolver degrades to this FREE value -
# see that function's own docstring), so a Pack Confort owner saves more
# favourites without this constant ever drifting from the free catalog entry.
# When that effective cap drops below what a user already has on record - the
# pack was refunded or revoked - nothing is deleted: the excess is ARCHIVED
# (:mod:`tools.premium_archive`'s lazy, computed-at-use-time rule, oldest
# ``added_at`` first, ties by ``identifier``). An archived favourite stays
# listed (marked "(archived)"), can still be removed, but cannot be played
# (alone, or as part of ``/playlist play``'s play-all, which silently skips
# it) until the cap rises again or it is removed.
MAX_FAVOURITES = 100

# How many LEGACY favourites (rows saved before the `encoded` column existed, so
# they carry no blob to bulk-decode) one `/playlist play` may resolve by search.
# Every resolved row is backfilled with its blob, so a list drains into the
# one-round-trip decode path after at most ceil(100/25) runs and then never
# searches again. 25 keeps the worst case a handful of seconds instead of the
# hundred serial round trips this replaces.
FAVOURITE_SEARCH_CAP = 25

# How many of those legacy searches run at once. Small on purpose: the searches
# fan out to Lavalink, and at 1000+ guilds a burst of one-per-favourite requests
# from several members at once is exactly the load pattern that starves a node.
# Three cuts the wall time by ~3x while keeping the burst per invocation tiny.
FAVOURITE_SEARCH_CONCURRENCY = 3

# Per-user preference key (JSONB in user_settings, owned by the UserSettings cog)
# that seeds a NEW session's autoplay mode. Kept in sync with the matching
# Preference in cogs/community/usersettings.py - both must use this exact string.
AUTOPLAY_PREF_KEY = "music_autoplay"

# Most consecutive suspected-mix autoplay tracks the controller will auto-skip
# before it gives up and lets one play, so a run of nothing-but-mixes can never
# spin forever skipping. The counter resets the instant any track plays normally.
ANTI_MIX_SKIP_CAP = 3

# 24/7 playlist (Yasuho+ V3a) refill shape. One refill reads RADIO247_BATCH
# blobs, decodes them in one Lavalink round trip and advances the stored
# position with one compare-and-set: one write per batch, never per track. A
# refill is scheduled when fewer than RADIO247_LOW_WATER playlist tracks are
# left in the lane, so the next one is always staged before the current one
# ends. An empty or failed batch backs off RADIO247_RETRY_SECONDS so a broken
# playlist costs one read per guild per 5 minutes, not one per tick.
RADIO247_BATCH = 10
RADIO247_LOW_WATER = 2
RADIO247_RETRY_SECONDS = 300.0
# Consecutive playlist tracks that fail to load (a source outage) before the
# lane is dropped and the playlist backs off - otherwise every dead track
# pulls the next one, refills every few tracks and edits the controller each
# time, for as long as the outage lasts.
RADIO247_FAIL_LIMIT = 3
# Songs in a row that fail to load before a loop, or music that picks its own songs,
# is stopped: both would go on for as long as somebody listens.
LOAD_FAIL_LIMIT = 5

# How long (seconds) after a controller is posted a same-track track_start still
# counts as a reconnect re-fire (keep the message, no flicker) rather than a
# fresh play of that track. A /loop track iteration re-fires the SAME track long
# after its panel went up, past this window, so it reposts the panel to the
# channel bottom instead of silently keeping the old message.
CONTROLLER_REFIRE_WINDOW = 30.0

# How long a PRIVATE (ephemeral) copy of the controller stays live. The public
# one is timeout=None because the cog explicitly deletes it; nothing deletes an
# ephemeral message, so a private copy has to expire on its own or every read of
# a session from outside its home channel would park a view in memory for ever.
PRIVATE_CONTROLLER_TIMEOUT = 300

# How much of a TRACK TITLE a chat message quotes back. A title is third-party
# text (on an HTTP-source track it is ICY / ID3 metadata written by whoever hosts
# the file), so every chat echo of one goes through safetext.public_echo under
# this cap - long enough for a real song title, short enough that a crafted one
# cannot wall a channel.
TITLE_ECHO_LIMIT = 120

# How often (seconds) the idle loop folds and logs the QuotaRegistry snapshot.
# The loop ticks every 60s; this gates the log to a ~10-minute heartbeat, and it
# only ever logs when a counter is nonzero (see effects.stats_are_nonzero).
QUOTA_LOG_INTERVAL = 600.0

# Slash choices for /music filter, built once from the effect catalog. Text (prefix)
# callers pass the raw key/label and are resolved with effects.resolve_preset.
EFFECT_CHOICES = [
    app_commands.Choice(name=f"{preset.emoji} {preset.label}", value=preset.key)
    for preset in effects.PRESET_CATALOG
]


# /music alwayson radio: the order choices (slash value -> shuffle flag) and the
# words the status line and the confirmation show for each.
RADIO_ORDER_CHOICES = [
    app_commands.Choice(name="Shuffle", value="shuffle"),
    app_commands.Choice(name="In order", value="order"),
]
_RADIO_ORDER_WORDS = {True: N_("shuffle"), False: N_("in order")}


def format_clock(total_ms: int) -> str:
    """Render a millisecond duration/position as ``mm:ss`` (or ``h:mm:ss``).

    Hours only appear once the value crosses an hour, so a short track reads
    ``03:42`` while a long one reads ``1:05:09``. Negative input is floored to
    zero. Pure - shared by :func:`format_duration` and the /music seek confirmation so
    a track's length and a seek target always render identically.
    """
    total_seconds = max(total_ms, 0) // 1000
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def format_duration(track: sonolink.models.Playable) -> str:
    """Return a track's duration as ``mm:ss``/``h:mm:ss`` (or ``LIVE`` for streams)."""
    if track.is_stream:
        return "LIVE"
    return format_clock(track.length)


def filter_tracks(
    tracks: typing.Sequence[sonolink.models.Playable],
    limit: int,
    *,
    seen_ids: typing.Optional[typing.Iterable[str]] = None,
    max_duration_ms: typing.Optional[int] = None,
    reject: typing.Optional[typing.Callable[[sonolink.models.Playable], bool]] = None,
) -> typing.List[sonolink.models.Playable]:
    """Return up to ``limit`` non-stream, de-duplicated tracks from ``tracks``.

    Skips live streams (a genre seed should be seekable tracks, not endless
    radio), drops any track whose source identifier is already in ``seen_ids``
    (seeded with what is already queued or playing so a genre pick never
    double-queues a track), rejects anything longer than ``max_duration_ms`` when
    given, and drops any track for which ``reject`` returns True (used to plug in
    the mix detector). Pure - the list-based primitive the genre ladder tiers over.
    """
    seen = set(seen_ids or ())
    picked: typing.List[sonolink.models.Playable] = []
    for track in tracks:
        if getattr(track, "is_stream", False):
            continue
        identifier = getattr(track, "identifier", None)
        if identifier is not None and identifier in seen:
            continue
        if max_duration_ms is not None and (getattr(track, "length", 0) or 0) > max_duration_ms:
            continue
        if reject is not None and reject(track):
            continue
        if identifier is not None:
            seen.add(identifier)
        picked.append(track)
        if len(picked) >= limit:
            break
    return picked


def select_playable(
    result: typing.Optional[typing.Any],
    limit: int,
    *,
    seen_ids: typing.Optional[typing.Iterable[str]] = None,
    max_duration_ms: typing.Optional[int] = None,
    reject: typing.Optional[typing.Callable[[sonolink.models.Playable], bool]] = None,
) -> typing.List[sonolink.models.Playable]:
    """Return up to ``limit`` non-stream, de-duplicated tracks from a search result.

    The multi-track sibling of :func:`_first_track`: normalises the Playlist /
    list / single-track shapes then runs :func:`filter_tracks`. ``max_duration_ms``
    and ``reject`` are optional and default to the original behaviour, so existing
    callers keep working unchanged. Pure.
    """
    return filter_tracks(
        _normalize_result_tracks(result),
        limit,
        seen_ids=seen_ids,
        max_duration_ms=max_duration_ms,
        reject=reject,
    )


# Genre-seed ladder ceilings. The strict tier treats a single track past
# GENRE_TRACK_MAX_MS as a mix even without a keyword tell (an individual song
# almost never runs this long); the middle tier relaxes to GENRE_MIX_MAX_MS, the
# same 20-minute line the mix detector calls near-certain.
GENRE_TRACK_MAX_MS = 15 * 60 * 1000  # 15 min
GENRE_MIX_MAX_MS = 20 * 60 * 1000  # 20 min


def choose_genre_tracks(
    tracks: typing.Sequence[sonolink.models.Playable],
    limit: int,
    *,
    seen_ids: typing.Optional[typing.Iterable[str]] = None,
) -> typing.Tuple[int, typing.List[sonolink.models.Playable]]:
    """Pick genre-seed tracks from interleaved candidates via a 3-tier ladder.

    Returns ``(tier, tracks)`` where ``tier`` is:

    * 1 - strict: reject anything the mix detector flags OR longer than
      :data:`GENRE_TRACK_MAX_MS` (individual songs only).
    * 2 - duration-only: reject anything longer than :data:`GENRE_MIX_MAX_MS`.
    * 3 - raw: only streams and duplicates are dropped.

    The ladder descends a tier only when the current one yields fewer than three
    tracks, so a good query stays on the strict tier and a thin one still seeds
    something rather than nothing. Pure, so the tier choice is unit-tested without
    a node. The caller logs the chosen tier.
    """

    def _is_mix(track: sonolink.models.Playable) -> bool:
        return vibes.looks_like_mix(
            getattr(track, "title", "") or "",
            getattr(track, "author", "") or "",
            getattr(track, "length", 0),
        )

    strict = filter_tracks(
        tracks,
        limit,
        seen_ids=seen_ids,
        max_duration_ms=GENRE_TRACK_MAX_MS,
        reject=_is_mix,
    )
    if len(strict) >= 3:
        return 1, strict

    duration_only = filter_tracks(
        tracks, limit, seen_ids=seen_ids, max_duration_ms=GENRE_MIX_MAX_MS
    )
    if len(duration_only) >= 3:
        return 2, duration_only

    return 3, filter_tracks(tracks, limit, seen_ids=seen_ids)


def _loop_to_int(mode) -> int:
    """Map a sonolink QueueMode to the persisted loop_mode column value."""
    if mode == sonolink.QueueMode.LOOP:
        return music_state.LOOP_TRACK
    if mode == sonolink.QueueMode.LOOP_ALL:
        return music_state.LOOP_QUEUE
    return music_state.LOOP_OFF


def _int_to_loop(value):
    """Map a persisted loop_mode value back to a sonolink QueueMode."""
    if value == music_state.LOOP_TRACK:
        return sonolink.QueueMode.LOOP
    if value == music_state.LOOP_QUEUE:
        return sonolink.QueueMode.LOOP_ALL
    return sonolink.QueueMode.NORMAL


def resolve_session_autoplay(user_pref, guild_default=None):
    """Initial autoplay for a NEW session, most specific signal first.

    Precedence, from most to least specific:

    1. ``user_pref`` - the starter's OWN saved preference (deliverable 4). An
       explicit personal choice always wins: it is the most specific signal there
       is, and the member set it deliberately.
    2. ``guild_default`` - this server's dashboard-configured default
       (``guild_config.KEY_AUTOPLAY``). A DEFAULT by definition applies only where
       nothing more specific was chosen, so it fills in for members who never
       touched their preference. ``None`` means the server never configured one.
    3. ON - the bot's own default, so autoplaying recommendations stays the
       out-of-the-box experience.

    Seeds a session's INITIAL state only; the controller toggle flips it live
    afterwards and neither signal is re-read. With both arguments absent this
    returns True, exactly as the one-argument version always did - which is what
    keeps an unconfigured guild's behaviour identical. Pure, so the whole
    precedence is unit-tested without a database or a live player.
    """
    if user_pref is not None:
        return bool(user_pref)
    if guild_default is not None:
        return bool(guild_default)
    return True


def is_radio247_track(track):
    """True when ``track`` came from the 24/7 playlist (Yasuho+ V3a).

    Reads the ``extras.radio247`` tag the refill stamps. Extras travel to
    Lavalink as user data and come back on the track_start event's track, so
    the tag survives that round trip (but not a restart: blobs carry no
    extras). Pure and None-safe.
    """
    return bool(getattr(getattr(track, "extras", None), "radio247", False))


def should_start_now(player):
    """Whether a USER add must start playing right away (Q1 of the V3a plan).

    True when nothing is playing - the historic "start from idle" rule - and
    also when the 24/7 playlist is: a member's /play interrupts the radio
    (``queue.get()`` serves the user lane first), it never waits behind it.
    """
    current = player.current
    return current is None or is_radio247_track(current)


def next_requested(player):
    """The song a user add starts right away (see :func:`should_start_now`).

    Single-track loop on a 24/7 playlist song would serve that song again instead of
    the request: interrupting it ends the loop.
    """
    if (
        is_radio247_track(player.current)
        and player.queue.mode == sonolink.QueueMode.LOOP
    ):
        player.queue.mode = sonolink.QueueMode.NORMAL
    return player.queue.get()


def is_autoplay_track(track):
    """True when ``track`` was sourced by sonolink autoplay (a recommendation).

    Reads the read-only ``Playable.autoplay`` flag sonolink stamps on every
    autoplay-discovered track (in ``AutoPlayHandler._apply_discovery`` and
    ``Queue.put_autoplay``), so the controller shows its recommendation notice
    only on autoplay-sourced tracks. A 24/7 playlist track rides the same lane
    (and so carries the same flag) but is the server's own pick, not a
    recommendation: it is excluded, which also keeps the anti-mix skip off it.
    Pure and None-safe.
    """
    if is_radio247_track(track):
        return False
    return bool(getattr(track, "autoplay", False))


def queued_track(event):
    """The Playable a track event is about, with its flags.

    ``event.track`` is REBUILT from the Lavalink payload, so it never carries the
    read-only autoplay flag; ``event.original`` is the Playable that was queued (None
    on a re-fire without a play() call: fall back). It is the LAST play()'s track, so
    only trust it when it is this very track.
    """
    track = event.track
    original = getattr(event, "original", None)
    if original is not None and getattr(original, "encoded", None) == getattr(
        track, "encoded", None
    ):
        return original
    return track


def _autoplay_on(player):
    """Whether sonolink's native autoplay is currently armed for this session."""
    return player.autoplay != sonolink.AutoPlayMode.DISABLED


def can_skip(player):
    """Whether a skip has somewhere to land, so it will not kill playback.

    sonolink's ``skip()`` STOPS the player before raising ``QueueEmpty`` when
    nothing can follow, so a bare "skip" on the last track silences the room and
    only then reports there was nothing to skip to. Callers use this pre-check
    to refuse the skip up front instead. A skip can land when:

    * the user lane holds tracks, or
    * the hidden autoplay lane holds pre-staged recommendations, or
    * the queue loops (``LOOP`` re-serves the current track, ``LOOP_ALL``
      restores from history), or
    * native autoplay is armed (the skip fetches a recommendation).

    Pure and total over the player/queue shapes the fakes mirror.
    """

    queue = player.queue
    if getattr(queue, "tracks", None):
        return True
    if getattr(queue, "autoplay_tracks", None):
        return True
    if getattr(queue, "mode", None) in (
        sonolink.QueueMode.LOOP,
        sonolink.QueueMode.LOOP_ALL,
    ):
        return True
    return _autoplay_on(player)


def can_go_previous(player):
    """Whether there is a genuinely previous track to step back to.

    The pure sibling of :func:`can_skip` for the Back control. sonolink's history
    holds the tracks played STRICTLY BEFORE the current one, newest at the right
    end: the current track is never in history - it is pushed there only when the
    NEXT track is popped (see sonolink ``Queue.pop`` / ``History._push``). So a
    non-empty history means exactly one thing - there is a previous track that
    ``Player.previous()`` will pop and replay. An empty history (the first track
    of a session, or a fresh cold-restore whose history has not rebuilt yet) means
    there is nothing sensible to go back to, so callers refuse up front instead of
    letting ``Player.previous()`` raise ``HistoryEmpty`` after it has already moved
    the current track to the queue front.

    ``bool(history)`` reads sonolink ``ReadableCollection.__bool__`` (``len > 0``),
    so a plain-list fake and the real ``History`` behave identically. Pure,
    None-safe, and total over the player/queue shapes the fakes mirror.
    """
    return bool(getattr(player.queue, "history", None))


async def resume_after_track_change(player: Player, was_paused: bool) -> None:
    """Resume a paused player right after a USER action started another track.

    sonolink's ``skip()`` and ``previous()`` both call ``play()`` internally with
    no explicit ``paused=`` argument, and ``play()`` then resends whatever
    ``player._paused`` already was (see sonolink's ``PlaybackHandler.play``:
    ``paused = paused if paused is not None else self._player._paused``). So a
    skip or a step-back taken while the player is paused lands the NEW track on
    Lavalink still paused - nothing plays.

    ``was_paused`` MUST be read by the caller BEFORE calling ``skip()`` /
    ``previous()`` - never re-derived from ``player.paused`` after the fact.
    sonolink 1.2.1's own ``TrackStartEvent`` handler resets ``player._paused`` to
    ``False`` the moment Lavalink's event for the new track arrives (see
    ``EventsHandler._dispatch_event``), and that event can land on the gateway
    and get processed BEFORE this coroutine resumes from the ``await skip()`` /
    ``await previous()`` call above it - both run on the same event loop, so
    whichever callback is scheduled first wins the race. Reading
    ``player.paused`` here, after the call, would then find it already False
    and wrongly conclude "nothing to resume", leaving Lavalink paused with the
    controller now showing "Playing" over silence - the exact bug this helper
    exists to close, reopened one await later. Capturing the flag up front
    removes the race entirely: it cannot be invalidated by an event the capture
    happened strictly before.

    This is the one owner-approved fix for the paused-carries-over bug: skip
    (the controller's Skip button, ``/skip``, a resolved vote, the dashboard's
    skip executor) and Back (the controller's Back button, ``/music previous``)
    all call this right after sonolink's own call returns a track, and it
    resumes IF ``was_paused`` is True - unconditionally calling ``player.resume()``
    even if ``player.paused`` now (already) reads False, since on 1.2.1 that
    live flag can no longer be trusted by this point and ``resume()`` is a
    harmless no-op-on-Lavalink's-side when the player is already playing (it
    only ever sends ``paused=False``). A no-op when ``was_paused`` is False, so
    nothing changes for a player that was already playing. Callers that invoke
    ``player.play()`` themselves go through :func:`start_now` instead, which is
    simpler and achieves the same thing in one request.

    Never raises: a disconnect race between the skip/previous above and the
    ``resume()`` here (the voice session tearing down mid-command) is logged
    and swallowed rather than failing a track change that already succeeded.

    After a resume actually happens, the guild's live controller (if any) is
    re-rendered once so it cannot keep showing "Paused" over a room that is, in
    fact, playing again - the next natural re-render (the 60 s idle tick, or
    the following track_start) would otherwise be the only thing to fix it.

    Deliberately NOT called from automatic transitions that are not a user
    action - a natural track end or an autoplay-filled queue keep whatever
    paused state the user chose (and in practice never run while paused, since
    sonolink only advances / autoplays a track that is actively playing).
    """
    if not was_paused:
        return
    try:
        await player.resume()
    except (AssertionError, sonolink.HTTPException) as exc:
        # AssertionError: sonolink's pause()/resume() assert the node still has
        # a resume session (``assert node._resume_session is not None``), which
        # is cleared on disconnect - the exact "voice session went away between
        # the skip and the resume" race this guard exists for.
        # sonolink.HTTPException: the REST PATCH to Lavalink can fail the same
        # way for the same reason once the session is gone.
        log.warning(
            "resume_after_track_change: resume() failed for guild %s after a "
            "track change (likely a disconnect race) - %s",
            playerinfo.guild_id_of(player),
            exc,
        )
        return
    controller = getattr(player, "controller", None)
    if controller is None:
        return
    try:
        await controller._rerender()
    except Exception:
        log.exception(
            "resume_after_track_change: controller re-render failed for guild %s",
            playerinfo.guild_id_of(player),
        )


def _set_autoplay(player, enabled):
    """Arm (ENABLED) or disarm (DISABLED) sonolink's native autoplay for a session.

    ENABLED pre-fills a hidden autoplay lane when the queue empties, so playback
    continues gaplessly with recommendations seeded by what the session has played.
    Our players keep history enabled (sonolink requires it for autoplay), so this
    setter never raises.
    """
    player.autoplay = (
        sonolink.AutoPlayMode.ENABLED if enabled else sonolink.AutoPlayMode.DISABLED
    )


def _track_looks_like_mix(track: typing.Any) -> bool:
    """True when ``track`` scores as an hour-long mix (None-safe field reads).

    The single-track adapter over :func:`vibes.looks_like_mix` used by the
    anti-mix auto-skip guard, mirroring the closure the genre ladder uses.
    """
    return vibes.looks_like_mix(
        getattr(track, "title", "") or "",
        getattr(track, "author", "") or "",
        getattr(track, "length", 0),
    )


def decide_anti_mix_skip(
    is_autoplay: bool,
    is_mix: bool,
    consecutive: int,
    *,
    cap: int = ANTI_MIX_SKIP_CAP,
) -> typing.Tuple[bool, int]:
    """Decide whether to auto-skip a suspected mix, and the new streak counter.

    Returns ``(should_skip, new_count)``. An autoplay-sourced track that looks
    like an hour-long mix is skipped while fewer than ``cap`` skips have happened
    back-to-back; each skip increments the streak. The moment a track is allowed
    to play - a real song, a user-queued track, or the ``cap`` being reached -
    the streak resets to 0, so at most ``cap`` mixes are ever skipped in a row.
    Pure, so the bound is unit-tested without a node.
    """
    if is_autoplay and is_mix and consecutive < cap:
        return True, consecutive + 1
    return False, 0


def decide_controller_action(
    *,
    dedupe: bool,
    has_live_controller: bool,
    displayed_id: typing.Optional[str],
    incoming_id: typing.Optional[str],
    age_seconds: typing.Optional[float],
    refire_window: float = CONTROLLER_REFIRE_WINDOW,
) -> str:
    """Decide how a controller (re)post should update the live now-playing panel.

    Returns one of:

    * ``"repost"`` - delete any previous controller and send a fresh message at
      the bottom of the channel. Used for user-driven reposts (``/play`` with no
      query, ``/nowplaying``), when there is no live controller to touch, and for
      a /loop track re-fire (the SAME track starting again long after its panel
      went up, which should come back to the channel bottom).
    * ``"keep"`` - a reconnect re-fire of the track the panel ALREADY displays,
      within ``refire_window`` seconds of the post: keep the message untouched so
      it never flickers.
    * ``"rerender"`` - a GENUINE change to a different track: edit the existing
      panel in place so it reflects the new track without churning the channel.

    The keep/rerender split turns on ``displayed_id`` - the identifier of the
    track the controller's message currently RENDERS - NOT the player's live
    ``current``. During a natural queue advance sonolink sets ``player.current``
    to the new track BEFORE that track's track_start reaches this cog, so
    comparing the incoming track against ``current`` always matched and wrongly
    KEPT the stale panel on every real track change (the live-reported bug).
    Comparing against what the panel actually rendered is what lets a real change
    update. Pure, so the classification is unit-tested without a node.
    """
    if not dedupe or not has_live_controller:
        return "repost"
    if displayed_id is not None and displayed_id == incoming_id:
        if age_seconds is not None and age_seconds < refire_window:
            return "keep"
        return "repost"
    return "rerender"


async def refresh_progress_bars(
    controllers: typing.Sequence[typing.Any],
    *,
    concurrency: int = PROGRESS_REFRESH_CONCURRENCY,
) -> int:
    """Advance a batch of now-playing progress bars; returns how many edits went out.

    Each controller decides for itself whether anything moved (an unchanged bar
    posts no edit at all), so this only owns the fan-out policy:

    * bounded-concurrent, like the startup restore - the edits are HTTP calls, and
      awaiting them in series made the 60s idle tick grow linearly with the number
      of active players, so a large fleet could spend its whole period editing;
    * isolated per controller - one guild's failed edit is logged and dropped, it
      can never sink the batch nor cost the other guilds their idle disconnect.

    Free when the batch is empty, so a bot with no playing player pays nothing.

    Batch membership is the caller's call and is deliberately NOT locked: when a
    voice reconnect rebinds a guild's controller between the moment the batch was
    collected and the moment these edits go out, that panel can take one redundant
    progress edit. Accepted rather than serialised - it is rare, it costs a single
    HTTP call, and the bar drawn is correct either way.
    """
    if not controllers:
        return 0

    semaphore = asyncio.Semaphore(max(concurrency, 1))

    async def _guarded(controller: typing.Any) -> bool:
        async with semaphore:
            try:
                return bool(await controller.refresh_progress())
            except Exception:
                log.exception("Failed to refresh a controller progress bar")
                return False

    results = await asyncio.gather(*(_guarded(c) for c in controllers))
    return sum(1 for edited in results if edited)


def radio_seen_ids(
    played_ids: typing.Iterable[str],
    queued_ids: typing.Iterable[typing.Optional[str]],
    current_id: typing.Optional[str],
) -> typing.Set[str]:
    """Identifiers a radio refill must exclude, as a set.

    A refill appends to the user lane, so it must skip everything already played
    this session (so a station never loops), everything still queued (so it never
    double-queues), and the current track. Falsy identifiers are dropped. Pure.
    """
    seen: typing.Set[str] = {i for i in played_ids if i}
    seen.update(i for i in queued_ids if i)
    if current_id:
        seen.add(current_id)
    return seen


def queued_track_count(queue: typing.Any) -> int:
    """Count the tracks waiting in BOTH lanes of a sonolink queue.

    Sums the user lane (``tracks``) and the hidden autoplay lane
    (``autoplay_tracks``). The CURRENT track belongs to neither lane, so it is
    never counted - clearing the queue leaves it playing. None-safe over both
    fields, so it is total over the queue shapes the fakes mirror. Pure.
    """
    tracks = getattr(queue, "tracks", None) or ()
    autoplay = getattr(queue, "autoplay_tracks", None) or ()
    return len(tracks) + len(autoplay)


def queue_room_left(queue: typing.Any) -> int:
    """How many more tracks fit under :data:`MAX_QUEUE_TRACKS`. Never negative.

    Reads the SAME two lanes :func:`queued_track_count` counts, so the cap covers
    the hidden autoplay lane too and cannot be walked around by a path that fills
    it. Clamped at 0 so a queue that somehow sits over the cap (an old snapshot,
    a cap lowered between versions) reads as "no room" instead of a negative
    slice. Pure, in-memory, no await.

    Cheap but not allocation-free: sonolink's ``tracks`` / ``autoplay_tracks`` are
    COPYING properties, so each call builds two lists of up to
    :data:`MAX_QUEUE_TRACKS` pointers. Bounded and fine on the enqueue seams that
    call it once per add; do not put it in a per-tick loop.
    """
    return max(0, MAX_QUEUE_TRACKS - queued_track_count(queue))


def fit_queue_additions(
    queue: typing.Any, tracks: typing.Iterable[typing.Any]
) -> typing.Tuple[typing.List[typing.Any], int]:
    """Split ``tracks`` into ``(accepted, dropped)`` against the queue cap.

    The one seam every BULK enqueue goes through: it takes as many tracks as fit
    and reports how many were cut, so the caller can queue the head and say so
    honestly rather than silently swallowing the tail. Materialises the iterable
    once (callers pass generators and playlist track lists alike). Pure.
    """
    candidates = list(tracks)
    accepted = candidates[: queue_room_left(queue)]
    return accepted, len(candidates) - len(accepted)


def own_track(track: typing.Any) -> typing.Any:
    """A private copy of ``track`` with its own ``extras``, safe to tag.

    sonolink hands the SAME ``Playable`` objects to every caller that loads the
    same thing (a search result's ``tracks`` list, a history entry), so tagging
    the original in place would rewrite the requester of every queue that holds
    it, in this guild or another. Every seam that sets ``requester``/``radio``
    tags the copy instead. Shallow on purpose: the immutable track data, client
    and playlist are shared; only the mutable ``extras`` namespace is new.
    """
    clone = copy.copy(track)
    clone.extras = types.SimpleNamespace(**vars(track.extras))
    return clone


def slow_down() -> str:
    return _("Slow down a little, then try again in a few seconds.")


def may_start(cog: typing.Any, player: typing.Any) -> bool:
    """Whether a member may start another song now: skip, back or a jump in the queue.

    A passed vote and the website do not count.
    """
    return cog.quotas.start_guild.hit(playerinfo.guild_id_of(player))


def queue_full_message() -> str:
    """The refusal a SINGLE add gets when the queue already sits at the cap."""
    return _("The queue is full ({cap} tracks). Skip or clear a few first.").format(
        cap=MAX_QUEUE_TRACKS
    )


def queue_full_suffix(dropped: int) -> str:
    """Tail a BULK add appends when the cap cut it short ("" when nothing was cut).

    Deliberately the same shape as the "could not be loaded" skip line the
    playlist and favourites paths already append, so one message can carry both
    facts ("Queued 40 tracks. 3 were skipped ... 12 were not added ...") without
    inventing a second grammar for the same kind of bad news.
    """
    if dropped <= 0:
        return ""
    return ngettext(
        " {dropped} track was not added - the queue is full at {cap}.",
        " {dropped} tracks were not added - the queue is full at {cap}.",
        dropped,
    ).format(dropped=dropped, cap=MAX_QUEUE_TRACKS)


def purge_queue_lanes(queue: typing.Any) -> None:
    """Clear BOTH the user lane and the hidden autoplay lane of a sonolink queue.

    ``Queue.clear()`` empties only the user lane; a radio zap must also drop the
    staged autoplay picks so the new station starts from a clean queue. The
    autoplay lane exposes no public clear, so its deque is emptied directly
    (verified against the installed sonolink ``Queue`` source, which stores it as
    ``_autoplay_items``).
    """
    queue.clear()
    queue._autoplay_items.clear()


def radio247_lane_count(queue: typing.Any) -> int:
    """How many 24/7 playlist tracks wait in the autoplay lane. Pure."""
    lane = getattr(queue, "autoplay_tracks", None) or ()
    return sum(1 for track in lane if is_radio247_track(track))


def drop_staged_autoplay(queue: typing.Any, *, keep_radio247: bool) -> None:
    """Drop staged picks from the autoplay lane, in place, with no await.

    ``keep_radio247=True`` (a refill) removes native autoplay recommendations
    staged behind the 24/7 playlist, which would otherwise play before its
    next batch; False (a config change) removes the old playlist's tracks.
    Same private deque :func:`purge_queue_lanes` reaches for.
    """
    items = queue._autoplay_items
    kept = [track for track in items if is_radio247_track(track) == keep_radio247]
    items.clear()
    items.extend(kept)


# How many upcoming tracks the queue view lists per page.
QUEUE_PAGE_SIZE = 10


def queue_page(
    total: int, page: int, per_page: int = QUEUE_PAGE_SIZE
) -> typing.Tuple[int, int, int, int]:
    """Resolve the paginated slice of ``total`` queued tracks for ``page``.

    Returns ``(clamped_page, total_pages, start, end)`` where ``[start:end]``
    slices the upcoming-tracks list for the requested page. ``page`` is
    0-indexed and clamped into ``[0, total_pages - 1]`` so a queue that shrank
    under the viewer never lands on a blank page; ``total_pages`` is at least 1
    even for an empty queue. Pure - the queue view's paging math lives here so it
    can be tested without any discord objects.
    """
    safe_total = max(total, 0)
    total_pages = max(1, (safe_total + per_page - 1) // per_page)
    clamped = max(0, min(page, total_pages - 1))
    start = clamped * per_page
    end = min(start + per_page, safe_total)
    return clamped, total_pages, start, end


async def refresh_panel(player: typing.Any, **options: typing.Any) -> None:
    """Draw the live panel again: its song, its queue or its last action changed."""
    controller = getattr(player, "controller", None)
    if controller is None:
        return
    try:
        await controller._rerender(**options)
    except Exception:
        # The action itself worked: a panel that cannot be drawn must not say otherwise.
        log.exception("Failed to refresh the now-playing panel")


def brief_if_shown(player: typing.Any, channel: typing.Any) -> typing.Dict[str, float]:
    """``ctx.send`` options for "added to the queue": it goes away under a panel.

    The panel in this channel says who added what, and each answer left below pushes
    it further up. A song about to start brings its panel here too. Without one the
    answer stays: nothing else would tell.
    """
    if should_start_now(player):
        missing = channel_access.missing_permissions(channel, channel.guild.me)
        return {} if missing else {"delete_after": ADDED_SECONDS}
    message = getattr(getattr(player, "controller", None), "message", None)
    if message is None or message.channel.id != channel.id:
        return {}
    return {"delete_after": ADDED_SECONDS}


async def start_now(player: typing.Any, track: typing.Any) -> None:
    """Play ``track``, out of a pause if there was one.

    Owner decision: what a user starts must never inherit a stale paused flag.
    sonolink clears that flag once Lavalink has answered, and the start of the song
    can draw the panel before: it is drawn again, or it would keep saying "Paused".
    """
    was_paused = getattr(player, "paused", False)
    await player.play(track, paused=False)
    if was_paused:
        # The start may still be on its way, and has to find a song it can replace.
        await refresh_panel(player, keep_rendered_id=True)


def can_move_on(player: typing.Any) -> bool:
    """:func:`can_skip`, leaving the loop of one song: skipping it means moving on."""
    queue = player.queue
    return bool(
        getattr(queue, "tracks", None)
        or getattr(queue, "autoplay_tracks", None)
        or queue.mode is sonolink.QueueMode.LOOP_ALL
        or _autoplay_on(player)
    )


def ready_to_skip(player: typing.Any) -> bool:
    """:func:`can_move_on`, and the loop of one song is off when it can.

    With nothing after that song the loop stays as it was, and so does the music.
    """
    if not can_move_on(player):
        return False
    if player.queue.mode is sonolink.QueueMode.LOOP:
        player.queue.mode = sonolink.QueueMode.NORMAL
    return True


async def add_song(
    cog: typing.Any, player: typing.Any, track: typing.Any, actor: typing.Any
) -> fairqueue.Placed:
    """Queue one song for ``actor``, started at once when nothing plays.

    The one add behind the panel's form and the player page.
    """
    placed = await cog._put_requested(player, [track], actor)
    if placed.accepted:
        # An explicit add turns a radio session into a normal one.
        player.radio_genre = None
        if should_start_now(player):
            await start_now(player, next_requested(player))
        await cog._snapshot(player)
    return placed


async def start_left_over(player: typing.Any) -> typing.Optional[typing.Any]:
    """Start the song somebody added while Autoplay was looking for one in vain.

    sonolink reads the queue before that search and never after: the song would wait
    in silence until the next add.
    """
    if player.current is not None or not player.queue.tracks:
        return None
    track = player.queue.get()
    try:
        await start_now(player, track)
    except Exception:
        log.exception("Could not start the song added while Autoplay was looking")
        if player.current is track:
            # Waiting again, for the next add to start it: as ``current`` it would look
            # like it plays, and every song after it would wait.
            player.queue.current_track = None
            player.queue.put_at(0, track)
        return None
    return track


async def play_queued(
    cog: typing.Any,
    player: typing.Any,
    index: int,
    expected: typing.Any,
    actor: typing.Any,
) -> typing.Optional[typing.Any]:
    """Play the queued track at ``index`` right now; None when the click went stale.

    The one jump behind the queue view and the panel's picker.
    """
    candidate = queued_track_at(player.queue, index, expected)
    if candidate is None:
        return None
    # Peek before mutating, exactly as Music._play_previous does: pop_at would
    # already have promoted the entry to current_track and pushed the outgoing
    # track to history by the time play() choked on a dead entry, leaving the
    # room's state wrong. Unreachable today (_snapshot filters encoded-less tracks
    # out and decode_track never yields one), kept so a future track source cannot
    # corrupt the queue behind this click.
    if not getattr(candidate, "encoded", None):
        raise ValueError("queued track has no encoded payload")
    # pop_at is sonolink's jump primitive: it removes the entry AND sets it as the
    # current track (pushing the outgoing one to history), so the direct play()
    # below is exactly the seam Music._play_previous uses - Lavalink ends the
    # outgoing track with REPLACED, whose can_start_next is False, so nothing
    # auto-advances and autoplay never fires behind us.
    chosen = player.queue.pop_at(index)
    with actions.noting(player, actor, "jump", title=chosen.title):
        await start_now(player, chosen)
    # The queue AND the current track changed: persist before the UI, the same
    # order _play_previous keeps.
    await cog._snapshot(player)
    return chosen


def queued_track_at(
    queue: typing.Any,
    index: int,
    expected: typing.Any = None,
) -> typing.Optional[typing.Any]:
    """Resolve the upcoming track at ``index``, or None when the click went stale.

    The queue browser renders absolute queue indexes into a select, and minutes
    can pass before someone picks one: the queue may have advanced, been
    shuffled, cleared or purged in between. This is the single re-check every
    per-track action runs at ACTION time, so a stale index can never raise
    IndexError - it returns None and the caller answers "that track is no longer
    in the queue".

    ``expected`` is the track object the surface was rendered from. When given,
    the slot must still hold an equal track (sonolink's ``Playable.__eq__``
    compares the ``encoded`` blob), otherwise the queue shifted under the viewer
    and the index now addresses a DIFFERENT song - refusing beats silently acting
    on the wrong one. Two byte-identical copies of the same song compare equal, so
    a duplicate at that slot is accepted: it is the very track the member picked.

    Reads only the user lane (``queue.tracks``), the lane the browser lists; the
    hidden autoplay lane is never addressable from the view. Pure - no mutation.
    """
    tracks = getattr(queue, "tracks", None) or ()
    if not isinstance(index, int) or isinstance(index, bool):
        return None
    if index < 0 or index >= len(tracks):
        return None
    track = tracks[index]
    if expected is not None and track != expected:
        return None
    return track


def remove_queue_index(
    queue: typing.Any,
    index: int,
    expected: typing.Any = None,
) -> typing.Optional[typing.Any]:
    """Drop the upcoming track at ``index`` from the user lane, index-faithfully.

    Returns the removed track, or None when :func:`queued_track_at` says the
    index (or the track that sat there) is gone - the stale-click path, which
    never mutates anything.

    Why not ``Queue.remove_wait(track, remove_all=False)``: sonolink compares
    tracks by their ``encoded`` blob (``models/track.py::Playable.__eq__``) and
    ``BaseQueue.remove`` walks the lane dropping the FIRST equal item, so with the
    same song queued twice, a click on the SECOND copy would delete the first.
    That is not cosmetic - removing index 2 instead of index 5 out of
    ``[A, B, X, C, D, X]`` leaves ``[A, B, C, D, X]`` instead of
    ``[A, B, X, C, D]``, a different playback order. ``Queue.pop_at`` IS
    index-faithful but also PROMOTES the popped track to ``current_track`` (it is
    the jump primitive), so it cannot serve a removal either. ``Queue.remove_at``
    (sonolink >= 1.3.0) is the index-faithful delete: no promotion to
    ``current_track``, no history push.

    ``queue.tracks`` is ``list(queue._items)``, so the index read and the delete
    address the same slot, and nothing is awaited between them.
    """
    if queued_track_at(queue, index, expected) is None:
        return None
    return queue.remove_at(index)


def history_entries(queue: typing.Any) -> typing.List[typing.Any]:
    """Return a player's played tracks, MOST RECENT FIRST.

    sonolink appends to ``queue.history``, so its natural order is oldest-first;
    a "what did we just play" surface reads the other way round. The lane is
    already hard-bounded at :data:`cogs.music.player.HISTORY_MAX_ITEMS`, so this
    copy is bounded too. None-safe over a queue with no history lane at all (the
    stub-sonolink dev box), returning an empty list rather than raising. Pure.

    The CURRENT track is never in this lane - sonolink pushes a track to history
    only when it is replaced - so the history card never lists what is playing.
    """
    history = getattr(queue, "history", None)
    if not history:
        return []
    return list(reversed(list(history)))


def history_entry_at(
    entries: typing.Sequence[typing.Any],
    index: int,
    expected: typing.Any = None,
) -> typing.Optional[typing.Any]:
    """Resolve the history entry at ``index``, or None when the click went stale.

    The sibling of :func:`queued_track_at` for the history card, and stale for
    the same reason: the lane keeps moving while a rendered page sits on screen
    (every finished track appends, and a full lane drops its oldest), so the
    index a member picked minutes ago may now address a DIFFERENT song. Takes the
    already-reversed :func:`history_entries` list rather than the queue, so the
    index the select rendered and the index re-checked here are the same
    most-recent-first index.

    ``expected`` is the track the option was rendered from; the slot must still
    hold an equal track (sonolink's ``Playable.__eq__`` compares the ``encoded``
    blob). Two byte-identical copies of the same song compare equal, which is
    correct here: replaying a song puts a second equal entry in the lane, and
    either one re-queues exactly the song the member picked. Pure - no mutation.
    """
    if not isinstance(index, int) or isinstance(index, bool):
        return None
    if index < 0 or index >= len(entries):
        return None
    entry = entries[index]
    if expected is not None and entry != expected:
        return None
    return entry


def plan_favourite_resolution(
    rows: typing.Sequence[typing.Any],
    cap: int = FAVOURITE_SEARCH_CAP,
) -> typing.Tuple[
    typing.List[typing.Any], typing.List[typing.Any], int
]:
    """Split stored favourites into ``(decodable, searchable, deferred)``.

    The whole point of the ``encoded`` column: a favourite that carries its blob
    is rebuilt by ONE bulk ``decode_tracks`` call for the entire list, exactly as
    the cold restore and the shared server playlists do. Only LEGACY rows (saved
    before the column existed, or saved from a track that had no blob) need a
    network search each, so only those are capped - at ``cap`` per invocation,
    with the rest reported as deferred rather than silently dropped.

    A row with no ``uri`` either is unplayable by both paths and is dropped here
    (it counts as deferred nothing - it is simply not resolvable and shows up in
    the "could not be loaded" tally downstream).

    Order is preserved inside each bucket, so the caller can re-thread the
    resolved tracks back into the stored (newest-first) order. Pure.
    """
    decodable: typing.List[typing.Any] = []
    searchable: typing.List[typing.Any] = []
    for row in rows:
        if row["encoded"]:
            decodable.append(row)
        elif row["uri"]:
            searchable.append(row)
    safe_cap = max(cap, 0)
    deferred = max(len(searchable) - safe_cap, 0)
    return decodable, searchable[:safe_cap], deferred


def pair_decoded_favourites(
    rows: typing.Sequence[typing.Any],
    decoded: typing.Optional[typing.Sequence[typing.Any]],
) -> typing.Tuple[typing.List[typing.Tuple[typing.Any, typing.Any]], int]:
    """Zip decoded tracks back onto the rows they came from; count the failures.

    ``decode_tracks`` answers positionally, and may return ``None`` entries (a
    blob Lavalink can no longer decode) or a SHORT list (a truncated / failed
    batch); both are failures, so the skipped count is derived from the rows, not
    from the answer's length. The pairing is what
    :func:`cogs.music.playlists_shared.account_decoded` cannot give - the shared
    playlists only need a tally, whereas a favourites load must know WHICH row
    produced which track to keep the list's order. Pure.
    """
    pairs = [
        (row, track)
        for row, track in zip(rows, decoded or ())
        if track is not None
    ]
    return pairs, max(len(rows) - len(pairs), 0)


def classify_favourites(
    rows: typing.Sequence[typing.Any], max_favourites: int
) -> ArchivalResult:
    """Classify favourite rows (from :meth:`Music._fetch_favourites`) against a cap.

    Pure and synchronous - no second query (M4c,
    .claude/plans/monetisation/4-plan-retenu.md). Keyed by ``identifier`` (the
    natural key every play/remove lookup already uses - the same shape
    :func:`cogs.music.playlists_shared.ServerPlaylistMixin._guild_playlist_archival`
    uses for ``name_norm``), ordered oldest ``added_at`` first, ties broken by
    ``identifier``. No ``kept`` flag is set on any row today (that admin choice
    is a FUTURE lot per the plan); every row classifies purely by creation
    order.
    """
    resources = [
        {"id": row["identifier"], "created_at": row["added_at"]} for row in rows
    ]
    return classify_archival(resources, max_favourites)


def joinable_voice_channels(
    guild: discord.Guild,
    member: discord.Member,
    *,
    limit: int = 5,
) -> typing.List[discord.VoiceChannel]:
    """Return up to ``limit`` of ``guild``'s voice channels ``member`` may join.

    Honours each channel's permissions and user limit so the join card never
    lists a room the member cannot actually enter, nor one the bot could not
    follow them into (they take a place first). Ordered by channel position
    (``guild.voice_channels`` is already position-sorted).
    """
    channels: typing.List[discord.VoiceChannel] = []
    for channel in guild.voice_channels:
        if (
            music_health.join_refusal(channel, member) is None
            and join_refusal(channel, ahead=1) is None
        ):
            channels.append(channel)
            if len(channels) >= limit:
                break
    return channels


def _bot_can_join(guild: typing.Any, channel: typing.Any) -> bool:
    """Whether the bot itself may enter ``channel`` (view + connect).

    For 24/7 (M4b): a voice join goes over the gateway and never comes back
    "forbidden" - a missing permission only surfaces as a connect timeout - so
    the refusal has to be read off the permissions before trying. When the bot's
    own member or the permissions cannot be read, answers True and lets the
    connect itself decide (never a false "no permission" auto-off).
    """
    me = getattr(guild, "me", None)
    if me is None:
        return True
    try:
        perms = channel.permissions_for(me)
    except Exception:
        return True
    return bool(perms.view_channel and perms.connect)


def station_select_options(
    current_key: typing.Optional[str],
) -> typing.List[discord.SelectOption]:
    """Build the station select's options, marking ``current_key`` as default.

    One option per catalog genre; exactly the current station is preselected so
    the picker opens showing where the session already is. Extracted so the
    "current genre is marked" invariant is unit-tested without a live view.
    """
    return [
        discord.SelectOption(
            label=genre.label,
            value=genre.key,
            description=_(genre.description),
            emoji=genre.emoji,
            default=(genre.key == current_key),
        )
        for genre in vibes.GENRE_CATALOG
    ]


def effect_select_options(
    current_key: typing.Optional[str],
) -> typing.List[discord.SelectOption]:
    """Build the effect picker's options, marking ``current_key`` as default.

    One option per preset in catalog order; the active preset (or Off when none
    is set) is preselected so the ephemeral picker opens on the current state.
    Extracted so the "current effect is marked" invariant is unit-tested without
    a live view. Descriptions are translated here (in-task); labels are proper
    names shown verbatim.
    """
    active = current_key or effects.OFF_KEY
    return [
        discord.SelectOption(
            label=preset.label,
            value=preset.key,
            description=_(preset.description),
            emoji=preset.emoji,
            default=(preset.key == active),
        )
        for preset in effects.PRESET_CATALOG
    ]


def is_in_player_voice(player: typing.Any, actor: typing.Any) -> bool:
    """True when ``actor`` is a member sitting in ``player``'s voice channel RIGHT NOW.

    THE single "are you in the room?" predicate. It was written out by hand in
    three places (``_require_player``, the view gate ``views._ensure_in_voice``,
    and - by omission - the paths that forgot it entirely, which is how a member
    outside the channel could push tracks into it and drag the controller
    around). One pure function instead, so a caller that needs the answer WITHOUT
    a refusal message (:meth:`Music._may_rebind_home`) shares the rule rather
    than growing a fourth copy of it.

    A player with no channel is not a room anyone is in, and an actor with no
    voice state cannot be in one - both are False. The voice state is read by
    duck typing rather than by ``isinstance(actor, discord.Member)``, which is
    what the hand-written copies did: only a Member HAS a ``voice`` attribute, so
    a ``discord.User`` (or any other stray actor) still answers False through the
    ``getattr`` - the same verdict, without making the rule untestable outside a
    live gateway.
    """
    channel = getattr(player, "channel", None)
    if channel is None:
        return False
    voice = getattr(actor, "voice", None)
    return voice is not None and getattr(voice, "channel", None) == channel


def is_bot_channel_move(
    is_own: bool,
    before_channel_id: typing.Optional[int],
    after_channel_id: typing.Optional[int],
) -> bool:
    """True when this voice-state change is OUR bot moving between two channels.

    A move has a real channel on BOTH sides and they differ - a mod dragging the
    bot from one room to another. A fresh connect (None -> B) and a disconnect /
    kick (B -> None) are NOT moves (sonolink's ``connect`` and the disconnect /
    cleanup paths own those, and the empty-channel auto-leave handles a leave), so
    both are excluded. Pure so the voice-state listener's bot-move branch is unit
    tested without a gateway. See :meth:`Player.on_voice_state_update` for the
    protocol-level channel sync this pairs with.
    """
    return (
        is_own
        and before_channel_id is not None
        and after_channel_id is not None
        and before_channel_id != after_channel_id
    )


def _queue_to_save(queue):
    """What a restart puts back after the current song.

    Under "loop all" the songs already played come round again, so they follow the
    upcoming ones (the 24/7 playlist refills itself)."""
    tracks = list(queue.tracks)
    if queue.mode == sonolink.QueueMode.LOOP_ALL:
        tracks += [t for t in queue.history or () if not is_radio247_track(t)]
    return [t.encoded for t in tracks if getattr(t, "encoded", None)][:MAX_QUEUE_TRACKS]


def _had_ended(row, current, now):
    """Whether a saved session was over: its last song done and nothing to follow."""
    length = getattr(current, "length", None)
    if (
        row["paused"]
        or row["queue"]
        or row["loop_mode"]
        or row.get("autoplay", True)
        or row.get("radio_genre")
        or not length
        or getattr(current, "is_stream", False)
    ):
        return False
    position = music_state.extrapolate_position(
        row["position_ms"], row["updated_at"], now, paused=False, length_ms=length
    )
    return position >= length


class Music(RequestPanelMixin, ServerPlaylistMixin, PlaylistSyncMixin, commands.Cog):
    """Music playback commands powered by sonolink (Lavalink v4)."""

    # True once the startup restore (and its 24/7 bare joins) has finished: the
    # 24/7 playlist engine stays off until then, so it never races a restore
    # for the same player. A class default so a bare instance reads False.
    _restore_done = False

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # Guards the one-shot startup restore (on_ready can fire repeatedly).
        self._restored = False
        self._restore_done = False
        # One live controller per guild, tracked at cog level so concurrent
        # posters (explicit restore post, track_start, reconnect re-fires) can
        # never leave two controllers standing - even across different Player
        # object instances. The lock serialises delete+post per guild.
        self._controllers: typing.Dict[int, MusicController] = {}
        # NEVER evicted, deliberately: _clear used to pop a guild's lock, which
        # could destroy the very object a _send_controller was holding - the next
        # poster then created a FRESH lock, took it uncontended and posted a
        # second controller, exactly what this map exists to prevent. One
        # uncontended asyncio.Lock per guild that has ever played is a few dozen
        # bytes, binds no event loop until it is awaited, and is the same
        # unbounded-by-design trade the sibling per-guild lock maps take
        # (cogs/system/dashboard_music_actions.py _MUSIC_LOCKS,
        # cogs/system/dashboard_actions.py _AUTOROOM_LOCKS).
        self._controller_locks: typing.Dict[int, asyncio.Lock] = {}
        # The last caller to ask for a panel, per guild.
        self._controller_turns: typing.Dict[int, object] = {}
        # Bounded, in-memory map of open "join a voice channel" cards awaiting the
        # invoker to join voice, so on_voice_state_update can swap each into the
        # vibe card exactly once. Lost on restart by design (the orphan card just
        # stays as it is).
        self._pending_watches = vibes.PendingVoiceWatches()
        # Strong refs to in-flight radio-refill tasks so they are not garbage
        # collected mid-await; each removes itself on completion.
        self._refill_tasks: typing.Set[asyncio.Task] = set()
        # The same for the songs starting because their member joined voice.
        self._kept_song_tasks: typing.Set[asyncio.Task] = set()
        # The chantier's shared quota registry (effects rate limit + the process-
        # wide filtered-players ceiling; lyrics/vote-skip lots read it too). One
        # instance per cog so its counters and bounded maps live for the process.
        self.quotas = QuotaRegistry()
        self.open_links = links.OpenLinks()
        # Live synced-lyrics sessions (lot P5), one per guild, bounded by the
        # process-wide synced_lyrics ceiling. Lives on the cog so its loops and
        # its bounded map span the process; torn down in cog_unload.
        self.lyrics_sessions = lyrics.LyricsSessions(self.quotas.synced_lyrics)
        # Live democratic skip votes (lot P6), at most one per guild. In-memory
        # and self-limiting (a 30s vote, self-detaching on pass / expiry / track
        # change / teardown), so it needs no quota slot; cleaned via _clear.
        self.skip_votes = voteskip.SkipVotes()
        # Burst accounting for track-failure announcements. A queue of tracks all
        # failing on the same cause used to post one message per track and earn
        # the bot a Discord 429 (see cogs/music/failures.py); this coalesces the
        # burst into a leading message plus one summary. Empty at rest - an entry
        # exists only while a guild has a burst open - so it lives for the process
        # like its siblings above, and is torn down in cog_unload.
        self.track_failures = failures.TrackFailureBursts()
        # Monotonic timestamp of the last quota-stats heartbeat log (see _idle_check).
        self._last_quota_log = time.monotonic()
        # 24/7 music (Yasuho+ M4b): the stored setting + live suspension cache
        # (cogs/music/always_on.py). Lives on the cog for the process, loaded
        # once (see _before_idle_check and _maybe_restore).
        self.always_on = always_on.AlwaysOnStore()
        # Guards the reconnect-rejoin pass (see _rejoin_247_after_reconnect)
        # against overlapping itself on a rapid run of node_ready events.
        self._reconnect_rejoin_running = False
        # Set when a node_ready lands mid-pass: run one more pass after it.
        self._reconnect_rejoin_again = False
        self._idle_check.start()

    async def cog_load(self) -> None:
        # A ?reload lands on a READY bot whose startup restore already ran in
        # the old instance and will not run again: open the 24/7 playlist gate
        # now instead of leaving it shut until the next restart.
        self._restore_done = self.bot.is_ready()
        self.bot.add_dynamic_items(RequestButton)
        # Its emojis may take a moment: the panels are plain until then.
        self._bar_task = asyncio.create_task(bar.load(self.bot))
        # A reload while the bot is up: the sweep timer may have fired into the
        # unloaded cog, so re-arm it (idempotent; on_ready covers a fresh start).
        if self.bot.is_ready():
            await self._ensure_sync_timer()

    def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(RequestButton)
        self._idle_check.cancel()
        self._bar_task.cancel()
        self.lyrics_sessions.shutdown()
        self.track_failures.shutdown()
        for task in list(self._kept_song_tasks):
            task.cancel()

    def _client(self) -> typing.Optional[sonolink.Client]:
        return getattr(self.bot, "sl_client", None)

    def _nodes_available(self) -> bool:
        client = self._client()
        return bool(client and client.nodes)

    def _nodes_connected(self) -> bool:
        """True when at least one node is actually CONNECTED, not just registered.

        The restore path must use this, not _nodes_available: a node exists in
        client.nodes as soon as create_node() runs, well before its websocket is
        up, and consuming the one-shot restore flag at that point would make
        every decode/play fail and silently kill the restore forever.
        """
        client = self._client()
        return bool(
            client
            and any(getattr(n, "is_connected", False) for n in client.nodes)
        )

    async def _require_player(self, ctx, *, in_channel=True, control=False):
        """Return the connected player, or None after telling the user why not.

        With ``in_channel`` (the default, for control actions like skip/stop/
        volume/disconnect) the invoker must be in the bot's voice channel, so a
        bystander cannot drive playback from anywhere - the controller buttons
        already enforce this, and this makes the commands match. Read-only
        callers (queue) pass ``in_channel=False``.

        ``control`` adds the DJ/mod gate on top of same-voice for the DJ-locked
        mirror commands (pause/resume/volume/loop/shuffle/disconnect/stop/previous/
        seek/clearqueue/filter): only the session DJ or a Manage-Server member may
        drive them, and a session with no DJ opens the gate to the room unless 24/7
        is on and the server set a DJ role. Gated identically to the controller
        buttons (:meth:`_can_control`) so typing the command can never bypass the
        button gate. The refusal is ephemeral.
        """
        player = ctx.voice_client
        if not isinstance(player, sonolink.Player):
            await ctx.send(_("Nothing is playing right now. Start something with `/play`."))
            return None
        if in_channel and not is_in_player_voice(player, ctx.author):
            await ctx.send(_("You must be in my voice channel to do that."))
            return None
        if in_channel and blocks.is_blocked(player, ctx.author):
            await ctx.send(blocks.refusal(), ephemeral=True)
            return None
        if control and not await self._can_control(player, ctx.author):
            await self._refuse_control(ctx, player)
            return None
        return player

    async def _refuse_control(self, ctx, player) -> None:
        """Name the DJ without a ping: a typed command answers in public."""
        await ctx.send(
            control_refusal(player),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _require_dj(self, ctx):
        """:meth:`_require_player` for the DJ and the music managers only.

        Never open to the whole room, even in a session without a DJ.
        """
        player = await self._require_player(ctx)
        if player is None or await self._skip_exempt(player, ctx.author):
            return player
        await self._refuse_control(ctx, player)
        return None

    async def _turn_away(self, ctx) -> bool:
        """Refuse a blocked member before a public defer, which would show them up."""
        if not blocks.is_blocked(ctx.voice_client, ctx.author):
            return False
        await ctx.send(blocks.refusal(), ephemeral=True)
        return True

    async def _may_rebind_home(self, player: Player, actor: typing.Any) -> bool:
        """Whether ``actor`` may MOVE a live session's output channel. Silent.

        Exactly the ``_require_player(ctx, control=True)`` rule - in my voice
        channel (:func:`is_in_player_voice`) AND past the DJ/mod gate
        (:meth:`_can_control`) - but it ANSWERS instead of refusing, because the
        callers still owe the invoker a reply. Rebinding ``player.home`` decides
        where a live session speaks for the rest of its life, which makes it an
        act of driving the room, not a read.
        """
        return (
            is_in_player_voice(player, actor)
            and not blocks.is_blocked(player, actor)
            and await self._can_control(player, actor)
        )

    async def _claim_home(self, player: Player, channel: typing.Any) -> bool:
        """:func:`player.claim_home`, bringing a controller already up along.

        A 24/7 session posts its controller in its default channel; a track change
        only edits it in place, so without this it would stay there.

        A member now uses a session the bot may have restored by itself, so a
        Stage notice that was only logged is due (stage.py).
        """
        previous = player.home
        claimed = claim_home(player, channel)
        await player.stage.member_started()
        if not claimed:
            return False
        if previous is not None and previous != channel:
            await self._send_controller(player)
        return True

    async def _guard_query(self, ctx, query: str) -> bool:
        """Refuse a URL that would aim Lavalink at our own infrastructure.

        Lavalink's HTTP source manager is ON, so a raw ``http(s)://`` query is
        fetched BY THE BOT'S HOST - see :mod:`cogs.music.urlguard` for the full
        threat model, what is rejected and the residual DNS-rebinding /
        redirect risk that only ``sources.http: false`` closes for good. This is
        the seam that runs it: every user-typed query the cog hands to Lavalink
        passes through here or through :meth:`_search`.

        Returns True when the caller may proceed. On a refusal it has already
        told the member, in ONE wording for every reason code - a per-reason
        message would turn the bot into an oracle answering "does this internal
        host exist?" one query at a time. The real reason is logged instead.
        """
        reason = await urlguard.check_query(query)
        if reason is None:
            return True
        log.warning(
            "Refused unsafe music URL (%s) from user %s in guild %s",
            reason,
            getattr(getattr(ctx, "author", None), "id", None),
            getattr(getattr(ctx, "guild", None), "id", None),
        )
        await ctx.send(
            _("I can only play public links - I can't reach that one."),
            ephemeral=True,
        )
        return False

    async def _search(
        self,
        query: str,
        *,
        source: TrackSourceType = SEARCH_SOURCE,
        asker: typing.Any = None,
    ) -> typing.Optional[typing.Any]:
        """Run a sonolink track search, returning the result (or None on node loss).

        Full URLs are resolved by Lavalink regardless of ``source``, so this is
        safe to call with a stored favourite's URI.

        SSRF: this is the cog's one shared search seam (the Add-track modal, the
        ``/search`` browser and its Spotify-outage degrade, the favourites
        resolver), so the :mod:`cogs.music.urlguard` check lives here too and a
        refused URL returns None - which every caller already handles as "found
        nothing". A non-URL query returns from the guard before any parse or
        lookup, so the internal genre / autoplay queries pay nothing.
        """
        reason = await urlguard.check_query(query)
        if reason is not None:
            log.warning("Refused unsafe music URL (%s) at the search seam", reason)
            return None
        try:
            return await self._load(query, asker, source=source)
        except links.NoAnswer:
            return None
        except RuntimeError:
            log.exception("Track search failed: no node available")
            return None

    async def _load(
        self, query: str, asker: typing.Any, *, source: TrackSourceType = SEARCH_SOURCE
    ) -> typing.Optional[typing.Any]:
        """Ask Lavalink; ``asker`` is the id of the member who gave the link."""
        search = self.bot.sl_client.search_track(query, source=source)
        if links.is_unknown_site(query):
            return await self.open_links.load(asker, query, search)
        return await search

    # ------------------------------------------------------------------
    # Favourites (per-user playlist)
    # ------------------------------------------------------------------

    async def add_favourite(
        self, user_id: int, track: sonolink.models.Playable
    ) -> str:
        """Store a track in a user's favourites, deduped on the track identifier.

        Returns "added" on a new row, "exists" if it was already saved, or
        "full" when the user is at their EFFECTIVE favourites cap
        (:func:`tools.premium.resolve_user_limits` - the FREE
        :data:`MAX_FAVOURITES` unless this user has Pack Confort) and a new
        track was refused. The INSERT only fires while under that cap, so
        growth is bounded.

        The track's ``encoded`` blob is stored alongside the metadata so
        ``/playlist play`` can rebuild the whole list in one bulk decode instead
        of one search per track. It is read defensively (a stub / partially built
        track may not carry one), and a missing blob simply lands NULL - the
        legacy search path resolves and backfills that row later.

        A conflicting row is left ALONE (``DO NOTHING``, not a blob-filling
        ``DO UPDATE``): an update would make asyncpg report "INSERT 0 1" and this
        method would answer "added" for a track that was already saved. The
        backfill belongs to the load path, which knows it is backfilling.
        """
        max_favourites = premium.resolve_user_limits(self.bot, user_id).max_favourites
        query = """
            INSERT INTO music_favorites
                (user_id, identifier, title, author, uri, source_name, encoded)
            SELECT $1, $2, $3, $4, $5, $6, $7
            WHERE (SELECT COUNT(*) FROM music_favorites WHERE user_id = $1) < $8
            ON CONFLICT (user_id, identifier) DO NOTHING
        """
        status = await self.bot.db_pool.execute(
            query,
            user_id,
            track.identifier,
            track.title,
            track.author,
            track.uri,
            track.source_name,
            getattr(track, "encoded", None),
            max_favourites,
        )
        # asyncpg returns a status string like "INSERT 0 1" (or "... 0" on a
        # conflict OR when the cap guard skipped the insert).
        if status.rsplit(" ", 1)[-1] == "1":
            return "added"
        return "exists" if await self.is_favourite(user_id, track) else "full"

    async def is_favourite(
        self, user_id: int, track: sonolink.models.Playable
    ) -> bool:
        return bool(
            await self.bot.db_pool.fetchval(
                "SELECT 1 FROM music_favorites WHERE user_id = $1 AND identifier = $2",
                user_id,
                track.identifier,
            )
        )

    async def _fetch_favourites(self, user_id: int) -> list:
        """Return a user's favourites, newest first.

        Bounded by the ABSOLUTE safety ceiling
        (``premium.USER_CEILINGS["max_favourites"]``), not by the user's
        current effective cap (M4c): an archived excess must stay visible to
        every caller (the card, play-all, the position-addressed remove) even
        when it is over today's cap, so this query can never stop short of
        returning it. ``added_at`` rides along so a caller can classify every
        row's archived status (:func:`classify_favourites`) with no second
        query.
        """
        query = """
            SELECT identifier, title, author, uri, source_name, encoded, added_at
            FROM music_favorites
            WHERE user_id = $1
            ORDER BY added_at DESC
            LIMIT $2
        """
        return await self.bot.db_pool.fetch(
            query, user_id, premium.USER_CEILINGS["max_favourites"]
        )

    async def delete_favourite(self, user_id: int, identifier: str) -> bool:
        """Drop one favourite by its identifier. True when a row was deleted.

        Identifier-addressed on purpose: the favourites card acts on the value
        carried by the option a member picked, so a list that changed under the
        card (a second surface removed something, an add pushed the ordering
        around) can never make a click delete a DIFFERENT track the way a
        positional delete could. False means the row was already gone, which the
        card answers by re-rendering rather than by claiming a removal.
        """
        status = await self.bot.db_pool.execute(
            "DELETE FROM music_favorites WHERE user_id = $1 AND identifier = $2",
            user_id,
            identifier,
        )
        return status.rsplit(" ", 1)[-1] != "0"

    async def _backfill_favourite_blobs(
        self, user_id: int, pairs: typing.Sequence[typing.Tuple[typing.Any, typing.Any]]
    ) -> None:
        """Store the blobs of freshly searched legacy favourites (best-effort).

        One statement for the whole batch (asyncpg is one-statement-per-call, and
        a per-row UPDATE loop would trade the serial search storm this lot
        removes for a serial write storm). ``encoded IS NULL`` keeps it a pure
        backfill: a row that gained a blob in the meantime is never rewritten,
        so two concurrent loads cannot fight over it.

        The row is addressed by its STORED identifier while the blob comes from
        the track the stored URI resolved to - that is the point (the blob is
        what plays the URI). Failure is logged and swallowed: the tracks are
        already queued, and a missed backfill only means this row is searched
        again next time.
        """
        rows = [(row["identifier"], getattr(track, "encoded", None)) for row, track in pairs]
        rows = [(identifier, blob) for identifier, blob in rows if blob]
        if not rows:
            return
        try:
            await self.bot.db_pool.execute(
                """
                UPDATE music_favorites AS f
                   SET encoded = v.encoded
                  FROM unnest($2::text[], $3::text[]) AS v(identifier, encoded)
                 WHERE f.user_id = $1
                   AND f.identifier = v.identifier
                   AND f.encoded IS NULL
                """,
                user_id,
                [identifier for identifier, _blob in rows],
                [blob for _identifier, blob in rows],
            )
        except Exception:
            log.exception("Favourite blob backfill failed")

    async def _search_favourite_rows(
        self, rows: typing.Sequence[typing.Any]
    ) -> typing.List[typing.Tuple[typing.Any, typing.Any]]:
        """Resolve legacy favourites by URI, BOUNDED-parallel, order preserved.

        The paper cut this replaces: the old load awaited one search per
        favourite, one after another, so a full list was a hundred serial
        Lavalink round trips - a stall measured in minutes on a slow node, with
        the invoker staring at a deferred response the whole time.

        Only rows with no stored blob ever reach here (the rest are one bulk
        decode), the batch is capped by the caller, and a semaphore of
        :data:`FAVOURITE_SEARCH_CONCURRENCY` keeps the fan-out per invocation
        tiny - the same bounded-concurrency shape as the startup restore, chosen
        for the same reason: never turn one member's command into a burst that a
        shared node feels. ``gather`` answers positionally, so the surviving
        pairs keep the stored order.
        """
        semaphore = asyncio.Semaphore(FAVOURITE_SEARCH_CONCURRENCY)

        async def resolve(row: typing.Any) -> typing.Optional[typing.Any]:
            async with semaphore:
                return _first_track(await self._search(row["uri"]))

        results = await asyncio.gather(
            *(resolve(row) for row in rows), return_exceptions=True
        )
        pairs: typing.List[typing.Tuple[typing.Any, typing.Any]] = []
        for row, track in zip(rows, results):
            if isinstance(track, BaseException):
                log.exception(
                    "Favourite search failed for %s", row["identifier"], exc_info=track
                )
                continue
            if track is not None:
                pairs.append((row, track))
        return pairs

    async def resolve_favourites(
        self, user_id: int, rows: typing.Sequence[typing.Any]
    ) -> typing.Tuple[typing.List[typing.Any], int, int]:
        """Rebuild playable tracks for stored favourites: ``(tracks, failed, deferred)``.

        The two-path load, in stored (newest-first) order:

        * every row that carries an ``encoded`` blob is rebuilt in ONE bulk
          ``decode_tracks`` round trip - a full 100-track list costs a single
          request, the seam ``_restore_one`` and the shared server playlists
          already use;
        * only LEGACY rows are searched, capped and bounded-parallel, and their
          blobs are backfilled so the same list never pays that cost twice.

        ``failed`` counts rows that resolved to nothing (a dead blob, a search
        that found nothing, a row with no URI at all); ``deferred`` counts legacy
        rows left for a later run by the cap. The caller states both - a load
        that silently queued 25 of 100 would be the dishonest half of the fix.
        """
        decodable, searchable, deferred = plan_favourite_resolution(rows)

        pairs: typing.List[typing.Tuple[typing.Any, typing.Any]] = []
        failed = len(rows) - len(decodable) - len(searchable) - deferred
        if decodable:
            try:
                decoded = await decode_blobs(
                    self.bot.sl_client, [row["encoded"] for row in decodable]
                )
            except RuntimeError:
                log.exception("Favourite decode failed: no node available")
                decoded = None
            paired, skipped = pair_decoded_favourites(decodable, decoded)
            pairs.extend(paired)
            failed += skipped

        if searchable:
            found = await self._search_favourite_rows(searchable)
            failed += len(searchable) - len(found)
            pairs.extend(found)
            await self._backfill_favourite_blobs(user_id, found)

        # Re-thread both buckets into the order the member sees on their card.
        by_identifier = {row["identifier"]: track for row, track in pairs}
        tracks = [
            by_identifier[row["identifier"]]
            for row in rows
            if row["identifier"] in by_identifier
        ]
        return tracks, failed, deferred

    async def _send_controller(
        self,
        player: Player,
        track: typing.Optional[sonolink.models.Playable] = None,
        *,
        dedupe: bool = False,
    ) -> None:
        """Send a fresh now-playing controller in the player's home channel.

        ``track`` is the just-started track from a track_start event. It lets the
        controller render during the brief window before sonolink sets
        player.current (its REST update lands after Lavalink's websocket event) -
        the cold-restore race that otherwise posts no controller.

        ``dedupe`` is set by event-driven posters (track_start): if a controller
        for the SAME track is already up, keep it instead of delete+repost, so a
        reconnect re-fire does not visibly flicker the panel. User-driven
        reposts (/play, /nowplaying) leave it False and always get a fresh
        message at the bottom of the channel.
        """
        if player.home is None:
            return

        track = track if track is not None else player.current
        if track is None:
            return

        # Channel-derived, NEVER player.guild: see cogs.music.playerinfo for
        # why that property is unusable here (it raises on an unattached player
        # and getattr does not catch it). The guild object below is looked up
        # from this id for the same reason.
        guild_id = playerinfo.guild_id_of(player)
        if guild_id is None:
            return
        await self._read_panel_settings(player, guild_id)

        # Serialise per guild: two concurrent posters (explicit restore post +
        # a track_start, or a reconnect re-fire) would otherwise both read "no
        # controller yet" and both post. Inside the lock, delete every known
        # previous controller (the cog registry catches ones attached to a
        # different Player instance), then post exactly one.
        lock = self._controller_locks.setdefault(guild_id, asyncio.Lock())
        turn = self._controller_turns[guild_id] = object()
        async with lock:
            if dedupe and self._controller_turns.get(guild_id) is not turn:
                return  # a newer song is waiting for its turn: only that one is drawn
            existing = self._controllers.get(guild_id)
            incoming_id = getattr(track, "identifier", None)
            action = decide_controller_action(
                dedupe=dedupe,
                has_live_controller=(
                    existing is not None and existing.message is not None
                ),
                # What the panel actually RENDERS, not existing.player.current: a
                # natural advance sets current to the new track BEFORE its
                # track_start reaches us, so current already equals the incoming
                # track and comparing against it wrongly kept the stale panel on
                # every real change. _rendered_id is the identity of the track on
                # screen, which only a genuine change actually differs from.
                displayed_id=getattr(existing, "_rendered_id", None),
                incoming_id=incoming_id,
                age_seconds=(
                    time.monotonic() - existing.created_at
                    if existing is not None
                    else None
                ),
            )

            if action == "keep":
                # Reconnect re-fire of the track already on screen: rebind to
                # this (possibly new) Player instance and keep the message so the
                # panel never flickers.
                existing.player = player
                player.controller = existing
                # Not a reconnect: somebody skipped to another copy of this song.
                last = getattr(player, "last_action", None)
                if last is not None and last is not existing._shown_action:
                    await existing._rerender()
                log.debug(
                    "Controller kept (re-fire) for guild %s: %s",
                    guild_id,
                    incoming_id,
                )
                return

            if action == "rerender":
                # Genuine change to a different track: update the existing panel
                # in place (no delete+repost churn). Rebind first so the render
                # reads this player, and thread the event's track through so the
                # render is correct even before player.current catches up.
                existing.player = player
                if await existing._rerender_for_track(track):
                    player.controller = existing
                    log.debug(
                        "Controller re-rendered for guild %s: %s",
                        guild_id,
                        incoming_id,
                    )
                    return
                # The message was gone/stale: fall through and repost a fresh one.

            for old in {player.controller, existing}:
                if old is None:
                    continue
                old.stop()
                if old.message is not None:
                    try:
                        await old.message.delete()
                    except discord.HTTPException:
                        # Keep this visible: a failed delete is exactly how a
                        # duplicate controller ends up lingering in the channel.
                        log.exception(
                            "Failed to delete the previous controller message"
                        )

            # A LayoutView carries its own content; it must be sent with no
            # embed. Components V2 TextDisplay resolves mentions (unlike an
            # embed), so suppress pings or the DJ/requester would be notified
            # on every repost.
            #
            # Built inside the GUILD's locale, and MusicController pins whatever
            # locale it is built in for the life of the panel (see
            # tools.views.PinnedRenderLocale). This is a public message that a
            # background tick, a track change and every listener's clicks all
            # re-render in place: without the pin it would speak the language of
            # whoever touched it last, and without this wrapper the background
            # posters (track_start, cold restore) carry no locale at all and it
            # would default to English in a French server. resolve_guild_locale
            # never raises and is an LRU hit after warmup.
            #
            # The guild comes from the guild_id derived above (see
            # cogs.music.playerinfo), NOT from player.guild: that property
            # RAISES RuntimeError on a player with no guild attached yet and
            # getattr cannot catch it, so reading it here would post no panel at
            # all.
            locale_code = await i18n.resolve_guild_locale(
                self.bot, self.bot.get_guild(guild_id)
            )
            with i18n.locale(locale_code):
                view = MusicController(self, player, track=track)

            async def post():
                return await player.home.send(
                    view=view, allowed_mentions=discord.AllowedMentions.none()
                )

            try:
                try:
                    message = await post()
                except discord.HTTPException as exc:
                    if not view.drop_cover(exc, view.cover):
                        raise
                    message = await post()
            except discord.HTTPException:
                log.exception("Failed to send the now-playing controller")
                return
            view.message = message
            player.controller = view
            self._controllers[guild_id] = view
            # Persist this controller's id right away so the next restart's
            # stale delete targets THIS message, not whatever the last full
            # snapshot captured.
            await music_state.save_controller_message_id(
                self.bot.db_pool, guild_id, message.id
            )

    def _settings_pool(self) -> typing.Any:
        """The pool the per-guild music configuration reads through, or ``None``.

        Resolved defensively (``getattr`` down the chain) so every configuration
        read degrades to "unconfigured" - i.e. to the bot's historical behaviour -
        rather than raising, on a cog stand-in that has no bot or a bot whose pool
        is not up yet.
        """
        return getattr(getattr(self, "bot", None), "db_pool", None)

    async def _queue_plan(
        self, player: typing.Any, actor: typing.Any
    ) -> typing.Optional[fairqueue.QueuePlan]:
        """What this guild asks of an enqueue, or ``None`` for plain FIFO.

        Every read is of the cached guild blob (the LRU every music setting
        shares). The Yasuho+ extras (DJ priority, per-member cap) are read only
        when the entitlement is live, so a lapsed server's stored values are
        ignored, never erased. Without a cap of its own, the server gets the fair
        share of the room (see :meth:`_fair_share`).
        """
        guild_id = playerinfo.guild_id_of(player)
        if guild_id is None:
            return None
        pool = self._settings_pool()
        fair = await guild_config.fair_queue_enabled(pool, guild_id)
        priority, cap = False, None
        if resolve_guild_limits(self.bot, guild_id).music_queue_controls:
            priority = await guild_config.dj_priority_enabled(pool, guild_id)
            cap = await guild_config.member_cap(pool, guild_id)
        manager = (
            await self._is_music_manager(player, actor) if (priority or cap) else False
        )
        if cap is None:
            cap = await self._fair_share(player, actor, guild_id)
        if not (fair or priority or cap):
            return None
        return fairqueue.QueuePlan(
            fair=fair, dj_priority=priority, member_cap=cap, manager=manager
        )

    async def _fair_share(
        self, player: typing.Any, actor: typing.Any, guild_id: int
    ) -> typing.Optional[int]:
        """The most tracks ``actor`` may have waiting in this room, or ``None``.

        Whoever is trusted to drive the room (the session's DJ, a music manager)
        has no limit: the same rule as the instant skip.
        """
        channel = getattr(player, "channel", None)
        share = fairqueue.fair_share(
            voteskip.count_humans(getattr(channel, "members", ()))
        )
        if (
            share is None
            or not await guild_config.fair_share_enabled(self._settings_pool(), guild_id)
            or await self._skip_exempt(player, actor)
        ):
            return None
        return share

    async def _put_requested(
        self, player: typing.Any, tracks: typing.Sequence[typing.Any], actor: typing.Any
    ) -> fairqueue.Placed:
        """THE enqueue seam for a member's request: requester, cap, fair order.

        With no plan this is the historical ``requester = actor.id`` then
        ``queue.put``. The queue room is re-fitted here because the plan read may
        have awaited since the caller's own check.
        """
        plan = await self._queue_plan(player, actor)
        light = [track for track in tracks if fits(track)]
        unfit = len(tracks) - len(light)
        accepted, room_dropped = fit_queue_additions(player.queue, light)
        accepted = [own_track(track) for track in accepted]
        for track in accepted:
            track.extras.requester = actor.id
            # A station's song asked for again is a member's request like any other.
            track.extras.radio = track.extras.radio247 = False
        if plan is None:
            # Legacy shape: a lone track goes in as itself, a batch as a list.
            player.queue.put(accepted[0] if len(accepted) == 1 else accepted)
            actions.note_added(player, actor, accepted)
            return fairqueue.Placed(
                accepted, dropped=room_dropped, queue_cap=MAX_QUEUE_TRACKS, unfit=unfit
            )
        capped = 0
        if plan.member_cap is not None and not plan.manager:
            accepted, capped = fairqueue.apply_member_cap(
                player.queue.tracks, accepted, actor.id, plan.member_cap
            )
        fairqueue.place(player.queue, accepted, actor.id, plan)
        actions.note_added(player, actor, accepted)
        return fairqueue.Placed(
            accepted,
            capped,
            plan.member_cap,
            dropped=room_dropped,
            queue_cap=MAX_QUEUE_TRACKS,
            unfit=unfit,
        )

    async def _init_autoplay(
        self, player: Player, member_id: typing.Optional[int]
    ) -> None:
        """Seed a NEW session's autoplay: personal preference, guild default, ON.

        Reads the starter's saved preference (deliverable 4) and this guild's
        dashboard-configured default (``guild_config.KEY_AUTOPLAY``) and hands both
        to :func:`resolve_session_autoplay`, which owns the precedence. This seeds a
        session's INITIAL state only; the controller toggle flips it live afterwards
        and never re-reads either signal. Best-effort: a settings read hiccup must
        not break playback, so a failed personal read degrades to "unset" and the
        guild read degrades to "unconfigured" (both leaving the ON default).

        With no personal preference and no guild default this arms autoplay ON,
        byte-identically to before the guild default existed. ``member_id`` is None
        for a session nobody started (24/7): it plays recommendations only when the
        server chose so, never by the bot's own default.
        """
        pref = None
        if member_id is not None:
            try:
                pref = await settings.get_user(
                    self.bot.db_pool, member_id, AUTOPLAY_PREF_KEY, None
                )
            except Exception:
                log.exception("Failed to read autoplay preference for %s", member_id)
        guild_id = playerinfo.guild_id_of(player)
        guild_default = await guild_config.autoplay_default(
            self._settings_pool(), guild_id
        )
        if member_id is None:
            _set_autoplay(player, bool(guild_default))
        else:
            _set_autoplay(player, resolve_session_autoplay(pref, guild_default))

    async def _apply_default_volume(self, player: Player) -> None:
        """Apply this guild's configured starting volume to a BRAND-NEW player.

        Runs at player birth, before the first track is played, so the very first
        second of audio is already at the configured level. An UNCONFIGURED guild
        makes NO call at all - sonolink's own default (100) stands and the node
        sees exactly the traffic it saw before this setting existed.

        Best-effort by design: the player was connected microseconds ago and its
        node-side registration is asynchronous, so a volume PATCH can lose that
        race. Losing it costs the room a default volume, never the session, so the
        failure is logged at debug and swallowed.
        """
        volume = await guild_config.default_volume(
            self._settings_pool(), playerinfo.guild_id_of(player)
        )
        if volume is None:
            return
        try:
            await player.set_volume(volume)
        except Exception:
            log.debug(
                "Could not apply the configured default volume for guild %s",
                playerinfo.guild_id_of(player),
                exc_info=True,
            )

    async def _init_session(self, player: Player, member: typing.Any) -> None:
        """Configure a BRAND-NEW player: autoplay seed, default volume, SponsorBlock.

        THE single player-birth seam for a member, shared by every fresh connect
        (``/play``, the vibe card's genre start, ``/playlist play`` and the shared
        server-playlist connect) so a new setting can never reach three of the four
        and be forgotten in the fourth. The caller has already assigned
        ``player.dj`` and ``player.home``; this handles only what is configurable
        (:meth:`_apply_server_defaults`).

        Also lifts a 24/7 suspension (always_on.py): this seam is shared by
        every HUMAN-initiated fresh connect (``/play``, the vibe card's genre
        start, the server-playlist / favourites connect) and NONE of the
        automatic ones (cold restore, the reconnect-rejoin pass), which is
        exactly "the next explicit /play" the suspension rule calls for. For the
        same reason it is where a Stage's audience is worth a message (stage.py).
        """
        self.always_on.lift_suspend(playerinfo.guild_id_of(player))
        await self._apply_server_defaults(player, member.id)
        await player.stage.member_started()

    async def _apply_server_defaults(
        self, player: Player, member_id: typing.Optional[int] = None
    ) -> None:
        """Give a new player this server's saved music settings.

        Shared by :meth:`_init_session` and the two 24/7 joins, which have no
        starter (``member_id`` None) and must not lift a suspension. The saved
        default effect is not here: the first track start applies it to every new
        player (:meth:`_apply_default_effect`).

        Order matters: autoplay is armed before anything can start playing, the
        volume lands before the first track, and SponsorBlock's categories PUT is
        backgrounded last so its 404-retry never delays the caller.
        """
        await self._init_autoplay(player, member_id)
        await self._apply_default_volume(player)
        if await guild_config.sponsorblock_enabled(
            self._settings_pool(), playerinfo.guild_id_of(player)
        ):
            sponsorblock.schedule_apply(player)

    # ------------------------------------------------------------------
    # Restart persistence (snapshot live players, restore them on startup)
    # ------------------------------------------------------------------

    async def _snapshot(
        self,
        player: Player,
        track: typing.Optional[sonolink.models.Playable] = None,
    ) -> None:
        """Persist a player's live state so a restart can resume it (best-effort).

        ``track`` is the just-started track from a track_start event: during the
        window where the websocket event beats play()'s REST update,
        player.current is still the OLD track (or None), so snapshotting without
        it would persist stale state on every natural queue advance.
        """
        try:
            channel = player.channel
            current = track if track is not None else player.current
            if channel is None or current is None or not current.encoded:
                return
            home = getattr(player, "home", None)
            dj = getattr(player, "dj", None)
            controller = getattr(player, "controller", None)
            controller_message_id = (
                controller.message.id
                if controller is not None and controller.message is not None
                else None
            )
            await music_state.save_state(
                self.bot.db_pool,
                guild_id=channel.guild.id,
                voice_channel_id=channel.id,
                home_channel_id=home.id if home is not None else None,
                dj_id=dj.id if dj is not None else None,
                # A plain "or 100" would coerce a legitimate volume of 0 (muted
                # but playing) back to full blast on restore; only None falls
                # back to the default.
                volume=(
                    100
                    if getattr(player, "volume", None) is None
                    else int(player.volume)
                ),
                loop_mode=_loop_to_int(player.queue.mode),
                position_ms=int(getattr(player, "position", 0) or 0),
                paused=bool(getattr(player, "paused", False)),
                current_track=current.encoded,
                queue=_queue_to_save(player.queue),
                controller_message_id=controller_message_id,
                autoplay=_autoplay_on(player),
                radio_genre=getattr(player, "radio_genre", None),
                effect=getattr(player, "effect_preset", None),
                title=getattr(current, "title", None),
                author=getattr(current, "author", None),
            )
        except Exception:
            log.exception("Failed to snapshot player state")

    async def _persist_snapshots(
        self,
        players: typing.Sequence[Player],
        *,
        concurrency: int = SNAPSHOT_CONCURRENCY,
    ) -> None:
        """Refresh a batch of persisted player states, bounded-concurrently.

        The idle tick used to await :meth:`_snapshot` player by player, so one
        tick cost the SUM of its DB round trips and a large fleet could spend its
        whole 60s period writing. This owns the fan-out policy only - what to
        persist is still :meth:`_snapshot`'s business:

        * bounded-concurrent, like the startup restore and the panel refreshes,
          so the tick is roughly constant-time without ever handing the whole
          fleet's worth of upserts to the shared pool at once;
        * isolated per player - one guild's failed write is logged and dropped,
          it can never sink the batch nor cost the other guilds their snapshot
          (or, further down the tick, their idle disconnect).

        Free when the batch is empty, so a bot with no playing player pays
        nothing.

        Batch membership is the caller's call, exactly as it is for
        :func:`refresh_progress_bars`: the caller must drop any player it tore
        down itself (a cleared row must not be written back), while a player
        stopped out of band between collection and write is left to
        :meth:`_snapshot`'s own channel / current guards.
        """
        if not players:
            return

        semaphore = asyncio.Semaphore(max(concurrency, 1))

        async def _guarded(player: Player) -> None:
            async with semaphore:
                try:
                    await self._snapshot(player)
                except Exception:
                    # _snapshot is already best-effort (it logs and swallows its
                    # own failures), so this only catches what escapes it - a
                    # cancellation-adjacent surprise, an attribute blowing up in
                    # a way it did not anticipate. Either way the batch survives.
                    log.exception("Failed to snapshot a player on the idle tick")

        await asyncio.gather(*(_guarded(player) for player in players))

    async def _drop_controller(
        self, player: Player, guild_id: typing.Optional[int]
    ) -> None:
        """Stop and delete a disconnected session's controller (best-effort).

        A controller is a ``timeout=None`` view bound to one Player. Left up
        after a disconnect, its buttons stay live, and since Lavalink addresses
        players by guild they would drive (or destroy) the guild's NEXT
        session. Every disconnect path calls this BEFORE :meth:`_clear` pops
        the registry, so both the player's own panel and the registry entry (a
        panel bound to another Player instance) are retired, under the same
        per-guild lock as :meth:`_send_controller` so a post in flight cannot
        slip past it.
        """
        lock = (
            self._controller_locks.setdefault(guild_id, asyncio.Lock())
            if guild_id is not None
            else contextlib.nullcontext()
        )
        async with lock:
            registered = (
                self._controllers.get(guild_id) if guild_id is not None else None
            )
            for old in {getattr(player, "controller", None), registered}:
                if old is None:
                    continue
                old.stop()
                if old.message is not None:
                    try:
                        await old.message.delete()
                    except Exception:  # best effort: never abort a teardown
                        log.exception("Failed to delete a disconnected controller")
            player.controller = None

    async def _clear(self, guild_id: int) -> None:
        """Forget a guild's persisted player state (best-effort).

        Also the universal effect-ceiling release point: every disconnect / stop
        / idle-teardown / restore-drop routes through here, so releasing the
        guild's ``filtered_players`` slot (idempotent - a no-op when it held
        none) keeps the process-wide ceiling honest without touching each path.
        """
        self._controllers.pop(guild_id, None)
        # The guild's controller LOCK is deliberately NOT popped here: _clear
        # runs on disconnect / stop / idle-teardown, any of which can land while
        # a _send_controller is holding that lock across its delete+post awaits.
        # Dropping it there left the holder guarding an orphan while the next
        # poster built a fresh lock and walked straight in - two controllers, the
        # exact race the lock exists to close. See the map's note in __init__ for
        # why keeping one lock per guild is the cheap side of the trade.
        self.quotas.filtered_players.release(guild_id)
        # End any live synced-lyrics session (idempotent; releases its ceiling
        # slot) - every disconnect / stop / idle-teardown / restore-drop lands here.
        await self.lyrics_sessions.stop(guild_id)
        # Cancel a live skip vote the same way (idempotent) - playback for this
        # guild is going away, so a pending vote can no longer resolve.
        await self.skip_votes.clear(guild_id)
        await music_state.clear_state(self.bot.db_pool, guild_id)

    # ------------------------------------------------------------------
    # Event listeners
    # ------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_sonolink_track_start(
        self, player: Player, event: sonolink.gateway.TrackStartEvent
    ) -> None:
        track = queued_track(event)
        dead_tracks = getattr(player, "dead_tracks", set())
        dead_tracks.discard(getattr(track, "encoded", None))
        guild_id = player.channel.guild.id if player.channel else None
        log.debug("Track start: %s (guild=%s)", track.title, guild_id)
        actions.forget_ending(player)

        # A new track is playing: end a synced-lyrics session and cancel any live
        # skip vote whose track this is not (a reconnect re-fire of the same track
        # keeps both - the ids match; see notify_track). Done before the anti-mix
        # guard below so a genuine change proactively finalises a stale vote/session
        # rather than leaving it to time out.
        if guild_id is not None:
            track_id = getattr(track, "identifier", None)
            await self.lyrics_sessions.notify_track(guild_id, track_id)
            await self.skip_votes.notify_track(guild_id, track_id)

        # Anti-mix guard: sonolink autoplay occasionally surfaces an hour-long
        # mix/compilation instead of a song. Skip it before it ever posts a
        # controller, bounded so a run of nothing-but-mixes cannot loop forever
        # skipping; the streak resets the instant a track plays normally.
        should_skip, player._automix_skips = decide_anti_mix_skip(
            is_autoplay_track(track),
            _track_looks_like_mix(track),
            getattr(player, "_automix_skips", 0),
        )
        if should_skip:
            log.info(
                "Auto-skipping suspected mix '%s' by '%s' (%d in a row, guild=%s)",
                getattr(track, "title", ""),
                getattr(track, "author", ""),
                player._automix_skips,
                guild_id,
            )
            try:
                await player.skip()
            except (sonolink.QueueEmpty, sonolink.AutoPlaySeedMissing):
                # Nothing to skip to (empty lane, autoplay off or no seed): the
                # player has stopped itself.
                if await start_left_over(player) is None:
                    await self._show_ended(player)
            return

        # Remember what actually played so a radio refill never re-seeds it.
        player.played_ids.add(getattr(track, "identifier", None))

        # 24/7 playlist: a track a human started (anything not from the
        # playlist) lifts a /stop hold; then keep the lane stocked so the next
        # playlist track is staged before this one ends. Cache reads only.
        if getattr(player, "radio247_hold", False) and not is_radio247_track(track):
            player.radio247_hold = False
        if self._radio247_may_refill(player, guild_id, time.monotonic()) and (
            radio247_lane_count(player.queue) < RADIO247_LOW_WATER
        ):
            self._schedule_radio247_refill(player, guild_id)

        # Saved server effect: once per player, before the controller renders so
        # the panel already shows it. The flag is set synchronously so two
        # overlapping track starts cannot both apply.
        # getattr: a Player built before a ?reload has no such attribute.
        if not getattr(player, "default_effect_done", True):
            player.default_effect_done = True
            try:
                await self._apply_default_effect(player, guild_id)
            except Exception:
                # Best-effort perk: never let it cost the controller.
                log.exception("Saved effect apply failed for guild %s", guild_id)

        if getattr(player, "home", None) is not None:
            # Pass the event's track so the controller renders even while
            # play()'s REST update is still in flight and player.current is not
            # set yet. dedupe=True: the per-guild lock in _send_controller
            # resolves any race with the explicit restore post or a reconnect
            # re-fire - the second poster keeps the first one's message.
            await self._send_controller(player, track, dedupe=True)
        # Snapshot AFTER the controller work so a reconnect that swapped in a
        # fresh Player instance persists the rebound controller's message id,
        # not None (which would defeat the next restart's stale delete). Pass
        # the event's track: player.current may still be the previous track (or
        # None) while play()'s REST update is in flight.
        # Not for a song that failed or was stopped meanwhile: its row would bring
        # the dead session back after a restart.
        if getattr(track, "encoded", None) not in dead_tracks:
            await self._snapshot(player, track)
        else:  # over before its panel was drawn
            await self._show_ended(player, track)

        # Radio refill: top the station's user lane back up while it is winding
        # down (a track start with the lane nearly empty), so playback stays
        # on-genre instead of falling through to generic autoplay. Guarded so two
        # rapid starts cannot double-refill.
        if getattr(player, "radio_genre", None) and len(player.queue.tracks) <= 1:
            self._schedule_radio_refill(player)

    @commands.Cog.listener()
    async def on_sonolink_track_exception(
        self, player: Player, event: sonolink.gateway.TrackExceptionEvent
    ) -> None:
        """Announce a failed track - ONCE PER BURST, not once per track.

        This listener used to send a message for every failure. When a whole
        queue fails on the same cause (the YouTube breakage of 2026-08-20: forty
        tracks, all dead, inside a couple of seconds) that was forty messages
        into one channel, and Discord answered with 429s that the bot's shared
        HTTP client then paid for in every other guild.

        The failure is still ALWAYS logged - the log is the diagnostic record and
        it stays one line per track. Only the user-facing announcement coalesces:
        the first failure speaks for itself (with its title, un-delayed - a lone
        dead track is by far the common case and it keeps the exact message it
        had), and everything the burst window swallows after it is stated once,
        as a count. See :mod:`cogs.music.failures`.
        """
        log.error(
            "Track exception on %s: %s",
            event.track.title,
            event.exception.message,
        )
        if is_radio247_track(event.track):
            self._radio247_note_failure(player, playerinfo.guild_id_of(player))
        home = getattr(player, "home", None)
        if home is None:
            return
        # Keyed per guild (one player, one home channel per guild); id(player) is
        # only a defensive fallback for a player with no guild attached, which
        # keeps a burst from being mis-shared across guilds under a None key.
        key = playerinfo.guild_id_of(player) or id(player)
        if not self.track_failures.record(key):
            # A burst is already open and its summary is armed: this failure is
            # now a number in that summary, and sending here is exactly the
            # behaviour that earned the rate limit.
            return
        language = await i18n.resolve_guild_locale(
            self.bot, getattr(home, "guild", None)
        )
        with i18n.locale(language):
            notice = _("There was a problem playing **{title}**, skipping it.").format(
                title=safetext.public_echo(event.track.title, limit=TITLE_ECHO_LIMIT)
            )
        await self._send_failure_notice(home, notice)
        self.track_failures.arm(key, self._summarise_track_failures(key, home))

    @commands.Cog.listener()
    async def on_sonolink_track_end(
        self, player: Player, event: sonolink.gateway.TrackEndEvent
    ) -> None:
        await self._count_failures(player, event)
        # sonolink has already started the next song if there is one.
        if player.current is None:
            # Not after a stop, whose reason says so.
            if event.reason.can_start_next and await start_left_over(player) is not None:
                return
            await self._show_ended(player, queued_track(event))

    async def _show_ended(
        self, player: Player, ended: typing.Optional[sonolink.models.Playable] = None
    ) -> None:
        """The panel stops showing a song that is over (best-effort)."""
        guild_id = playerinfo.guild_id_of(player)
        if guild_id is None:
            return
        # Same lock as _send_controller: never drawn over the next song's panel.
        async with self._controller_locks.setdefault(guild_id, asyncio.Lock()):
            controller = getattr(player, "controller", None)
            if controller is not None:
                await controller.show_ended(ended)

    async def _count_failures(
        self, player: Player, event: sonolink.gateway.TrackEndEvent
    ) -> None:
        """Count the songs that fail in a row; one that really played starts over.

        Lavalink sends TrackStart even for a track that then fails to load (followed
        by TrackException and a ``loadFailed`` end), so the start is no proof."""
        if event.reason == sonolink.TrackEndReason.LOAD_FAILED:
            self._note_dead(player, event.track)
            player.load_failures = getattr(player, "load_failures", 0) + 1
            if player.load_failures >= LOAD_FAIL_LIMIT:
                await self._stop_endless_failures(player, queued_track(event))
            return
        player.load_failures = 0
        if event.reason == sonolink.TrackEndReason.FINISHED:
            player.failures_told = False
            getattr(player, "dead_tracks", set()).clear()
        elif getattr(player, "failures_told", False):
            self._note_dead(player, event.track)  # stopped with the others
        if getattr(player, "radio247_failures", 0) and is_radio247_track(event.track):
            player.radio247_failures = 0

    @staticmethod
    def _note_dead(player: Player, track: typing.Any) -> None:
        if not hasattr(player, "dead_tracks"):
            player.dead_tracks = set()
        encoded = getattr(track, "encoded", None)
        if encoded is not None:
            player.dead_tracks.add(encoded)

    async def _stop_endless_failures(
        self, player: Player, failed: typing.Any
    ) -> None:
        """Every song fails: end what would retry for ever.

        A plain queue ends by itself. A loop gives the same dead songs back, autoplay
        and a station find new ones. The 24/7 playlist backs off on its own (see
        :meth:`_radio247_note_failure`).
        """
        queue = player.queue
        looping = queue.mode != sonolink.QueueMode.NORMAL
        if looping:
            queue.mode = sonolink.QueueMode.NORMAL
            player.load_failures = 0
        # sonolink has already started the next song: it is ``current``, not queued.
        # One that a member asked for still gets its chance, and so does the first
        # pick of autoplay after a queue of dead songs.
        elif getattr(player, "radio_genre", None) or (
            is_autoplay_track(failed) and is_autoplay_track(player.current)
        ):
            if getattr(player, "failures_stopping", False):
                return
            told = getattr(player, "failures_told", False)
            player.failures_told = True
            if not await self._stop_failing_player(player):
                player.failures_told = told  # the next try still has to say it
                return
            if told:
                return
        else:
            return
        home = getattr(player, "home", None)
        if home is None:
            return
        language = await i18n.resolve_guild_locale(
            self.bot, getattr(home, "guild", None)
        )
        with i18n.locale(language):
            notice = (
                _("I turned the loop off: these songs can't be played right now.")
                if looping
                else _(
                    "I stopped the music: several songs in a row could not be played. "
                    "Try again in a few minutes."
                )
            )
        await self._send_failure_notice(home, notice)

    async def _stop_failing_player(self, player: Player) -> bool:
        """Stop and forget the session; False when Lavalink refused.

        Autoplay is off meanwhile and both lanes are emptied first, so a song that
        fails during the stop leaves sonolink nothing to start.
        """
        player.failures_stopping = True
        current = player.current
        player.radio_genre = None
        autoplay = player.autoplay
        player.autoplay = sonolink.AutoPlayMode.DISABLED
        purge_queue_lanes(player.queue)
        try:
            await player.stop(clear_queue=True)
        except Exception:
            log.exception("Could not stop a player whose songs all fail")
            return False
        finally:
            player.autoplay = autoplay
            player.failures_stopping = False
        self._note_dead(player, current)
        await self._clear(playerinfo.guild_id_of(player))
        await self._show_ended(player)
        return True

    async def _summarise_track_failures(self, key, home) -> None:
        """Wait out the burst window, then state what it swallowed in one message.

        Nothing to say when the leading edge was the only failure (``close``
        returns 0) - it was already announced with its title.
        """
        await asyncio.sleep(self.track_failures.window)
        count = self.track_failures.close(key)
        if count <= 0:
            return
        language = await i18n.resolve_guild_locale(
            self.bot, getattr(home, "guild", None)
        )
        with i18n.locale(language):
            notice = ngettext(
                "{count} more track could not be played, skipping it.",
                "{count} more tracks could not be played, skipping them.",
                count,
            ).format(count=count)
        await self._send_failure_notice(home, notice)

    @staticmethod
    async def _send_failure_notice(home, content: str) -> None:
        """Post a failure notice to a session's home channel, never raising.

        Mentions are suppressed: the leading message carries a track TITLE, which
        on an HTTP-source track is metadata the requester wrote, so it must never
        be able to ping anyone.
        """
        try:
            await home.send(
                content, allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException:
            log.exception("Failed to notify channel of track exception")

    @commands.Cog.listener()
    async def on_sonolink_websocket_closed(
        self, player: Player, event: sonolink.gateway.WebSocketClosedEvent
    ) -> None:
        """Self-heal remote voice closes that sonolink leaves dead.

        sonolink force-disconnects on 4014/4022 and re-negotiates closes it
        initiated itself, but a REMOTE 4006 (voice session invalidated) or 4009
        (session timeout) is only logged - the player then sits in the channel
        with no audio until someone manually reconnects. Re-running the voice
        handshake negotiates a fresh session; Lavalink keeps the player's track
        and position, so playback resumes where it broke.
        """
        if getattr(event, "code", None) not in (4006, 4009):
            return
        if not getattr(event, "by_remote", False):
            return
        if player.channel is None:
            return
        guild_id = player.channel.guild.id
        try:
            await player.connect(timeout=10.0, reconnect=True)
            log.info(
                "Re-negotiated voice session after remote close %s in guild %s",
                event.code,
                guild_id,
            )
        except Exception:
            log.exception(
                "Failed to recover from voice close %s in guild %s",
                event.code,
                guild_id,
            )

    @commands.Cog.listener()
    async def on_sonolink_unknown_event(
        self, player: Player, data: dict
    ) -> None:
        """Log SponsorBlock plugin telemetry (segment skips) at debug.

        sonolink surfaces every event type it does not model as
        ``sonolink_unknown_event``; SponsorBlock's SegmentSkipped / SegmentsLoaded
        and chapter events arrive here. Instrumentation only - no playback effect
        and nothing user-facing.
        """
        sponsorblock.log_ws_event(player, data)

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """React to voice joins/leaves.

        Three concerns share this listener: fire a pending "join a voice channel"
        watch the moment the invoker joins (or moves into) any voice channel of
        this guild; follow OUR OWN bot's move (persist + refresh the controller
        when a mod drags it to another room); then run the DJ handoff (or give the
        role back to a DJ who returns) and the empty-channel auto-disconnect.
        """
        if (
            not member.bot
            and after.channel is not None
            and after.channel != before.channel
        ):
            await self._fire_voice_watch(member)

        # The bot itself was dragged to another channel. Player.on_voice_state_update
        # has already pointed player.channel at the new room (and sonolink moved the
        # audio); here we persist the new voice_channel_id and refresh the controller
        # so the panel shows the room the bot is really in. Runs BEFORE the member.bot
        # early-return, which otherwise skips every bot voice event.
        bot_user = self.bot.user
        if bot_user is not None and is_bot_channel_move(
            member.id == bot_user.id,
            before.channel.id if before.channel is not None else None,
            after.channel.id if after.channel is not None else None,
        ):
            player = member.guild.voice_client
            if isinstance(player, sonolink.Player):
                # Belt-and-suspenders: make the channel ref the new room even if this
                # listener happened to run before the protocol handler updated it, so
                # the snapshot never persists the stale voice_channel_id.
                player.channel = after.channel
                await self._snapshot(player)
                controller = getattr(player, "controller", None)
                if controller is not None:
                    await controller._rerender()

        if member.bot:
            return

        player = member.guild.voice_client
        if not isinstance(player, sonolink.Player):
            return

        channel = player.channel
        if channel is None:
            return

        # DJ handoff: when the current DJ leaves the player's channel, pass the
        # role to the first remaining human so control never dies with them.
        # Runs before, and independent of, the empty-channel sleep below - if the
        # room is now empty the handoff clears the DJ (None) and that block then
        # handles the disconnect. A DJ who left an empty room is the DJ again when
        # they come back to it and would be refused the controls: under 24/7 the bot
        # stays, and the server's DJ role would lock them out of what they started.
        # Where the controls are open to the room they stay open, or the listeners
        # who came in the meantime would lose them; with nobody there, the DJ only
        # reloaded Discord.
        dj = getattr(player, "dj", None)
        if (
            dj is not None
            and before.channel == channel
            and after.channel != channel
            and member.id == dj.id
        ):
            player.dj = vibes.next_dj(blocks.not_blocked(player), leaving_id=member.id)
            player.absent_dj_id = member.id if player.dj is None else None
        elif (
            dj is None
            and before.channel != channel
            and after.channel == channel
            and member.id == getattr(player, "absent_dj_id", None)
            # With members blocked, an open room has nobody left to undo it.
            and (
                all(each.bot or each.id == member.id for each in channel.members)
                or getattr(player, "blocked", None)
                or not await self._can_control(player, member)
            )
            and getattr(player, "dj", None) is None
        ):
            player.dj = member
            player.absent_dj_id = None
        if getattr(player, "dj", None) is not dj:
            await self._snapshot(player)
            controller = getattr(player, "controller", None)
            if controller is not None:
                await controller._rerender()

        humans = [m for m in channel.members if not m.bot]
        if humans:
            player.leaving = None
            # A human walked into an idle 24/7 room: start its playlist.
            if after.channel == channel and before.channel != channel:
                self._kick_radio247_if_idle(player, channel.guild.id)
            return

        if self._is_247_active(channel.guild.id):
            # 24/7: stay put, silently, even with nobody left in the room.
            return

        # One wait at a time, and a full one each time the room empties again.
        if player.leaving is not None:
            return
        player.leaving = waiting = object()
        await asyncio.sleep(EMPTY_ROOM_SECONDS)
        if player.leaving is not waiting:
            return
        player.leaving = None

        # The session may have ended (and a new one started) during the sleep:
        # disconnecting this stale Player would tear down the NEW one, since
        # Lavalink and discord.py both key the voice client by guild.
        if member.guild.voice_client is not player:
            return
        channel = player.channel
        if channel is None:
            return
        if any(not m.bot for m in channel.members):
            return
        if self._is_247_active(channel.guild.id):  # turned on during the wait
            return

        guild_id = channel.guild.id
        try:
            await player.disconnect()
        except Exception:
            log.exception("Failed to auto-disconnect from an empty channel")
        await self._drop_controller(player, guild_id)
        await self._clear(guild_id)

    # ------------------------------------------------------------------
    # Idle timeout
    # ------------------------------------------------------------------

    async def _teardown(self, player: Player) -> None:
        """Disconnect a player cleanly and drop its controller message."""
        guild = getattr(player.channel, "guild", None)
        await self._drop_controller(player, getattr(guild, "id", None))
        try:
            await player.disconnect()
        except Exception:
            log.exception("Failed to disconnect an idle player")
        if guild is not None:
            # _clear also drops the controller registry/lock entries.
            await self._clear(guild.id)

    @staticmethod
    def _is_idle(player: Player) -> bool:
        """A player is idle when paused, empty, or alone in its voice channel."""
        if player.paused:
            return True
        if player.current is None and not player.queue.tracks:
            return True
        channel = player.channel
        if channel is not None and not any(not m.bot for m in channel.members):
            return True
        return False

    def _is_247_active(self, guild_id: typing.Optional[int]) -> bool:
        """Whether 24/7 (Yasuho+ M4b) should keep ``guild_id`` connected now.

        Every check here is a plain cache read - :class:`always_on.AlwaysOnStore`
        (dict/set lookups) and :func:`resolve_guild_limits` (sonolink's own
        synchronous, defensive cache) - so this adds no ``await`` and no query
        on either hot path that calls it (the 60s idle tick, the empty-channel
        voice-state listener): a guild that never configured 24/7 pays one
        dict miss, exactly like today.

        A SUSPENDED guild (someone else disconnected the bot, or an explicit
        ``/music disconnect``/``/stop``-adjacent action - see always_on.py)
        reads as inactive here even if it is still configured and entitled:
        that is the whole mechanism that stops an auto-rejoin loop, since the
        idle/empty-channel paths that would otherwise leave the player alone
        simply see "not 24/7 right now" and fall back to normal behaviour.
        """
        if guild_id is None:
            return False
        if not self.always_on.is_enabled(guild_id):
            return False
        if self.always_on.is_suspended(guild_id):
            return False
        return resolve_guild_limits(self.bot, guild_id).music_247

    async def _apply_no_listener_stop(
        self, player: Player, guild_id: typing.Optional[int], now: float
    ) -> None:
        """24/7's one resource guard: pause a player nobody is around to hear.

        24/7 (Yasuho+ M4b) never disconnects for an empty channel or for
        being idle - callers already short-circuit that above. But a 24/7
        guild whose queue (or autoplay) keeps a track ACTUALLY PLAYING while
        the voice channel has sat empty of humans for
        ``NO_LISTENER_STOP_SECONDS`` is still paying Lavalink's full
        decode/encode cost and Discord's full voice egress for an audience
        of nobody - the real resource bill 24/7 asks for, which the empty-
        channel exception alone does not address.

        The intervention is a PAUSE, not a stop or a disconnect: it changes
        nothing else (current track, position, queue and autoplay lane all
        survive untouched - exactly as if a human had pressed the controller's
        own Pause button), and it never auto-resumes. A human who returns
        sees the panel's existing "Paused" status and presses Resume
        themselves - the same control surface pause/resume already had, not
        a new one. This also means ``_is_idle`` (which already treats a
        paused player as idle) and the 24/7 branch above keep working
        unchanged: a player this pauses is simply idle like any other paused
        24/7 session, clock reset, never torn down.

        ``no_listener_since`` is this tick's ONLY mutation point for that
        clock (no voice-state listener involved - a once-a-minute read of
        who is in the channel is resolution enough for a 15-minute bar), and
        it is reset to None, not just left alone, the moment there is
        nothing to time: a listener is present, nothing is playing, or the
        player is already paused (by this guard or by a human) - so a guild
        that regains a listener gets a FRESH window if it is ever abandoned
        again, never a clock that kept running underneath.
        """
        channel = player.channel
        has_listener = channel is not None and any(
            not member.bot for member in channel.members
        )
        if has_listener or player.current is None or player.paused:
            player.no_listener_since = None
            return
        if player.no_listener_since is None:
            player.no_listener_since = now
            return
        if now - player.no_listener_since < NO_LISTENER_STOP_SECONDS:
            return
        try:
            await player.pause()
        except Exception:
            log.exception("Failed to pause an unattended 24/7 player")
            return
        player.no_listener_since = None
        log.info(
            "MUSIC-247-IDLE-STOP guild=%s after=%ss",
            guild_id,
            NO_LISTENER_STOP_SECONDS,
        )
        # Make it visible right away rather than waiting on refresh_progress's
        # own change-key heuristic, which compares POSITION/duration and can
        # easily see no change on the very tick that just froze them - the
        # controller must show "Paused" the moment this guard acts, not
        # whenever the progress bar next happens to redraw. One edit to the
        # EXISTING message, no new message, no ping (allowed_mentions.none()
        # on every controller edit).
        controller = getattr(player, "controller", None)
        if controller is not None:
            await controller._rerender()

    @tasks.loop(seconds=60)
    async def _idle_check(self) -> None:
        """Disconnect players that have stayed idle longer than ``IDLE_TIMEOUT``."""
        try:
            now = time.monotonic()
            # Panels to advance this tick, collected here and refreshed together
            # once the (fast, local) idle bookkeeping is done - see
            # refresh_progress_bars for why the edits must not be serialised.
            pending: typing.List[typing.Tuple[Player, typing.Any]] = []
            # Players whose persisted state to refresh this tick, collected here
            # and written together afterwards - see _persist_snapshots for why
            # the upserts must not be serialised.
            snapshots: typing.List[Player] = []
            # Players torn down during this pass, by identity. Their music_state
            # row was just DELETED by _clear, so a snapshot collected earlier in
            # the same tick must never be written back: doing so would resurrect
            # a dead player and the next restart would rejoin its channel.
            torn_down: typing.Set[int] = set()
            for voice_client in list(self.bot.voice_clients):
                if not isinstance(voice_client, Player):
                    continue
                # Refresh the persisted snapshot: volume / loop / pause / position
                # drift between the event-driven snapshots.
                if voice_client.current is not None:
                    snapshots.append(voice_client)
                    # Same tick advances the now-playing progress bar. The view
                    # itself decides whether anything moved, so an unchanged bar
                    # (paused player, live stream, long track between segments)
                    # posts no edit.
                    controller = getattr(voice_client, "controller", None)
                    if controller is not None:
                        pending.append((voice_client, controller))
                guild_id = playerinfo.guild_id_of(voice_client)
                if self._is_247_active(guild_id):
                    # 24/7: never time out for idleness or an empty channel -
                    # that is the whole feature. Reset the clock rather than
                    # freezing it, so a guild that loses 24/7 mid-session
                    # (expiry, a revocation) starts a FRESH IDLE_TIMEOUT
                    # countdown from the next tick, instead of disconnecting
                    # the instant it stops being entitled because the clock
                    # had already been running underneath for however long
                    # 24/7 was masking it.
                    voice_client.idle_since = None
                    # The one thing 24/7 does NOT get a pass on: an actively
                    # STREAMING player nobody is around to hear. See the
                    # method's own docstring for why this is a separate
                    # check from _is_idle above.
                    await self._apply_no_listener_stop(voice_client, guild_id, now)
                    # Safety net for a bare join / restore / failed refill:
                    # an idle 24/7 room with a listener gets its playlist.
                    self._kick_radio247_if_idle(voice_client, guild_id, now)
                    continue
                if self._is_idle(voice_client):
                    if voice_client.idle_since is None:
                        voice_client.idle_since = now
                    elif now - voice_client.idle_since >= IDLE_TIMEOUT:
                        log.info(
                            "Disconnecting idle player in guild %s",
                            getattr(voice_client.channel, "guild", None),
                        )
                        await self._teardown(voice_client)
                        torn_down.add(id(voice_client))
                else:
                    voice_client.idle_since = None
            # Write every surviving snapshot at once (a paused player can be both
            # snapshotted and torn down in the SAME pass, and the teardown wins).
            await self._persist_snapshots(
                [player for player in snapshots if id(player) not in torn_down]
            )
            # Advance every surviving panel at once. A player torn down above has
            # had its controller dropped (and its message deleted), so it is
            # filtered out here rather than edited into a 404.
            await refresh_progress_bars(
                [
                    controller
                    for player, controller in pending
                    if getattr(player, "controller", None) is controller
                ]
            )
            # Quota-stats heartbeat: fold the whole registry into one INFO line
            # about every QUOTA_LOG_INTERVAL, and only when something has actually
            # happened, so an idle process stays silent.
            if now - self._last_quota_log >= QUOTA_LOG_INTERVAL:
                self._last_quota_log = now
                stats = self.quotas.stats()
                if effects.stats_are_nonzero(stats):
                    log.info("Music quota stats: %s", effects.format_quota_stats(stats))
            # Safety net for the linked-playlist sweep series (hourly, one cheap
            # idempotent statement): see PlaylistSyncMixin._rearm_with_retry.
            await self._ensure_sync_timer_hourly(now)
        except Exception:
            log.exception("idle-timeout loop iteration failed")

    @_idle_check.before_loop
    async def _before_idle_check(self) -> None:
        await self.bot.wait_until_ready()
        # Warm the 24/7 cache before the very first tick can run - ensure_loaded
        # is idempotent (one-shot internally) and also called from
        # _maybe_restore, so whichever runs first actually hits the database.
        try:
            await self.always_on.ensure_loaded(self.bot.db_pool)
        except Exception:
            log.exception("Failed to load 24/7 settings before the idle loop started")

    @_idle_check.error
    async def _idle_check_error(self, error: BaseException) -> None:
        log.exception("idle-timeout loop crashed; restarting", exc_info=error)
        self._idle_check.restart()

    # ------------------------------------------------------------------
    # Startup restore (survive a restart)
    # ------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Resume players left behind by a restart, exactly once.

        ``on_ready`` can fire repeatedly on reconnects, so a flag keeps this to a
        single run. The node usually connects in the background now (see
        core.py's ``_supervise_lavalink``), well after this fires - the real
        trigger for the common case is ``on_sonolink_node_ready`` below; this
        listener only covers the node happening to already be connected by the
        time discord.py's own READY lands (both call the same one-shot guard).
        """
        await self._maybe_restore()

    @commands.Cog.listener()
    async def on_sonolink_node_ready(self, event) -> None:
        """Node connect (first connect or a reconnect) - persist + maybe restore.

        This fires once per successful connect, including every reconnect, so
        it is the only reliably-ordered trigger for the restore now that the
        node connects on its own background schedule instead of inline in
        ``setup_hook``: ``on_ready`` above may well have already happened by
        the time this does. ``_maybe_restore`` is shared and one-shot, so
        whichever of the two fires second is a no-op.
        """
        # save_session already swallows and logs its own DB errors (diagnostics
        # only - nothing reads this back yet), so a hiccup here never blocks
        # the restore below.
        await music_state.save_session(
            self.bot.db_pool, music_state.MUSIC_NODE_ID, event.session_id
        )
        # Captured BEFORE _maybe_restore (which flips it True on its one run):
        # True here means the startup restore already happened, so THIS
        # node_ready is a genuine RECONNECT, not the first connect - see
        # _rejoin_247_after_reconnect for why every live session needs a
        # rejoin pass for one of those and not the other.
        was_restored = self._restored
        await self._maybe_restore()
        # A RESUMED session kept every player alive on the node, so there is
        # nothing to rebuild - the rejoin pass force-disconnects first and would
        # cut healthy sessions. Never true with resume_timeout=0 (core.py),
        # but the pass must not depend on that setting staying as it is.
        if was_restored and not getattr(event, "resumed", False):
            await self._rejoin_247_after_reconnect()

    async def _maybe_restore(self) -> None:
        """Run the one-shot startup restore from whichever trigger fires first.

        Both ``on_ready`` and ``on_sonolink_node_ready`` call this. The flag is
        set BEFORE the first ``await`` below, so if both fire on the same event
        loop tick (no ``await`` happens between the flag check and the set),
        only one of them can pass the guard and start the restore - the other
        sees ``_restored`` already True.
        """
        if self._restored:
            return
        if not self.bot.is_ready():
            # Too early: wait for discord.py's own READY as well.
            return
        if not self._nodes_connected():
            # Try again on the next trigger, once a node has connected.
            return
        self._restored = True
        try:
            await self.always_on.ensure_loaded(self.bot.db_pool)
        except Exception:
            log.exception("Failed to load 24/7 settings before the startup restore")
        try:
            await self._restore_players()
        except Exception:
            log.exception("Music startup restore failed")
        try:
            await self._restore_247_bare_joins()
        except Exception:
            log.exception("24/7 startup bare-join pass failed")
        finally:
            self._restore_done = True
            self._radio247_after_restore()

    def _radio247_after_restore(self) -> None:
        """Stock the 24/7 playlist lane of every restored player at once.

        A restored track comes back untagged (blobs carry no extras), so its
        track_start trigger already ran behind the closed gate: without this,
        the track after it would be a native recommendation. Cache reads only.
        """
        now = time.monotonic()
        for player in list(getattr(self.bot, "voice_clients", ()) or ()):
            if not isinstance(player, Player):
                continue
            try:
                guild_id = playerinfo.guild_id_of(player)
                if player.current is None:
                    self._kick_radio247_if_idle(player, guild_id, now)
                elif self._radio247_may_refill(player, guild_id, now) and (
                    radio247_lane_count(player.queue) < RADIO247_LOW_WATER
                ):
                    self._schedule_radio247_refill(player, guild_id)
            except Exception:
                log.exception("24/7 playlist post-restore refill failed")

    async def _restore_players(self) -> None:
        """Rejoin and resume every recently-active player, bounded-concurrently.

        Restores run in parallel but capped at ``RESTORE_CONCURRENCY`` so a large
        fleet cannot fire a burst of voice reconnects at Discord's rate limits;
        each restore is isolated so one failure never sinks the others.
        """
        rows = await music_state.load_all_states(self.bot.db_pool)
        if not rows:
            return
        await self._restore_rows(rows)
        log.info("Music restore complete: processed %d player(s)", len(rows))

    async def _restore_rows(self, rows, *, torn_down=None) -> None:
        """Run :meth:`_restore_one` over ``rows``, bounded and isolated.

        ``torn_down`` maps guild id -> the stale Player the reconnect pass just
        disconnected. A guild whose voice client is by now another Player got
        a new session (someone ran /play once the bot left) and is skipped,
        checked when its restore starts, so the old row never replaces it.
        """
        now = datetime.now(timezone.utc)
        semaphore = asyncio.Semaphore(RESTORE_CONCURRENCY)

        async def _guarded(row) -> None:
            async with semaphore:
                if torn_down is not None:
                    guild = self.bot.get_guild(row["guild_id"])
                    live = getattr(guild, "voice_client", None)
                    if isinstance(live, Player) and live is not torn_down.get(
                        row["guild_id"]
                    ):
                        return
                try:
                    await self._restore_one(row, now)
                except Exception:
                    log.exception(
                        "Failed to restore music for guild %s", row["guild_id"]
                    )

        await asyncio.gather(*(_guarded(row) for row in rows))

    async def _restore_one(self, row, now: datetime) -> None:
        """Cold-restore a single guild's playback, or forget a stale/unusable row.

        Rejoins the voice channel and replays the saved track at the
        extrapolated position, leaving exactly one fresh, working controller -
        PAUSED rather than actually playing when the voice channel is empty
        (24/7's own case; see the ``restore_paused`` local below), so a
        restart of a 24/7 fleet never comes back streaming to empty rooms.
        """
        guild_id = row["guild_id"]

        age = (now - row["updated_at"]).total_seconds()
        if age > RESTORE_MAX_AGE or not row["current_track"]:
            await self._clear(guild_id)
            return

        guild = self.bot.get_guild(guild_id)
        channel = guild.get_channel(row["voice_channel_id"]) if guild else None
        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            await self._clear(guild_id)
            return

        # Nobody left to listen -> do not rejoin. 24/7 (Yasuho+ M4b) is the
        # one exception: the whole point of the feature is staying connected
        # (and, at restart, rejoining) even when the room has emptied out -
        # see always_on.py. This same check, reused unchanged, is also what
        # the node-reconnect rejoin pass runs through (_admit_and_join),
        # so a 24/7 guild resumes there too even if the channel is empty right
        # now.
        channel_has_listener = any(not m.bot for m in channel.members)
        if not channel_has_listener and not self._is_247_active(guild_id):
            await self._clear(guild_id)
            return

        home_text = (
            guild.get_channel(row["home_channel_id"])
            if row["home_channel_id"]
            else None
        )
        home_text = home_text if isinstance(home_text, discord.abc.Messageable) else None
        # Fall back to the voice channel's own text chat when the saved home text
        # channel is missing / unresolved / was never persisted. A VoiceChannel
        # is Messageable, so the controller still lands somewhere sensible; a
        # None home used to skip BOTH the stale-delete and the controller post,
        # leaving the guild with only the dead pre-restart controller.
        home = home_text if home_text is not None else channel
        dj = guild.get_member(row["dj_id"]) if row["dj_id"] else None
        loop_mode = _int_to_loop(row["loop_mode"])

        # Drop the now-dead controller from before the restart, so its buttons
        # (bound to the old process) do not linger unresponsive. Use home (with
        # the voice fallback applied): that is the same channel resolution the
        # previous run used to post it, so a controller posted into the voice
        # chat is deleted too, not just one in the saved text channel.
        stale_id = row["controller_message_id"]
        if stale_id:
            try:
                await home.get_partial_message(stale_id).delete()
            except (discord.HTTPException, AttributeError):
                pass

        # Decode the exact tracks (no re-search) in ONE round trip to Lavalink:
        # the current track first, then the queue. Only an undecodable CURRENT
        # track drops the session; a bad queued blob is just skipped.
        decoded = await decode_blobs(
            self.bot.sl_client, [row["current_track"], *(row["queue"] or [])]
        )
        if not decoded or decoded[0] is None:
            await self._clear(guild_id)
            return
        current = decoded[0]
        # The queue had ended by itself: nothing to resume, only its last seconds. A
        # 24/7 session goes on: its playlist is not in the saved queue.
        if _had_ended(row, current, now) and not self._is_247_active(guild_id):
            await self._clear(guild_id)
            return
        queue_tracks = [track for track in decoded[1:] if track is not None]

        # Read the guild's SponsorBlock choice BEFORE connecting: the categories
        # PUT below is the only birth configuration a restore applies, and doing
        # the settings read here keeps the connect -> wire-up sequence free of any
        # new await, so the window in which a player exists without its .home /
        # .dj is exactly the one that already existed.
        sponsorblock_on = await guild_config.sponsorblock_enabled(
            self._settings_pool(), guild_id
        )

        # Rejoin and replay at the extrapolated position. The track_start event
        # posts a fresh controller, but a track restored in a paused state (or a
        # missed/late event) emits no track_start, so we also post one
        # explicitly below.
        player = guild.voice_client
        if not isinstance(player, Player):
            # Same seam as every member-driven connect: a restore that races the
            # node's websocket coming up is logged as the state it is, not as a
            # traceback (nobody is standing there to be told).
            player = await connect_player(channel, timeout=RESTORE_JOIN_TIMEOUT)
        player.home = home
        # Still nobody's choice: the voice chat fallback, and the default home of
        # a 24/7 session no member started.
        player.home_provisional = home_text is None or (
            row["dj_id"] is None and self._is_247_active(guild_id)
        )
        player.dj = dj
        # Player birth: hand the node its SponsorBlock skip categories (best-effort,
        # backgrounded so the 404 retry never stalls the restore) - unless this
        # guild turned SponsorBlock off, in which case the restored session comes
        # back with segment skipping disarmed, like a fresh one would.
        #
        # The rest of a restore is deliberately NOT re-configured from the guild
        # settings: the persisted volume and autoplay mode below are THIS session's
        # own live state, and a cold restart must resume the session it saved, not
        # reset it to the server defaults.
        if sponsorblock_on:
            sponsorblock.schedule_apply(player)
        player.queue.mode = loop_mode
        # Restores obey the cap too, defensively: a snapshot written by a build
        # from before MAX_QUEUE_TRACKS existed can carry more rows than the cap
        # now allows, and the restore must not be the one path that quietly
        # reintroduces an unbounded queue. Silent by design - a cold restore
        # speaks through the controller it reposts, not through chat, and there
        # is no invoker standing there to tell.
        restored, dropped = fit_queue_additions(player.queue, queue_tracks or [])
        for track in restored:
            player.queue.put(track)
        if dropped:
            log.warning(
                "Restore for guild %s dropped %d queued track(s) over the %d cap",
                guild_id,
                dropped,
                MAX_QUEUE_TRACKS,
            )
        # Restore the persisted session autoplay mode so a cold restart resumes
        # with the same behaviour. Defensive ON default if the column somehow
        # predates this row (it is added by schema.sql's additive migration).
        _set_autoplay(
            player, bool(row["autoplay"]) if "autoplay" in row else True
        )
        # Restore the radio station so the controller shows its picker again and
        # the refill keeps the genre going. Validate the key still exists in the
        # catalog (a genre could be retired between versions), else drop to None.
        radio_key = row["radio_genre"] if "radio_genre" in row else None
        player.radio_genre = radio_key if radio_key in vibes.GENRES_BY_KEY else None

        position = music_state.extrapolate_position(
            row["position_ms"],
            row["updated_at"],
            now,
            paused=row["paused"],
            length_ms=getattr(current, "length", None),
        )
        # An empty-channel restore only gets here because 24/7 is active (the
        # gate above already refused one for any other guild). Rejoining is
        # right - that is the feature - but STARTING the restored track is
        # exactly the no-listener-stop gap this lot closes: a cold restart
        # must not come back blasting audio into an empty room any more than
        # a live session is allowed to keep doing it (_apply_no_listener_stop).
        # The position above is still extrapolated from the row's OWN paused
        # flag (whether it was really playing when it was last saved) - this
        # only overrides whether playback STARTS now, so Resume lands at the
        # correct spot whichever reason it was held back for.
        restore_paused = bool(row["paused"]) or not channel_has_listener
        if restore_paused and not row["paused"]:
            log.info(
                "24/7 restore for guild %s started paused: voice channel is empty",
                guild_id,
            )
        # The row's own effect (including none) wins over the server default.
        # Set BEFORE play(): its TrackStart can arrive ahead of the REST reply.
        player.default_effect_done = True
        await player.play(
            current,
            start=position,
            paused=restore_paused,
            # None-check, not "or 100": volume 0 is legitimate (muted) and must
            # not come back at full blast after a restart.
            volume=100 if row["volume"] is None else int(row["volume"]),
        )
        # Re-apply the persisted audio effect, re-acquiring a filtered-players
        # ceiling slot. A stale/unknown key is dropped (resolve_preset -> None);
        # a FULL ceiling skips the effect and keeps playing, holding no slot -
        # the session simply plays unfiltered until one frees and it is re-picked.
        effect_key = row["effect"] if "effect" in row else None
        if effect_key and effects.resolve_preset(effect_key) is not None:
            result = await effects.apply_preset(
                player, effect_key, quotas=self.quotas
            )
            if result == effects.RESULT_CEILING_FULL:
                log.info(
                    "Effect '%s' skipped on restore for guild %s: filtered-player "
                    "ceiling full",
                    effect_key,
                    guild_id,
                )
            elif result == effects.RESULT_OK:
                log.info("Restored effect '%s' for guild %s", effect_key, guild_id)

        # Post the controller explicitly: track_start may not fire at all for a
        # track restored paused, which used to leave no working controller.
        # dedupe=True lets _send_controller's per-guild lock resolve the race
        # with a track_start that DID fire, whichever lands first - the second
        # poster keeps the first one's message instead of duplicating it.
        await self._send_controller(player, dedupe=True)
        log.info(
            "Cold-restored music in guild %s at %dms (home_id=%s, home=%s, controller=%s)",
            guild_id,
            position,
            row["home_channel_id"],
            "text" if home_text is not None else "voice-fallback",
            "ok" if player.controller is not None else "missing",
        )

    # ------------------------------------------------------------------
    # 24/7 music (Yasuho+ M4b): restore at boot, rejoin after a Lavalink
    # reconnect, and the shared bounded-concurrency / global-ceiling admission
    # the two share.
    # ------------------------------------------------------------------

    async def _restore_247_bare_joins(self) -> None:
        """Boot-time pass: silently join every entitled, non-suspended 24/7
        guild that ``_restore_players`` above did not already reconnect.

        A guild with a saved, fresh ``music_state`` row was just handled by
        the normal cold-restore path (now 24/7-aware itself - see
        ``_restore_one``'s empty-channel exception). This pass only picks up
        the other two cases: a 24/7 guild with NO saved row (nothing was
        playing when the bot went down - "one without a queue just joins",
        per the spec), and one whose row WAS too stale to resume
        (``RESTORE_MAX_AGE``) and got cleared. Either way, by the time this
        runs, such a guild has no voice client yet.
        """
        await self.always_on.ensure_loaded(self.bot.db_pool)
        rows = await music_state.load_all_states(self.bot.db_pool)
        by_guild = {row["guild_id"]: row for row in rows}
        candidates = []
        for guild_id in self.always_on.ordered_guild_ids():
            if not self._is_247_active(guild_id):
                continue
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                # Soft skip, not an auto-off: at boot this is as likely to be
                # a guild this shard has not finished chunking in yet as it
                # is a genuine departure - a real departure is handled by
                # on_guild_remove (always_on.py's module docstring) and the
                # 30-day purge, never by disabling a paying guild's feature
                # on a cache-not-ready race. The next reconnect/restart tries
                # again.
                continue
            if isinstance(guild.voice_client, Player):
                continue  # already reconnected above
            candidates.append(guild_id)
        await self._admit_and_join(candidates, by_guild, label="boot")

    async def _rejoin_247_after_reconnect(self) -> None:
        """After a Lavalink node RECONNECT (not the first connect), rebuild
        every session whose player the node drop killed server-side.

        core.py's node is created with ``resume_timeout=0`` (no cross-restart
        OR cross-reconnect session resume), so when the node comes back every
        in-flight player's LAVALINK-side state is gone even though the local
        ``Player`` object is usually still sitting in ``bot.voice_clients``
        (sonolink's own ``node.close()`` never tears a player's DISCORD voice
        connection down - only the Lavalink-side registration is lost; see
        ``cogs/music/always_on.py`` for the disconnect-classification this
        pairs with). Patching that zombie object risks silently doing nothing
        if its node-side state really is gone, so every admitted guild is
        force-disconnected FIRST (a clean local slate - ``classify_player_
        disconnect`` reads this as ``MANUAL``, never a suspend-worthy
        external disconnect) and then rejoined exactly like a cold restore:
        with its saved queue/position if ``music_state`` still has a fresh
        row, bare otherwise.

        A guild WITHOUT 24/7 that still holds a music Player gets the same
        force-disconnect and then only the saved-row restore: no bare join,
        no 24/7 ceiling, and ``_restore_one``'s listener check drops it when
        nobody is left in the room. Left alone, it would stay connected and
        silent, its panel ticking on local time, with no track_end ever
        coming to end it.

        Guarded against overlapping itself (``_reconnect_rejoin_running``) so
        a rapid flap of node_ready events cannot run two passes at once. A
        node_ready that lands WHILE a pass runs is not dropped: it means the
        node changed session again, so the players this pass just built may
        already be dead - one more pass runs right after (a flag, not a
        queue: any number of overlapping events collapse into one rerun).
        """
        if self._reconnect_rejoin_running:
            self._reconnect_rejoin_again = True
            return
        self._reconnect_rejoin_running = True
        try:
            while True:
                self._reconnect_rejoin_again = False
                await self._rejoin_247_pass()
                if not self._reconnect_rejoin_again:
                    break
        finally:
            self._reconnect_rejoin_running = False

    async def _rejoin_247_pass(self) -> None:
        """One reconnect-rejoin pass - see ``_rejoin_247_after_reconnect``."""
        await self.always_on.ensure_loaded(self.bot.db_pool)
        guild_ids = [
            guild_id
            for guild_id in self.always_on.ordered_guild_ids()
            if self._is_247_active(guild_id)
        ]
        # Every other live music session, and which of them had a track: a
        # queue that already ended keeps a fresh row too, and restoring it
        # would replay its last track's tail and set autoplay going.
        others = []
        playing = set()
        for voice_client in list(getattr(self.bot, "voice_clients", ()) or ()):
            if not isinstance(voice_client, Player):
                continue
            guild_id = playerinfo.guild_id_of(voice_client)
            if guild_id is not None and guild_id not in guild_ids + others:
                others.append(guild_id)
                if voice_client.current is not None:
                    playing.add(guild_id)
        if not guild_ids and not others:
            return
        log.info(
            "Lavalink node reconnected; re-checking %d 24/7 and %d other guild(s)",
            len(guild_ids),
            len(others),
        )
        # Loaded BEFORE the _clear below deletes the rows: _restore_one
        # rebuilds each session from this in-memory copy.
        rows = await music_state.load_all_states(self.bot.db_pool)
        by_guild = {row["guild_id"]: row for row in rows}
        # Where each player really was before the reset. A moderator may have
        # moved the bot during this session, and the rule is to stay where it
        # was put - the bare rejoin below must not drag it back to the
        # configured channel just because the node blinked.
        current_channels: typing.Dict[int, typing.Any] = {}
        torn_down: typing.Dict[int, typing.Any] = {}
        for guild_id in guild_ids + others:
            guild = self.bot.get_guild(guild_id)
            existing = getattr(guild, "voice_client", None) if guild else None
            if isinstance(existing, Player):
                current_channels[guild_id] = getattr(existing, "channel", None)
                torn_down[guild_id] = existing
                try:
                    await existing.disconnect(force=True)
                except Exception:
                    log.exception(
                        "Failed to clear a stale player for guild %s",
                        guild_id,
                    )
                await self._drop_controller(existing, guild_id)
                await self._clear(guild_id)
        await asyncio.gather(
            self._admit_and_join(
                guild_ids, by_guild, label="reconnect", channels=current_channels
            ),
            self._restore_rows(
                [by_guild[guild_id] for guild_id in playing if guild_id in by_guild],
                torn_down=torn_down,
            ),
        )

    async def _admit_and_join(
        self,
        guild_ids: typing.List[int],
        by_guild: typing.Dict[int, typing.Any],
        *,
        label: str,
        channels: typing.Optional[typing.Dict[int, typing.Any]] = None,
    ) -> None:
        """Admit ``guild_ids`` under the global 24/7 ceiling, then join them
        bounded-concurrently (``RESTORE_CONCURRENCY``), reusing the saved
        queue (``_restore_one``) when ``by_guild`` has a fresh row for a
        guild, or a bare join (``_bare_join_247``) otherwise.

        The bare join is ALSO the fallback when a saved row exists but
        ``_restore_one`` gave up on it (row older than ``RESTORE_MAX_AGE`` -
        the common case for an idle 24/7 server whose queue ended a while
        ago, since a natural queue end never clears the row - an undecodable
        track, a deleted channel in the row): a 24/7 server rejoins with or
        without something to resume. ``channels`` optionally maps a guild to
        the voice channel the bot was in a moment ago (see
        ``_rejoin_247_pass``), preferred over the configured one.

        Oldest-enabled guilds are admitted first (``ordered_guild_ids``'s
        order, preserved by both callers): the two-layer story is one channel
        per guild (enforced at enable time) and this GLOBAL ceiling
        (``MAX_247_SESSIONS``) on top, and an existing session is kept over
        admitting a new one past the cap - the same "oldest stays" posture
        the rest of this codebase's commercial limits already use.
        """
        if not guild_ids:
            return
        budget = max(
            0,
            always_on.MAX_247_SESSIONS
            - always_on.count_active_sessions(self.bot, self.always_on),
        )
        admitted = guild_ids[:budget]
        skipped = len(guild_ids) - len(admitted)
        if skipped:
            log.warning(
                "MUSIC-247-CEILING skipped=%d admitted=%d max=%d label=%s",
                skipped,
                len(admitted),
                always_on.MAX_247_SESSIONS,
                label,
            )
        if not admitted:
            return

        semaphore = asyncio.Semaphore(RESTORE_CONCURRENCY)
        now = datetime.now(timezone.utc)

        async def _guarded(guild_id: int) -> None:
            async with semaphore:
                try:
                    row = by_guild.get(guild_id)
                    if row is not None:
                        await self._restore_one(row, now)
                    guild = self.bot.get_guild(guild_id)
                    if not isinstance(
                        getattr(guild, "voice_client", None), Player
                    ) and self._is_247_active(guild_id):
                        await self._bare_join_247(
                            guild_id, channel=(channels or {}).get(guild_id)
                        )
                except Exception:
                    log.exception(
                        "24/7 %s rejoin failed for guild %s", label, guild_id
                    )

        await asyncio.gather(*(_guarded(guild_id) for guild_id in admitted))

    async def _bare_join_247(
        self, guild_id: int, *, channel: typing.Any = None
    ) -> None:
        """Silently join a 24/7 guild's configured channel with no queue.

        ``channel`` (the room the bot was just in, see ``_rejoin_247_pass``)
        wins over the configured one while it still resolves in this guild.
        """
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return
        voice_types = (discord.VoiceChannel, discord.StageChannel)
        if not (
            isinstance(channel, voice_types)
            and guild.get_channel(channel.id) is channel
        ):
            channel_id = self.always_on.channel_id(guild_id)
            channel = guild.get_channel(channel_id) if channel_id else None
            if not isinstance(channel, voice_types):
                await self._turn_off_247(guild_id, reason="channel-deleted")
                return
        channel_id = channel.id
        # discord.py joins over the GATEWAY (change_voice_state), which never
        # answers "forbidden", so the Forbidden branch below can never see a
        # missing Connect. Ask first: it is the one refusal that turns 24/7 off.
        if not _bot_can_join(guild, channel):
            await self._turn_off_247(guild_id, reason="no-permission")
            return
        try:
            player = await connect_player(channel)
        except VoiceConnectFailed:
            # No Lavalink node ready yet, a timeout, a full channel...: nothing
            # that should turn 24/7 off, and connect_player has logged it. The
            # next reconnect/restart trigger tries again.
            return
        except discord.Forbidden:
            await self._turn_off_247(guild_id, reason="no-permission")
            return
        except discord.HTTPException:
            log.warning(
                "24/7 bare join failed for guild %s (Discord HTTP error)",
                guild_id,
                exc_info=True,
            )
            return
        # The controller needs a channel; the first member to use the player from
        # another one takes it over (see player.claim_home).
        player.home = channel
        player.home_provisional = True
        await self._apply_server_defaults(player)
        log.info("24/7 bare-joined guild %s in channel %s", guild_id, channel_id)

    async def _turn_off_247(self, guild_id: int, *, reason: str) -> None:
        """Disable 24/7 for ``guild_id`` and log the one greppable line.

        Used for the three auto-off triggers the feature can detect on its
        own: the configured channel no longer resolves ("channel-deleted",
        checked both when we are about to join and reactively when Discord
        force-closes the voice call - see ``on_sonolink_player_disconnect``),
        and a refused connect ("no-permission"). A guild that is merely not
        entitled right now, or whose guild object is not in cache yet, is NOT
        turned off here - see ``_is_247_active`` and ``_restore_247_bare_joins``.
        """
        try:
            await self.always_on.disable(self.bot.db_pool, guild_id)
        except Exception:
            log.exception(
                "Failed to persist 24/7 auto-off for guild %s (reason=%s)",
                guild_id,
                reason,
            )
            return
        log.warning("MUSIC-247-OFF guild=%s reason=%s", guild_id, reason)

    @commands.Cog.listener()
    async def on_sonolink_player_disconnect(self, player: Player, event) -> None:
        """Retire a session no call site of ours ended, then decide 24/7.

        Our own disconnects (:data:`always_on.OWN`: ``/music disconnect``, the
        idle teardown, the empty-channel auto-leave, the 24/7 rejoin pass)
        already drop the controller and ``_clear`` at their call site. A
        disconnect nothing of ours initiated - Discord ending the call
        (:data:`always_on.EXTERNAL`: a moderator kick, 4014/4022), or a
        Lavalink failure (NODE/UNKNOWN) - reaches no such call site, so it is
        cleared here: otherwise its ``music_state`` row lets a restart rejoin
        and replay, and its effect slot leaks. NODE/UNKNOWN keep the row of a
        24/7 guild: ``_rejoin_247_after_reconnect`` restores the queue from it.

        Then, for 24/7 only, :data:`always_on.EXTERNAL` suspends (or turns off
        when the channel is gone) - Discord itself ended the call, with
        nothing our own code decided.
        """
        guild_id = playerinfo.guild_id_of(player)
        if guild_id is None:
            return
        kind = always_on.classify_player_disconnect(event)
        guild = self.bot.get_guild(guild_id)
        # sonolink's cleanup() already took this player out of voice_clients,
        # so a Player here is a NEW session: _clear is keyed by guild and would
        # wipe its state instead.
        replaced = isinstance(getattr(guild, "voice_client", None), Player)
        if (
            kind != always_on.OWN
            and not replaced
            and (kind == always_on.EXTERNAL or not self.always_on.is_enabled(guild_id))
        ):
            await self._drop_controller(player, guild_id)
            await self._clear(guild_id)
        if not self.always_on.is_enabled(guild_id) or kind != always_on.EXTERNAL:
            return
        channel_id = self.always_on.channel_id(guild_id)
        channel = guild.get_channel(channel_id) if guild and channel_id else None
        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            await self._turn_off_247(guild_id, reason="channel-deleted")
            return
        if self.always_on.suspend(guild_id):
            log.info(
                "24/7 suspended for guild %s (disconnected by someone else)",
                guild_id,
            )

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        """Drop a departed guild's 24/7 setting from the cache right away.

        The row itself survives the usual 30-day grace purge
        (tools/retention.py), same as every other guild-scoped table - this
        only keeps the IN-MEMORY cache (ceiling counts, the restore/reconnect
        candidate lists) from holding a guild we can no longer reach the
        instant it leaves, rather than waiting on a cache that is only ever
        reloaded at process start.
        """
        if self.always_on.is_enabled(guild.id):
            self.always_on.evict(guild.id)
            log.warning("MUSIC-247-OFF guild=%s reason=bot-removed", guild.id)

    # ------------------------------------------------------------------
    # Commands
    #
    # /music - the secondary-controls group.
    #
    # Discord caps a bot at 100 GLOBAL top-level application commands. This
    # tree had grown to 101, so whichever cog happened to load last died with
    # CommandLimitReached - in production that was cogs/utility/utility.py, and
    # /poll, /quickpoll, /snipe and /translate were simply absent. A GROUP
    # costs exactly ONE slot no matter how many subcommands it holds, and this
    # cog owned by far the most top-level commands, so folding the ten
    # secondary controls under /music hands NINE slots back with nothing
    # removed. The now-playing controller already exposes most of them as
    # buttons, so the day-to-day cost is close to zero.
    #
    # The daily drivers stay top-level and are NOT to be nested: play, queue,
    # skip, stop, pause, resume, nowplaying, volume.
    #
    # Every folded command keeps its prefix form: the "prefix compatibility"
    # block right after the group re-declares each old name and alias as a root
    # PREFIX-ONLY command, which registers no application command and so costs
    # no slot.
    # ------------------------------------------------------------------

    @commands.hybrid_group(name="music")
    @commands.guild_only()
    async def music(self, ctx: commands.Context) -> None:
        """Secondary music controls: seek, loop, shuffle, lyrics, effects..."""
        if ctx.invoked_subcommand is None:
            await ctx.send(
                _(
                    "Secondary music controls (the everyday ones - play, queue, "
                    "skip, pause, resume, stop, volume, nowplaying - stay on "
                    "their own):\n"
                    "- `{p}music search <query>` - browse tracks and albums\n"
                    "- `{p}music seek <position>` - jump within the track\n"
                    "- `{p}music previous` - replay the previous track\n"
                    "- `{p}music shuffle` - shuffle the queue\n"
                    "- `{p}music loop <mode>` - loop track, all, or off\n"
                    "- `{p}music clearqueue` - empty the upcoming queue\n"
                    "- `{p}music played` - what this session has played\n"
                    "- `{p}music lyrics` - lyrics for the current track\n"
                    "- `{p}music filter <preset>` - apply an audio effect\n"
                    "- `{p}music disconnect` - leave the voice channel"
                ).format(p=ctx.clean_prefix)
            )

    @commands.hybrid_command(name="play", aliases=["p"])
    @commands.guild_only()
    @app_commands.describe(query="A song name or URL to search for and play.")
    async def play(
        self, ctx: commands.Context, *, query: typing.Optional[str] = None
    ) -> None:
        """Play a track or playlist, or add it to the queue.

        Called with no query this re-posts the now-playing controller when
        something is playing; otherwise it opens the "choose your vibe" picker
        (when you are in a voice channel) or an auto-updating join-a-channel
        prompt (when you are not).
        """
        if not query or not query.strip():
            await self._play_no_query(ctx)
            return

        # Opt-in search picker: for a NON-URL slash query when the member enabled
        # it, this shows the top matches and returns True (fully handled). It
        # returns False for a URL, a prefix invocation or the preference OFF (the
        # default), so the two lines below run byte-identically to before.
        if await self._turn_away(ctx):
            return
        if await search.maybe_play_picker(self, ctx, query):
            return

        await ctx.defer()
        await self._play_query(ctx, query, keep_as=query)

    @music.command(name="search")
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.user)
    @app_commands.describe(
        query="What to search for - a song, album, artist or playlist."
    )
    async def search_cmd(self, ctx: commands.Context, *, query: str) -> None:
        """Browse tracks, albums, artists and playlists, and queue any of them.

        Opens an ephemeral tabbed browser powered by the LavaSearch plugin. No
        voice channel is needed to browse; you are only asked to join when you
        pick something to play.
        """
        await search.run_search(self, ctx, query)

    async def _repost_controller(
        self, ctx, player: Player, *, may_read_elsewhere: bool = False
    ) -> None:
        """Re-post the now-playing controller, moving its home ONLY if allowed.

        The shared body of ``/nowplaying`` and a bare ``/play`` on a live session.
        Both used to assign ``player.home = ctx.channel`` unconditionally, so ANY
        member - not in the voice channel, no permissions, from any channel they
        could type in - could drag a live session's controller into a channel of
        their choosing, or bury it in one nobody reads, and every later
        announcement (track starts, failures, votes) followed it there for the
        rest of the session.

        Moving the session's output is now gated exactly like driving it
        (:meth:`_may_rebind_home`). Two cases need no gate at all and keep the
        old behaviour for everyone: a session with no home yet (nothing to steal)
        and an invocation from the home channel itself (the controller is simply
        re-posted where it already lives, which is the everyday case). A home nobody
        chose (24/7) goes to the first listener in the voice channel. Only another
        genuine MOVE is gated, and a member who may not move it is not stonewalled
        - they get pointed at the channel the session already speaks in, in the
        wording ``/play <query>`` has always used for the same fact, and the live
        session does not budge.

        THE MOVE IS GATED, THE READ IS NOT. Gating both cost a legitimate
        listener - somebody sitting in the voice channel who simply is not the DJ
        - the controller they had every right to look at, from anywhere but the
        home channel. ``may_read_elsewhere`` splits the two: with it, a refused
        MOVE still hands the invoker a PRIVATE copy of the controller. It is
        ephemeral (nobody else's channel is touched), it is never registered as
        the session's controller (``player.controller`` and the cog registry keep
        pointing at the live one in ``home``), and it carries a finite timeout
        because nothing ever deletes an ephemeral message.

        Its controls are DISABLED, which is what keeps this a read. Two reasons,
        and either alone would be enough. Not being registered, the copy never
        re-renders on a track change, so a live button here would act on a panel
        showing a track that stopped playing minutes ago. And the whole finding
        was that the READ was refused, not that the drive was - handing out a
        working control surface in a channel the session was refused would be
        answering a different question. Driving the session is still exactly
        where it was: the live controller, or the commands.

        ``/nowplaying`` passes the flag because it is a read; a bare ``/play``
        does not, because it is asking to take the room over.

        A prefix invocation gets the pointer alone: ``ephemeral`` means nothing
        without an interaction, so "private copy" would in fact be a second
        public controller in a channel the session was refused.
        """
        home = getattr(player, "home", None)
        may_move = (
            home is None
            or (
                home_is_free(player)
                and is_in_player_voice(player, ctx.author)
                and not blocks.is_blocked(player, ctx.author)
            )
            or (
                home != ctx.channel
                and await self._may_rebind_home(player, ctx.author)
            )
        )
        if may_move:
            player.home = ctx.channel
            player.home_provisional = False
        if may_move or home == ctx.channel:
            await self._send_controller(player)
            if ctx.interaction is not None:
                await ctx.send(_("Here is the player."), ephemeral=True)
            return
        await ctx.send(
            _("The player is already active in {channel}.").format(
                channel=home.mention
            ),
            ephemeral=True,
        )
        if may_read_elsewhere and ctx.interaction is not None:
            # A LayoutView carries its own content, so this cannot ride along
            # with the pointer above and is sent as its own ephemeral follow-up.
            private = MusicController(
                self, player, timeout=PRIVATE_CONTROLLER_TIMEOUT
            )
            private._disable_all()
            await ctx.send(view=private, ephemeral=True)

    async def _play_no_query(self, ctx: commands.Context) -> None:
        """Handle a bare /play: repost the controller, or offer the vibe / join card.

        The already-playing branch re-posts the now-playing controller through the
        shared :meth:`_repost_controller` seam (which is what keeps a bystander
        from moving the live session's output channel). With nothing playing, a
        member in a voice channel gets the vibe picker and a member not in voice
        gets the auto-updating join prompt.
        """
        player = ctx.voice_client
        # A Playable is never tested by truthiness: sonolink's Playable defines
        # __len__ (the track length in ms) and no __bool__, so a zero-length
        # track - documented in views.py and produced by the cold-restore race -
        # is FALSY even while it is genuinely playing. Always compare to None.
        if isinstance(player, sonolink.Player) and player.current is not None:
            await self._repost_controller(ctx, player)
            return

        author = ctx.author
        if (
            isinstance(author, discord.Member)
            and author.voice is not None
            and author.voice.channel is not None
        ):
            await self._send_vibe_card(ctx)
        else:
            await self._send_join_card(ctx)

    async def _send_vibe_card(self, ctx: commands.Context) -> None:
        """Post the "choose your vibe" card, gated to the invoker."""
        view = VibeCard(self, ctx.author.id)
        view.message = await ctx.send(
            view=view, allowed_mentions=discord.AllowedMentions.none()
        )

    async def _send_join_card(
        self, ctx: typing.Any, song: typing.Optional[vibes.KeptSong] = None
    ) -> None:
        """Post the auto-updating "join a voice channel" card and arm its watch.

        With ``song`` the join plays it instead of opening the vibe card.
        """
        channels = joinable_voice_channels(ctx.guild, ctx.author)
        view = JoinVoiceCard(ctx.author.id, channels, song=song)
        view.message = await ctx.send(
            view=view, allowed_mentions=discord.AllowedMentions.none()
        )
        # Overwrites any earlier pending watch for this user in this guild, so only
        # the latest join card auto-updates.
        replaced = self._pending_watches.pop(ctx.guild.id, ctx.author.id)
        self._pending_watches.add(ctx.guild.id, ctx.author.id, view)
        if replaced is not None and replaced.song is not None:
            # It still promises a song that will not start any more.
            await replaced.remove()
        voice = ctx.author.voice
        if song is not None and voice is not None and voice.channel is not None:
            # They joined while the card was being posted, before the watch.
            await self._fire_voice_watch(ctx.author)

    async def _play_query(
        self,
        ctx,
        query: str,
        *,
        keep_as: typing.Optional[str] = None,
        replay: bool = False,
    ) -> None:
        """Search for ``query`` and queue the result - the shared /play <query> body.

        Extracted verbatim from the play command so the vibe card's "Search for
        music instead" modal runs the identical path through a minimal ctx adapter
        (:class:`_ModalPlayContext`). The caller has already deferred.

        This is the busiest user-input seam in the cog - ``/play <query>``, the
        vibe card's search modal, every ``/music search`` browser pick and every
        ``/play`` picker pick land here - so it carries BOTH of this lot's
        entry-point guards, in this order and before any state changes (the
        member's own quota comes first: the check may look a name up):

        1. the SSRF check (:meth:`_guard_query`), so a URL aimed at our own host
           never reaches Lavalink - and never even causes a voice connect;
        2. the same-voice gate on an EXISTING session, below.

        ``keep_as`` is for ``/play`` itself: out of voice, the query is kept under
        that name and starts when the member joins, instead of a plain refusal.
        ``replay`` marks that later start, already counted (tools/music_usage.py).
        """
        if not self._nodes_available():
            music_usage.refused(
                self.bot, ctx.voice_client, music_usage.SEARCH_ERROR, replay=replay
            )
            await ctx.send(
                _("Music is unavailable right now. Try again in a few minutes.")
            )
            return

        # Before joining: a refusal must not leave the bot silent in the room.
        if not replay and not self.quotas.search_user.hit(ctx.author.id):
            await ctx.send(slow_down(), ephemeral=True)
            return
        if not await self._guard_query(ctx, query):
            music_usage.refused(
                self.bot, ctx.voice_client, music_usage.NOT_FOUND, replay=replay
            )
            return
        if links.is_unknown_site(query) and not self.open_links.has_room(
            ctx.author.id, query
        ):
            await ctx.send(links.no_answer(), ephemeral=True)
            return

        player = ctx.voice_client
        # The player, once THIS request opened its session: nobody else may end it.
        start = None
        if player is None:
            if not ctx.author.voice or not ctx.author.voice.channel:
                music_usage.refused(
                    self.bot, None, music_usage.NOT_IN_VOICE, replay=replay
                )
                if keep_as is None:
                    await ctx.send(_("You must be in a voice channel first."))
                else:
                    await self._send_join_card(
                        ctx, vibes.KeptSong(query, keep_as, ctx.channel)
                    )
                return
            try:
                player = start = await music_usage.started(
                    self.bot, connect_player(ctx.author.voice.channel), replay=replay
                )
            except VoiceConnectFailed as exc:
                # Every refusal comes back already worded - see
                # player.connect_player.
                await ctx.send(exc.message)
                return
            player.dj = ctx.author
            player.home = ctx.channel
            # Player birth: autoplay seed, this guild's default volume, and the
            # SponsorBlock categories - the one shared configuration seam.
            await self._init_session(player, ctx.author)
        elif not is_in_player_voice(player, ctx.author):
            # ENQUEUEING INTO A SESSION THAT ALREADY EXISTS IS DRIVING THE ROOM.
            # Only the fresh-connect branch above is open to everyone - that is
            # how a session begins, and the connect itself already requires the
            # member to be in a voice channel. Once the bot is in a room, adding
            # to its queue is an act ON that room: without this, a member who
            # never joined could push tracks (a jingle, an air horn, a slur read
            # aloud) into a channel they are not in and cannot hear, from any
            # text channel they can type in. Same rule and same wording as every
            # other "you are not in here" refusal (``_require_player``); the
            # DJ/mod tier is deliberately NOT applied - adding a song is a
            # room-open action for the people actually listening, exactly like
            # the controller's Add-track button.
            await ctx.send(_("You must be in my voice channel to do that."))
            return
        elif blocks.is_blocked(player, ctx.author):
            await ctx.send(blocks.refusal(), ephemeral=True)
            return

        # Only refused here: a home nobody chose (24/7) is taken once something is
        # really queued, further down, not by a search that finds nothing.
        if not home_is_free(player) and player.home != ctx.channel:
            await ctx.send(
                _("The player is already active in {channel}.").format(
                    channel=player.home.mention
                )
            )
            return

        # The cap is checked BEFORE the search: a full queue cannot take this
        # result either way, so refusing here spares the node a round trip that a
        # thousand guilds could otherwise fire at it for nothing. It also leaves
        # the single-track branch below with at least one slot guaranteed.
        if queue_room_left(player.queue) <= 0:
            await ctx.send(queue_full_message())
            return

        try:
            with music_usage.lavalink_errors(music_usage.ended, self.bot, start):
                result = await self._load(query, ctx.author.id)
        except links.NoAnswer:
            await ctx.send(links.no_answer(), ephemeral=True)
            return
        except RuntimeError:
            log.exception("Track search failed: no node available")
            await ctx.send(
                _("Music is unavailable right now. Try again in a few minutes.")
            )
            return

        if result.is_error() or result.is_empty() or result.result is None:
            music_usage.ended(self.bot, start, music_usage.empty_search(result))
            await ctx.send(_("Could not find any tracks for that query."))
            return

        # Blocked while the search ran.
        if await self._turn_away(ctx):
            return

        data = result.result

        if isinstance(data, sonolink.models.Playlist):
            # A playlist is a bulk add: queue the head that fits and state the
            # tail that did not, rather than refusing a 300-track load outright
            # over the last few slots.
            queued, dropped = fit_queue_additions(player.queue, data.tracks)
            if not queued:
                # The queue filled during the search: nothing landed, so say the
                # plain refusal rather than "added the playlist (0 tracks)".
                await ctx.send(queue_full_message())
                return
            placed = await self._put_requested(player, queued, ctx.author)
            queued = placed.accepted
            if not queued:
                await ctx.send(
                    placed.refusal()
                )
                return
            # Plural-aware: the cap can truncate a playlist down to exactly ONE
            # accepted track, so "(1 tracks)" is now an ordinary outcome rather
            # than the edge case a 1-track playlist used to be. Same ngettext
            # shape the favourites path uses for the identical fact.
            # What did not fit is said nowhere else: that answer stays.
            whole = not (dropped or placed.dropped or placed.capped)
            await ctx.send(
                ngettext(
                    "Added the playlist **{name}** ({count} track) to the queue.",
                    "Added the playlist **{name}** ({count} tracks) to the queue.",
                    len(queued),
                ).format(name=data.name, count=len(queued))
                + queue_full_suffix(dropped)
                + placed.suffix(),
                **(brief_if_shown(player, ctx.channel) if whole else {}),
            )
        else:
            # Re-checked at the put: the search above is an await, so a bulk load
            # can have taken the slot the pre-search check saw.
            if queue_room_left(player.queue) <= 0:
                await ctx.send(queue_full_message())
                return
            track = data[0] if isinstance(data, list) else data
            placed = await self._put_requested(player, [track], ctx.author)
            if not placed.accepted:
                await ctx.send(
                    placed.refusal()
                )
                return
            await ctx.send(
                _("Added **{title}** by `{author}` to the queue.").format(
                    title=safetext.public_echo(track.title, limit=TITLE_ECHO_LIMIT),
                    author=safetext.code_span(track.author, limit=TITLE_ECHO_LIMIT),
                ),
                **brief_if_shown(player, ctx.channel),
            )

        # An explicit query ends radio mode: a station session becomes a normal
        # one and the controller drops its station select on the next rerender.
        player.radio_genre = None
        await self._claim_home(player, ctx.channel)
        starting = should_start_now(player)
        if starting:
            with music_usage.lavalink_errors(music_usage.ended, self.bot, start):
                await start_now(player, next_requested(player))
        await self._snapshot(player)
        if not starting:
            await refresh_panel(player)

    async def _search_genre_tracks(self, genre, seen_ids):
        """Run both curated queries, blend them and pick genre tracks (tier, list).

        Runs the trending + all-time searches, interleaves them so a session is
        neither all this month's virals nor all evergreen classics, then filters
        the blend down the mix-detector ladder excluding ``seen_ids``. A tier of
        None means a search failed and the rest gave nothing. The shared search
        core behind both the initial seed/zap (:meth:`_apply_genre`) and the
        radio refill (:meth:`_radio_refill`).
        """
        result_trending = await self._search(vibes.resolve_query(genre.query_trending))
        result_alltime = await self._search(vibes.resolve_query(genre.query_alltime))
        candidates = vibes.interleave_results(
            _normalize_result_tracks(result_trending),
            _normalize_result_tracks(result_alltime),
        )
        tier, tracks = choose_genre_tracks(
            candidates, vibes.TRACKS_PER_GENRE, seen_ids=seen_ids
        )
        if not tracks and music_usage.SEARCH_ERROR in (
            music_usage.empty_search(result_trending),
            music_usage.empty_search(result_alltime),
        ):
            tier = None
        return tier, tracks

    async def _apply_genre(self, player, genre, requester_id, *, replace):
        """Seed ``genre`` onto ``player``; the shared vibe-card / station-select core.

        Returns ``(tier, tracks)``; an empty ``tracks`` means the search found
        nothing (the caller reports it) and the player is left untouched.

        ``replace=True`` is the radio zap: purge BOTH queue lanes (the user lane
        and the hidden autoplay lane) and start the new genre immediately,
        replacing whatever was playing - without touching the cog's restore
        snapshot the way ``/stop`` would. ``replace=False`` is the start-from-
        silence path: playback only kicks off when nothing is current. Either way
        the tracks are radio-tagged and ``player.radio_genre`` is set (before the
        play, so the reposted controller shows the new station), and a fresh
        snapshot is written. The seed excludes the current track and everything
        played this session; the non-replace path also excludes what is queued
        (the replace path is about to purge it).
        """
        seen = radio_seen_ids(
            player.played_ids,
            () if replace else (getattr(t, "identifier", None) for t in player.queue.tracks),
            getattr(player.current, "identifier", None),
        )
        tier, tracks = await self._search_genre_tracks(genre, seen)
        log.info(
            "Genre seed for %s: tier %s (%d tracks, replace=%s)",
            genre.key,
            tier,
            len(tracks),
            replace,
        )
        if not tracks:
            return tier, []

        if replace:
            purge_queue_lanes(player.queue)
            # Single-track LOOP makes queue.get() re-serve the OUTGOING track
            # (its current_track survives the purge), so the zap would replay the
            # old song forever and strand the new station in the lane. A station
            # is a stream, not a one-track loop: drop LOOP to NORMAL so get()
            # serves the new genre. LOOP_ALL still serves the new track (its lane
            # is non-empty), so leave it untouched.
            if player.queue.mode == sonolink.QueueMode.LOOP:
                player.queue.mode = sonolink.QueueMode.NORMAL
        # The seed obeys the cap and RETURNS only what it queued, so both callers'
        # "({count} track(s))" line stays honest without either of them learning
        # about the cap. A zap (replace=True) purged both lanes a few lines up, so
        # it always has the full room; only a seed onto a loaded queue can be cut.
        tracks, dropped = fit_queue_additions(player.queue, tracks)
        if dropped:
            log.info(
                "Genre seed for %s trimmed by the queue cap: %d track(s) dropped",
                genre.key,
                dropped,
            )
        if not tracks:
            # Only reachable on the non-replace path (a zap purged both lanes
            # just above, so it always has the full cap to spend): the queue was
            # already full, so the caller reports "nothing found right now" and
            # the player is left exactly as it was.
            return tier, []
        tracks = [own_track(track) for track in tracks]
        for track in tracks:
            track.extras.requester = requester_id
            track.extras.radio = True
            player.queue.put(track)
        player.radio_genre = genre.key
        if replace or should_start_now(player):
            await start_now(player, next_requested(player))
        await self._snapshot(player)
        return tier, tracks

    def _schedule_radio_refill(self, player) -> None:
        """Kick off a background radio refill unless one is already in flight.

        The in-flight flag is set synchronously (no await between the check and
        the set), so two track-start handlers racing on the same player can never
        both launch a refill.
        """
        if getattr(player, "_radio_refilling", False):
            return
        player._radio_refilling = True
        task = asyncio.create_task(self._radio_refill(player))
        self._refill_tasks.add(task)
        task.add_done_callback(self._refill_tasks.discard)

    async def _radio_refill(self, player) -> None:
        """Append TRACKS_PER_GENRE more of the station's genre to the user lane.

        Excludes every identifier already played this session, everything still
        queued and the current track, so the station keeps moving rather than
        looping. Fills the USER lane (``queue.put``) so the tracks show in
        "Up Next" and keep the player off the idle path. If it finds nothing new
        it does NOT stop - an ENABLED autoplay session then fills the gap, and an
        autoplay-off session simply ends, respecting that choice.
        """
        try:
            key = getattr(player, "radio_genre", None)
            genre = vibes.GENRES_BY_KEY.get(key) if key else None
            if genre is None:
                return
            guild_id = player.channel.guild.id if player.channel else None
            # A refill is best-effort filler, so a full queue simply skips this
            # cycle - SILENTLY and before the two searches, since there is nobody
            # to tell (no invoker, no interaction) and a chat line about a queue
            # nobody asked to extend would be pure noise. The station is unharmed:
            # the next track-start retries, and by then the queue has drained.
            if queue_room_left(player.queue) <= 0:
                log.info(
                    "Radio refill for %s skipped: queue at the %d cap (guild=%s)",
                    genre.key,
                    MAX_QUEUE_TRACKS,
                    guild_id,
                )
                return
            seen = radio_seen_ids(
                player.played_ids,
                (getattr(t, "identifier", None) for t in player.queue.tracks),
                getattr(player.current, "identifier", None),
            )
            tier, tracks = await self._search_genre_tracks(genre, seen)
            if not tracks:
                log.info(
                    "Radio refill for %s: nothing new, leaving to autoplay (guild=%s)",
                    genre.key,
                    guild_id,
                )
                return
            # The station can change or end while our two searches are in flight:
            # a zap moves radio_genre to a new key, and an explicit query / Add /
            # favourites clears it to None. Either way these stale-genre tracks
            # must not be injected into what is now a different (or normal)
            # session, so bail if the station is no longer the one we searched.
            if getattr(player, "radio_genre", None) != key:
                log.info(
                    "Radio refill for %s: station changed mid-search, discarding "
                    "(guild=%s)",
                    genre.key,
                    guild_id,
                )
                return
            dj = getattr(player, "dj", None)
            requester_id = dj.id if dj is not None else None
            # Re-check the cap at the put: the two searches above are awaits, and
            # a bulk add can land in that window. Truncate to whatever fits (the
            # log below then reports the real +N), still silently.
            tracks, dropped = fit_queue_additions(player.queue, tracks)
            if not tracks:
                log.info(
                    "Radio refill for %s dropped all %d track(s): queue hit the "
                    "%d cap mid-search (guild=%s)",
                    genre.key,
                    dropped,
                    MAX_QUEUE_TRACKS,
                    guild_id,
                )
                return
            tracks = [own_track(track) for track in tracks]
            for track in tracks:
                if requester_id is not None:
                    track.extras.requester = requester_id
                track.extras.radio = True
                player.queue.put(track)
            log.info(
                "Radio refill for %s: tier %d, +%d track(s) (guild=%s)",
                genre.key,
                tier,
                len(tracks),
                guild_id,
            )
            await self._snapshot(player)
            controller = getattr(player, "controller", None)
            if controller is not None:
                await controller._rerender()
        except Exception:
            log.exception("Radio refill failed")
        finally:
            player._radio_refilling = False

    # ------------------------------------------------------------------
    # 24/7 playlist (Yasuho+ V3a): an idle 24/7 player plays a server playlist
    # on its own. Its tracks ride sonolink's AUTOPLAY lane, which queue.get()
    # serves only once the user lane is empty and which keeps native autoplay
    # from firing while it holds anything - so members always go first and no
    # recommendation cuts in. Every trigger below is cache reads only; the
    # I/O (two indexed reads, one decode, one compare-and-set) happens in the
    # background refill, once per batch of RADIO247_BATCH tracks.
    # ------------------------------------------------------------------

    def _radio247_active(self, guild_id: typing.Optional[int]) -> bool:
        """Restore finished, a 24/7 playlist is configured, and 24/7 itself is
        live (entitled, not suspended - which also covers a lapse). Cache only:
        a guild without a 24/7 playlist pays one dict miss."""
        return (
            self._restore_done
            and self.always_on.radio(guild_id) is not None
            and self._is_247_active(guild_id)
        )

    def _radio247_may_refill(
        self, player: Player, guild_id: typing.Optional[int], now: float
    ) -> bool:
        """The gate every trigger shares: active, not held by /stop, no refill
        already in flight, not backing off after an empty batch."""
        if not self._radio247_active(guild_id):
            return False
        # getattr throughout: a Player built before a ?reload has none of these.
        if getattr(player, "radio247_hold", False) or getattr(
            player, "_radio247_refilling", False
        ):
            return False
        return now >= getattr(player, "radio247_retry_at", 0.0)

    def _kick_radio247_if_idle(
        self,
        player: Player,
        guild_id: typing.Optional[int],
        now: typing.Optional[float] = None,
    ) -> bool:
        """Start the 24/7 playlist on an idle player a human is listening to.

        Idle means nothing loaded and not paused (Q2: a paused player is left
        for the human to resume). Returns whether a refill was scheduled.
        """
        if now is None:
            now = time.monotonic()
        if not self._radio247_may_refill(player, guild_id, now):
            return False
        if player.current is not None or player.paused:
            return False
        channel = player.channel
        if channel is None or not any(not m.bot for m in channel.members):
            return False
        self._schedule_radio247_refill(player, guild_id)
        return True

    def radio247_refresh(self, guild_id: int) -> bool:
        """Seam for the 24/7 playlist setting (V3a-3): the choice just changed.

        Drops the previous playlist's staged tracks (the one playing finishes),
        lifts a /stop hold and the backoff, then restocks - for the track
        playing now, or right away when idle with a listener. With the playlist
        turned off the gate fails and the lane simply stays empty. Returns
        whether a refill was scheduled. No I/O here.
        """
        guild = self.bot.get_guild(guild_id)
        player = getattr(guild, "voice_client", None)
        if not isinstance(player, Player):
            return False
        drop_staged_autoplay(player.queue, keep_radio247=False)
        player.radio247_hold = False
        player.radio247_retry_at = 0.0
        now = time.monotonic()
        if player.current is None:
            return self._kick_radio247_if_idle(player, guild_id, now)
        if not self._radio247_may_refill(player, guild_id, now):
            return False
        self._schedule_radio247_refill(player, guild_id)
        return True

    def _schedule_radio247_refill(
        self, player: Player, guild_id: typing.Optional[int]
    ) -> None:
        """Launch one background refill; the flag is set with no await between
        check and set, so two triggers can never run two refills."""
        if getattr(player, "_radio247_refilling", False):
            return
        player._radio247_refilling = True
        task = asyncio.create_task(self._radio247_refill(player, guild_id))
        self._refill_tasks.add(task)
        task.add_done_callback(self._refill_tasks.discard)

    def _radio247_still_wanted(
        self, player: Player, guild_id: int, norm: str
    ) -> bool:
        """Re-checked after every await: same playlist, still active, not held,
        not backing off (a failing source dropped the lane meanwhile), and still
        THE player of that guild (not a dead one replaced by a reconnect)."""
        config = self.always_on.radio(guild_id)
        if config is None or config[0] != norm:
            return False
        if not self._radio247_active(guild_id) or getattr(
            player, "radio247_hold", False
        ):
            return False
        if time.monotonic() < getattr(player, "radio247_retry_at", 0.0):
            return False
        guild = self.bot.get_guild(guild_id)
        return guild is not None and guild.voice_client is player

    async def _radio247_decode(
        self, blobs: typing.Sequence[str]
    ) -> typing.List[typing.Any]:
        """Decode a batch, positionally, None for a blob that cannot be decoded
        (see :func:`decode_blobs`: at most RADIO247_BATCH single decodes when
        Lavalink refuses the batch). RuntimeError (no node at all) propagates:
        that is a retry-later, not a bad blob."""
        return await decode_blobs(self.bot.sl_client, blobs)

    def _radio247_note_failure(self, player: Player, guild_id: typing.Any) -> None:
        """A 24/7 playlist track failed to load: after RADIO247_FAIL_LIMIT in a
        row, drop the staged playlist tracks and back off, so a source outage
        costs a few dead tracks, not a refill and a controller edit per track
        for as long as it lasts. Reset by a playlist track that really played
        (see on_sonolink_track_end). No I/O."""
        failures = getattr(player, "radio247_failures", 0) + 1
        if failures < RADIO247_FAIL_LIMIT:
            player.radio247_failures = failures
            return
        player.radio247_failures = 0
        drop_staged_autoplay(player.queue, keep_radio247=False)
        player.radio247_retry_at = time.monotonic() + RADIO247_RETRY_SECONDS
        log.warning(
            "RADIO247-FAILING guild=%s %d tracks in a row failed to load, backing off",
            guild_id,
            failures,
        )

    async def _radio247_refill(
        self, player: Player, guild_id: typing.Optional[int]
    ) -> None:
        """Stage the next batch of the 24/7 playlist in the autoplay lane, and
        start it when the player is idle.

        A batch is only discarded (no backoff) when the world moved under it -
        the playlist changed, /stop held it, 24/7 lapsed, the player was
        replaced, or the stored position moved (compare-and-set lost). An
        empty or failed batch backs off RADIO247_RETRY_SECONDS. The lane is
        never persisted: a restart rebuilds it from ``radio_pos``.
        """
        backoff = False
        try:
            config = self.always_on.radio(guild_id)
            if config is None:
                return
            norm = config[0]
            batch = min(RADIO247_BATCH, queue_room_left(player.queue))
            if batch <= 0:
                backoff = True
                return
            pool = self.bot.db_pool
            state = await always_on.fetch_radio_state(pool, guild_id, norm)
            if state is None or not state["track_count"]:
                log.info("RADIO247-EMPTY guild=%s playlist missing or empty", guild_id)
                backoff = True
                return
            pos = int(state["radio_pos"])
            indexes = always_on.radio247_positions(
                guild_id,
                int(state["track_count"]),
                pos,
                batch,
                bool(state["radio_shuffle"]),
            )
            blobs = await always_on.fetch_radio_blobs(pool, guild_id, norm, indexes)
            stored = [blob for blob in blobs if blob]
            try:
                decoded = await self._radio247_decode(stored)
            except RuntimeError:
                # No node: retry later without moving the position.
                backoff = True
                return
            usable, skipped = account_decoded(decoded, len(indexes))
            if not self._radio247_still_wanted(player, guild_id, norm):
                return
            # The position moves past undecodable blobs too, so one stale
            # track can never pin the playlist on the same batch.
            if not await always_on.advance_radio_pos(
                pool, guild_id, norm, pos, pos + len(indexes)
            ):
                return
            if not self._radio247_still_wanted(player, guild_id, norm):
                return
            # From here to play() there is no await: nothing can slip in
            # between the lane check, the current-is-None check and get().
            usable, _over_cap = fit_queue_additions(player.queue, usable)
            if not usable:
                backoff = True
                return
            drop_staged_autoplay(player.queue, keep_radio247=True)
            for track in usable:
                track.extras.radio247 = True
            player.queue.put_autoplay(usable)
            log.info(
                "RADIO247-REFILL guild=%s +%d skipped=%d pos=%d",
                guild_id,
                len(usable),
                skipped,
                pos + len(indexes),
            )
            if player.current is None and not player.paused:
                await player.play(player.queue.get(), paused=False)
        except Exception:
            log.exception("24/7 playlist refill failed (guild=%s)", guild_id)
            backoff = True
        finally:
            player._radio247_refilling = False
            if backoff:
                player.radio247_retry_at = time.monotonic() + RADIO247_RETRY_SECONDS

    async def _start_genre(self, interaction: discord.Interaction, genre) -> None:
        """Join the author's voice channel and start (or zap to) a genre station.

        Reuses the exact playback seams: the same connect
        (``channel.connect(cls=Player)``) and the same search/queue/play/snapshot
        core (:meth:`_apply_genre`) the controller station select uses. When
        something is already playing the pick REPLACES it (the radio zap);
        otherwise it starts a fresh session and the existing track_start ->
        controller flow takes over. All feedback is ephemeral.
        """
        author = interaction.user
        if (
            not isinstance(author, discord.Member)
            or author.voice is None
            or author.voice.channel is None
        ):
            music_usage.refused(
                self.bot,
                getattr(interaction.guild, "voice_client", None),
                music_usage.NOT_IN_VOICE,
            )
            await interaction.response.send_message(
                _("You must be in a voice channel first."), ephemeral=True
            )
            return
        if not self._nodes_available():
            music_usage.refused(
                self.bot, interaction.guild.voice_client, music_usage.SEARCH_ERROR
            )
            await interaction.response.send_message(
                _("Music is unavailable right now. Try again in a few minutes."),
                ephemeral=True,
            )
            return

        # thinking: a join and two searches take seconds, and a plain defer shows
        # nothing on a component. Every path below must send a followup.
        await interaction.response.defer(ephemeral=True, thinking=True)

        player = interaction.guild.voice_client
        start = None
        if not isinstance(player, sonolink.Player):
            try:
                player = start = await music_usage.started(
                    self.bot, connect_player(author.voice.channel)
                )
            except VoiceConnectFailed as exc:
                await interaction.followup.send(exc.message, ephemeral=True)
                return
            player.dj = author
            player.home = interaction.channel
            # Player birth: autoplay seed, this guild's default volume, and the
            # SponsorBlock categories - the one shared configuration seam.
            await self._init_session(player, author)
        elif blocks.is_blocked(player, author):
            await interaction.followup.send(blocks.refusal(), ephemeral=True)
            return

        replace = player.current is not None
        # A pick that REPLACES a live session is the same destructive station zap
        # as the controller's station select, so it takes the same DJ/mod gate
        # (only the DJ or a Manage-Server member may zap; a no-DJ session opens
        # unless 24/7 is on and the server set a DJ role).
        # Starting from silence stays open - the vibe card is the /play entry for
        # everyone. Reuses the station wording and the whole-room seam via
        # _can_control, so this can never drift from _change_station.
        if replace and not await self._can_control(player, author):
            dj = getattr(player, "dj", None)
            await interaction.followup.send(
                control_refusal(player)
                if dj is None
                else _("Only the DJ ({dj}) can change the station.").format(
                    dj=dj.mention
                ),
                ephemeral=True,
            )
            return
        # A zap purges both lanes before it seeds, so only the start-from-silence
        # pick can meet a full queue. Say so plainly here: the seed seam refuses
        # by returning nothing, and "I couldn't find any tracks" would be a lie.
        if not replace and queue_room_left(player.queue) <= 0:
            await interaction.followup.send(queue_full_message(), ephemeral=True)
            return
        await self._claim_home(player, interaction.channel)
        with music_usage.lavalink_errors(music_usage.ended, self.bot, start):
            tier, tracks = await self._apply_genre(
                player, genre, author.id, replace=replace
            )
        if not tracks:
            music_usage.ended(
                self.bot,
                start,
                music_usage.SEARCH_ERROR if tier is None else music_usage.NOT_FOUND,
            )
            await interaction.followup.send(
                _("I couldn't find any {genre} tracks right now.").format(
                    genre=genre.label
                ),
                ephemeral=True,
            )
            return

        if replace:
            await interaction.followup.send(
                _("Switched to the {genre} station ({count} track(s)).").format(
                    genre=genre.label, count=len(tracks)
                ),
                ephemeral=True,
            )
        else:
            await interaction.followup.send(
                _("Starting a {genre} session with {count} track(s). Enjoy!").format(
                    genre=genre.label, count=len(tracks)
                ),
                ephemeral=True,
            )

    async def _fire_voice_watch(self, member: discord.Member) -> None:
        """Swap a member's open join card into the vibe card once they join voice.

        The replacement speaks the SAME language as the card it replaces. We are
        in a voice-state listener, a gateway task that carries no locale at all,
        so building the vibe card here would render it in the English default and
        a French member would watch their own card switch language. The join card
        captured the invoker's locale when it was posted (see
        ``JoinVoiceCard.render_locale``); reuse it rather than resolving anything
        from scratch - this is one member's card, not a guild surface.

        A card that kept a song plays it instead, in its own task: the voice
        listener awaits this, and a join and a search can take many seconds.
        """
        view = self._pending_watches.pop(member.guild.id, member.id)
        if view is None:
            return
        if view.song is not None:
            task = asyncio.create_task(self._play_kept_song(member, view))
            self._kept_song_tasks.add(task)
            task.add_done_callback(self._kept_song_tasks.discard)
            return
        try:
            locale_code = (
                getattr(view, "render_locale", None) or i18n.current_locale.get()
            )
            with i18n.locale(locale_code):
                card = VibeCard(self, member.id)
            await view.message.edit(
                view=card, allowed_mentions=discord.AllowedMentions.none()
            )
            card.message = view.message
            view.stop()
        except discord.HTTPException:
            log.exception("Failed to swap the join card into the vibe card")

    async def _play_kept_song(
        self, member: discord.Member, card: "JoinVoiceCard"
    ) -> None:
        """Play the song a join card kept, answering on the card itself.

        No ``keep_as`` here: a member who left again gets the plain refusal, never
        another join card.
        """
        failed = N_("Something went wrong starting that song. Please try again.")
        with i18n.locale(card.render_locale or i18n.DEFAULT_LOCALE):
            try:
                await card.show(_("Starting **{song}**...").format(song=card.title))
                # A join-to-create room (cogs/config/rooms.py) moves the member out
                # of the channel they just joined: go where they end up.
                await asyncio.sleep(vibes.VOICE_SETTLE)
                await self._play_query(
                    _JoinCardContext(card, member), card.song.query, replay=True
                )
            except asyncio.CancelledError:
                # The cog is being unloaded: do not leave "Starting" for ever.
                await card.show(_(failed))
                raise
            except Exception:
                log.exception(
                    "Failed to start a kept song in guild %s", member.guild.id
                )
                await card.show(_(failed))

    @commands.hybrid_command(name="pause")
    @commands.guild_only()
    async def pause(self, ctx: commands.Context) -> None:
        """Pause the current track."""
        player = await self._require_player(ctx, control=True)
        if player is None:
            return
        if not await controls.set_paused(self, player, ctx.author, True):
            await ctx.send(_("The player is already paused."))
            return
        # The answer first, here and below: Discord can make an edit wait.
        await ctx.send(_("Paused the player."))
        await refresh_panel(player)

    @commands.hybrid_command(name="resume")
    @commands.guild_only()
    async def resume(self, ctx: commands.Context) -> None:
        """Resume the player if it is paused."""
        player = await self._require_player(ctx, control=True)
        if player is None:
            return
        if not await controls.set_paused(self, player, ctx.author, False):
            await ctx.send(_("The player is not paused."))
            return
        await ctx.send(_("Resumed the player."))
        await refresh_panel(player)

    async def _is_music_manager(
        self, player: Player, actor: typing.Any
    ) -> bool:
        """Whether ``actor`` holds this guild's MUSIC-manager privilege.

        THE one place the "Manage Server" half of every music gate is decided, so
        the per-guild DJ role (``guild_config.KEY_DJ_ROLE``) reaches the skip
        exemption, the playback-control lock and the effects quota exemption
        together instead of being wired into one of the three.

        A guild with no DJ role configured gets exactly ``_has_manage_guild``
        back - the same boolean, from the same check - so an untouched guild's
        privilege rule is unchanged. When a role IS configured, holding it is
        equivalent to Manage Server for music and NOTHING else; this never grants
        a moderation permission, it only opens the music gates.

        The read rides the ``tools.settings`` LRU (one shared guild blob, evicted
        by the dashboard's ``music_config`` notification), so a warm guild costs a
        dict lookup, not a query. Manage Server is checked FIRST and short-circuits,
        so the common privileged path does not read settings at all.
        """
        if self._has_manage_guild(actor):
            return True
        # Identity, not truthiness: only "the player resolved to no guild at
        # all" may fall through to the actor's own, so a present-but-falsy id
        # can never drag this into reading the wrong (or no) configuration.
        guild_id = playerinfo.guild_id_of(player)
        if guild_id is None:
            guild_id = getattr(getattr(actor, "guild", None), "id", None)
        role_id = await guild_config.dj_role_id(self._settings_pool(), guild_id)
        return guild_config.member_has_role(actor, role_id)

    async def _privileged(
        self, predicate: typing.Any, player: Player, actor: typing.Any
    ) -> bool:
        """Run a pure privilege predicate, resolving the manager bit only if it matters.

        ``predicate`` is one of the pure ``effects`` decisions
        (:func:`effects.can_control_playback` or :func:`effects.is_effect_exempt`),
        both of which take ``(dj_id, actor_id, has_manage_guild)`` and are MONOTONE
        in that last argument: a manager is never refused something a plain listener
        is allowed. So asking the predicate with ``False`` first and only consulting
        :meth:`_is_music_manager` when that says no is EXACTLY equivalent - the pure
        predicate still owns the rule on both branches, and neither branch can
        answer something the one-call version would not have.

        Why bother: the commonest gated path, the DJ acting on their own session, is
        already decided without the manager bit. It would otherwise pay a settings
        read whose result is discarded, which on a cold guild blob is a real
        database round trip inside a button callback. Warm reads were already free;
        this makes that hot path free even on an LRU miss.
        """
        dj = getattr(player, "dj", None)
        dj_id = dj.id if dj is not None else None
        actor_id = getattr(actor, "id", 0)
        if predicate(dj_id, actor_id, False):
            return True
        return predicate(
            dj_id, actor_id, await self._is_music_manager(player, actor)
        )

    async def _skip_exempt(self, player: Player, actor: typing.Any) -> bool:
        """Whether ``actor`` skips instantly, bypassing a vote (privileged actor).

        Reuses the P4 effects exemption predicate (:func:`effects.is_effect_exempt`)
        and the shared :meth:`_is_music_manager` helper rather than re-deriving the
        DJ / manager gate, so "who is trusted to drive the room" stays one rule.
        Runs it through :meth:`_privileged`, which spares the settings read on the
        paths the predicate already decides (here: the session DJ).
        """
        return await self._privileged(effects.is_effect_exempt, player, actor)

    async def _can_control(self, player: Player, actor: typing.Any) -> bool:
        """Whether ``actor`` may drive the DJ-locked playback controls for ``player``.

        THE single gate behind every DJ-locked command and controller button:
        reuses the effects "trusted to drive the room" predicate plus the
        no-DJ-opens fallback (:func:`effects.can_control_playback`), threading the
        shared :meth:`_is_music_manager` check so the rule lives in exactly one
        place and a button gate can never drift from its mirror command. Same-voice
        is enforced separately (``_require_player``/``_ensure_in_voice``).

        While 24/7 is on, a session can have no DJ for good: nobody started it, or
        its DJ left the bot behind and is not back. The server's DJ role, if it set
        one, then decides instead of the whole room. Any other session ends soon
        after its last listener leaves, so there the fallback stays open.

        A stored DJ role that was deleted in Discord counts as no DJ role here:
        nobody can hold it, so it would lock every listener out for good.

        Goes through :meth:`_privileged`, so the DJ driving their own session costs
        no settings read at all.
        """
        guild_id = playerinfo.guild_id_of(player)
        if getattr(player, "dj", None) is None and self._is_247_active(guild_id):
            role_id = await guild_config.dj_role_id(self._settings_pool(), guild_id)
            guild = getattr(actor, "guild", None)
            # Only a server that is really there proves the role is gone.
            if role_id is not None and (
                guild is None or guild.unavailable or guild.get_role(role_id) is not None
            ):
                return await self._is_music_manager(player, actor)
        return await self._privileged(effects.can_control_playback, player, actor)

    async def _request_skip(
        self, player: Player, actor: typing.Any, fallback_channel: typing.Any
    ) -> str:
        """Route a skip request: instant skip, or open/join a public vote.

        Returns :data:`voteskip.SKIP_INSTANT` when the caller should perform its
        own (unchanged) skip - a privileged actor, a room of two or fewer humans,
        a player with nothing playing, or a guild that turned vote-skip off - or a
        vote-record outcome (which the caller acks ephemerally) when a public vote
        was opened or joined instead. The exempt / threshold decision is the pure
        :func:`voteskip.skip_mode`.

        The per-guild vote-skip toggle (``guild_config.KEY_VOTESKIP``, default ON)
        is read HERE, the one routing point every VOTING skip surface passes
        through: ``/skip`` and the controller's Skip button both end up in this
        method, so turning votes off cannot leave one of them still voting. Off
        means everyone who is allowed to ask for a skip at all - the same-voice
        gate upstream still applies - skips directly, with no vote message posted.

        The dashboard's skip executor deliberately does NOT come through here: it
        calls ``_execute_skip`` directly because the dashboard's own Manage-Guild
        gate already authorised it (see
        ``cogs/system/dashboard_music_actions._exec_music_skip``), and a
        Manage-Server actor is vote-exempt on this path anyway. A NEW skip surface
        open to ordinary listeners must route through this method, not around it.
        """
        if getattr(player, "current", None) is None:
            return voteskip.SKIP_INSTANT
        guild_id = playerinfo.guild_id_of(player)
        if not await guild_config.voteskip_enabled(self._settings_pool(), guild_id):
            return voteskip.SKIP_INSTANT
        humans = voteskip.count_humans(blocks.not_blocked(player))
        mode = voteskip.skip_mode(
            humans, exempt=await self._skip_exempt(player, actor)
        )
        if mode == voteskip.SKIP_INSTANT:
            return voteskip.SKIP_INSTANT
        return await self.skip_votes.open(self, player, actor, fallback_channel)

    async def _execute_skip(
        self, player: Player, actor: typing.Any = None
    ) -> typing.Tuple[str, typing.Optional[sonolink.models.Playable]]:
        """The one skip behind /skip, the panel, the website and a passed vote.

        Returns ``(result, track)``: :data:`voteskip.SKIP_RESULT_NONE` when there
        is nothing to skip to (playback is left untouched),
        :data:`voteskip.SKIP_RESULT_ADVANCED` with the new track, or
        :data:`voteskip.SKIP_RESULT_ENDED` when the skip emptied the queue (state
        cleared). sonolink stops the player BEFORE raising QueueEmpty, so the
        can_skip precheck refuses up front instead of silencing the room. Past it,
        only Autoplay finding nothing (or no song to start from) still ends there.
        ``actor`` is who asked for it, None for a passed vote.
        """
        if not ready_to_skip(player):
            return voteskip.SKIP_RESULT_NONE, None
        # Captured BEFORE skip(): see resume_after_track_change's docstring for
        # why reading player.paused AFTER the call is a lost race on 1.2.1.
        was_paused = player.paused
        try:
            with actions.noting(player, actor, "skip" if actor is not None else "vote"):
                track = await player.skip()
        except (sonolink.QueueEmpty, sonolink.AutoPlaySeedMissing):
            track = await start_left_over(player)
        if track is not None:
            # Owner decision: a skip (user action) must leave playback going,
            # even if the player was paused. See resume_after_track_change.
            await resume_after_track_change(player, was_paused)
            return voteskip.SKIP_RESULT_ADVANCED, track
        guild_id = playerinfo.guild_id_of(player)
        if guild_id is not None:
            await self._clear(guild_id)
        await self._show_ended(player)
        return voteskip.SKIP_RESULT_ENDED, None

    @commands.hybrid_command(name="skip", aliases=["next"])
    @commands.guild_only()
    async def skip(self, ctx: commands.Context) -> None:
        """Skip the current track and play the next one."""
        player = await self._require_player(ctx)
        if player is None:
            return
        # Scaled vote-skip (lot P6): a non-exempt member in a room of more than two
        # humans opens (or joins) a public vote instead of skipping outright; the
        # DJ, Manage-Server members, and tiny rooms keep the instant skip below,
        # byte-identical to before.
        decision = await self._request_skip(player, ctx.author, ctx.channel)
        if decision != voteskip.SKIP_INSTANT:
            await ctx.send(voteskip.skip_ack(decision), ephemeral=True)
            return
        if not may_start(self, player):
            await ctx.send(slow_down(), ephemeral=True)
            return
        result, track = await self._execute_skip(player, ctx.author)
        if result == voteskip.SKIP_RESULT_NONE:
            if getattr(player, "current", None) is None:
                text = _("Nothing is playing right now. Start something with `/play`.")
            elif await self._can_control(player, ctx.author):
                text = _("This is the last track. Use `/stop` to stop the music.")
            else:
                text = _("This is the last track.")
            await ctx.send(text)
        elif result == voteskip.SKIP_RESULT_ADVANCED:
            await ctx.send(
                _("Skipped to **{title}** by `{author}`.").format(
                    title=safetext.public_echo(track.title, limit=TITLE_ECHO_LIMIT),
                    author=safetext.code_span(track.author, limit=TITLE_ECHO_LIMIT),
                )
            )
        else:
            await ctx.send(_("Skipped. The queue is now empty."))

    async def _play_previous(
        self, player: Player, actor: typing.Any = None
    ) -> typing.Optional[sonolink.models.Playable]:
        """Step back to the previous track; the shared /music previous + Back seam.

        The single engine implementation both the command and the controller
        button call. Returns the now-playing previous track on success, or None
        for a clean refusal - either there is nothing to go back to, or the most
        recent history entry can no longer be dispatched (its ``encoded`` blob is
        gone). On a None return playback, the queue and history are left EXACTLY
        as they were: the encoded guard peeks the candidate BEFORE any state is
        mutated, so a dead entry never silences the room.

        On success this defers to ``Player.previous()`` (sonolink's
        ``queue.previous()`` + a direct ``play()``): the current track is pushed
        to the FRONT of the user lane so a natural end returns the listener to
        where they were (the Rythm/Spotify convention), and the previous track is
        dispatched through the direct ``play()`` path - a REPLACED end reason on
        the outgoing track, no autoplay fire - the same seam the radio zap uses in
        ``_apply_genre``. Repeated calls step further back through history. A
        successful step writes a fresh snapshot (both the queue and the current
        track changed). Re-recording the replayed track in ``played_ids`` (via its
        own track_start) is harmless and accepted: the bounded set simply refreshes
        that id's recency.
        """
        if not can_go_previous(player):
            return None
        # Peek the exact entry Player.previous() will pop (history's right end)
        # and refuse up front if it can no longer be dispatched, so the queue /
        # history mutation inside previous() never runs against a dead track.
        candidate = player.queue.history[-1]
        if not getattr(candidate, "encoded", None):
            return None
        # Captured BEFORE previous(): see resume_after_track_change's docstring
        # for why reading player.paused AFTER the call is a lost race on 1.2.1.
        was_paused = player.paused
        # Before the song starts: its start is what draws the panel again.
        try:
            with actions.noting(player, actor, "back"):
                track = await player.previous()
        except sonolink.HistoryEmpty:
            # Unreachable after can_go_previous under the single-threaded loop
            # (nothing mutates history between the check and here), but mirrored
            # on skip's QueueEmpty catch so a future refactor cannot silence the
            # room by surprise.
            return None
        # Owner decision: stepping back (user action) must leave playback going,
        # even if the player was paused. See resume_after_track_change.
        await resume_after_track_change(player, was_paused)
        await self._snapshot(player)
        return track

    # ------------------------------------------------------------------
    # Request panels and the fair queue (configuration, Manage Server).
    # HybridGroup parent checks never run for subcommands, so each one
    # carries its own has_permissions.
    # ------------------------------------------------------------------

    @music.group(name="requests")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def requests_group(self, ctx: commands.Context) -> None:
        """Song-request panels: a button members press to request a song."""
        if ctx.invoked_subcommand is None:
            await ctx.send(
                _(
                    "Use `{p}music requests post [channel]` to post a request "
                    "panel and `{p}music requests remove [channel]` to remove it."
                ).format(p=ctx.clean_prefix)
            )

    @requests_group.command(name="post")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(channel="Where to post the panel (default: this channel).")
    async def requests_post_cmd(
        self, ctx: commands.Context, channel: typing.Optional[discord.TextChannel] = None
    ) -> None:
        """Post a "Request a song" panel in a channel."""
        await self.requests_post(ctx, channel)

    @requests_group.command(name="remove")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(channel="The channel whose panel to remove (default: this one).")
    async def requests_remove_cmd(
        self, ctx: commands.Context, channel: typing.Optional[discord.TextChannel] = None
    ) -> None:
        """Remove the request panel of a channel."""
        await self.requests_remove(ctx, channel)

    @music.command(name="fairqueue")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(enabled="Interleave requesters instead of first come first served.")
    async def fairqueue_cmd(self, ctx: commands.Context, enabled: bool) -> None:
        """Turn the fair queue on or off (take turns between requesters)."""
        await settings.set_guild(
            self.bot.db_pool, ctx.guild.id, guild_config.KEY_FAIR_QUEUE, bool(enabled)
        )
        await ctx.send(
            _("Fair queue is now on: requesters take turns.")
            if enabled
            else _("Fair queue is now off: tracks play first come first served."),
            ephemeral=True,
        )

    @music.command(name="fairshare")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(enabled="Limit each listener's waiting tracks by the size of the room.")
    async def fairshare_cmd(self, ctx: commands.Context, enabled: bool) -> None:
        """Turn the limit of waiting tracks per listener on or off."""
        await settings.set_guild(
            self.bot.db_pool, ctx.guild.id, guild_config.KEY_FAIR_SHARE, bool(enabled)
        )
        cap = None
        if resolve_guild_limits(self.bot, ctx.guild.id).music_queue_controls:
            cap = await guild_config.member_cap(self.bot.db_pool, ctx.guild.id)
        if not enabled:
            text = _(
                "Fair share is now off: the size of the room no longer limits how many"
                " tracks each listener can add."
            )
        elif cap is None:
            text = _(
                "Fair share is now on: the more people are listening, the fewer tracks"
                " each one can have waiting. The DJ and the server's managers have no"
                " limit."
            )
        else:
            text = _(
                "Fair share is now on, but this server has its own limit, and that one"
                " applies: {cap} per member."
            ).format(cap=cap)
        await ctx.send(text, ephemeral=True)

    @music.command(name="cover")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(size="How large the cover is on the player panel.")
    async def cover_cmd(
        self, ctx: commands.Context, size: typing.Literal["large", "small"]
    ) -> None:
        """Choose a large or a small cover for the player panel."""
        large = size == "large"
        await settings.set_guild(
            self.bot.db_pool, ctx.guild.id, guild_config.KEY_LARGE_COVER, large
        )
        player = ctx.voice_client
        if player is not None:
            player.large_cover = large
            await refresh_panel(player)
        await ctx.send(
            _(
                "The player now shows a large cover. Square ones, from Spotify for"
                " example, stay small."
            )
            if large
            else _("The player now shows a small cover."),
            ephemeral=True,
        )

    async def _read_panel_settings(self, player, guild_id) -> None:
        """Give the panel its server's choices."""
        pool = self._settings_pool()
        player.large_cover = await guild_config.large_cover_enabled(pool, guild_id)
        player.player_page = self._page_opens() and await (
            guild_config.player_page_enabled(pool, guild_id)
        )

    async def panel_settings_changed(self, guild_id: int) -> None:
        """The dashboard wrote this server's music settings: show them now."""
        guild = self.bot.get_guild(guild_id)
        player = guild.voice_client if guild is not None else None
        if player is None:
            return
        before = player.large_cover, player.player_page
        await self._read_panel_settings(player, guild_id)
        if before != (player.large_cover, player.player_page):
            await refresh_panel(player, keep_rendered_id=True)

    def _page_opens(self) -> bool:
        """Whether a button of this bot can open the player page."""
        page = self.bot.get_cog("Activity")
        return page is not None and page.opens

    @music.command(name="open")
    @commands.guild_only()
    async def open_cmd(self, ctx: commands.Context) -> None:
        """Open the player in your voice channel."""
        if not self._page_opens():
            text = _("The player can't be reached right now. Try again in a moment.")
        elif ctx.interaction is None:  # Discord opens it from an interaction only
            text = _("Type `/music open` to open the player: it only works with a slash.")
        else:  # the page checks everything by itself, the server's choice included
            return await ctx.interaction.response.launch_activity()
        await ctx.send(text, ephemeral=True)

    @music.command(name="player")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(enabled="Whether members can open it on this server.")
    async def player_cmd(self, ctx: commands.Context, enabled: bool) -> None:
        """Turn the player people open in a voice channel on or off."""
        await settings.set_guild(
            self.bot.db_pool, ctx.guild.id, guild_config.KEY_PLAYER_PAGE, bool(enabled)
        )
        player, opens = ctx.voice_client, self._page_opens()
        if player is not None:
            player.player_page = enabled and opens
            await refresh_panel(player)
        if not enabled:
            text = _(
                "The voice channel player is off on this server. The panel and the"
                " commands still work."
            )
        elif opens:
            text = _(
                "The voice channel player is on: members can open it with `/music open`,"
                " from the panel or from the voice channel's activities."
            )
        else:
            text = _(
                "The voice channel player is on for this server, but it isn't available"
                " right now."
            )
        await ctx.send(text, ephemeral=True)

    @music.command(name="block")
    @commands.guild_only()
    @app_commands.describe(
        member="Who can no longer add songs, vote or use the controls.",
        remove_songs="Also take their waiting songs out of the queue.",
    )
    async def block(
        self,
        ctx: commands.Context,
        member: discord.Member,
        remove_songs: bool = False,
    ) -> None:
        """Keep a member out of the music until this session ends."""
        player = await self._require_dj(ctx)
        if player is None:
            return
        if (
            member.bot
            or member.id == ctx.author.id
            or await self._is_music_manager(player, member)
        ):
            await ctx.send(
                _(
                    "You can't block yourself, a bot, or someone who manages this"
                    " server's music."
                ),
                ephemeral=True,
            )
            return
        player.blocked.add(member.id)
        # The controls must not stay in the hands of someone who cannot use them.
        if getattr(player.dj, "id", None) == member.id:
            player.dj = ctx.author
        if player.absent_dj_id == member.id:
            player.absent_dj_id = None
        vote = self.skip_votes.get(ctx.guild.id)
        if vote is not None:
            vote.votes.discard(member.id)
        removed = fairqueue.drop_queued_by(player.queue, member.id) if remove_songs else 0
        await self._snapshot(player)
        text = _(
            "{member} can no longer add songs, vote or use the controls until this"
            " session ends. `/music unblock` undoes it."
        ).format(member=member.mention)
        if removed:
            text += ngettext(
                " {count} waiting song was removed.",
                " {count} waiting songs were removed.",
                removed,
            ).format(count=removed)
        await ctx.send(
            text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )
        if vote is not None:
            await vote.recount()
        await refresh_panel(player)

    @music.command(name="unblock")
    @commands.guild_only()
    @app_commands.describe(member="Who can use the music again.")
    async def unblock(self, ctx: commands.Context, member: discord.Member) -> None:
        """Let a blocked member use the music again."""
        player = await self._require_dj(ctx)
        if player is None:
            return
        if member.id in player.blocked:
            player.blocked.discard(member.id)
            text = _("{member} can use the music again.")
        else:
            text = _("{member} is not blocked from the music.")
        await ctx.send(
            text.format(member=member.mention),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @music.command(name="previous")
    @commands.guild_only()
    async def previous(self, ctx: commands.Context) -> None:
        """Replay the previous track and requeue the current one."""
        player = await self._require_player(ctx, control=True)
        if player is None:
            return
        # Pre-check so the "nothing before this" case gets its own precise
        # message; a None from _play_previous past this gate means the history
        # entry is no longer playable (mirrors skip's can_skip pre-check).
        if not can_go_previous(player):
            await ctx.send(_("There's no previous track to go back to."))
            return
        if not may_start(self, player):
            await ctx.send(slow_down(), ephemeral=True)
            return
        track = await self._play_previous(player, ctx.author)
        if track is None:
            await ctx.send(
                _("I can't go back - the previous track is no longer available.")
            )
            return
        await ctx.send(
            _("Went back to **{title}** by `{author}`.").format(
                title=safetext.public_echo(track.title, limit=TITLE_ECHO_LIMIT),
                author=safetext.code_span(track.author, limit=TITLE_ECHO_LIMIT),
            )
        )

    @music.command(name="seek")
    @commands.guild_only()
    @app_commands.describe(
        position="A timestamp (1:23 or 1:02:03), whole seconds (90), or a relative +30 / -15."
    )
    async def seek(self, ctx: commands.Context, *, position: str) -> None:
        """Jump to a position in the current track."""
        player = await self._require_player(ctx, control=True)
        if player is None:
            return
        track = player.current
        if track is None:
            await ctx.send(_("There's nothing playing right now."))
            return
        if track.is_stream:
            await ctx.send(_("I can't seek within a live stream."))
            return
        target = vibes.parse_seek_target(position)
        if target is None:
            await ctx.send(
                _("I couldn't read that position. Try `1:23`, `90`, or `+30`.")
            )
            return
        target_ms = await controls.seek(self, player, ctx.author, target)
        await ctx.send(
            _("Jumped to {position}.").format(position=format_clock(target_ms))
        )
        await refresh_panel(player)

    @commands.hybrid_command(name="stop")
    @commands.guild_only()
    async def stop(self, ctx: commands.Context) -> None:
        """Stop playback and clear the queue (stays connected)."""
        player = await self._require_player(ctx, control=True)
        if player is None:
            return
        await controls.stop(self, player, ctx.author)
        await ctx.send(_("Stopped playback and cleared the queue."))
        await self._show_ended(player)

    @commands.hybrid_command(name="volume", aliases=["vol"])
    @commands.guild_only()
    @app_commands.describe(value="Volume level between 0 and 200 (100 is default).")
    async def volume(
        self, ctx: commands.Context, value: commands.Range[int, 0, 200]
    ) -> None:
        """Set the player volume (0-200)."""
        player = await self._require_player(ctx, control=True)
        if player is None:
            return
        await controls.set_volume(player, ctx.author, value)
        await ctx.send(_("Set the volume to {volume}%.").format(volume=value))
        await refresh_panel(player)

    @music.command(name="shuffle")
    @commands.guild_only()
    async def shuffle(self, ctx: commands.Context) -> None:
        """Shuffle the upcoming tracks in the queue."""
        player = await self._require_player(ctx, control=True)
        if player is None:
            return
        if not await controls.shuffle(self, player, ctx.author):
            await ctx.send(_("Add a few more tracks to the queue before shuffling."))
            return
        await ctx.send(_("Shuffled the queue."))
        await refresh_panel(player)

    @music.command(name="clearqueue")
    @commands.guild_only()
    async def clearqueue(self, ctx: commands.Context) -> None:
        """Clear the upcoming queue while the current track keeps playing."""
        player = await self._require_player(ctx, control=True)
        if player is None:
            return
        count = await controls.clear(self, player, ctx.author)
        if count == 0:
            await ctx.send(_("The queue is already empty."))
            return
        await ctx.send(
            _("Cleared {count} track(s) from the queue.").format(count=count)
        )
        await refresh_panel(player)

    @music.command(name="loop")
    @commands.guild_only()
    @app_commands.describe(mode="One of: track, all, off.")
    async def loop(
        self,
        ctx: commands.Context,
        mode: typing.Literal["track", "all", "off"] = "track",
    ) -> None:
        """Set the loop mode for the queue."""
        player = await self._require_player(ctx, control=True)
        if player is None:
            return
        controls.set_loop(player, ctx.author, mode)
        await ctx.send(_("Loop mode set to `{mode}`.").format(mode=mode))
        await refresh_panel(player)

    @commands.hybrid_command(name="queue", aliases=["q", "que"])
    @commands.guild_only()
    async def queue(self, ctx: commands.Context) -> None:
        """Show the currently playing track and the next tracks in the queue."""
        player = await self._require_player(ctx, in_channel=False)
        if player is None:
            return

        # Always post the interactive view, even for an empty queue: the
        # empty-state still offers the Add-track affordance, so a viewer can
        # populate the queue straight from the surface (the controller's Queue
        # button reaches the same view).
        view = QueueView(self, player)
        view.message = await ctx.send(
            view=view, allowed_mentions=discord.AllowedMentions.none()
        )

    # NOT named "history": the moderation cog's /cases already claims that as an
    # alias, and a prefix user typing ?history must keep reaching the moderation
    # case log they have always reached (test_command_tree_hygiene enforces it).
    @music.command(name="played")
    @commands.guild_only()
    async def played(self, ctx: commands.Context) -> None:
        """Show what this session has already played, newest first."""
        # Read-only browse, so the same gate as /queue: connected player, no
        # same-voice requirement to LOOK. Re-queueing from the card is gated on
        # the card itself (same-voice, like the queue view's Add track).
        player = await self._require_player(ctx, in_channel=False)
        if player is None:
            return

        entries = history_entries(player.queue)
        if not entries:
            await ctx.send(_("Nothing has played yet in this session."))
            return

        view = HistoryCard(self, player)
        view.message = await ctx.send(
            view=view, allowed_mentions=discord.AllowedMentions.none()
        )

    @commands.hybrid_command(name="nowplaying", aliases=["np", "current"])
    @commands.guild_only()
    async def nowplaying(self, ctx: commands.Context) -> None:
        """Show the interactive now-playing controller."""
        player = ctx.voice_client
        if not isinstance(player, sonolink.Player) or player.current is None:
            await ctx.send(
                _("Nothing is playing right now. Start something with `/play`.")
            )
            return
        # Same shared body as a bare /play: re-post here, but only MOVE the live
        # session's output channel for someone allowed to drive the room. Unlike
        # /play this is a READ, so a refused move still answers the question -
        # privately, with a copy nobody else sees (may_read_elsewhere).
        await self._repost_controller(ctx, player, may_read_elsewhere=True)

    @music.command(name="disconnect")
    @commands.guild_only()
    async def disconnect(self, ctx: commands.Context) -> None:
        """Disconnect the player from the voice channel."""
        player = await self._require_player(ctx, control=True)
        if player is None:
            return
        # The pause is only worth a word when 24/7 was keeping the bot here.
        was_247 = await controls.leave(self, player, ctx.author)
        if was_247:
            await ctx.send(
                _(
                    "Disconnected from the voice channel. 24/7 is paused for "
                    "this server until you /play again or re-enable it."
                )
            )
        else:
            await ctx.send(_("Disconnected from the voice channel."))

    # ------------------------------------------------------------------
    # 24/7 music (Yasuho+ M4b)
    #
    # No existing Discord-side command surface to extend: every other music
    # config key (cogs/music/guild_config.py) is dashboard-only, written by
    # the Node process straight into guild_settings, with no slash/prefix
    # command of its own. 24/7 gets one, nested under /music (zero extra
    # top-level command slots - see the module's own capacity note above),
    # gated like every other admin-config group in this codebase
    # (``commands.has_permissions(manage_guild=True)`` - e.g. /levelconfig,
    # /ticket, /automod), not the DJ/mod playback gate the rest of /music
    # uses: this changes server CONFIGURATION, not who may drive a live
    # session.
    # ------------------------------------------------------------------

    @music.group(name="alwayson")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def alwayson(self, ctx: commands.Context) -> None:
        """Configure 24/7 music (Yasuho+): enable, disable, status."""
        if ctx.invoked_subcommand is None:
            await self._send_alwayson_status(ctx)

    async def _send_247_upsell(self, ctx: commands.Context) -> None:
        """The 24/7 "part of Yasuho+" refusal with its upsell riding along."""
        text = _("24/7 music is part of Yasuho+. See /premium for options.")
        # Both callers sit behind has_permissions(manage_guild=True), so the
        # invoker always has Manage Server here - is_admin is never False.
        upsell = await premium_upsell.for_guild_refusal(
            self.bot,
            limit_key="music_247",
            guild_id=ctx.guild.id,
            person_id=ctx.author.id,
            is_admin=True,
            already_top_tier=False,
            kind="unlock",
            allow_button=premium_upsell.is_slash_context(ctx),
        )
        view = None
        if upsell is not None:
            text = text + "\n" + upsell.line
            view = upsell.view()
        await ctx.send(text, ephemeral=True, view=view)

    @alwayson.command(name="enable")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(channel="The voice channel to stay connected in.")
    async def alwayson_enable(
        self,
        ctx: commands.Context,
        channel: typing.Union[discord.VoiceChannel, discord.StageChannel],
    ) -> None:
        """Turn on 24/7 music in a voice channel (Yasuho+)."""
        limits = resolve_guild_limits(self.bot, ctx.guild.id)
        if not limits.music_247:
            await self._send_247_upsell(ctx)
            return

        if not _bot_can_join(ctx.guild, channel):
            # Checked BEFORE anything is stored: the join itself would only
            # time out (see _bot_can_join), leaving a setting that can never
            # connect.
            await ctx.send(
                _(
                    "I do not have permission to join {channel} (I need "
                    "Connect and Speak there). 24/7 was not enabled."
                ).format(channel=channel.mention)
            )
            return

        await self.always_on.ensure_loaded(self.bot.db_pool)
        # A guild that is already an active 24/7 session (re-picking its
        # channel, or re-enabling after a suspend) does not need a fresh
        # ceiling slot - it already holds one. Only a guild NOT currently
        # counted needs the capacity check before admission.
        already_active = isinstance(
            ctx.guild.voice_client, Player
        ) and self._is_247_active(ctx.guild.id)
        if not already_active:
            active = always_on.count_active_sessions(self.bot, self.always_on)
            if active >= always_on.MAX_247_SESSIONS:
                await ctx.send(
                    _(
                        "Yasuho+ 24/7 is at capacity right now ({max} "
                        "servers). Please try again later."
                    ).format(max=always_on.MAX_247_SESSIONS),
                    ephemeral=True,
                )
                return

        await self.always_on.enable(self.bot.db_pool, ctx.guild.id, channel.id)

        player = ctx.guild.voice_client
        if not isinstance(player, Player):
            try:
                player = await connect_player(channel)
            except VoiceConnectFailed as exc:
                # Every refusal, a timeout included, comes back already worded -
                # see player.connect_player.
                # The setting itself stays configured; the restore/reconnect
                # passes (or another /music alwayson enable) try again.
                await ctx.send(
                    _(
                        "24/7 is now configured for {channel}, but I could "
                        "not join yet: {reason}"
                    ).format(channel=channel.mention, reason=exc.message)
                )
                return
            except discord.Forbidden:
                await self.always_on.disable(self.bot.db_pool, ctx.guild.id)
                log.warning(
                    "MUSIC-247-OFF guild=%s reason=no-permission", ctx.guild.id
                )
                await ctx.send(
                    _(
                        "I do not have permission to join {channel} (I need "
                        "Connect and Speak there). 24/7 was not enabled."
                    ).format(channel=channel.mention)
                )
                return
            player.home = ctx.channel
            player.home_provisional = True
            await self._apply_server_defaults(player)
        await ctx.send(
            _("24/7 is on for {channel}. I will stay connected there.").format(
                channel=channel.mention
            )
        )
        await player.stage.member_started()

    @alwayson.command(name="disable")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def alwayson_disable(self, ctx: commands.Context) -> None:
        """Turn off 24/7 music for this server."""
        await self.always_on.ensure_loaded(self.bot.db_pool)
        if not self.always_on.is_enabled(ctx.guild.id):
            await ctx.send(_("24/7 is already off for this server."))
            return
        await self.always_on.disable(self.bot.db_pool, ctx.guild.id)
        await ctx.send(
            _(
                "24/7 is now off for this server. I will leave like normal "
                "when idle or empty."
            )
        )

    async def _set_radio_playlist(
        self, guild_id: int, playlist: typing.Optional[str], shuffle: bool
    ) -> typing.Tuple[str, typing.Optional[str]]:
        """Pick (or with ``playlist=None`` clear) the 24/7 playlist; return
        ``(code, display_name)``.

        THE one seam behind ``/music alwayson radio`` and the dashboard action;
        callers own the who-may-do-it gate. ``playlist`` is a name or a
        ``name_norm`` (normalisation is idempotent). Codes: ``set`` / ``off`` /
        ``not_premium`` / ``not_247`` / ``playlist_not_found``. Clearing is never
        premium-gated: a lapsed server must be able to unset it.
        """
        name = None
        if playlist is not None:
            if not resolve_guild_limits(self.bot, guild_id).music_247:
                return "not_premium", None
        await self.always_on.ensure_loaded(self.bot.db_pool)
        if not self.always_on.is_enabled(guild_id):
            return "not_247", None
        norm = None
        if playlist is not None:
            norm = normalize_name(playlist)
            name = await self._fetch_guild_playlist_name(guild_id, norm)
            if name is None:
                return "playlist_not_found", None
        if not await self.always_on.set_radio(
            self.bot.db_pool, guild_id, norm, shuffle
        ):
            return "not_247", None
        self.radio247_refresh(guild_id)
        if name is None:
            return "off", None
        return "set", name

    @alwayson.command(name="radio")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(
        playlist="The server playlist to loop 24/7. Leave empty to turn it off.",
        order="Play it shuffled or in order.",
    )
    @app_commands.choices(order=RADIO_ORDER_CHOICES)
    async def alwayson_radio(
        self,
        ctx: commands.Context,
        playlist: typing.Optional[str] = None,
        order: str = "shuffle",
    ) -> None:
        """Loop a server playlist on the 24/7 player (Yasuho+)."""
        await ctx.defer(ephemeral=True)
        shuffle = order != "order"
        code, name = await self._set_radio_playlist(ctx.guild.id, playlist, shuffle)
        if code == "not_premium":
            await self._send_247_upsell(ctx)
        elif code == "not_247":
            await ctx.send(
                _("24/7 is not on yet. Use /music alwayson enable first."),
                ephemeral=True,
            )
        elif code == "playlist_not_found":
            await ctx.send(
                _("There's no server playlist called **{name}**.").format(
                    name=echo_name(playlist)
                ),
                ephemeral=True,
                allowed_mentions=NO_PINGS,
            )
        elif code == "off":
            await ctx.send(_("The 24/7 playlist is off."), ephemeral=True)
        else:
            await ctx.send(
                _("The 24/7 playlist is now **{name}** ({order}).").format(
                    name=echo_name(name), order=_(_RADIO_ORDER_WORDS[shuffle])
                ),
                ephemeral=True,
                allowed_mentions=NO_PINGS,
            )

    @alwayson_radio.autocomplete("playlist")
    async def _alwayson_radio_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> typing.List[app_commands.Choice[str]]:
        return await self._serverplaylist_play_autocomplete(interaction, current)

    async def _radio_status_line(self, guild_id: int) -> str:
        """The status line for the 24/7 playlist (display name, not name_norm)."""
        radio = self.always_on.radio(guild_id)
        if radio is None:
            return _("24/7 playlist: off")
        norm, shuffle = radio
        # One indexed lookup of the name only: the tracks array (up to the
        # playlist cap of encoded blobs) is never read for a status line.
        name = await self._fetch_guild_playlist_name(guild_id, norm) or norm
        return _("24/7 playlist: **{name}** ({order})").format(
            name=echo_name(name), order=_(_RADIO_ORDER_WORDS[shuffle])
        )

    @alwayson.command(name="status")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def alwayson_status(self, ctx: commands.Context) -> None:
        """Show this server's 24/7 configuration."""
        await self._send_alwayson_status(ctx)

    async def _send_alwayson_status(self, ctx: commands.Context) -> None:
        """The shared body of a bare ``/music alwayson`` and its ``status``
        subcommand - see the ``levelconfig``/``_send_overview`` precedent."""
        await self.always_on.ensure_loaded(self.bot.db_pool)
        channel_id = self.always_on.channel_id(ctx.guild.id)
        if channel_id is None:
            await ctx.send(
                _("24/7 is off for this server. See /premium to turn it on.")
            )
            return
        channel = ctx.guild.get_channel(channel_id)
        channel_text = (
            channel.mention if channel is not None else _("an unknown channel")
        )
        limits = resolve_guild_limits(self.bot, ctx.guild.id)
        radio_line = await self._radio_status_line(ctx.guild.id)
        if not limits.music_247:
            await ctx.send(
                _(
                    "24/7 is configured for {channel} (inactive - needs "
                    "Yasuho+)."
                ).format(channel=channel_text)
                + "\n"
                + radio_line
            )
            return
        if self.always_on.is_suspended(ctx.guild.id):
            await ctx.send(
                _(
                    "24/7 is configured for {channel}, but paused until the "
                    "next /play or restart (someone disconnected me)."
                ).format(channel=channel_text)
                + "\n"
                + radio_line
            )
            return
        await ctx.send(
            _("24/7 is on for {channel}.").format(channel=channel_text)
            + "\n"
            + radio_line
        )

    # ------------------------------------------------------------------
    # Audio effects
    # ------------------------------------------------------------------

    @staticmethod
    def _has_manage_guild(actor: typing.Any) -> bool:
        """True when ``actor`` is a Member holding the Manage Server permission."""
        return (
            isinstance(actor, discord.Member)
            and actor.guild_permissions.manage_guild
        )

    @staticmethod
    def _format_retry_delay(seconds: float) -> str:
        """Humanise a quota retry_after (seconds) as a short, localised phrase."""
        seconds = max(1, int(math.ceil(seconds)))
        if seconds < 60:
            return ngettext("{count} second", "{count} seconds", seconds).format(
                count=seconds
            )
        minutes = int(math.ceil(seconds / 60))
        return ngettext("{count} minute", "{count} minutes", minutes).format(
            count=minutes
        )

    async def _run_effect_change(
        self, player: Player, guild_id: int, actor: typing.Any, key: str
    ) -> str:
        """Gate, apply and confirm an effect change; return a translated line.

        The single seam behind both /music filter and the controller's ephemeral
        picker. Same-voice is enforced by the callers. Here: resolve the preset,
        spend the guild effects quota (unless the actor is the DJ or a music
        manager, or the change is Off), apply through the effects seam (which owns
        the filtered-players ceiling), then refresh the controller and snapshot.
        Never raises - the effects seam swallows node errors and returns a code.

        The exemption goes through :meth:`_privileged` (hence
        :meth:`_is_music_manager`), not the raw Manage-Server check, so a guild's
        configured DJ role is exempt from the effects quota exactly as it is exempt
        from the vote and the control lock - one privilege rule, three gates, and
        the same "read the setting only when it can change the answer" ordering.
        """
        preset = effects.resolve_preset(key)
        if preset is None:
            return _("That effect isn't available.")
        is_off = preset.key == effects.OFF_KEY
        exempt = await self._privileged(effects.is_effect_exempt, player, actor)
        # Quota gate: only an ordinary listener switching to a real effect pays.
        if not is_off and not exempt and not self.quotas.effects_guild.check(guild_id):
            delay = self._format_retry_delay(
                self.quotas.effects_guild.retry_after(guild_id)
            )
            return _(
                "You're changing effects too quickly. Try again in {delay}."
            ).format(delay=delay)
        result = await effects.apply_preset(player, preset.key, quotas=self.quotas)
        if result == effects.RESULT_CEILING_FULL:
            return _(
                "A lot of servers are using effects right now - try again in a moment."
            )
        if result in (effects.RESULT_ERROR, effects.RESULT_UNKNOWN):
            return _("Something went wrong applying that effect.")
        # Success: charge the quota (non-off, non-exempt), refresh UI, persist.
        if not is_off and not exempt:
            self.quotas.effects_guild.hit(guild_id)
        if is_off:
            actions.note(player, actor, "effect_off")
        else:
            actions.note(player, actor, "effect", effect=f"{preset.emoji} {preset.label}")
        await refresh_panel(player)
        await self._snapshot(player)
        if is_off:
            return _("Effects cleared.")
        return _("Effect set to {emoji} {label}.").format(
            emoji=preset.emoji, label=preset.label
        )

    async def _apply_default_effect(self, player: Player, guild_id: typing.Any) -> None:
        """Apply the server's saved effect to a fresh player (Yasuho+), best-effort.

        Free guilds stop at the in-memory limits lookup (zero queries). The
        settings read rides the guild blob LRU. A full filtered-players ceiling
        is logged and the player simply plays unfiltered.
        """
        if guild_id is None or player.effect_preset is not None:
            return
        if not resolve_guild_limits(self.bot, guild_id).music_saved_effects:
            return
        key = await guild_config.default_effect(self._settings_pool(), guild_id)
        # Someone may have picked an effect while the read was in flight.
        if key is None or player.effect_preset is not None:
            return
        result = await effects.apply_preset(player, key, quotas=self.quotas)
        if result == effects.RESULT_CEILING_FULL:
            log.info(
                "Saved effect '%s' skipped for guild %s: filtered-player ceiling full",
                key,
                guild_id,
            )

    async def _save_default_effect(self, guild_id: int, key: str) -> str:
        """Save (or, for Off, clear) the server default effect; return a code.

        Codes: ``saved`` / ``cleared`` / ``unknown_preset`` / ``not_premium``.
        THE one seam behind the slash option, the panel button and the dashboard
        action; callers own the who-may-do-it gate. The CANONICAL key is stored
        (the input may be a label or another case; apply_preset looks keys up
        exactly), and clearing is never premium-gated: a lapsed server can
        always remove what it saved.
        """
        preset = effects.resolve_preset(key)
        if preset is None:
            return "unknown_preset"
        is_off = preset.key == effects.OFF_KEY
        if not is_off and not resolve_guild_limits(
            self.bot, guild_id
        ).music_saved_effects:
            return "not_premium"
        await settings.set_guild(
            self.bot.db_pool,
            guild_id,
            guild_config.KEY_DEFAULT_EFFECT,
            None if is_off else preset.key,
        )
        return "cleared" if is_off else "saved"

    async def _request_default_effect(
        self, player: Player, guild: discord.Guild, actor: typing.Any, key: str
    ) -> typing.Tuple[str, typing.Any]:
        """The member-facing save: manager gate, premium upsell, a line to show.

        Returns ``(text, view_or_None)``; the view carries the upsell button.
        """
        if not await self._is_music_manager(player, actor):
            return (
                _(
                    "Only members with Manage Server or the DJ role can save "
                    "the server's default effect."
                ),
                None,
            )
        code = await self._save_default_effect(guild.id, key)
        if code == "not_premium":
            text = _("Saving a default effect is a Yasuho+ perk.")
            upsell = await premium_upsell.for_guild_refusal(
                self.bot,
                limit_key="music_saved_effects",
                guild_id=guild.id,
                person_id=actor.id,
                is_admin=premium_upsell.invoker_is_admin(actor),
                already_top_tier=premium_upsell.is_guild_already_top_tier(
                    self.bot, guild.id
                ),
                kind="unlock",
            )
            if upsell is None:
                return text, None
            return text + "\n" + upsell.line, upsell.view()
        if code == "saved":
            return _("Saved as this server's default effect."), None
        if code == "cleared":
            return _("The server's default effect was cleared."), None
        return _("That effect isn't available."), None

    @music.command(name="filter")
    @commands.guild_only()
    @app_commands.describe(
        preset="The audio effect to apply, or Off to clear.",
        save_as_default="Also save it as the server's default effect (Yasuho+).",
    )
    @app_commands.choices(preset=EFFECT_CHOICES)
    async def filter_command(
        self, ctx: commands.Context, *, preset: str, save_as_default: bool = False
    ) -> None:
        """Apply an audio effect preset to the current playback (Off to clear)."""
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            # The panel is drawn again before the reply: answer the 3 s clock first.
            await ctx.defer(ephemeral=True)
        player = await self._require_player(ctx, control=True)
        if player is None:
            return
        message = await self._run_effect_change(
            player, ctx.guild.id, ctx.author, preset
        )
        if not save_as_default:
            await ctx.send(message, ephemeral=True)
            return
        saved, view = await self._request_default_effect(
            player, ctx.guild, ctx.author, preset
        )
        kwargs = {"view": view} if view is not None else {}
        await ctx.send(message + "\n" + saved, ephemeral=True, **kwargs)

    # ------------------------------------------------------------------
    # Lyrics
    # ------------------------------------------------------------------

    async def _start_lyrics_follow(
        self, player: Player, result: lyrics.LyricsResult, track: typing.Any
    ) -> str:
        """Start (or replace) this guild's synced-lyrics session; return a code.

        The seam the static card's Follow button calls. Posts the live message in
        the player's home (music) channel and drives it off the timed lines. Only
        a timed result with a home channel can follow; a full process-wide ceiling
        refuses cleanly (:data:`lyrics.START_CEILING_FULL`) and the card says so.
        """
        channel = getattr(player, "home", None)
        guild = getattr(getattr(player, "channel", None), "guild", None)
        if channel is None or guild is None or not result.is_timed:
            return lyrics.START_UNAVAILABLE
        try:
            session = await self.lyrics_sessions.start(
                guild_id=guild.id,
                player=player,
                channel=channel,
                result=result,
                track=track,
            )
        except lyrics.LyricsPostFailed:
            return lyrics.START_UNAVAILABLE
        return lyrics.START_OK if session is not None else lyrics.START_CEILING_FULL

    def count_lyrics_lookup(self, user_id: int, guild_id: int) -> typing.Optional[str]:
        """Charge one lookup of lyrics, or say why there can't be one now.

        Once per lookup, whatever it finds: per member (stop one person hammering the
        provider) and per server (stop a whole one).
        """
        quotas = self.quotas
        if not quotas.lyrics_user.check(user_id):
            delay = self._format_retry_delay(quotas.lyrics_user.retry_after(user_id))
            return _(
                "You've looked up lyrics too many times. Try again in {delay}."
            ).format(delay=delay)
        if not quotas.lyrics_guild.check(guild_id):
            delay = self._format_retry_delay(quotas.lyrics_guild.retry_after(guild_id))
            return _(
                "This server has looked up too many lyrics. Try again in {delay}."
            ).format(delay=delay)
        quotas.lyrics_user.hit(user_id)
        quotas.lyrics_guild.hit(guild_id)
        return None

    @music.command(name="lyrics")
    @commands.guild_only()
    async def lyrics_command(self, ctx: commands.Context) -> None:
        """Show the lyrics for the current track, with an optional live follow."""
        # Read-only: anyone may look up lyrics (no DJ / same-voice gate). The
        # synced follow, which posts publicly, re-checks same-voice on its button.
        player = await self._require_player(ctx, in_channel=False)
        if player is None:
            return
        if player.current is None:
            await ctx.send(_("There's nothing playing right now."), ephemeral=True)
            return

        track = player.current  # the next song may start during the search
        result = lyrics.known(track)
        if result is None:
            refusal = self.count_lyrics_lookup(ctx.author.id, ctx.guild.id)
            if refusal is not None:
                await ctx.send(refusal, ephemeral=True)
                return
            await ctx.defer(ephemeral=True)
            result = await lyrics.fetch_lyrics(player)
        if not result.has_lyrics:
            await ctx.send(
                _("I couldn't find any lyrics for this track."), ephemeral=True
            )
            return
        await ctx.send(
            view=lyrics.StaticLyricsCard(self, player, result, track),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    # ------------------------------------------------------------------
    # Prefix compatibility shims for the commands folded into /music.
    #
    # These are commands.command (NOT hybrid): they exist only on the text
    # side, so they register no application command and cost none of the 100
    # global slash slots that forced the fold. Each shim re-declares the exact
    # name, aliases, checks and short_doc of the command it replaces, so every
    # prefix invocation anyone has in muscle memory keeps working unchanged -
    # ?search, ?previous, ?back, ?seek, ?shuffle, ?mix, ?clearqueue, ?cq,
    # ?clearq, ?loop, ?played, ?hist, ?recent, ?disconnect, ?dc, ?leave,
    # ?filter, ?fx, ?effect, ?effects, ?filters, ?lyrics, ?ly - and ?help still
    # lists them one per line.
    #
    # Each shim delegates through Command.__call__ (discord.py's documented
    # "call the callback directly" API), so every body stays in exactly one
    # place: the subcommand above. Cooldowns are declared on the shim as well
    # as on the subcommand where the original carried one - the two are
    # separate commands with separate buckets, so each surface needs its own.
    # ------------------------------------------------------------------
    @commands.command(name="search")
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def search_prefix(self, ctx: commands.Context, *, query: str) -> None:
        """Browse tracks, albums, artists and playlists, and queue any of them."""
        await self.search_cmd(ctx, query=query)

    @commands.command(name="previous", aliases=["back"])
    @commands.guild_only()
    async def previous_prefix(self, ctx: commands.Context) -> None:
        """Replay the previous track and requeue the current one."""
        await self.previous(ctx)

    @commands.command(name="seek")
    @commands.guild_only()
    async def seek_prefix(self, ctx: commands.Context, *, position: str) -> None:
        """Jump to a position in the current track."""
        await self.seek(ctx, position=position)

    @commands.command(name="shuffle", aliases=["mix"])
    @commands.guild_only()
    async def shuffle_prefix(self, ctx: commands.Context) -> None:
        """Shuffle the upcoming tracks in the queue."""
        await self.shuffle(ctx)

    @commands.command(name="clearqueue", aliases=["cq", "clearq"])
    @commands.guild_only()
    async def clearqueue_prefix(self, ctx: commands.Context) -> None:
        """Clear the upcoming queue while the current track keeps playing."""
        await self.clearqueue(ctx)

    @commands.command(name="loop")
    @commands.guild_only()
    async def loop_prefix(
        self,
        ctx: commands.Context,
        mode: typing.Literal["track", "all", "off"] = "track",
    ) -> None:
        """Set the loop mode for the queue."""
        await self.loop(ctx, mode)

    @commands.command(name="played", aliases=["hist", "recent"])
    @commands.guild_only()
    async def played_prefix(self, ctx: commands.Context) -> None:
        """Show what this session has already played, newest first."""
        await self.played(ctx)

    @commands.command(name="disconnect", aliases=["dc", "leave"])
    @commands.guild_only()
    async def disconnect_prefix(self, ctx: commands.Context) -> None:
        """Disconnect the player from the voice channel."""
        await self.disconnect(ctx)

    @commands.command(name="filter", aliases=["fx", "effect", "effects", "filters"])
    @commands.guild_only()
    async def filter_prefix(self, ctx: commands.Context, *, preset: str) -> None:
        """Apply an audio effect preset to the current playback (Off to clear)."""
        await self.filter_command(ctx, preset=preset)

    @commands.command(name="lyrics", aliases=["ly"])
    @commands.guild_only()
    async def lyrics_prefix(self, ctx: commands.Context) -> None:
        """Show the lyrics for the current track, with an optional live follow."""
        await self.lyrics_command(ctx)

    # ------------------------------------------------------------------
    # Favourites / playlist commands
    # ------------------------------------------------------------------

    async def _show_favourites(
        self, ctx: commands.Context, member: discord.Member
    ) -> None:
        """Send the interactive favourites card for a member (newest first).

        Own list: every listed track carries Play / Remove actions, so removing
        one is a pick rather than a number typed against a listing that may have
        moved. Someone else's list stays a read-only card - their saved tracks
        are theirs to manage.
        """
        rows = await self._fetch_favourites(member.id)
        if not rows:
            if member == ctx.author:
                await ctx.send(_("You have no saved favourites yet."))
            else:
                await ctx.send(
                    _("{name} has no saved favourites yet.").format(
                        name=member.display_name
                    )
                )
            return

        card = FavouritesCard(self, ctx.author.id, member, list(rows))
        card.message = await ctx.send(
            view=card, allowed_mentions=discord.AllowedMentions.none()
        )

    @commands.hybrid_group(
        name="playlist",
        aliases=["fav", "favorites", "pl"],
        fallback="list",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @app_commands.describe(member="Whose favourites to show (defaults to you).")
    async def playlist(
        self, ctx: commands.Context, member: typing.Optional[discord.Member] = None
    ) -> None:
        """Show your saved favourite tracks, or another member's."""
        await self._show_favourites(ctx, member or ctx.author)

    @playlist.command(name="play")
    @commands.guild_only()
    async def playlist_play(self, ctx: commands.Context) -> None:
        """Queue every track in your favourites and start playing.

        Resolve first, connect second - the sibling ``/serverplaylist play``
        shape, so a load that turns up nothing never drags the bot into a voice
        channel to announce its own failure.
        """
        if await self._turn_away(ctx):
            return
        await ctx.defer()

        if not self._nodes_available():
            music_usage.refused(self.bot, ctx.voice_client, music_usage.SEARCH_ERROR)
            await ctx.send(
                _("Music is unavailable right now. Try again in a few minutes.")
            )
            return

        rows = await self._fetch_favourites(ctx.author.id)
        # Archived (M4c): over today's effective cap, this guild member has
        # lost Pack Confort since saving the excess. Play-all silently skips
        # them (removal/export still see every row - only this load path
        # drops them) rather than refusing the whole command for the active
        # majority; a single archived pick still gets its own explicit
        # refusal (FavouritesCard._play_one).
        limits = premium.resolve_user_limits(self.bot, ctx.author.id)
        archival = classify_favourites(rows, limits.max_favourites)
        rows = [r for r in rows if archival.is_active(r["identifier"])]
        if not rows:
            music_usage.refused(self.bot, ctx.voice_client, music_usage.NOT_FOUND)
            await ctx.send(_("You have no saved favourites to play."))
            return

        # Cheap refusal BEFORE the resolve. The connect seam below says the same
        # thing, but reaching it costs up to a full batch of Lavalink searches
        # (legacy favourites carry no blob) plus a backfill write - work for a
        # caller who cannot hear the result. Word-for-word the connect seam's
        # line, so there is one refusal wording, not two.
        if ctx.voice_client is None and (
            not ctx.author.voice or not ctx.author.voice.channel
        ):
            music_usage.refused(self.bot, ctx.voice_client, music_usage.NOT_IN_VOICE)
            await ctx.send(_("You must be in a voice channel first."))
            return

        # Second cheap refusal, same reasoning as the one above: a queue already
        # at the cap has no room for ANY of these, and the resolve below can cost
        # a full batch of Lavalink searches plus a backfill write for a caller who
        # will hear none of it. Only a live player can be full - no voice client
        # (or one with no queue at all) reads as "all the room in the world", so
        # a session about to be born is never refused here.
        if queue_room_left(getattr(ctx.voice_client, "queue", None)) <= 0:
            await ctx.send(queue_full_message())
            return

        with music_usage.lavalink_errors(
            music_usage.refused, self.bot, ctx.voice_client
        ):
            tracks, skipped, deferred = await self.resolve_favourites(
                ctx.author.id, rows
            )
        if not tracks:
            music_usage.refused(self.bot, ctx.voice_client, music_usage.SEARCH_ERROR)
            message = _("None of your favourites could be loaded right now.")
            if deferred:
                # The cap is stated even when the batch it covered failed, so a
                # list whose loadable half is still queued behind it never looks
                # like it was tried in full. Same wording as the success path.
                message += ngettext(
                    " {deferred} older favourite is still waiting - run this again"
                    " to add it.",
                    " {deferred} older favourites are still waiting - run this again"
                    " to add them.",
                    deferred,
                ).format(deferred=deferred)
            await ctx.send(message)
            return

        opened = ctx.voice_client is None
        player = await self._connect_for_playlist(ctx)
        if player is None:
            return

        # The cap decides last, at the put: the connect and the resolve above are
        # awaits, so the queue can have grown since the cheap refusal. Queue the
        # head that fits and state the tail below.
        tracks, over_cap = fit_queue_additions(player.queue, tracks)
        if not tracks:
            await ctx.send(queue_full_message())
            return

        placed = await self._put_requested(player, tracks, ctx.author)
        tracks = placed.accepted
        if not tracks:
            await ctx.send(placed.refusal())
            return

        # Playing favourites is an explicit choice: it ends any radio session.
        player.radio_genre = None
        starting = should_start_now(player)
        if starting:
            with music_usage.lavalink_errors(
                music_usage.ended, self.bot, player if opened else None
            ):
                await start_now(player, next_requested(player))
        await self._snapshot(player)
        if not starting:
            await refresh_panel(player)

        count = len(tracks)
        message = ngettext(
            "Queued {count} track from your favourites.",
            "Queued {count} tracks from your favourites.",
            count,
        ).format(count=count)
        if skipped:
            # Byte-identical to the shared-playlist skip line on purpose: same
            # fact, same wording, one msgid already translated in every locale.
            message += ngettext(
                " {skipped} track was skipped - it could not be loaded.",
                " {skipped} tracks were skipped - they could not be loaded.",
                skipped,
            ).format(skipped=skipped)
        if deferred:
            # Honest about the cap instead of pretending the list is done: these
            # are older favourites with no stored blob, and every run converts a
            # batch of them, so running it again finishes the job for good.
            message += ngettext(
                " {deferred} older favourite is still waiting - run this again"
                " to add it.",
                " {deferred} older favourites are still waiting - run this again"
                " to add them.",
                deferred,
            ).format(deferred=deferred)
        message += queue_full_suffix(over_cap) + placed.suffix()
        await ctx.send(message)

    @playlist.command(name="add")
    @commands.guild_only()
    @app_commands.describe(
        query="A song to search for and save (defaults to the current track)."
    )
    async def playlist_add(
        self, ctx: commands.Context, *, query: typing.Optional[str] = None
    ) -> None:
        """Save the current track, or a searched track, to your favourites."""
        if not query or not query.strip():
            player = ctx.voice_client
            if not isinstance(player, sonolink.Player) or player.current is None:
                await ctx.send(
                    _("Nothing is playing - give me a song name or URL to save.")
                )
                return
            track = player.current
        else:
            if not self._nodes_available():
                await ctx.send(
                    _("Music is unavailable right now. Try again in a few minutes.")
                )
                return
            if not self.quotas.search_user.hit(ctx.author.id):
                await ctx.send(slow_down(), ephemeral=True)
                return
            await ctx.defer()
            track = _first_track(await self._search(query, asker=ctx.author.id))
            if track is None:
                await ctx.send(_("Could not find any tracks for that query."))
                return

        result = await self.add_favourite(ctx.author.id, track)
        if result == "added":
            await ctx.send(
                _("Added **{title}** by `{author}` to your favourites.").format(
                    title=safetext.public_echo(track.title, limit=TITLE_ECHO_LIMIT),
                    author=safetext.code_span(track.author, limit=TITLE_ECHO_LIMIT),
                )
            )
        elif result == "full":
            max_favourites = premium.resolve_user_limits(
                self.bot, ctx.author.id
            ).max_favourites
            text = _(
                "Your favourites are full (max {max}). Remove some first."
            ).format(max=max_favourites)
            # Same "favourites" key the controller's star button already
            # wires - this is the OTHER Discord-facing site for the same cap
            # (``/playlist add``). ``ctx.send`` here is public (no
            # ``ephemeral=True``), so on slash the upsell rides a separate
            # ephemeral followup instead of being merged into it; on prefix
            # it is appended to the one and only message.
            is_slash = premium_upsell.is_slash_context(ctx)
            upsell = await premium_upsell.for_user_refusal(
                self.bot,
                limit_key="favourites",
                person_id=ctx.author.id,
                already_top_tier=premium_upsell.is_user_already_top_tier(
                    self.bot, ctx.author.id
                ),
                benefit=str(premium.USER_PREMIUM.max_favourites),
                allow_button=is_slash,
            )
            if upsell is None:
                await ctx.send(text)
            elif not is_slash:
                await ctx.send(text + "\n" + upsell.line)
            else:
                await ctx.send(text)
                followup_kwargs = {"ephemeral": True}
                view = upsell.view()
                if view is not None:
                    followup_kwargs["view"] = view
                await ctx.interaction.followup.send(upsell.line, **followup_kwargs)
        else:
            await ctx.send(
                _("**{title}** is already in your favourites.").format(
                    title=safetext.public_echo(track.title, limit=TITLE_ECHO_LIMIT)
                )
            )

    @playlist.command(name="remove", aliases=["rm", "delete", "del"])
    @commands.guild_only()
    @app_commands.describe(index="The number of the favourite in your list.")
    async def playlist_remove(self, ctx: commands.Context, index: int) -> None:
        """Remove the favourite at the given position in your list.

        Kept for back-compat (and for anyone who prefers typing), but the card
        ``/playlist`` opens is the primary surface now: it removes by pick, so
        there is no position to miscount. Both paths end at the same
        identifier-addressed delete.
        """
        rows = await self._fetch_favourites(ctx.author.id)
        if not rows:
            await ctx.send(_("You have no saved favourites to remove."))
            return
        if index < 1 or index > len(rows):
            await ctx.send(
                _("Pick a number between 1 and {max}.").format(max=len(rows))
            )
            return

        row = rows[index - 1]
        await self.delete_favourite(ctx.author.id, row["identifier"])
        await ctx.send(
            _("Removed **{title}** from your favourites.").format(
                title=safetext.public_echo(
                    row["title"] or _("Unknown title"), limit=TITLE_ECHO_LIMIT
                )
            )
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Music(bot))


# ---------------------------------------------------------------------------
# UI layer
# ---------------------------------------------------------------------------
# The interactive Discord UI (now-playing controller, queue view, vibe / join
# cards, their modals and selects) lives in views.py, and the /search browser and
# /play picker in search.py. Both are imported here at the BOTTOM, after this
# module's engine helpers are defined, because views.py imports those helpers at
# module load (and search.py imports _ModalPlayContext from views lazily, only
# inside its pick callbacks); music.py is always the package's import entry point
# (the loaded extension), so the cycle resolves music-first. The view classes are
# re-bound into this module's namespace so the cog's call sites - and the test
# suite, which references them as cogs.music.music.<name> - keep working.
from cogs.music import controls, search
from cogs.music.views import (
    FavouritesCard,
    HistoryCard,
    JoinVoiceCard,
    MusicController,
    QueueView,
    VibeCard,
    _JoinCardContext,
    control_refusal,
)
