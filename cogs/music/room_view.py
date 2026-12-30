"""What a member may see of the music in their voice channel, for the player page.

Read only. The page never says which server or channel it wants: :func:`player_for`
finds the room the member is in, and looks again each time.
"""

from __future__ import annotations

import re
import typing
import urllib.parse

# ``music`` first: it and ``views`` import each other.
from cogs.music import music, playerinfo, views
from cogs.music.player import Player

MAX_SONGS = 30
MAX_TEXT = 200
# A position further than this from where it should be is a jump to tell the page.
JUMP_SECONDS = 1.5

# Discord only lets the page load the addresses declared for the application ("URL
# Mappings" in its portal): each of these hosts has one there, under this prefix.
COVER_PATHS = {
    "i.ytimg.com": "/ytimg",
    "i.scdn.co": "/scdn",
    "i1.sndcdn.com": "/sndcdn",
}


def player_for(bot: typing.Any, user_id: int) -> typing.Optional[Player]:
    """The live player of the voice channel this member is in, or None.

    Read from the bot's current caches: a player may still hold the guild and the
    channel of before a full reconnection.
    """
    if user_id in bot.blacklist:
        return None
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
            return player
    return None


def _cover(player: Player, track: typing.Any) -> typing.Optional[str]:
    """The picture's address for the page, or None when it could not load it."""
    url = urllib.parse.urlsplit(views._cover_url(player, track) or "")
    prefix = COVER_PATHS.get(url.netloc)
    if prefix is None or not re.fullmatch(r"(/[\w-][\w.-]*)+", url.path, re.ASCII):
        return None
    return prefix + url.path


def _song(player: Player, track: typing.Any) -> typing.Dict[str, typing.Any]:
    length = views.track_duration_ms(track)
    return {
        "title": str(track.title or "")[:MAX_TEXT],
        "author": str(track.author or "")[:MAX_TEXT],
        "length": None if length is None else length // 1000,  # None: a live stream
        "cover": _cover(player, track),
    }


def state(player: typing.Optional[Player]) -> typing.Dict[str, typing.Any]:
    """The message the page draws. ``t`` is its kind."""
    if player is None:
        return {"t": "nowhere"}
    # Never by truthiness: a song without a length is falsy (see playerinfo).
    if player.current is None:
        return {"t": "idle"}
    waiting = player.queue.tracks
    return {
        "t": "state",
        "now": _song(player, player.current),
        "position": round(player.position / 1000, 1),
        "paused": player.paused,
        "volume": player.volume,
        "queue": [_song(player, track) for track in waiting[:MAX_SONGS]],
        "more": max(0, len(waiting) - MAX_SONGS),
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
