"""Members kept out of the music until the session ends (``/music block``).

A leaf module, read by every place where a member acts on the music. The ids live
on the player, so a block ends with the session or with a restart of the bot.
"""

from __future__ import annotations

import typing

from tools.i18n import _


def is_blocked(player: typing.Any, member: typing.Any) -> bool:
    return getattr(member, "id", None) in getattr(player, "blocked", ())


def not_blocked(player: typing.Any) -> typing.List[typing.Any]:
    """Who is in the room and may act on its music, bots included."""
    members = getattr(getattr(player, "channel", None), "members", ())
    return [member for member in members if not is_blocked(player, member)]


def refusal() -> str:
    """The words for a member :func:`is_blocked` just refused."""
    return _("A DJ or a moderator blocked you from the music until this session ends.")
