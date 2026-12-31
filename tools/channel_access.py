"""Can Yasuho post in the channel an admin just picked?

One check and one sentence for every feature that posts somewhere on its own: a
channel she cannot write in is refused when it is chosen, not discovered through
silence later. So is a channel where the person who chooses it, or turns a feature
back on there, may not write. Changing the text of a feature already set up is not
checked: the channel was chosen by somebody who could write in it.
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


def actor_refusal(channel, member) -> str | None:
    """Why ``member`` may not make Yasuho post in ``channel``, or None when they may."""

    if can_write(channel, member):
        return None
    missing = missing_permissions(channel, member) or [
        permission_names.name("view_channel")
    ]
    return _(
        "I only post where you can write yourself. In {channel}, you need: "
        "{permissions}."
    ).format(channel=channel.mention, permissions=", ".join(missing))


def stored_refusal(guild, channel_id, member) -> str | None:
    """Why ``member`` may not turn back on what posts in a stored channel.

    None too when the channel is gone: nothing is posted there.
    """

    channel = guild.get_channel_or_thread(channel_id or 0)
    return None if channel is None else actor_refusal(channel, member)


def refusal(guild, channel, *extra, actor=None) -> str | None:
    """Why Yasuho cannot post in ``channel`` of ``guild``, or None when she can.

    ``channel`` is a real channel or an id. Pass the id for what a channel select
    hands back: that partial channel cannot answer for its permissions. ``actor`` is
    the person choosing it, who must be able to write there too.
    """

    if isinstance(channel, int):
        channel = guild.get_channel_or_thread(channel)
        if channel is None:
            return _("I can't see that channel any more - pick another one.")
    problem = actor_refusal(channel, actor) if actor is not None else None
    if problem:
        return problem
    missing = missing_permissions(channel, guild.me, *extra)
    if not missing:
        return None
    return _(
        "I'm missing permissions in {channel}: {permissions}. Give them to me "
        "there, then try again."
    ).format(channel=channel.mention, permissions=", ".join(missing))
