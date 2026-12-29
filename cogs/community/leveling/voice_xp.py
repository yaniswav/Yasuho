"""Voice XP (leveling L7): earn XP for time spent together in voice.

Arcane's growth wedge, free here. A guild opts in
(``/levelconfig voicexp on``); its members then accrue XP for every minute they
share a voice channel with at least one other human, subject to the usual
anti-idle rules. This cog owns three things and nothing else:

* an IN-MEMORY session map ``{(guild_id, user_id): _VoiceSession}``, maintained
  by its OWN ``on_voice_state_update`` listener (discord.py dispatches the event
  to every cog that listens, so this lives alongside the music cog's three voice
  concerns without touching them - see that listener's guard style);
* a single periodic SWEEP (one ``tasks.loop``) that, every
  :data:`VOICE_SWEEP_INTERVAL` seconds, credits each eligible live session in ONE
  batched DB write and routes any level-ups through the Leveling cog's existing
  announce + role-reward seams;
* nothing user-facing: the ``/levelconfig voicexp`` admin commands live in
  cogs/community/leveling/level_config_ui.py, and every level-up message/role is emitted
  by the Leveling cog (credit_voice_levelup), so this module carries no prose.

The pure decisions (eligibility predicate, credit arithmetic, batch-payload
building) live in cogs/community/leveling/engine.py; this cog is only the I/O and the clock.

Restart drops every live session (in-memory only) - accepted and documented.
To soften it, on_ready seeds sessions from the CURRENT voice states once (see
_seed_sessions and its docstring for why on_ready, not cog_load).

Scale story: the listener's non-matching path (bots, guilds without voice XP) is
pure O(1) dict work with ZERO awaits and zero allocations; all real work is
deferred to the sweep, which does exactly ONE DB round-trip per tick regardless
of how many members earned XP. See :meth:`_run_sweep`.

Typography rule: ASCII '-' and '...' only. No em dashes, en dashes, or the
fancy ellipsis anywhere in this file.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

import discord
from discord.ext import commands, tasks

from . import engine as leveling

log = logging.getLogger(__name__)

# How often the sweep credits live voice sessions. 300s (5 min) keeps the DB
# write rate to at most one round-trip every 5 minutes bot-wide (see the scale
# story) while still crediting time at a fair, minute-level granularity.
VOICE_SWEEP_INTERVAL = 300

# Ceiling on the unpaid voice time ONE session may carry forward across failed
# batched grants (_VoiceSession.owed_seconds, set in _run_sweep's failure path).
#
# Why a ceiling at all: the carry-forward exists so a DB blip costs a delay
# rather than everybody's XP, and it works by widening the next tick's anti-idle
# cap by exactly what the failed tick could not pay. That is right for a blip and
# wrong for an outage - half a day of unreachable database would otherwise land
# as one colossal grant (and one burst of level-up announcements) the moment it
# came back. Past this bound the excess is simply dropped: an outage that long is
# an incident, and losing the tail of it is the cheaper failure.
MAX_OWED_SECONDS = VOICE_SWEEP_INTERVAL * 6

# Hard ceiling on the live-session map. This is a BACKSTOP against a pathological
# leak of sessions whose leave event was missed (a gateway outage can drop the
# on_voice_state_update that would end a session) - the sweep is the real,
# continuous evictor (it drops every session whose member is no longer in voice).
# Sized comfortably above the design's peak of ~1000 guilds x 5 concurrent voice
# users (== 5000), so legitimate load never triggers eviction; only a genuine
# runaway leak ever reaches it, and then the oldest-inserted entry is dropped so
# the map can never grow without bound.
SESSION_CAP = 8192

# One batched upsert credits every member who earned XP this sweep: unnest turns
# the three parallel arrays (cogs.community.leveling.engine.build_voice_grant_payload) into rows,
# and RETURNING hands back each member's NEW total so the caller can detect
# level-ups (old = new - the gain it recorded). EXCLUDED.xp is the per-row
# proposed gain, added onto the stored total on conflict.
#
# L6: the SAME round trip also credits both period rollups (xp_period,
# weekly + monthly - $4/$5, scalar) for every credited member. period_key
# depends only on the wall-clock instant, not on the row, so - unlike
# guild_id/user_id/gain - it is the SAME for every row in one sweep tick and
# needs no third array. This is ONE parameterized SQL command (a WITH query
# whose CTEs are the three upserts), never three statements joined by ';':
# asyncpg's extended query protocol (used whenever arguments are passed)
# prepares exactly one command, so a multi-statement string would raise
# "cannot insert multiple commands into a prepared statement". PostgreSQL
# guarantees every data-modifying CTE in a WITH clause executes exactly once,
# in full, even when the primary SELECT never reads its output (see
# "Data-Modifying Statements in WITH" in the Postgres docs) - so `week`/
# `month` below run unconditionally even though only `xp_grant` is selected
# from. NOTE: the CTE is named `xp_grant`, not `grant` - GRANT is a reserved
# SQL keyword and Postgres rejects it unquoted as a CTE name ("syntax error
# at or near 'grant'"), confirmed live.
_BATCH_GRANT_QUERY = """
    WITH batch(guild_id, user_id, gain) AS (
        SELECT * FROM unnest($1::bigint[], $2::bigint[], $3::bigint[])
    ), xp_grant AS (
        INSERT INTO levels (guild_id, user_id, xp)
        SELECT guild_id, user_id, gain FROM batch
        ON CONFLICT (guild_id, user_id)
        DO UPDATE SET xp = levels.xp + EXCLUDED.xp
        RETURNING guild_id, user_id, xp
    ), week AS (
        INSERT INTO xp_period (guild_id, user_id, period_key, xp)
        SELECT guild_id, user_id, $4, gain FROM batch
        ON CONFLICT (guild_id, user_id, period_key)
        DO UPDATE SET xp = xp_period.xp + EXCLUDED.xp
    ), month AS (
        INSERT INTO xp_period (guild_id, user_id, period_key, xp)
        SELECT guild_id, user_id, $5, gain FROM batch
        ON CONFLICT (guild_id, user_id, period_key)
        DO UPDATE SET xp = xp_period.xp + EXCLUDED.xp
    )
    SELECT guild_id, user_id, xp FROM xp_grant;
    """


@dataclass
class _VoiceSession:
    """One member's live voice session: the room they are in and the marker.

    ``channel_id`` tracks the channel the listener last saw them in (updated on a
    move). ``last_credit`` is a ``time.monotonic()`` timestamp of the last sweep
    that consumed this session's minutes; the sweep advances it by the whole
    minutes it consumes (credited or not - see cogs.community.leveling.engine.voice_credit), so
    ineligible or capped time is never banked.

    WHEN it advances is load-bearing: a window that earned XP is only marked
    consumed AFTER the batched grant has landed (see :meth:`VoiceXP._run_sweep`),
    so a failed write leaves the marker where it was and the minutes are
    credited on the next tick instead of vanishing. A window that earned nothing
    is marked immediately - there is no write for it to wait on.

    ``owed_seconds`` is what makes that retry worth anything, and it is not
    optional bookkeeping. Holding the marker back is NOT enough on its own:
    engine.voice_credit caps a returning window at ``interval_seconds // 60``
    minutes, and the sweep passes VOICE_SWEEP_INTERVAL, so the cap is exactly one
    tick - the next tick would see twice the elapsed time, pay the same single
    window, and CONSUME both. The un-acked minutes would be lost just as surely
    as if the marker had advanced. So a failed grant records what it could not
    pay here, and the next tick adds it to the cap: the retry gets exactly enough
    headroom for the window that was lost, and never more (MAX_OWED_SECONDS
    bounds the carry). Any tick that pays - or that earns nothing, so consumes
    its time unpaid - clears it back to 0.
    """

    channel_id: int
    last_credit: float
    owed_seconds: int = 0


class VoiceXP(commands.Cog):
    """Time-in-voice XP: the session map, the listener, and the sweep loop."""

    def __init__(self, bot):
        self.bot = bot
        # (guild_id, user_id) -> live session. Bounded by SESSION_CAP; entries are
        # created on join/move by the listener and dropped on leave (or evicted by
        # the sweep when a leave was missed).
        self._sessions: dict[tuple[int, int], _VoiceSession] = {}
        # on_ready fires on every reconnect; seed the session map exactly once.
        self._seeded = False
        # Cumulative instrumentation (scale story): swept / credited / evicted.
        self._stats = {"swept": 0, "credited": 0, "evicted": 0, "writes": 0}

    async def cog_load(self):
        self._voice_sweep.start()

    async def cog_unload(self):
        self._voice_sweep.cancel()

    # ------------------------------------------------------------------
    # Config read-through (the Leveling cog's cached, DB-free config)
    # ------------------------------------------------------------------
    def _config_for(self, guild_id):
        """This guild's cached LevelConfig, or None (leveling off / cog absent).

        O(1), zero awaits: a bot.get_cog dict lookup plus the Leveling cog's own
        in-memory ``_configs`` read. Never hits the DB, so it is safe on the hot
        voice-event path.
        """
        leveling_cog = self.bot.get_cog("Leveling")
        if leveling_cog is None:
            return None
        return leveling_cog.get_config(guild_id)

    # ------------------------------------------------------------------
    # Session bookkeeping (in-memory, synchronous)
    # ------------------------------------------------------------------
    def _start_session(self, guild_id, user_id, channel_id, now):
        """Begin OR refresh a session. A join creates one; a move keeps the
        running ``last_credit`` (they keep accruing across rooms) and only
        repoints ``channel_id``. Enforces the SESSION_CAP backstop."""
        key = (guild_id, user_id)
        existing = self._sessions.get(key)
        if existing is not None:
            existing.channel_id = channel_id
            return
        if len(self._sessions) >= SESSION_CAP:
            # Backstop only: drop the oldest-inserted entry (O(1)) so the map is
            # hard-bounded even if a flood of missed-leave sessions ever leaks.
            oldest = next(iter(self._sessions), None)
            if oldest is not None:
                del self._sessions[oldest]
        self._sessions[key] = _VoiceSession(channel_id=channel_id, last_credit=now)

    def _apply_transition(self, member, before, after, now):
        """Map a voice-state change to a session start/move/end (enabled guilds
        only). Pure in-memory dict work; the sweep re-reads live deaf/mute at
        credit time, so a same-channel mute/deaf/stream toggle is a no-op here."""
        key = (member.guild.id, member.id)
        after_channel = after.channel
        if after_channel is None:
            # Left voice entirely -> end the session.
            self._sessions.pop(key, None)
            return
        before_channel = before.channel
        if before_channel is None or before_channel.id != after_channel.id:
            # Joined voice, or moved between channels -> start / refresh.
            self._start_session(
                member.guild.id, member.id, after_channel.id, now
            )
        # else: same channel, a non-structural state change -> ignore.

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        """React to voice joins/moves/leaves for guilds that opted into voice XP.

        HOT GLOBAL event: discord.py dispatches every voice-state change here AND
        to the music cog's own listener. The non-matching path (a bot, or a guild
        without voice XP enabled) must cost ZERO awaits and zero allocations - it
        is a bot flag check, one bot.get_cog + dict lookup, and a return.
        """
        if member.bot:
            return
        config = self._config_for(member.guild.id)
        if config is None or not config.voice_xp_enabled:
            # Not a voice-XP guild (or leveling off). A guild that just toggled
            # voice XP OFF may still hold live sessions; the sweep evicts those,
            # so this path stays a pure early return.
            return
        self._apply_transition(member, before, after, time.monotonic())

    # ------------------------------------------------------------------
    # The sweep
    # ------------------------------------------------------------------
    @tasks.loop(seconds=VOICE_SWEEP_INTERVAL)
    async def _voice_sweep(self):
        try:
            await self._run_sweep()
        except Exception:
            log.exception("voice-xp sweep iteration failed")

    @_voice_sweep.before_loop
    async def _before_voice_sweep(self):
        await self.bot.wait_until_ready()

    @_voice_sweep.error
    async def _voice_sweep_error(self, error):
        log.exception("voice-xp sweep crashed; restarting", exc_info=error)
        self._voice_sweep.restart()

    async def _run_sweep(self, now=None):
        """Credit every eligible live session in ONE batched write, then route
        any level-ups through the Leveling cog. ``now`` is injectable for tests;
        it defaults to ``time.monotonic()`` (the same clock the sessions use)."""
        if not self._sessions:
            return
        leveling_cog = self.bot.get_cog("Leveling")
        if leveling_cog is None:
            return
        if now is None:
            now = time.monotonic()

        snapshots: dict[int, object] = {}  # per-guild no-xp snapshot memo
        multiplier_snapshots: dict[int, object] = {}  # per-guild multiplier memo
        # Wall clock, read ONCE per sweep and shared by everything in the loop
        # that needs one: the multiplier event window and the vote-boost expiry
        # check (V1).
        wall_now = discord.utils.utcnow()
        credits: list[tuple[int, int, int]] = []  # (guild_id, user_id, gain)
        # (session, consumed_seconds) for every session whose minutes are IN the
        # batch below. Their markers are advanced only once that write has
        # landed - see the block after the fetch.
        marks: list[tuple[_VoiceSession, int]] = []
        # (guild_id, user_id) -> (member, channel, config, gain) for level-up routing.
        pending: dict[tuple[int, int], tuple] = {}
        evicted = 0

        for key, session in list(self._sessions.items()):
            guild_id, user_id = key
            try:
                config = leveling_cog.get_config(guild_id)
                if config is None or not config.voice_xp_enabled:
                    del self._sessions[key]  # leveling / voice XP turned off
                    evicted += 1
                    continue
                guild = self.bot.get_guild(guild_id)
                member = guild.get_member(user_id) if guild is not None else None
                voice = member.voice if member is not None else None
                channel = voice.channel if voice is not None else None
                if channel is None:
                    # Member left the guild or left voice without an event
                    # (missed leave) - evict the dead session.
                    del self._sessions[key]
                    evicted += 1
                    continue

                if guild_id not in snapshots:
                    snapshots[guild_id] = await leveling_cog.ensure_no_xp_snapshot(
                        guild_id
                    )
                snapshot = snapshots[guild_id]
                is_no_xp = bool(snapshot.channels or snapshot.roles) and (
                    leveling.is_no_xp_message(
                        snapshot,
                        channel.id,
                        getattr(channel, "category_id", None),
                        (r.id for r in member.roles),
                    )
                )

                afk_channel = guild.afk_channel
                eligible = leveling.is_voice_xp_eligible(
                    enabled=True,
                    in_voice=True,
                    human_count=sum(1 for m in channel.members if not m.bot),
                    is_afk_channel=(
                        afk_channel is not None and channel.id == afk_channel.id
                    ),
                    self_deaf=voice.self_deaf,
                    self_mute=voice.self_mute,
                    is_no_xp=is_no_xp,
                )
                # XP multipliers (L4): applied to the per-minute RATE, once,
                # before voice_credit multiplies it by the whole-minute count
                # (see cogs.community.leveling.engine.apply_multiplier's docstring for why
                # rounding happens here and not on the aggregated total). The
                # common case (no boosts/event configured) is a single
                # ``is_trivial`` check - zero extra allocation, zero rate
                # change.
                if guild_id not in multiplier_snapshots:
                    multiplier_snapshots[
                        guild_id
                    ] = await leveling_cog.ensure_multiplier_snapshot(guild_id)
                multiplier_snapshot = multiplier_snapshots[guild_id]
                rate = config.voice_xp_per_minute
                if not multiplier_snapshot.is_trivial:
                    role_ids = (
                        (r.id for r in member.roles)
                        if multiplier_snapshot.roles
                        else ()
                    )
                    multiplier = leveling.compute_multiplier(
                        multiplier_snapshot,
                        channel.id,
                        getattr(channel, "category_id", None),
                        role_ids,
                        wall_now,
                    )
                    rate = leveling.apply_multiplier(rate, multiplier)
                # Top.gg vote boost (V1): the same seam the message path uses
                # (Leveling.apply_vote_boost - one dict.get, no await, no DB),
                # so a voter's boost is worth exactly the same in voice as in
                # chat. Applied to the RATE and AFTER the guild multiplier for
                # both of the reasons the block above already gives: rounding
                # happens once per minute rather than once per aggregated tick,
                # and the boost multiplies whatever the guild's own maths
                # produced (a guild that muted this channel keeps it muted).
                rate = leveling_cog.apply_vote_boost(user_id, rate, wall_now)

                # The anti-idle cap is one sweep interval PLUS whatever a failed
                # grant still owes this session (0 in the normal case, so the cap
                # is exactly one tick). See _VoiceSession.owed_seconds: without
                # that term the retry below would be decorative.
                gain, consumed = leveling.voice_credit(
                    now - session.last_credit,
                    rate,
                    VOICE_SWEEP_INTERVAL + session.owed_seconds,
                    eligible=eligible,
                )
                if gain > 0:
                    credits.append((guild_id, user_id, gain))
                    pending[key] = (member, channel, config, gain)
                    # NOT advanced here: this session's minutes are owed a DB
                    # write that has not happened yet. See `marks` below.
                    marks.append((session, consumed))
                else:
                    # Nothing to grant, so nothing can fail for this session:
                    # advance it now, and drop any carry with it. It MUST be
                    # advanced (engine.voice_credit's rule) or ineligible and
                    # capped time would bank up and be paid out later, which is
                    # exactly what the anti-idle rules exist to prevent - and a
                    # carry that outlived the window it belonged to would bank
                    # by the back door.
                    session.last_credit += consumed
                    session.owed_seconds = 0
            except Exception:
                # One bad session must never abort the whole sweep (or block the
                # batch write for everyone else). Skip it; it is retried next tick.
                log.exception(
                    "voice-xp: failed to evaluate session %s", key
                )

        self._stats["swept"] += len(self._sessions)
        self._stats["evicted"] += evicted
        if not credits:
            return

        guild_ids, user_ids, gains = leveling.build_voice_grant_payload(credits)
        week_key, month_key = leveling.current_period_keys(wall_now)
        try:
            rows = await self.bot.db_pool.fetch(
                _BATCH_GRANT_QUERY, guild_ids, user_ids, gains, week_key, month_key
            )
        except Exception:
            # WRITE FIRST, ADVANCE AFTER. Every marker in `marks` is still where
            # it was, so this tick's minutes are not consumed and the NEXT tick
            # sees them again: a single DB blip costs a delay, never the XP of
            # everybody who was in voice.
            #
            # Holding the marker is only HALF of that, and the other half is the
            # `owed_seconds` line below. engine.voice_credit caps a returning
            # window at ``interval_seconds // 60`` minutes; pass the bare sweep
            # interval and the cap is exactly one tick, so the retry tick would
            # see two windows, pay one, and consume both - the same XP burnt,
            # just one tick later. Recording what this tick could not pay widens
            # the next tick's cap by precisely that much, and by nothing else:
            # `payable` is what the cap would have allowed HERE, so a session
            # already over the anti-idle limit carries only the part it was
            # actually owed, and MAX_OWED_SECONDS bounds a long outage.
            #
            # The direction of the remaining risk is chosen, not accidental: a
            # write that COMMITTED and then lost its acknowledgement is credited
            # twice, at most the owed window, for the members of one tick. Paying
            # a rare window twice is better than silently burning everyone's.
            for session, consumed in marks:
                payable = min(consumed, VOICE_SWEEP_INTERVAL + session.owed_seconds)
                session.owed_seconds = min(payable, MAX_OWED_SECONDS)
            log.exception(
                "voice-xp: batched grant failed; %d session(s) keep their "
                "marker and are retried next tick",
                len(marks),
            )
            return
        for session, consumed in marks:
            session.last_credit += consumed
            # Paid: the carry has done its job (and a session that never had one
            # is unchanged).
            session.owed_seconds = 0
        self._stats["credited"] += len(credits)
        self._stats["writes"] += 1
        log.debug(
            "voice-xp sweep: credited %d, evicted %d dead session(s)",
            len(credits),
            evicted,
        )

        # L6 lazy retention: piggyback the prune-decision on this tick, once
        # per DISTINCT guild actually credited (not once per session) - the
        # common case is a cache hit (a tuple compare, zero DB) on every one
        # of them, so this never adds a real round trip except on the rare
        # tick where a guild's week or month just rolled over.
        # Bounded even on the WORST tick (the first one after midnight UTC on
        # the 1st, where every credited guild rolls its month at once): a
        # rolled-over guild costs the DELETE plus, only while its period marker
        # is still cold - the first such tick after a restart - one indexed
        # single-row lookup, and the season rollover itself is SCHEDULED as a
        # task by the leveling cog, never awaited here. So the sweep cannot be
        # dragged out by anyone's rate-limited role moves or announce.
        for credited_guild_id in {c[0] for c in credits}:
            await leveling_cog.maybe_prune_expired_periods(
                credited_guild_id, wall_now
            )

        # Level-up handful: the ONLY per-user awaits in the sweep, gated by the
        # PURE level_up_between test so a member who merely gained XP without
        # crossing a threshold (the common case) costs no await at all - only
        # actual level-ups route through the announce + reward seams.
        for row in rows:
            key = (row["guild_id"], row["user_id"])
            ctx = pending.get(key)
            if ctx is None:
                continue
            member, channel, config, gain = ctx
            new_xp = row["xp"]
            old_xp = new_xp - gain
            if leveling.level_up_between(old_xp, new_xp) is None:
                continue
            await leveling_cog.credit_voice_levelup(
                guild=member.guild,
                member=member,
                channel=channel,
                config=config,
                old_xp=old_xp,
                new_xp=new_xp,
            )

    # ------------------------------------------------------------------
    # Startup seeding (soften the restart-loses-sessions gap)
    # ------------------------------------------------------------------
    @commands.Cog.listener()
    async def on_ready(self):
        """Seed sessions from the CURRENT voice states, exactly once.

        DECISION: seed on on_ready, NOT cog_load. cog_load runs inside
        setup_hook, BEFORE the gateway delivers any guild - ``bot.guilds`` is
        empty there, so a cog_load scan would find nothing. By on_ready the guild
        and voice-state caches are populated AND the Leveling cog's config cache
        is loaded (its cog_load ran during setup_hook), so the read-through in
        _config_for is valid. on_ready can fire repeatedly on reconnects, hence
        the once-flag. A failure here only skips seeding (members' sessions still
        start on their next join/move) and never blocks startup.
        """
        if self._seeded:
            return
        self._seeded = True
        try:
            self._seed_sessions()
        except Exception:
            log.exception("Failed to seed voice XP sessions on ready")

    def _seed_sessions(self):
        """Open the sessions of every voice-XP guild once (see :meth:`seed_guild`)."""
        seeded = 0
        for guild in self.bot.guilds:
            config = self._config_for(guild.id)
            if config is None or not config.voice_xp_enabled:
                continue
            seeded += self.seed_guild(guild)
        if seeded:
            log.info(
                "Seeded %d voice XP session(s) from current voice states", seeded
            )

    def seed_guild(self, guild):
        """Open a session per non-bot member already in voice; returns how many.

        Marked from NOW: time spent before is never credited, and a session already
        running keeps its own mark. Gateway caches only: no awaits, no DB."""
        now = time.monotonic()
        present = [
            (member.id, channel.id)
            for channel in (*guild.voice_channels, *guild.stage_channels)
            for member in channel.members
            if not member.bot
        ]
        for user_id, channel_id in present:
            self._start_session(guild.id, user_id, channel_id, now)
        return len(present)


async def setup(bot):
    await bot.add_cog(VoiceXP(bot))
