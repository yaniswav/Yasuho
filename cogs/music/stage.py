"""Getting the bot out of a Stage channel's audience, where nobody hears it.

Discord makes every newcomer of a Stage a listener (voice state ``suppress``),
the bot included. :class:`StageEntry` follows one player's raw voice states
(:meth:`Player.on_voice_state_update`), which every way into a channel goes
through: a connect, a reconnect, a moderator's drag.
"""

from __future__ import annotations

import logging
import typing

import discord

from tools import i18n
from tools.i18n import _

log = logging.getLogger(__name__)

REQUESTED = "requested"
REFUSED = "refused"


def _notice(outcome: str, channel: typing.Any) -> str:
    if outcome == REQUESTED:
        text = _(
            "Nobody can hear me in {channel} yet: a Stage puts me in the audience. "
            "I asked to speak, and a moderator must accept my request. With the "
            "Mute Members permission I can speak on my own next time."
        )
    else:
        text = _(
            "Nobody can hear me in {channel}: a Stage puts me in the audience, and "
            "I am not allowed to ask to speak. Please give me the Mute Members or "
            "the Request to Speak permission there."
        )
    return text.format(channel=channel.mention)


class StageEntry:
    """One player's arrivals in voice, and what its session is told about them."""

    def __init__(self, player: typing.Any) -> None:
        self._player = player
        # (channel id, voice session id), None out of voice. Compared by identity
        # once taken: a later arrival, even an equal one, replaces it.
        self._arrival: typing.Optional[tuple] = None
        # The last room, kept through a disconnect: coming back to it is a
        # reconnect, which is not announced a second time.
        self._channel_id: typing.Any = None
        self._told = False
        # Whether somebody just started this session or moved it here. If not (a
        # restore, a 24/7 rejoin), the outcome is only logged, or every restart
        # would post it again.
        self._by_member = False
        self._moved = False
        self._held: typing.Optional[tuple] = None

    def arrive(self, data: typing.Any) -> typing.Optional[tuple]:
        """Take a new arrival in the audience out of a voice state, else None.

        Call it before any await, so two events cannot take the same arrival. The
        raw payload is read because the cached states do not tell an arrival: after
        a restart they can already hold the bot in the channel it is joining. A
        suppress later in the same voice session is a moderator's choice.
        """
        channel_id = data.get("channel_id")
        if channel_id is None:
            self._arrival = None
            return None
        arrival = (channel_id, data.get("session_id"))
        if arrival == self._arrival:
            return None
        self._arrival = arrival
        if channel_id != self._channel_id:
            self._moved = self._channel_id is not None
            self._channel_id = channel_id
            self._told = False
            self._held = None
        return arrival if data.get("suppress") else None

    def _in_audience(self, arrival: tuple, channel: typing.Any) -> bool:
        """Whether the bot is still there, still waiting to speak.

        The requests act on the bot's CURRENT channel, not on the event's.
        """
        voice = channel.guild.me.voice
        return (
            self._arrival is arrival
            and voice is not None
            and voice.channel == channel
            and voice.suppress
        )

    async def speak(self, arrival: tuple) -> None:
        """Become a speaker, or ask to. Never raises."""
        channel = self._player.channel
        # An ordinary channel reports suppress too (AFK, no Speak permission).
        if not isinstance(channel, discord.StageChannel):
            return
        try:
            if not self._in_audience(arrival, channel):
                return
            me = channel.guild.me
            try:
                await me.edit(suppress=False)
                return
            except discord.Forbidden:
                pass
            if not self._in_audience(arrival, channel):
                return
            outcome = REQUESTED
            try:
                await me.request_to_speak()
            except discord.Forbidden:
                outcome = REFUSED
            if not self._in_audience(arrival, channel):
                return
            log.info(
                "In the audience of Stage %s in guild %s, request to speak: %s",
                channel.id,
                channel.guild.id,
                outcome,
            )
            if not self._told:
                self._held = (arrival, outcome, channel)
                await self._tell()
        except Exception:
            log.exception(
                "Failed to become a speaker in Stage %s in guild %s",
                channel.id,
                channel.guild.id,
            )

    async def member_started(self) -> None:
        """A member asked for this session, whose ``home`` is set. Never raises."""
        self._by_member = True
        await self._tell()

    async def _tell(self) -> None:
        """Post the held notice, once the session has a place to speak. Never raises.

        The outcome can come before the connect returns, so before ``home``:
        whichever of the two is last posts it.
        """
        home = self._player.home
        if self._held is None or home is None:
            return
        if not (self._by_member or self._moved):
            return
        (arrival, outcome, channel), self._held = self._held, None
        try:
            if not self._in_audience(arrival, channel):
                return
            self._told = True
            # A gateway task carries no locale.
            locale_code = await i18n.resolve_guild_locale(
                self._player.client, channel.guild
            )
            with i18n.locale(locale_code):
                content = _notice(outcome, channel)
            await home.send(content, allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            log.exception("Failed to post the Stage notice in guild %s", channel.guild.id)
