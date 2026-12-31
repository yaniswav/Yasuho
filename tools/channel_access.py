"""Can Yasuho post in the channel an admin just picked?

One check and one sentence for every feature that posts somewhere on its own: a
channel she cannot write in is refused when it is chosen, not discovered through
silence later.
"""

from __future__ import annotations

import discord

from tools import permission_names
from tools.i18n import _


def missing_permissions(channel, me, *extra) -> list[str]:
    """Names of what Yasuho lacks to post in ``channel`` (empty when fine).

    A channel she cannot see answers False for everything else too: only that one is
    named then, not permissions she already has.

    ``extra`` adds to the two permissions every post needs, for example
    ``"embed_links"``.
    """

    try:
        perms = channel.permissions_for(me)
    except discord.ClientException:  # a thread whose parent is not cached
        return []
    send = (
        "send_messages_in_threads"
        if isinstance(channel, discord.Thread)
        else "send_messages"
    )
    wanted = (send, *extra) if perms.view_channel else ("view_channel",)
    return [permission_names.name(each) for each in wanted if not getattr(perms, each)]


def can_view(channel, member) -> bool:
    """Whether ``member`` sees ``channel``. No when it cannot be known."""

    try:
        return channel.permissions_for(member).view_channel
    except discord.ClientException:  # a thread whose parent is not cached
        return False


def can_write(channel, member) -> bool:
    """Whether ``member`` may write in ``channel``, where Yasuho would post for them."""

    return can_view(channel, member) and not missing_permissions(channel, member)


def refusal(guild, channel, *extra) -> str | None:
    """Why Yasuho cannot post in ``channel`` of ``guild``, or None when she can.

    ``channel`` is a real channel or an id. Pass the id for what a channel select
    hands back: that partial channel cannot answer for its permissions.
    """

    if isinstance(channel, int):
        channel = guild.get_channel_or_thread(channel)
        if channel is None:
            return _("I can't see that channel any more - pick another one.")
    missing = missing_permissions(channel, guild.me, *extra)
    if not missing:
        return None
    return _(
        "I'm missing permissions in {channel}: {permissions}. Give them to me "
        "there, then try again."
    ).format(channel=channel.mention, permissions=", ".join(missing))
