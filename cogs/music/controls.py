"""What each music control does, written once for the buttons, commands and website.

Each function acts, saves what a restart must find again and notes who did it. None
checks who may act, answers anybody or draws the panel: the caller does, its own way.
Skipping and going back are ``Music._execute_skip`` and ``Music._play_previous``;
starting a queued song is :func:`cogs.music.music.play_queued`.
"""

from __future__ import annotations

import typing

import sonolink

from cogs.music import actions, playerinfo, vibes
from cogs.music.music import (
    _set_autoplay,
    format_clock,
    purge_queue_lanes,
    queued_track_count,
    remove_queue_index,
)

LOOP_MODES = {
    "off": sonolink.QueueMode.NORMAL,
    "all": sonolink.QueueMode.LOOP_ALL,
    "track": sonolink.QueueMode.LOOP,
}


async def set_paused(
    cog: typing.Any, player: typing.Any, actor: typing.Any, paused: bool
) -> bool:
    """Pause or resume; False when it already was."""
    if player.paused == paused:
        return False
    await (player.pause() if paused else player.resume())
    # At once: this flag drives the position a restart resumes from.
    await cog._snapshot(player)
    actions.note(player, actor, "pause" if paused else "resume")
    return True


async def set_volume(player: typing.Any, actor: typing.Any, volume: int) -> None:
    await player.set_volume(volume)
    actions.note(player, actor, "volume", volume=volume)


def loop_of(player: typing.Any) -> str:
    """The key of :data:`LOOP_MODES` that is on."""
    return next(key for key, mode in LOOP_MODES.items() if mode == player.queue.mode)


def set_loop(player: typing.Any, actor: typing.Any, mode: str) -> None:
    """``mode`` is a key of :data:`LOOP_MODES`."""
    player.queue.mode = LOOP_MODES[mode]
    actions.note(player, actor, f"loop_{mode}")


async def set_autoplay(
    cog: typing.Any, player: typing.Any, actor: typing.Any, enabled: bool
) -> None:
    _set_autoplay(player, enabled)
    await cog._snapshot(player)
    actions.note(player, actor, "autoplay_on" if enabled else "autoplay_off")


async def shuffle(cog: typing.Any, player: typing.Any, actor: typing.Any) -> bool:
    """Mix the waiting songs; False when there are not two of them."""
    if len(player.queue.tracks) < 2:
        return False
    player.queue.shuffle()
    await cog._snapshot(player)
    actions.note(player, actor, "shuffle")
    return True


async def clear(cog: typing.Any, player: typing.Any, actor: typing.Any) -> int:
    """Empty both lanes, the current song plays on; how many songs left.

    A station stays on and restocks at the end of the song.
    """
    count = queued_track_count(player.queue)
    if count:
        purge_queue_lanes(player.queue)
        await cog._snapshot(player)
        actions.note(player, actor, "clear")
    return count


async def remove(
    cog: typing.Any,
    player: typing.Any,
    actor: typing.Any,
    index: int,
    expected: typing.Any,
) -> typing.Optional[typing.Any]:
    """Drop one waiting song; None when it is no longer at that place."""
    track = remove_queue_index(player.queue, index, expected)
    if track is not None:
        await cog._snapshot(player)
        actions.note(player, actor, "remove", title=track.title)
    return track


async def seek(
    cog: typing.Any, player: typing.Any, actor: typing.Any, target: vibes.SeekTarget
) -> int:
    """Move within the current song, one that has a length; the new position, in ms."""
    track = player.current
    position = vibes.resolve_seek_ms(target, player.position, track.length)
    await player.seek(position)
    # The synced lyrics follow now, not at the end of their current wait.
    session = cog.lyrics_sessions.get(playerinfo.guild_id_of(player))
    if session is not None:
        session.nudge()
    actions.note(
        player, actor, "seek", position=format_clock(position), song=track.identifier
    )
    return position


async def stop(cog: typing.Any, player: typing.Any, actor: typing.Any) -> None:
    """Stop and forget the queue; the bot stays in the room."""
    # Before the await: a 24/7 refill under way reads it again and stands down.
    player.radio247_hold = True
    # Noted first: the end of the song can draw the panel before the lines below.
    with actions.noting(player, actor, "stop"):
        await player.stop(clear_queue=True)
    await cog._clear(playerinfo.guild_id_of(player))


async def leave(
    cog: typing.Any, player: typing.Any, actor: typing.Any, *, keep_panel: bool = False
) -> bool:
    """Leave the room, which pauses 24/7; whether 24/7 was what kept the bot there."""
    guild_id = playerinfo.guild_id_of(player)
    await player.disconnect()
    actions.note(player, actor, "leave")
    if not keep_panel:
        await cog._drop_controller(player, guild_id)
    await cog._clear(guild_id)
    was_247 = cog._is_247_active(guild_id)
    cog.always_on.suspend(guild_id)
    return was_247
