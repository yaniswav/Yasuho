"""DM the bot owner when music stops working, and again when it is back.

The sonolink listeners here only feed :mod:`tools.music_health`, which decides
what a failure is (its proof of sound also counts a start as heard, see
:mod:`tools.music_usage`). One 60 s loop checks the Lavalink node, then tells the owner
about each incident: one DM when it opens, one when it is over, nothing in
between.

Every incident also logs ``OPS-ALERT kind=... state=open|closed ...``, delivered
or not. Neither the DM nor the log line ever names a server, a user, a channel,
a query, a track or an exception.
"""

import asyncio
import dataclasses
import logging
import time

from discord.ext import commands, tasks

from tools import botstats_health, music_health, music_usage, owner_dm

log = logging.getLogger(__name__)

CHECK_INTERVAL = 60  # seconds

# After an alert of a kind, further incidents of that kind stay quiet this long.
COOLDOWN = 6 * 3600  # seconds

# Ticks to wait after each failed delivery. Once they are used up, an incident
# that is still open gets another round every GIVE_UP_TICKS.
RETRY_TICKS = (1, 2, 4, 8)
GIVE_UP_TICKS = COOLDOWN // CHECK_INTERVAL

_BROKEN = {
    music_health.VOICE: "the bot joins voice channels but no sound comes out, "
    "or it cannot join at all",
    music_health.TRACKS: "tracks fail to play",
    music_health.NODE: "the bot is not connected to Lavalink",
}
_CHECK = {
    music_health.VOICE: "outbound UDP high ports and TCP "
    "443/2053/2083/2087/2096/8443 to Discord, then the Lavalink logs",
    music_health.TRACKS: "the Lavalink logs and the YouTube source",
    music_health.NODE: "the Lavalink container",
}
_WORKING = {
    music_health.VOICE: "sound is playing in voice channels again",
    music_health.TRACKS: "tracks are playing again",
    music_health.NODE: "the bot is connected to Lavalink again",
}


def alert_text(incident, missed=0):
    since = int(incident.since)
    lines = [
        f"**Music is broken:** {_BROKEN[incident.kind]}.",
        f"{incident.failures} failures in a row since <t:{since}:f> (<t:{since}:R>).",
        f"Check: {_CHECK[incident.kind]}.",
    ]
    if missed:
        lines.append(f"Earlier incidents of this kind not reported: {missed}.")
    return "\n".join(lines)


def recovery_text(incident):
    return (
        f"**Music is back:** {_WORKING[incident.kind]}. "
        f"Broken from <t:{int(incident.since)}:f> to <t:{int(incident.over)}:f>."
    )


@dataclasses.dataclass
class _Alert:
    """One incident and what the owner still has to be told about it."""

    incident: music_health.Streak
    told: bool = False
    closed: bool = False
    failed_sends: int = 0
    gave_up: bool = False
    next_tick: int = 0


class OpsAlerts(commands.Cog):
    """Tells the bot owner when music breaks."""

    def __init__(self, bot):
        self.bot = bot
        self._clock = time.monotonic
        self._ticks = 0
        self._alerts = {kind: [] for kind in music_health.THRESHOLDS}
        self._last_alert = {}
        self._missed = dict.fromkeys(music_health.THRESHOLDS, 0)
        self.check_music.start()

    def cog_unload(self):
        self.check_music.cancel()

    # -- what sonolink reports -------------------------------------------
    # No await in these: the order of the events is what makes them readable.

    @commands.Cog.listener()
    async def on_sonolink_track_start(self, player, event):
        music_health.health.track_started(player.guild.id)

    @commands.Cog.listener()
    async def on_sonolink_track_end(self, player, event):
        music_health.health.forget(player.guild.id)

    @commands.Cog.listener()
    async def on_sonolink_track_exception(self, player, event):
        music_health.health.track_failed(player.guild.id)

    @commands.Cog.listener()
    async def on_sonolink_player_disconnect(self, player, event):
        music_health.health.forget(player.guild.id)

    @commands.Cog.listener()
    async def on_sonolink_player_update(self, event):
        # The event has the raw position but neither the track nor the pause.
        # player.position is extrapolated with a local clock: it moves even
        # when nothing plays, so it is never read here.
        player = event.node.get_player(event.guild_id)
        if player is None:
            music_health.health.forget(event.guild_id)
            return
        if music_health.health.position_reported(
            event.guild_id,
            event.state.position,
            playing=player.current is not None and not player.paused,
        ):
            music_usage.ended(self.bot, player, music_usage.HEARD)

    # -- what the owner is told ------------------------------------------

    def _check_node(self):
        states = botstats_health.node_states(getattr(self.bot, "sl_client", None))
        if states:
            music_health.health.node_checked(
                any(state == "connected" for _, state in states)
            )

    def _log_incidents(self):
        """Pick up the new incidents, and log each opening and closing once."""
        for incident in music_health.health.take_incidents():
            self._alerts[incident.kind].append(_Alert(incident))
            log.warning(
                "OPS-ALERT kind=%s state=open failures=%d since=%d",
                incident.kind,
                incident.failures,
                incident.since,
            )
        for alerts in self._alerts.values():
            for alert in alerts:
                incident = alert.incident
                if incident.over is not None and not alert.closed:
                    alert.closed = True
                    log.warning(
                        "OPS-ALERT kind=%s state=closed failures=%d since=%d over=%d",
                        incident.kind,
                        incident.failures,
                        incident.since,
                        incident.over,
                    )

    async def _send(self, alert, text, state):
        if self._ticks < alert.next_tick:
            return False
        if await owner_dm.deliver_owner_dm(
            self.bot,
            text,
            kind=f"{alert.incident.kind}-{state}",
            prefix="OPS-ALERT-DM",
            log=log,
        ):
            alert.failed_sends = 0
            alert.gave_up = False
            return True
        alert.gave_up = alert.failed_sends >= len(RETRY_TICKS)
        if alert.gave_up:
            alert.failed_sends = 0
            alert.next_tick = self._ticks + GIVE_UP_TICKS
        else:
            alert.next_tick = self._ticks + RETRY_TICKS[alert.failed_sends]
            alert.failed_sends += 1
        return False

    async def _tell_owner(self, kind):
        """Send what is due for ``kind``, oldest incident first."""
        alerts = self._alerts[kind]
        while alerts:
            alert = alerts[0]
            if not alert.told:
                last = self._last_alert.get(kind)
                quiet = last is not None and self._clock() - last < COOLDOWN
                if alert.closed and (quiet or alert.gave_up):
                    self._missed[kind] += 1
                    alerts.pop(0)
                    continue
                # Quiet but still broken: it waits here, and is reported if it
                # outlasts the cooldown rather than never.
                if quiet or not await self._send(
                    alert, alert_text(alert.incident, self._missed[kind]), "open"
                ):
                    return
                alert.told = True
                self._last_alert[kind] = self._clock()
                self._missed[kind] = 0
            if not alert.closed:
                return
            if (
                not await self._send(alert, recovery_text(alert.incident), "closed")
                and not alert.gave_up
            ):
                return
            alerts.pop(0)

    @tasks.loop(seconds=CHECK_INTERVAL)
    async def check_music(self):
        try:
            self._ticks += 1
            self._check_node()
            self._log_incidents()
            for kind in self._alerts:
                await self._tell_owner(kind)
        except asyncio.CancelledError:
            raise
        except Exception:
            # One bad tick must never end the loop; the next one tries again.
            log.exception("ops-alerts tick failed")

    @check_music.before_loop
    async def _before_check_music(self):
        await self.bot.wait_until_ready()

    @check_music.error
    async def _check_music_error(self, error):
        log.exception("ops-alerts loop crashed; restarting", exc_info=error)
        self.check_music.restart()


async def setup(bot):
    await bot.add_cog(OpsAlerts(bot))
