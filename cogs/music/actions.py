"""Who did what to the music, for the last line of the now-playing panel.

A leaf module: every surface that changes the playback (panel buttons, commands,
the dashboard, a passed vote) calls :func:`note`, and only the panel reads it.
"""

from __future__ import annotations

import contextlib
import time
import typing

from cogs.music import safetext
from tools.i18n import N_, _

# What happened -> the sentence shown. "vote" is the only one with nobody to name.
TEXTS = {
    "pause": N_("{user} paused the music"),
    "resume": N_("{user} resumed the music"),
    "skip": N_("{user} skipped a song"),
    "vote": N_("The room voted to skip a song"),
    "back": N_("{user} went back to the previous song"),
    "add": N_("{user} added {title}"),
    "add_many": N_("{user} added {count} songs"),
    "jump": N_("{user} picked {title} from the queue"),
    "seek": N_("{user} moved to {position}"),
    "volume": N_("{user} set the volume to {volume}%"),
    "loop_all": N_("{user} put the queue on loop"),
    "loop_track": N_("{user} put this song on loop"),
    "loop_off": N_("{user} turned off the loop"),
    "remove": N_("{user} removed {title} from the queue"),
    "clear": N_("{user} cleared the queue"),
    "shuffle": N_("{user} shuffled the queue"),
    "autoplay_on": N_("{user} turned on Autoplay"),
    "autoplay_off": N_("{user} turned off Autoplay"),
    "effect": N_("{user} set the effect to {effect}"),
    "effect_off": N_("{user} turned off the effects"),
    "station": N_("{user} changed the station"),
    "stop": N_("{user} stopped the music"),
    "leave": N_("{user} disconnected me"),
}

# What ends the music: shown only while nothing plays, the others only while it does.
ENDINGS = ("stop", "leave")


def note(player: typing.Any, actor: typing.Any, what: str, **values: typing.Any) -> None:
    """Remember the last action; the caller refreshes the panel.

    Kept as data, not as text: the panel is drawn in the server's language, and
    whoever clicks may read another one.
    """
    player.last_action = (what, getattr(actor, "id", None), values, int(time.time()))


def note_added(
    player: typing.Any, actor: typing.Any, tracks: typing.Sequence[typing.Any]
) -> None:
    """:func:`note` for what a member just queued; nothing landed, nothing said."""
    if len(tracks) == 1:
        note(player, actor, "add", title=tracks[0].title)
    elif tracks:
        note(player, actor, "add_many", count=len(tracks))


@contextlib.contextmanager
def noting(player: typing.Any, actor: typing.Any, what: str, **values: typing.Any):
    """:func:`note` ahead of an action, taken back if that action fails.

    For what starts a song: its start draws the panel, so the note has to be there
    first. Yields the function that takes it back, for a failure that does not raise.
    """
    before = getattr(player, "last_action", None)
    note(player, actor, what, **values)
    noted = player.last_action

    def undo() -> None:
        # Somebody else may have acted while this one was waiting.
        if player.last_action is noted:
            player.last_action = before

    try:
        yield undo
    except BaseException:
        undo()
        raise


def forget_ending(player: typing.Any) -> None:
    """A song starts: who stopped the one before is over, even once this one ends."""
    action = getattr(player, "last_action", None)
    if action is not None and action[0] in ENDINGS:
        player.last_action = None


def last_line(player: typing.Any) -> typing.Optional[str]:
    """The panel's line for the last action, with its age, or None."""
    action = getattr(player, "last_action", None)
    if action is None:
        return None
    what, actor_id, values, when = action
    if (what in ENDINGS) == (player.current is not None):
        return None
    # A position only means something in the song it was chosen in.
    if what == "seek" and values["song"] != getattr(player.current, "identifier", None):
        return None
    values = dict(values, user=f"<@{actor_id}>")
    if "title" in values:
        values["title"] = safetext.public_echo(values["title"], limit=60)
    return f"-# {_(TEXTS[what]).format(**values)} <t:{when}:R>"
