"""Bot-wide observability: gateway health counters and a periodic load line.

Two blind spots this cog closes:

* Gateway churn (a promo-time throttle, a mid-session reconnect) is only
  visible today buried inside discord.py's own INFO logging - there is no
  grep-able, bot-owned signal, and no running count across the process's
  lifetime. ``on_resumed`` / ``on_disconnect`` listeners here each log one
  line with a lifetime counter, so a spike is visible at a glance.
* A DB pool running low on idle connections is otherwise invisible until a
  command hangs waiting for a slot. asyncpg does not expose a per-acquire
  hook without subclassing Pool (out of scope here - YAGNI, and the task
  explicitly rules out a per-call timeout or circuit breaker), so the
  zero-idle check rides the same 60s tick as the load line below: a
  tick-cadence signal is exactly the "once-ish, not per-acquire spam"
  cadence asked for, at zero extra plumbing.

The periodic load line folds the ALREADY-EXISTING per-subsystem
instrumentation - :class:`tools.quotas.QuotaRegistry` (owned by the Music
cog), the webhook :class:`tools.rate_limit.FixedWindowRateLimiter` (owned by
Webstats), the interactive :class:`cogs.anilist.throttle.AniListThrottle`
(owned by the AniList cog), the DB pool, the gateway counters above, and
the usage counts of the argument-completion prompt and the unknown-command
suggestions (module-level in cogs.system.arg_completion / .suggestions) -
into one compact, grep-able INFO line every 60s. Every read is O(1)
(counters, dict sizes, or asyncpg's own
get_size()/get_idle_size()/get_max_size() getters), so the loop can never
itself become a load problem. Every other cog is read defensively
(``get_cog`` + ``getattr``) so this cog degrades to "n/a" for a subsystem
that failed to load, rather than crashing the loop.
"""

import asyncio
import faulthandler
import logging

from discord.ext import commands, tasks

# NOTE: cogs.anilist.breaker is imported INSIDE _anilist_stats, not here. It is
# a leaf module with no dependencies of its own, but `cogs.anilist` is a package
# whose __init__ pulls in the whole AniList cog (20-odd modules), so a
# module-scope import would make an import fault anywhere in AniList take THIS
# cog down with it - and the LOAD line is the surface an operator reads to find
# out that something is broken. The monitor must outlive the thing it monitors.

log = logging.getLogger(__name__)

# How often the load line ticks. Matches the other bot-internal tasks.loop
# heartbeats (music's idle/quota check, retention's daily pass) in spirit:
# cheap, bounded, no external scheduler.
LOAD_LOG_INTERVAL = 60  # seconds

# A bot that does nothing at all for this long is stopped, and Docker starts it again.
FROZEN_SECONDS = 120
ALIVE_SECONDS = 5


def _format_kv(stats: dict) -> str:
    """Render a flat ``{name: count}`` dict as ``name=count name=count``."""
    return " ".join(f"{k}={v}" for k, v in stats.items())


def _format_nested(stats: dict) -> str:
    """Render a ``{member: {name: count}}`` dict as ``member(name=count ...)``.

    Same shape as ``cogs.music.effects.format_quota_stats``; kept as a small
    local formatter rather than importing across the music/system boundary
    for one function.
    """
    return " ".join(
        f"{member}({_format_kv(inner)})" for member, inner in stats.items()
    )


def format_load_line(
    *,
    pool_size: int,
    pool_idle: int,
    pool_max: int,
    quota_stats: dict | None,
    webhook_stats: dict | None,
    anilist_stats: dict | None,
    gw_resumes: int,
    gw_disconnects: int,
    completion_stats: dict | None = None,
    suggest_stats: dict | None = None,
) -> str:
    """Fold every subsystem's counters into one compact, grep-able line.

    Pure and side-effect free so it is unit-testable without a bot, a pool,
    or a running loop. ``quota_stats``/``webhook_stats``/``anilist_stats`` are
    ``None`` when the owning cog has not (yet) loaded; that subsystem then
    renders as ``n/a`` instead of failing the whole line.
    """
    parts = [f"pool={pool_size}/{pool_max}", f"idle={pool_idle}"]
    parts.append(
        "quotas=" + (_format_nested(quota_stats) if quota_stats else "n/a")
    )
    parts.append(
        "webhook=" + (_format_kv(webhook_stats) if webhook_stats else "n/a")
    )
    parts.append(
        "anilist=" + (_format_kv(anilist_stats) if anilist_stats else "n/a")
    )
    parts.append(f"gw_resumes={gw_resumes}")
    parts.append(f"gw_disconnects={gw_disconnects}")
    # Appended last so the fields above keep their positions for parsers.
    parts.append(
        "completion="
        + (f"({_format_kv(completion_stats)})" if completion_stats else "n/a")
    )
    parts.append(
        "suggest=" + (f"({_format_kv(suggest_stats)})" if suggest_stats else "n/a")
    )
    return "LOAD " + " ".join(parts)


class Health(commands.Cog):
    """Gateway health counters plus a periodic bot-wide load line."""

    def __init__(self, bot):
        self.bot = bot
        # Lifetime (process-uptime) counters, deliberately in-memory only -
        # like the retention cog's pause flag, these reset on restart and
        # that is fine: they exist to make a live-process anomaly visible,
        # not to be a durable audit log.
        self.gw_resumes = 0
        self.gw_disconnects = 0
        self.load_line.start()
        self.alive.start()

    def cog_unload(self):
        self.load_line.cancel()
        self.alive.cancel()

    @tasks.loop(seconds=ALIVE_SECONDS)
    async def alive(self):
        """Put off the end of the process, which comes if this stops being called.

        faulthandler waits outside Python: it also works when one long computation keeps
        every Python thread from running. It writes where the bot was stuck, no values.
        """
        faulthandler.dump_traceback_later(FROZEN_SECONDS, exit=True)

    @alive.before_loop
    async def _before_alive(self):
        await self.bot.wait_until_ready()

    @alive.after_loop
    async def _after_alive(self):
        faulthandler.cancel_dump_traceback_later()

    @commands.Cog.listener()
    async def on_resumed(self):
        # A resume is the healthy recovery path after a dropped gateway
        # connection, but a burst of them (promo-time throttling, a flaky
        # network) is exactly the signal this exists to surface - WARNING so
        # it is never mistaken for routine INFO noise.
        self.gw_resumes += 1
        log.warning("Gateway session resumed (count=%d)", self.gw_resumes)

    @commands.Cog.listener()
    async def on_disconnect(self):
        self.gw_disconnects += 1
        log.info("Gateway disconnected (count=%d)", self.gw_disconnects)

    def _quota_stats(self):
        """QuotaRegistry.stats() from the Music cog, or None if unavailable."""
        music = self.bot.get_cog("Music")
        quotas = getattr(music, "quotas", None)
        return quotas.stats() if quotas is not None else None

    def _webhook_stats(self):
        """The webhook rate limiter's stats(), or None if unavailable."""
        webstats = self.bot.get_cog("Webstats")
        limiter = getattr(webstats, "_limiter", None)
        return limiter.stats() if limiter is not None else None

    def _anilist_stats(self):
        """AniList pressure counters, or None when nothing AniList has loaded.

        Three independent subsystems land in one ``anilist=`` segment because an
        operator reads them together:

        * the INTERACTIVE throttle
          (:attr:`~cogs.anilist.throttle.AniListThrottle.throttled_count`,
          lifetime 429s, plus the process-wide window's hits/rejections against
          ``GLOBAL_LIMIT``) - "AniList is throttling us";
        * the 429 diagnostic recorder
          (:class:`~cogs.anilist.throttle.AniListCallRecorder`) -
          ``anilist_60s`` is the bot's own request volume, from every source,
          in the trailing 60s, the number to compare against the degraded
          30/min limit whenever an ``ANILIST-429`` line shows up in the logs;
        * the POLLER circuit breaker (:mod:`cogs.anilist.breaker`) -
          ``breaker=open`` is "AniList is DOWN and every poller is off the
          network", the state that otherwise showed up only as a wall of
          WARNINGs during the 2026-09 outage. ``breaker_opens`` and
          ``breaker_skipped`` keep the trace after it heals, so an outage that
          started and ended overnight is still legible in the morning.

        Each piece degrades on its own: the throttle and the recorder live on
        the ``AniList`` cog, the breaker on the bot, and any one of them can be
        missing without taking the others (or the line) down.
        """
        stats = {}
        anilist = self.bot.get_cog("AniList")
        throttle = getattr(anilist, "_throttle", None)
        if throttle is not None:
            global_stats = throttle.stats()["global"]
            stats["throttled_429"] = throttle.throttled_count
            stats["global_hits"] = global_stats["hits"]
            stats["global_rejections"] = global_stats["rejections"]
        # The 429 diagnostic recorder (2026-10-08): how many AniList requests the
        # bot itself sent, from EVERY source (pollers and interactive alike), in
        # the last 60s - the number an operator compares against the degraded
        # 30/min limit when an ANILIST-429 line shows up. Independent of the
        # throttle above (and of whether the AniList cog's interactive half is
        # even wired), so it is read defensively on its own.
        recorder = getattr(anilist, "_call_recorder", None)
        if recorder is not None:
            stats["anilist_60s"] = recorder.snapshot()["total_60s"]
        # Imported here rather than at module scope: see the note at the top of
        # this module - an AniList import fault must not also kill the LOAD
        # line. And caught rather than raised, for the same reason the throttle
        # above is read with getattr: a subsystem that is not there drops its
        # own fields and leaves the rest of the line standing.
        try:
            from cogs.anilist.breaker import breaker_state
        except Exception:
            breaker_state = None

        # Read-only: a monitor must never be the thing that creates the state it
        # reports, so this is breaker_state (returns None) and not breaker_for.
        breaker = None if breaker_state is None else breaker_state(self.bot)
        if breaker is not None:
            stats.update(breaker.health_fields())
        return stats or None

    def _usage_stats(self):
        """Lifetime (since boot) usage counts of the argument-completion prompt
        and the unknown-command suggestions, as ``(completion, suggest)``.

        Imported here and caught, like the AniList breaker above: a fault in
        either module drops its own field and leaves the LOAD line standing.
        """
        try:
            from cogs.system.arg_completion import counters as completion
        except Exception:
            completion = None
        try:
            from cogs.system.suggestions import counters as suggest
        except Exception:
            suggest = None
        return (
            completion.stats() if completion is not None else None,
            suggest.stats() if suggest is not None else None,
        )

    @tasks.loop(seconds=LOAD_LOG_INTERVAL)
    async def load_line(self):
        try:
            pool = self.bot.db_pool
            pool_idle = pool.get_idle_size()
            completion_stats, suggest_stats = self._usage_stats()
            line = format_load_line(
                pool_size=pool.get_size(),
                pool_idle=pool_idle,
                pool_max=pool.get_max_size(),
                quota_stats=self._quota_stats(),
                webhook_stats=self._webhook_stats(),
                anilist_stats=self._anilist_stats(),
                gw_resumes=self.gw_resumes,
                gw_disconnects=self.gw_disconnects,
                completion_stats=completion_stats,
                suggest_stats=suggest_stats,
            )
            if pool_idle == 0 and pool.get_size() >= pool.get_max_size():
                # True saturation only: zero idle AND the pool is already at
                # its max size, so there is no margin left to grow into. With
                # asyncpg's lazy pool, idle==0 alone is a false positive most
                # of the time (e.g. pool=1/30 idle=0 is one connection in use
                # with 29 of headroom) - it would otherwise warn every tick.
                # Once per tick (never per-acquire) is the cheap, non-spammy
                # cadence asked for - see the module docstring.
                log.warning("DB pool has zero idle connections: %s", line)
            else:
                log.info(line)
        except asyncio.CancelledError:
            raise
        except Exception:
            # A bad read here (e.g. a cog mid-teardown) must never take the
            # loop down permanently; the next tick simply tries again.
            log.exception("load-line tick failed")

    @load_line.before_loop
    async def _before_load_line(self):
        await self.bot.wait_until_ready()

    @load_line.error
    async def _load_line_error(self, error):
        log.exception("load-line loop crashed; restarting", exc_info=error)
        self.load_line.restart()


async def setup(bot):
    await bot.add_cog(Health(bot))
