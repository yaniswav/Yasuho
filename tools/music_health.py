"""Is music actually working? Failures counted in a row, never per minute.

THE INCIDENT (production, 2026-11-25 to 2026-12-16). A firewall dropped the
voice UDP: Lavalink accepted every track and the player looked connected, but
its reported position stayed at 0. Three weeks of silence, nothing logged. The
bot sees a few ``/play`` a week, so a rate would never have crossed any
threshold; a streak that only real playback resets does.

Pure and synchronous: cogs/system/ops_alerts.py feeds it the sonolink events
and turns its incidents into owner DMs, ``connect_player`` reports the refused
connects. In memory only: three streaks, plus one small entry per guild with a
live player. Counts and timestamps only, never who, where or what was playing.
"""

from __future__ import annotations

import dataclasses
import logging
import time

log = logging.getLogger(__name__)

VOICE = "voice"
TRACKS = "tracks"
NODE = "node"

# Failures in a row that make an incident. NODE counts the 60 s checks of
# cogs/system/ops_alerts.py that found no connected node.
THRESHOLDS = {VOICE: 2, TRACKS: 3, NODE: 5}

# Why a server keeps the bot out of a voice channel, see join_refusal.
ACCESS = "access"
FULL = "full"

# How long a playing track may report the same position before it is silent.
SILENT_AFTER = 30.0  # seconds


@dataclasses.dataclass
class Streak:
    """Failures in a row of one kind. ``since`` / ``over`` are epoch seconds."""

    kind: str
    since: float
    failures: int = 0
    over: float | None = None


@dataclasses.dataclass
class _Session:
    """What one live player's current track has reported so far."""

    moved_at: float | None  # None while paused or idle: the wait is not running
    position: int | None = None
    advances: int = 0
    proven: bool = False
    silent: bool = False


class MusicHealth:
    def __init__(self, clock=time.monotonic, wall=time.time):
        self._clock = clock
        self._wall = wall
        self._streaks: dict[str, Streak] = {}
        self._opened: list[Streak] = []
        self._sessions: dict[int, _Session] = {}

    # -- streaks ---------------------------------------------------------

    def failed(self, kind):
        streak = self._streaks.get(kind)
        if streak is None:
            streak = self._streaks[kind] = Streak(kind, since=self._wall())
        streak.failures += 1
        if streak.failures == THRESHOLDS[kind]:
            self._opened.append(streak)

    def recovered(self, kind):
        streak = self._streaks.pop(kind, None)
        if streak is not None:
            streak.over = self._wall()

    def failures(self, kind):
        streak = self._streaks.get(kind)
        return 0 if streak is None else streak.failures

    def take_incidents(self):
        """The streaks that reached their threshold since the last call. Each
        stays live: ``failures`` keeps growing, ``over`` is set on recovery."""
        opened, self._opened = self._opened, []
        return opened

    def node_checked(self, connected):
        if connected:
            self.recovered(NODE)
            return
        # The players died with the node: whatever comes back starts afresh.
        self._sessions.clear()
        self.failed(NODE)

    # -- sessions --------------------------------------------------------

    def track_started(self, guild_id):
        """Every start is a new track, a loop of the same one included."""
        self._sessions[guild_id] = _Session(moved_at=self._clock())

    def track_failed(self, guild_id):
        self.forget(guild_id)
        self.failed(TRACKS)

    def forget(self, guild_id):
        """The track ended or the player went away. The streaks stay."""
        self._sessions.pop(guild_id, None)

    def position_reported(self, guild_id, position, *, playing):
        """One raw position from Lavalink. ``playing``: a track is current and
        the player is not paused. True when this report proves the track moves.

        Lavalink's position is the timecode of the last frame it handed to the
        voice connection, so a live stream moves forward like any other track.
        """
        now = self._clock()
        session = self._sessions.get(guild_id)
        if session is None:
            session = self._sessions[guild_id] = _Session(moved_at=now)
        previous, session.position = session.position, position
        if not playing:
            session.moved_at = None
            session.advances = 0
            return False
        if session.moved_at is None:
            session.moved_at = now
        # The first report is only a baseline: a restored track starts at a
        # non-zero position without having played anything.
        if previous is not None and position != previous:
            session.moved_at = now
            session.advances = session.advances + 1 if position > previous else 0
            # Two in a row, because one jump can be a seek. Once per track, so
            # an hours-long stream somewhere cannot keep wiping the failures
            # every other server is having.
            if session.advances >= 2 and not session.proven:
                session.proven = True
                self.recovered(VOICE)
                self.recovered(TRACKS)
                return True
            return False
        session.advances = 0
        if not session.silent and now - session.moved_at >= SILENT_AFTER:
            session.silent = True
            session.proven = False
            self.failed(VOICE)
        return False


health = MusicHealth()


def join_refusal(channel, who=None, *, ahead=0):
    """Why the server keeps ``who`` out of this voice channel, None if it does not.

    ``who`` is the bot by default, and ``ahead`` is how many people will take a
    place there before them. Raises when the member or its permissions cannot be
    read: each caller decides what an unknown answer means.
    """
    if who is None:
        who = channel.guild.me
    perms = channel.permissions_for(who)
    if not (perms.view_channel and perms.connect):
        return ACCESS
    # A half-finished join can still list the bot itself as an occupant.
    others = sum(1 for user_id in channel.voice_states if user_id != who.id)
    if (
        channel.user_limit
        and others + ahead >= channel.user_limit
        and not perms.move_members
    ):
        return FULL
    return None


def record_connect_failure(channel):
    """Count a voice connect that timed out, unless the server refused it.

    Called while the caller is handling that failure, so it never raises.
    """
    try:
        try:
            refused = join_refusal(channel) is not None
        except Exception:
            log.debug("could not read the voice channel's limits", exc_info=True)
            refused = False
        if not refused:
            health.failed(VOICE)
    except Exception:
        log.exception("could not record a voice connect failure")
