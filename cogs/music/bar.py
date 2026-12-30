"""The panel's progress bar, drawn with the application's own emojis.

Seven small pictures (``ressources/music_bar/``) put side by side. They belong to the
application, so they work in every server without any permission, and :func:`load` adds
the ones it does not have yet. Until they are all known, or when Discord refuses, the
bar is drawn with plain characters.
"""

import logging
import pathlib

import aiohttp
import discord

log = logging.getLogger(__name__)

FILES = pathlib.Path(__file__).resolve().parents[2] / "ressources" / "music_bar"
PREFIX = "yasuho_bar_"
PIECES = (
    "left_full", "middle_full", "middle_empty", "right_empty",
    "left_knob", "middle_knob", "right_knob",
)
# As many as fit on one line of a small phone: 11 left under 4 px at 375 px wide.
SEGMENTS = 10

_emojis = {}  # piece -> its markup; empty until every piece is known


async def load(bot):
    """Find the seven emojis of the application, adding the missing ones."""

    try:
        known = {emoji.name: emoji for emoji in await bot.fetch_application_emojis()}
        found = {}
        for piece in PIECES:
            name = PREFIX + piece
            emoji = known.get(name) or await bot.create_application_emoji(
                name=name, image=(FILES / f"{piece}.png").read_bytes()
            )
            found[piece] = str(emoji)
    except (discord.DiscordException, aiohttp.ClientError, OSError) as exc:
        log.warning("The progress bar stays in plain characters: %r", exc)
        return
    _emojis.update(found)


def draw(filled):
    """The bar with ``filled`` of its SEGMENTS played."""

    last = SEGMENTS - 1
    at = min(filled, last)
    if not _emojis:
        return "▬" * at + "🔘" + "▬" * (last - at)
    pieces = ["middle_full"] * at + ["middle_knob"] + ["middle_empty"] * (last - at)
    pieces[0] = "left_full" if at else "left_knob"
    pieces[-1] = "right_empty" if at < last else "right_knob"
    return "".join(_emojis[piece] for piece in pieces)
