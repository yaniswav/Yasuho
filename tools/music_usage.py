"""Do the people who ask for music end up hearing it? Totals per UTC day.

The unit is a session START: a member asks for music while the bot has no player
in their server. It is counted ``asked`` once, then at most once more for how it
ended. Songs added to a live session, 24/7 joins, cold restores and node
reconnections are no start.

A song kept by a join card (``vibes.KeptSong``) is counted asked and
not_in_voice when it is typed. When it plays later (``replay``) it can only add
``heard``, so heard never exceeds asked.

The counts wait in ``BotStats.music`` and its flush loop is the only writer
(cogs/system/botstats.py). Without that cog nothing is counted and music plays
on. Never a server, a member, a channel or a query.
"""

from __future__ import annotations

import contextlib
import logging

from tools.botstats_health import utc_today
from tools.i18n import N_, _

log = logging.getLogger(__name__)

ASKED = "asked"
HEARD = "heard"
NOT_IN_VOICE = "not_in_voice"
JOIN_REFUSED = "join_refused"  # no permission, or a full channel
JOIN_FAILED = "join_failed"  # timeout, Discord error, node not ready
SEARCH_ERROR = "search_error"  # Lavalink answered with an error, or no node
NOT_FOUND = "not_found"

# The order they are shown in.
FAILURES = {
    NOT_IN_VOICE: N_("Not in voice"),
    JOIN_REFUSED: N_("Join refused"),
    JOIN_FAILED: N_("Join failed"),
    SEARCH_ERROR: N_("Search error"),
    NOT_FOUND: N_("Nothing found"),
}
ENDINGS = (HEARD, *FAILURES)
OUTCOMES = (ASKED, *ENDINGS)

RETENTION_DAYS = 400
WEEK_DAYS = 7
MONTH_DAYS = 30


# ---------------------------------------------------------------------------
# Counting (synchronous, no database, never raises into the music path)
# ---------------------------------------------------------------------------
def count(bot, outcome):
    try:
        buffer = getattr(bot.get_cog("BotStats"), "music", None)
        if buffer is not None:
            buffer[utc_today(), outcome] += 1
    except Exception:
        log.debug("could not count a music start", exc_info=True)


def refused(bot, player, outcome, *, replay=False):
    """A request that ended before any join. With a live ``player`` it is no start."""
    if player is None and not replay:
        count(bot, ASKED)
        count(bot, outcome)


async def started(bot, joining, *, replay=False):
    """Await ``joining``, a member's fresh ``connect_player``, and count the start."""
    if not replay:
        count(bot, ASKED)
    try:
        player = await joining
    except Exception as exc:
        if not replay:
            count(bot, getattr(exc, "outcome", JOIN_FAILED))
        raise
    player.start_endings = (HEARD,) if replay else ENDINGS
    return player


def ended(bot, player, outcome):
    """End the start that opened ``player``'s session, once.

    A request that did not open the session passes None: it ends nothing.
    """
    if outcome in getattr(player, "start_endings", ()):
        player.start_endings = ()
        count(bot, outcome)


@contextlib.contextmanager
def lavalink_errors(end, bot, player):
    """Count what Lavalink raises in the block, then let it through.

    ``end`` is :func:`refused` before the join, :func:`ended` after it.
    """
    try:
        yield
    except Exception:
        end(bot, player, SEARCH_ERROR)
        raise


def empty_search(result):
    """Why a search gave nothing to play."""
    if result is None or result.is_error():
        return SEARCH_ERROR
    return NOT_FOUND


# ---------------------------------------------------------------------------
# SQL (additive upsert, day as a parameter: same rules as botstats_health)
# ---------------------------------------------------------------------------
FLUSH = """
    INSERT INTO music_usage (day, outcome, count)
    SELECT day, outcome, count
    FROM unnest($1::date[], $2::text[], $3::bigint[]) AS batch(day, outcome, count)
    ON CONFLICT (day, outcome)
    DO UPDATE SET count = music_usage.count + EXCLUDED.count;
    """

# At most seven rows a day, so one plain DELETE is already bounded.
PRUNE = """
    WITH stale AS (
        DELETE FROM music_usage WHERE day < $1::date RETURNING 1
    )
    SELECT count(*)::bigint AS rows FROM stale;
    """

# Both windows include today.
TOTALS = """
    SELECT outcome,
           COALESCE(SUM(count) FILTER (WHERE day >= $1::date - ($2::int - 1)), 0)::bigint
               AS week,
           SUM(count)::bigint AS month
    FROM music_usage
    WHERE day >= $1::date - ($3::int - 1) AND day <= $1::date
    GROUP BY outcome
    """


def build_flush_payload(counts):
    """The three parallel arrays :data:`FLUSH` unnests."""
    return (
        [day for day, _outcome in counts],
        [outcome for _day, outcome in counts],
        list(counts.values()),
    )


async def fetch_music_usage(pool, *, timeout, today=None):
    """``((days, {outcome: count}), ...)``, the short window first."""
    rows = await pool.fetch(
        TOTALS, today or utc_today(), WEEK_DAYS, MONTH_DAYS, timeout=timeout
    )
    return (
        (WEEK_DAYS, {row["outcome"]: int(row["week"]) for row in rows}),
        (MONTH_DAYS, {row["outcome"]: int(row["month"]) for row in rows}),
    )


# ---------------------------------------------------------------------------
# The block on the Usage page
# ---------------------------------------------------------------------------
def render_music_usage(windows):
    if windows is None:
        return [_("Recorded usage is unavailable right now.")]
    lines = []
    for days, counts in windows:
        if not any(counts.values()):
            lines.append(_("{days} days: nothing recorded.").format(days=days))
            continue
        asked = counts.get(ASKED, 0)
        heard = counts.get(HEARD, 0)
        lines.append(
            _("{days} days: {asked} asked, {heard} heard ({percent}%)").format(
                days=days,
                asked=format(asked, ","),
                heard=format(heard, ","),
                # Capped: a start asked just before the window can be heard in it.
                percent=min(100, round(100 * heard / max(asked, 1))),
            )
        )
        failures = [
            "{0}: {1:,}".format(_(label), counts[outcome])
            for outcome, label in FAILURES.items()
            if counts.get(outcome)
        ]
        if failures:
            lines.append("-# " + " - ".join(failures))
    lines.append(
        "-# "
        + _(
            "One count per session: songs added later are not counted. A song kept "
            "until its member joins can be both not in voice and heard."
        )
    )
    return lines
