"""What a member does from the player page (``cogs/system/activity.py``).

The page names an action, the number of the song it was aimed at and at most one whole
number, or the words of a search; never a server or a channel. Each action goes through the functions the panel
and the commands use, so the rules, the saved state and "who did what" are the same.
What the page shows is only a help: :func:`act` checks everything again.
"""

from __future__ import annotations

import asyncio
import json
import logging
import typing

# ``room_view`` first: the music modules import each other in that order.
from cogs.music import (
    blocks,
    controls,
    guild_config,
    lyrics,
    playerinfo,
    room_view,
    vibes,
    views,
    voteskip,
)
from cogs.music.music import (
    add_song,
    can_go_previous,
    can_move_on,
    may_start,
    play_queued,
    refresh_panel,
    slow_down,
)
from cogs.music.player import _first_track, _normalize_result_tracks
from cogs.music.search import is_url_query
from cogs.system.dashboard_music_actions import _MUSIC_LOCKS
from tools.i18n import _, ngettext
from tools.quotas import SlidingWindowQuota
from tools.rate_limit import FixedWindowRateLimiter

log = logging.getLogger(__name__)

RESULTS = 10
MAX_QUERY = 300  # characters: a link with its tracking tail fits
# Each action, and the highest number it takes (None: it takes none). A search takes words.
ORDERS = {
    "pause": None,
    "resume": None,
    "next": None,
    "previous": None,
    "seek": 604_800,  # seconds
    "volume": views.VOLUME_BUTTON_MAX,
    "play": 2**32 - 1,  # room_view.song_id
    "add": RESULTS - 1,  # its place in the last search of that page
    "search": MAX_QUERY,
    "shuffle": None,
    "loop": 2,  # its place in LOOPS
    "favorite": 1,  # 0: no longer one
    "lyrics": None,
}
LOOPS = tuple(controls.LOOP_MODES)  # off, the whole queue, this song
LOCK_SECONDS = 5
PANEL_SECONDS = 1.0
SEARCH_SECONDS = 8  # less than a page waits (activity.ACTION_SECONDS)

# One search every 5 seconds for one member, two in a row at most.
_searches = SlidingWindowQuota(2, 10.0)
_room_searches = SlidingWindowQuota(4, 10.0)  # so one room can't take them all
# For everybody: they all reach YouTube from this one address. The window is longer than a
# search can last, so this also limits how many run at the same time.
_all_searches = FixedWindowRateLimiter(limit=10, window=10.0, capacity=1)

_redrawing: typing.Dict[typing.Any, asyncio.Task] = {}


class Refused(Exception):
    """Its text is for the member, already in their language."""


def read(text: str) -> typing.Optional[typing.Tuple[str, int, typing.Any]]:
    """``(action, song, number)`` from a message, None when our page did not write it."""
    try:
        order = json.loads(text)
        do, song, to = order["do"], order["n"], order.get("to")
        most = ORDERS[do]
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
        return None
    if do == "search":
        # A text cut in the middle of an emoji cannot be sent to Lavalink as it is.
        to = to.encode("utf-8", "ignore").decode().strip() if type(to) is str else ""
        return (do, song, to) if type(song) is int and 0 < len(to) <= most else None
    # ``type``: a bool is an int too.
    fits = to is None if most is None else type(to) is int and 0 <= to <= most
    return (do, song, to) if fits and type(song) is int else None


def _not_a_dj() -> str:
    return _("Only a DJ or a moderator can control playback.")


async def rights(cog, player, member) -> typing.Dict[str, typing.Any]:
    """What the page may offer this member, and why not the rest."""
    blocked = blocks.is_blocked(player, member)
    control = not blocked and await cog._can_control(player, member)
    return {
        "why": blocks.refusal() if blocked else "" if control else _not_a_dj(),
        "can": {
            "control": control,
            "next": not blocked and can_move_on(player),
            "previous": control and can_go_previous(player),
            "add": not blocked,
            "shuffle": control and len(player.queue.tracks) > 1,
        },
        "loop": LOOPS.index(controls.loop_of(player)),
    }


def _check(bot, player, user_id, song, *, personal=False):
    """The member, if they may still act on that song (None: on no song in particular).

    ``personal``: it changes nothing for the others, so a blocked member may do it.

    No await in here, nor between it and the action: nothing can change meanwhile. Only
    an add reads the server's settings once more, as /play does.
    """
    current, member = room_view.seat(bot, user_id)
    if current is None or current is not player:
        raise Refused(_("You must be in my voice channel to use these controls."))
    if not personal and blocks.is_blocked(player, member):
        raise Refused(blocks.refusal())
    if song is not None and (
        player.current is None or player.choosing or player.playback != song
    ):
        raise Refused(_("This track already ended."))
    return member


def _unreachable() -> str:
    return _("The player can't be reached right now. Try again in a moment.")


async def is_open(bot, guild_id) -> bool:
    """Whether this server lets its members use the page."""
    return await guild_config.player_page_enabled(bot.db_pool, guild_id)


async def _check_open(bot, player):
    if not await is_open(bot, playerinfo.guild_id_of(player)):
        raise Refused(_("The player is turned off on this server."))


async def _present(bot, player, user_id, song, *, personal=False):
    """:func:`_check`, once Discord has confirmed who is in the room."""
    _check(bot, player, user_id, song, personal=personal)
    await _check_open(bot, player)
    if not await bot.get_cog("Webstats").gateway_answers(player.channel.guild):
        raise Refused(_unreachable())
    return _check(bot, player, user_id, song, personal=personal)


async def act(bot, user_id, do, song, to) -> str:
    """Do what a page asked; what to tell the member, "" when the page shows it.

    To add a song, ``song`` is None and ``to`` is the track itself.
    """
    cog, player = bot.get_cog("Music"), room_view.seat(bot, user_id)[0]
    try:
        member = await _present(bot, player, user_id, song)
        # Before the lock: a vote writes to Discord.
        if do == "next":
            if not can_move_on(player):  # no public vote for a song nothing can follow
                raise Refused(_("There is nothing left to skip to."))
            # Never None: without a channel for its message, the vote is an instant skip.
            decision = await cog._request_skip(player, member, player.channel)
            if decision != voteskip.SKIP_INSTANT:
                return voteskip.skip_ack(decision)
        async with (
            asyncio.timeout(LOCK_SECONDS) as waiting,
            _MUSIC_LOCKS[playerinfo.guild_id_of(player)],
        ):
            waiting.reschedule(None)  # only for the lock: the action takes what it takes
            if do not in ("next", "add") and not await cog._can_control(player, member):
                raise Refused(_not_a_dj())
            await _check_open(bot, player)  # it may have been turned off while waiting
            member = _check(bot, player, user_id, song)
            said = await _run(cog, player, member, do, to)
    except Refused as refusal:
        return str(refusal)
    # The start of a song draws the panel by itself.
    if do in ("pause", "resume", "seek", "volume", "add", "shuffle", "loop"):
        _redraw_soon(player)
    return said or ""


async def _run(cog, player, member, do, to) -> typing.Optional[str]:
    if do in ("previous", "next", "play") and not may_start(cog, player):
        raise Refused(slow_down())
    if do in ("pause", "resume"):
        await controls.set_paused(cog, player, member, do == "pause")
    elif do == "volume":
        await controls.set_volume(player, member, to)
    elif do == "seek":
        if views.track_duration_ms(player.current) is None:
            raise Refused(_("I can't seek within a live stream."))
        target = vibes.SeekTarget(relative=False, milliseconds=to * 1000)
        await controls.seek(cog, player, member, target)
    elif do == "loop":
        controls.set_loop(player, member, LOOPS[to])
    elif do == "shuffle":
        if not await controls.shuffle(cog, player, member):
            raise Refused(_("Add a few more tracks before shuffling."))
    elif do == "previous":
        if not can_go_previous(player):
            raise Refused(_("There's no previous track to go back to."))
        if await cog._play_previous(player, member) is None:
            raise Refused(
                _("I can't go back - the previous track is no longer available.")
            )
    elif do == "next":
        result, _track = await cog._execute_skip(player, member)
        if result == voteskip.SKIP_RESULT_NONE:
            raise Refused(_("There is nothing left to skip to."))
    elif do == "add":
        placed = await add_song(cog, player, to, member)
        if not placed.accepted:
            raise Refused(placed.refusal())
        # Where it is now: the turns of each member decide its place, not the order of adds.
        for position, track in enumerate(player.queue.tracks, 1):
            if track is placed.accepted[0]:
                return _("Added to the queue at position {position}.").format(
                    position=position
                )
        return _("Now Playing")
    else:
        for index, track in enumerate(player.queue.tracks):
            if room_view.song_id(track) == to:
                await play_queued(cog, player, index, track, member)
                return None
        raise Refused(_("That track is no longer in the queue."))


def _check_nodes(cog) -> None:
    if not cog._nodes_connected():
        raise Refused(_("Music is unavailable right now. Try again in a few minutes."))


async def favorite(bot, user_id, song, wanted) -> str:
    """Put the song in the member's favourites, or take it out."""
    cog, player = bot.get_cog("Music"), room_view.seat(bot, user_id)[0]
    try:
        await _present(bot, player, user_id, song, personal=True)
        track = player.current
        if not wanted:
            await cog.delete_favourite(user_id, track.identifier)
        elif await cog.add_favourite(user_id, track) == "full":
            raise Refused(views.favourites_full(bot, user_id))
    except Refused as refusal:
        return str(refusal)
    return ""


async def find_lyrics(bot, user_id, song) -> typing.Union[str, typing.Dict[str, typing.Any]]:
    """The message with the lyrics of the song, or the text saying why there is none."""
    cog, player = bot.get_cog("Music"), room_view.seat(bot, user_id)[0]
    try:
        async with asyncio.timeout(SEARCH_SECONDS):
            await _present(bot, player, user_id, song, personal=True)
            result = lyrics.known(player.current)
            if result is None:
                _check_nodes(cog)
                refusal = cog.count_lyrics_lookup(user_id, playerinfo.guild_id_of(player))
                if refusal is not None:
                    raise Refused(refusal)
                result = await lyrics.fetch_lyrics(player)
                await _check_open(bot, player)
            _check(bot, player, user_id, song, personal=True)  # still that song
    except Refused as refusal:
        return str(refusal)
    return room_view.lyrics(song, result)


async def search(bot, user_id, query) -> typing.Union[str, typing.List[typing.Any]]:
    """The songs found, the best first, or the text saying why there is no answer."""
    cog, player = bot.get_cog("Music"), room_view.seat(bot, user_id)[0]
    try:
        # It changes nothing, so it can be cut.
        async with asyncio.timeout(SEARCH_SECONDS):
            await _present(bot, player, user_id, None)
            _check_nodes(cog)
            if not (
                _searches.hit(user_id)
                and _room_searches.hit(playerinfo.guild_id_of(player))
            ):
                raise Refused(slow_down())
            allowed, first = _all_searches.check("all")
            if not allowed:
                if first:
                    log.warning("Player page: too many searches at once")
                raise Refused(_unreachable())
            result = await cog._search(query, asker=user_id)
            await _check_open(bot, player)
    except Refused as refusal:
        return str(refusal)
    if not is_url_query(query):
        return _normalize_result_tracks(result)[:RESULTS]
    track = _first_track(result)
    # Never by truthiness: a song without a length is falsy (see playerinfo).
    return [] if track is None else [track]


def count(songs: typing.Sequence[typing.Any]) -> str:
    if not songs:
        return _("Could not find any tracks for that query.")
    return ngettext("{count} track", "{count} tracks", len(songs)).format(count=len(songs))


def _redraw_soon(player) -> None:
    """Draw the panel in a second, once for every change made until then."""
    if player in _redrawing:
        return

    async def redraw():
        try:
            await asyncio.sleep(PANEL_SECONDS)
        finally:
            del _redrawing[player]
        # A song may have started meanwhile: its own start still has to draw its panel.
        await refresh_panel(player, keep_rendered_id=True)

    _redrawing[player] = asyncio.create_task(redraw())
