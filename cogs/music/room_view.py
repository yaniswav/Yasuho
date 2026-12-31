"""What a member may see of the music in their voice channel, for the player page.

The page never says which server or channel it wants: :func:`seat` finds the room the
member is in, and looks again each time. What they do there is in
``cogs/system/activity_actions.py``.
"""

from __future__ import annotations

import re
import typing
import urllib.parse
import zlib

# ``music`` first: it and ``views`` import each other.
from cogs.music import music, playerinfo, views
from cogs.music.player import Player

MAX_SONGS = 30
MAX_TEXT = 200
MAX_LINES = 500
MAX_LYRICS = 20_000
# A position further than this from where it should be is a jump to tell the page.
JUMP_SECONDS = 1.5

# Discord only lets the page load the addresses declared for the application ("URL
# Mappings" in its portal): each of these hosts has one there, under this prefix.
COVER_PATHS = {
    "i.ytimg.com": "/ytimg",
    "i.scdn.co": "/scdn",
    "i1.sndcdn.com": "/sndcdn",
}


def seat(bot: typing.Any, user_id: int) -> typing.Tuple[typing.Any, typing.Any]:
    """The live player of the voice channel this member is in, and the member.

    ``(None, None)`` when there is none.

    Read from the bot's current caches: a player may still hold the guild and the
    channel of before a full reconnection.
    """
    if user_id in bot.blacklist:
        return None, None
    for player in bot.voice_clients:
        if not isinstance(player, Player):
            continue
        guild = bot.get_guild(playerinfo.guild_id_of(player))
        member = guild.get_member(user_id) if guild is not None else None
        if (
            member is not None
            and guild.voice_client is player
            and music.is_in_player_voice(player, member)
            and member.voice.channel.permissions_for(member).use_embedded_activities
        ):
            return player, member
    return None, None


def without_player(bot: typing.Any, user_id: int) -> typing.Any:
    """The server where a member :func:`seat` has no player for only needs a song.

    They are already in a voice channel there and the bot is in none. None: they need
    a channel first.
    """
    for guild in bot.guilds:
        voice = getattr(guild.get_member(user_id), "voice", None)
        if voice is not None and voice.channel is not None and guild.voice_client is None:
            return guild
    return None


def _cover(player: typing.Optional[Player], track: typing.Any) -> typing.Optional[str]:
    """The picture's address for the page, or None when it could not load it."""
    url = urllib.parse.urlsplit(views._cover_url(player, track) or "")
    prefix = COVER_PATHS.get(url.netloc)
    if prefix is None or not re.fullmatch(r"(/[\w-][\w.-]*)+", url.path, re.ASCII):
        return None
    return prefix + url.path


def _song(player: typing.Optional[Player], track: typing.Any) -> typing.Dict[str, typing.Any]:
    length = views.track_duration_ms(track)
    return {
        "title": str(track.title or "")[:MAX_TEXT],
        "author": str(track.author or "")[:MAX_TEXT],
        "length": None if length is None else length // 1000,  # None: a live stream
        "cover": _cover(player, track),
    }


def song_id(track: typing.Any) -> int:
    """What the page calls a waiting song. Two copies of one song share it."""
    return zlib.crc32((track.encoded or "").encode())


def state(
    player: Player,
    rights: typing.Optional[typing.Dict[str, typing.Any]] = None,
) -> typing.Dict[str, typing.Any]:
    """The message the page draws. ``t`` is its kind, ``n`` the number of the song."""
    # Never by truthiness: a song without a length is falsy (see playerinfo).
    if player.current is None:
        return {"t": "idle", **(rights or {})}
    waiting = player.queue.tracks
    return {
        "t": "state",
        "n": player.playback,
        **(rights or {}),
        "now": _song(player, player.current),
        "position": round(player.position / 1000, 1),
        "paused": player.paused,
        "volume": player.volume,
        "queue": [
            {"id": song_id(track), **_song(player, track)} for track in waiting[:MAX_SONGS]
        ],
        "more": max(0, len(waiting) - MAX_SONGS),
    }


def found(tracks: typing.Iterable[typing.Any]) -> typing.Dict[str, typing.Any]:
    """The message with the songs a search found; the page asks for one by its place."""
    return {"t": "found", "songs": [_song(None, track) for track in tracks]}


def lyrics(song: int, result: typing.Any) -> typing.Dict[str, typing.Any]:
    """The message with a song's lyrics: timed lines, else a text, else nothing."""
    return {
        "t": "lyrics",
        "n": song,
        "lines": [
            (round(line.start_ms / 1000, 2), line.content[:MAX_TEXT])
            for line in result.lines[:MAX_LINES]
        ],
        "text": result.text[:MAX_LYRICS],
        "source": (result.source or "")[:MAX_TEXT],
    }


def differs(
    shown: typing.Dict[str, typing.Any],
    fresh: typing.Dict[str, typing.Any],
    seconds: float,
) -> bool:
    """Whether a page that got ``shown`` that long ago needs ``fresh``.

    It moves its own clock, so a position that only advanced is not news.
    """
    if {**shown, "position": 0} != {**fresh, "position": 0}:
        return True
    if fresh["t"] != "state":
        return False
    expected = shown["position"] + (0 if fresh["paused"] else seconds)
    return abs(fresh["position"] - expected) > JUMP_SECONDS
