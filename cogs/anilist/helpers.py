import datetime
import logging
import re

import discord
from discord import app_commands

from tools import premium as _premium
from tools.formats import fold, random_colour
from tools.i18n import N_, _
from tools.premium_archive import classify as _classify_archival

log = logging.getLogger(__name__)

API_URL = "https://graphql.anilist.co"
TOKEN_URL = "https://anilist.co/api/v2/oauth/token"
REDIRECT_URI = "https://anilist.co/api/v2/oauth/pin"


class EntryUnavailable(Exception):
    """AniList did not say what the member's list holds for a title."""


def _is_invalid_token(data):
    """True when an AniList error body rejects the bearer token itself.

    AniList answers a revoked/garbage token with HTTP 400 and
    ``{"errors": [{"message": "Invalid token", "status": 400}]}``, not a 401,
    so the status code alone would misread it as a deleted activity.
    """

    errors = data.get("errors") if isinstance(data, dict) else None
    if not isinstance(errors, list):
        return False
    return any(
        isinstance(err, dict)
        and (err.get("message") == "Invalid token" or err.get("status") == 401)
        for err in errors
    )


def no_answer(data):
    """Whether AniList failed to answer (down, too slow, our own call limit).

    A title or a person that does not exist is an answer: its error is a 404. An
    error that leaves nothing in ``data`` (``{"Page": null}``) is not one.
    """

    if not isinstance(data, dict):
        return True
    errors = data.get("errors") or ()
    if any(isinstance(e, dict) and e.get("status") == 404 for e in errors):
        return False
    found = data.get("data")
    if not isinstance(found, dict):
        return True
    return bool(errors) and all(value is None for value in found.values())


def no_answer_message(data=None):
    """``data`` is the answer to a request made with the member's own link."""

    if _is_invalid_token(data):
        return _(
            "Your AniList link seems invalid now - re-link it with "
            "`/anilist login`."
        )
    return _("AniList isn't answering right now. Try again in a few minutes.")


async def find_channel(bot, channel_id):
    """The channel or thread, or None. Discord.py forgets an archived thread, so one
    that is not cached is asked for (one request)."""

    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except discord.HTTPException:
            return None
        except Exception:  # the network: it must not stop the poller's round
            log.warning("AniList: channel %s not found", channel_id, exc_info=True)
            return None
    return channel


async def wake_thread(thread):
    """Reopen an archived thread. False when it is locked and stays so."""

    if not thread.archived:
        return True
    me = thread.guild.me
    if thread.locked and not (me and thread.permissions_for(me).manage_threads):
        return False
    await thread.edit(archived=False)
    return True


async def open_channel(bot, channel_id, guild_id):
    """The channel of that server to post in, its thread reopened if need be, or None.

    A thread that cannot be reopened is returned as it is: the send then says why.
    """

    channel = await find_channel(bot, channel_id)
    if channel is not None and getattr(getattr(channel, "guild", None), "id", None) != guild_id:
        log.warning("AniList: channel %s is not in server %s", channel_id, guild_id)
        return None
    await reopen(channel)
    return channel


async def reopen(channel):
    """Reopen ``channel`` if it is an archived thread; never raises."""

    if isinstance(channel, discord.Thread):
        try:
            await wake_thread(channel)
        except Exception:
            log.warning("AniList: thread %s not reopened", channel.id, exc_info=True)


def resolve_guild_limits(bot, guild_id):
    """Effective per-guild premium limits for ``guild_id`` - FREE on any
    failure, never premium, never a crash (M4a-2,
    .claude/plans/monetisation/4-plan-retenu.md).

    Shared by every AniList poller/command that reads a per-guild cap
    (feed.py's feeds/follows/subs, airing.py's and chapters.py's channel-sub
    archival). A thin alias of :func:`tools.premium.resolve_guild_limits`, the
    one defensive lookup every feature uses: synchronous and I/O-free, so the
    activity poller can call it once per guild per tick.
    """

    return _premium.resolve_guild_limits(bot, guild_id)


# Why an episode / chapter post did not reach its feed channel, as stored in
# ``anilist_feeds.release_fail_reason`` and read by the web dashboard:
# ``unreachable`` - the bot does not see the channel (deleted or hidden from it);
# ``wrong_type`` - a channel nobody can post in directly (a forum);
# ``forbidden`` / ``not_found`` - Discord's 403 / 404; ``http_error`` - any other
# refusal from Discord; ``unexpected`` - our own failure.
RELEASE_FAIL_REASONS = (
    "unreachable",
    "wrong_type",
    "forbidden",
    "not_found",
    "http_error",
    "unexpected",
)


async def record_release_post(bot, guild_id, channel_id, reason):
    """Remember how the last episode / chapter post to a feed channel went.

    ``reason`` is one of :data:`RELEASE_FAIL_REASONS`, or None when the post went
    out. Record only, never a pause: ``enabled`` is shared with the activity feed,
    and one tick can carry several releases for one channel, so a short outage would
    turn a healthy feed off. A server the bot is not in right now (an outage, or it
    was removed) says nothing about the channel and is not recorded. Never raises: the
    caller has a cursor to save.
    """

    try:
        if reason is None:
            await bot.db_pool.execute(
                "UPDATE anilist_feeds SET release_fail_count = 0, "
                "release_failed_at = NULL, release_fail_reason = NULL "
                "WHERE guild_id = $1 AND channel_id = $2 AND release_fail_count > 0;",
                guild_id,
                channel_id,
            )
            return
        guild = bot.get_guild(guild_id)
        if guild is None or guild.unavailable:
            return
        await bot.db_pool.execute(
            "UPDATE anilist_feeds SET release_fail_count = release_fail_count + 1, "
            "release_failed_at = now(), release_fail_reason = $3 "
            "WHERE guild_id = $1 AND channel_id = $2;",
            guild_id,
            channel_id,
            reason,
        )
    except Exception:
        log.exception(
            "AniList: could not record a release post for channel %s", channel_id
        )


def filter_active_channel_subs(bot, rows):
    """Drop every ARCHIVED row from a channel-sub query's result (M4a-2).

    Shared by ``airing.py``'s and ``chapters.py``'s ``_load_channel_subs``,
    whose ``anilist_channel_subs`` JOIN ``anilist_feeds`` (``fe.enabled =
    TRUE``) already excludes a disabled feed; this excludes two more things,
    purely in Python, with zero extra queries - ``rows`` must already carry
    ``guild_id``, ``channel_id``, ``media_id``, ``created_at`` (the sub's own)
    and ``feed_created_at`` (its feed's), and every other column rides along
    untouched (chapters.py's ``title`` included):

    * the FEED itself ARCHIVED - over its guild's current effective
      ``max_feeds_per_guild`` - gets nothing delivered to it at all, exactly
      like the activity poller (:meth:`cogs.anilist.feed.AniListFeed._load_feeds`);
    * within a feed that stays active, a SUBSCRIPTION beyond the guild's
      effective ``max_subs_per_feed`` is archived on its own (oldest-first
      within that feed).

    Both archival passes are plain :func:`tools.premium_archive.classify`
    calls, grouped by guild (feeds) then by feed (subs) - the same shape as
    the activity feed's own archival, see its module docstring.
    """

    if not rows:
        return rows

    by_guild_feeds = {}
    seen_feeds = set()
    for row in rows:
        key = (row["guild_id"], row["channel_id"])
        if key in seen_feeds:
            continue
        seen_feeds.add(key)
        by_guild_feeds.setdefault(row["guild_id"], []).append(
            {"id": row["channel_id"], "created_at": row["feed_created_at"]}
        )
    active_feeds = set()
    for guild_id, resources in by_guild_feeds.items():
        max_feeds = resolve_guild_limits(bot, guild_id).max_feeds_per_guild
        archival = _classify_archival(resources, max_feeds)
        active_feeds.update((guild_id, cid) for cid in archival.active_ids)
    rows = [
        row for row in rows if (row["guild_id"], row["channel_id"]) in active_feeds
    ]
    if not rows:
        return rows

    by_feed_subs = {}
    for row in rows:
        by_feed_subs.setdefault((row["guild_id"], row["channel_id"]), []).append(row)
    kept = []
    for (guild_id, _channel_id), feed_rows in by_feed_subs.items():
        max_subs = resolve_guild_limits(bot, guild_id).max_subs_per_feed
        resources = [
            {"id": row["media_id"], "created_at": row["created_at"]}
            for row in feed_rows
        ]
        archival = _classify_archival(resources, max_subs)
        kept.extend(row for row in feed_rows if archival.is_active(row["media_id"]))
    return kept

VALID_STATUSES = {
    "CURRENT",
    "PLANNING",
    "COMPLETED",
    "DROPPED",
    "PAUSED",
    "REPEATING",
}

# Friendly labels for the AniList list statuses (CURRENT is type-aware below).
_STATUS_LABELS = {
    "CURRENT": N_("Watching"),
    "PLANNING": N_("Planning"),
    "COMPLETED": N_("Completed"),
    "DROPPED": N_("Dropped"),
    "PAUSED": N_("Paused"),
    "REPEATING": N_("Repeating"),
}

# Accept friendly words / aliases (not just the raw enum) when a user types a status.
_STATUS_ALIASES = {
    "watching": "CURRENT", "reading": "CURRENT", "current": "CURRENT",
    "watch": "CURRENT", "read": "CURRENT",
    "planning": "PLANNING", "plan": "PLANNING", "planned": "PLANNING",
    "ptw": "PLANNING", "plantowatch": "PLANNING", "plantoread": "PLANNING",
    "completed": "COMPLETED", "complete": "COMPLETED", "done": "COMPLETED",
    "finished": "COMPLETED",
    "dropped": "DROPPED", "drop": "DROPPED",
    "paused": "PAUSED", "pause": "PAUSED", "hold": "PAUSED", "onhold": "PAUSED",
    "repeating": "REPEATING", "repeat": "REPEATING",
    "rewatching": "REPEATING", "rereading": "REPEATING",
}


# What the slash options show; the values are the words the text commands read too.
MEDIA_TYPE_CHOICES = [
    app_commands.Choice(name="Anime", value="anime"),
    app_commands.Choice(name="Manga", value="manga"),
]
STATUS_CHOICES = [
    app_commands.Choice(name="Watching or reading", value="CURRENT"),
    app_commands.Choice(name="Planning", value="PLANNING"),
    app_commands.Choice(name="Completed", value="COMPLETED"),
    app_commands.Choice(name="Paused", value="PAUSED"),
    app_commands.Choice(name="Dropped", value="DROPPED"),
    app_commands.Choice(name="Repeating", value="REPEATING"),
]


def _status_label(status, media=None):
    """Friendly label for a MediaListStatus (CURRENT -> Watching, or Reading for manga)."""

    if not status:
        return None
    upper = status.upper()
    if upper == "CURRENT" and media is not None and _is_manga(media):
        return _("Reading")
    label = _STATUS_LABELS.get(upper)
    return _(label) if label else status.title()


# AniList's own words for seasons, character roles and relations, as shown on a card.
_API_WORDS = {
    "WINTER": N_("Winter"),
    "SPRING": N_("Spring"),
    "SUMMER": N_("Summer"),
    "FALL": N_("Fall"),
    "MAIN": N_("Main"),
    "SUPPORTING": N_("Supporting"),
    "BACKGROUND": N_("Background role"),
    "ADAPTATION": N_("Adaptation"),
    "PREQUEL": N_("Prequel"),
    "SEQUEL": N_("Sequel"),
    "PARENT": N_("Parent story"),
    "SIDE_STORY": N_("Side story"),
    "CHARACTER": N_("Shared characters"),
    "SUMMARY": N_("Recap"),
    "ALTERNATIVE": N_("Alternative"),
    "SPIN_OFF": N_("Spin-off"),
    "OTHER": N_("Related"),
    "SOURCE": N_("Original work"),
    "COMPILATION": N_("Compilation"),
    "CONTAINS": N_("Contains"),
}


def _api_word(value):
    """``Side story`` for "SIDE_STORY", in the current language."""
    label = _API_WORDS.get(value.upper())
    return _(label) if label else value.replace("_", " ").title()


def _parse_status(text):
    """Map a friendly word, alias, or raw enum to a MediaListStatus (or None)."""

    if not text:
        return None
    key = text.strip().lower().replace(" ", "").replace("-", "").replace("_", "")
    if key in _STATUS_ALIASES:
        return _STATUS_ALIASES[key]
    upper = text.strip().upper()
    if upper in VALID_STATUSES:
        return upper
    # The words the cards and the menu show, in the member's language.
    shown = [(label, status) for status, label in _STATUS_LABELS.items()]
    shown += [("Reading", "CURRENT"), *((c.name, c.value) for c in STATUS_CHOICES)]
    for label, status in shown:
        if fold(_(label)) == fold(text.strip()):
            return status
    return None


def _status_refusal():
    """What to say when :func:`_parse_status` knows no such status."""
    return _("Choose one of these: {choices}.").format(
        choices=", ".join(f"`{_(choice.name)}`" for choice in STATUS_CHOICES)
    )


# Ordered so we can step forwards/backwards through the seasonal calendar.
SEASONS = ("WINTER", "SPRING", "SUMMER", "FALL")


SEASON_CHOICES = [
    app_commands.Choice(name=season.capitalize(), value=season) for season in SEASONS
]


def _media_title(media):
    """Return a friendly "Romaji (English)" title for a media dict."""

    title = media.get("title") or {}
    romaji = title.get("romaji") or "Unknown"
    english = title.get("english")
    if english and english != romaji:
        return f"{romaji} ({english})"
    return romaji


def _media_colour(media):
    """Use the cover image's accent colour ("#aabbcc") as an int, else random."""

    colour = (media.get("coverImage") or {}).get("color")
    if isinstance(colour, str) and colour.startswith("#"):
        try:
            return int(colour[1:], 16)
        except ValueError:
            pass
    return random_colour()


# AniList's named profile colours -> a matching embed colour.
_PROFILE_COLOURS = {
    "blue": 0x3DB4F2,
    "purple": 0xC063FF,
    "pink": 0xFC9DD6,
    "orange": 0xEF881A,
    "red": 0xE13333,
    "green": 0x4CCB48,
    "gray": 0x677B94,
    "grey": 0x677B94,
}


def _profile_colour(value):
    """Map an AniList profile colour (a named colour or "#hex") to an int."""

    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    if value in _PROFILE_COLOURS:
        return _PROFILE_COLOURS[value]
    if value.startswith("#"):
        try:
            return int(value[1:], 16)
        except ValueError:
            return None
    return None


def _is_manga(media):
    """Whether ``media`` is read in chapters rather than watched in episodes.

    Relies on the ``type`` field, falling back to whichever count it actually has.
    """
    mtype = media.get("type")
    if mtype in ("MANGA", "ANIME"):
        return mtype == "MANGA"
    return bool(media.get("chapters")) and not media.get("episodes")


def _media_unit(media, *, plural=False):
    """The progress unit ("episode"/"chapter") of ``media``, in the current language."""
    if _is_manga(media):
        return _("chapters") if plural else _("chapter")
    return _("episodes") if plural else _("episode")


def step_progress(entry, delta, maximum):
    """``(field, progress)`` to save for a +1 / -1, or None when nothing changes.

    ``progress`` also marks the title as being watched; ``step`` leaves its status
    alone. Only a +1 on a title not started, paused or dropped starts it: a finished
    one or a rewatch stays what it is.
    """
    entry = entry or {}
    current = entry.get("progress") or 0
    new = max(0, current + delta)
    if maximum is not None:
        new = min(new, maximum)
    if new == current:
        return None
    starts = delta > 0 and entry.get("status") in (None, "PLANNING", "PAUSED", "DROPPED")
    return ("progress" if starts else "step"), new


def _progress_max(media):
    """Return the total episodes/chapters for clamping progress, or None.

    Returns ``None`` when the total is unknown (e.g. an ongoing series), so
    callers should treat a missing value as "no upper bound".
    """

    if _is_manga(media):
        total = media.get("chapters")
    else:
        total = media.get("episodes")
    return total if total else None


def _format_ranking(ranking):
    """Format an AniList ranking dict as ``"#3 Most Popular (all time)"``.

    Returns ``None`` when the ranking lacks a rank or context to display.
    """

    rank = ranking.get("rank")
    context = (ranking.get("context") or "").strip()
    if not rank or not context:
        return None

    if ranking.get("allTime") and "all time" in context.lower():
        label = re.sub(r"\s*all time", "", context, flags=re.IGNORECASE).strip()
        label = f"{label.title()} (all time)"
    else:
        label = context.title()
    return f"#{rank} {label}"


def _format_fuzzy_date(date):
    """Format an AniList fuzzy date dict (year/month/day) as ``YYYY-MM-DD``.

    Month and day may be missing; returns ``None`` when there is no year.
    """

    if not date:
        return None
    year = date.get("year")
    if not year:
        return None
    month = date.get("month")
    day = date.get("day")
    if month and day:
        return f"{year:04d}-{month:02d}-{day:02d}"
    if month:
        return f"{year:04d}-{month:02d}"
    return str(year)


def _format_score(score):
    """Render a raw AniList score, dropping a trailing ``.0`` on whole numbers.

    Format-agnostic: returns the bare in-format number (e.g. ``"8"`` or
    ``"8.5"``), so it stays the right editable value to pre-fill a text input
    regardless of the viewer's score format. For decorated display use
    :func:`render_score`.
    """

    if score is None:
        return None
    try:
        value = float(score)
    except (TypeError, ValueError):
        return str(score)
    if value.is_integer():
        return str(int(value))
    return str(score)


# --- Score formats ----------------------------------------------------------
#
# AniList users pick one of five list score formats (Viewer.mediaListOptions.
# scoreFormat). A score is stored, returned and accepted BY THE MUTATION all in
# the viewer's own format, so the bot renders/parses in that format directly and
# never converts. ``POINT_100`` is the historical default and the silent
# fallback whenever the format is unknown or cannot be fetched.
DEFAULT_SCORE_FORMAT = "POINT_100"

SCORE_FORMATS = frozenset(
    {"POINT_100", "POINT_10_DECIMAL", "POINT_10", "POINT_5", "POINT_3"}
)

# POINT_3's three AniList faces (sad / neutral / happy), keyed by the 1-3 value.
_POINT_3_FACES = {1: "🙁", 2: "😐", 3: "🙂"}

# Short numeric-range placeholders shown in the score input (not translated:
# they are bare digit ranges).
_SCORE_HINTS = {
    "POINT_100": "0-100",
    "POINT_10": "0-10",
    "POINT_10_DECIMAL": "0.0-10.0",
    "POINT_5": "0-5",
    "POINT_3": "1-3",
}


def _coerce_score(value):
    """Best-effort float from a raw score value, or None if not numeric."""

    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _score_format(score_format):
    """Normalise a score format, falling back to the default when unknown."""

    return score_format if score_format in SCORE_FORMATS else DEFAULT_SCORE_FORMAT


def render_score(value, score_format=DEFAULT_SCORE_FORMAT):
    """Render an ENTRY score for display in the viewer's score format.

    Returns ``None`` for an unset score - both ``None`` and ``0`` (AniList's
    "0 means no score" convention) - so callers can just skip a falsy result.
    A set score renders as:

      * POINT_100         -> ``"85"``
      * POINT_10          -> ``"8/10"``
      * POINT_10_DECIMAL  -> ``"8.5/10"``
      * POINT_5           -> star glyphs, e.g. ``"★★★★☆"``
      * POINT_3           -> a face emoji, e.g. ``"🙂"``

    Unknown formats fall back to POINT_100 semantics.
    """

    num = _coerce_score(value)
    if not num:  # None or 0.0 -> unset per AniList convention.
        return None

    fmt = _score_format(score_format)
    if fmt == "POINT_10":
        return "{}/10".format(int(round(num)))
    if fmt == "POINT_10_DECIMAL":
        return "{:.1f}/10".format(num)
    if fmt == "POINT_5":
        n = max(0, min(5, int(round(num))))
        return "★" * n + "☆" * (5 - n)
    if fmt == "POINT_3":
        return _POINT_3_FACES.get(int(round(num)), _POINT_3_FACES[2])
    return str(int(round(num)))  # POINT_100


def parse_score(text, score_format=DEFAULT_SCORE_FORMAT):
    """Parse score input in the viewer's format to a float, or None if invalid.

    The returned value is sent to SaveMediaListEntry as-is (AniList interprets
    it in the viewer's format). ``0`` is a valid input meaning "unset" and is
    returned as ``0.0`` rather than rejected. Out-of-range or malformed input
    (e.g. a decimal where the format is integer) returns ``None``. Unknown
    formats fall back to POINT_100 semantics.
    """

    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    try:
        num = float(text)
    except ValueError:
        return None

    fmt = _score_format(score_format)
    if fmt == "POINT_10_DECIMAL":
        lo, hi, integer = 0.0, 10.0, False
    elif fmt == "POINT_10":
        lo, hi, integer = 0.0, 10.0, True
    elif fmt == "POINT_5":
        lo, hi, integer = 0.0, 5.0, True
    elif fmt == "POINT_3":
        lo, hi, integer = 0.0, 3.0, True
    else:  # POINT_100
        lo, hi, integer = 0.0, 100.0, True

    if num < lo or num > hi:
        return None
    if integer and not num.is_integer():
        return None
    return num


def score_hint(score_format=DEFAULT_SCORE_FORMAT):
    """Short numeric-range placeholder for the viewer's score format."""

    return _SCORE_HINTS[_score_format(score_format)]


def _current_season(now=None):
    """Return the ``(SEASON, year)`` matching the given UTC datetime.

    AniList names a winter after its January, so December already belongs to the
    next year's (:func:`_step_season` rolls the same way)."""

    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    if now.month in (12, 1, 2):
        season = "WINTER"
    elif now.month in (3, 4, 5):
        season = "SPRING"
    elif now.month in (6, 7, 8):
        season = "SUMMER"
    else:
        season = "FALL"
    return season, now.year + (now.month == 12)


def _step_season(season, year, *, forward=True):
    """Step one season forward/backward, rolling the year at the boundaries."""

    try:
        index = SEASONS.index(season)
    except ValueError:
        return _current_season()

    if forward:
        index += 1
        if index >= len(SEASONS):
            return SEASONS[0], year + 1
        return SEASONS[index], year

    index -= 1
    if index < 0:
        return SEASONS[-1], year - 1
    return SEASONS[index], year


def _clean_description(text):
    """Strip HTML, collapse whitespace and truncate AniList descriptions."""

    if not text:
        return ""

    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > 600:
        text = text[:600].rstrip() + "..."
    return text


def channel_allows_adult(channel):
    """Whether a destination channel may be shown AniList adult media.

    The ONE resolver behind :func:`cogs.anilist.feed_policy.blocks_adult`, used
    by both surfaces that can put adult content in a channel: the feed poller
    (which resolves the channel by id first) and the lookup commands (which
    already hold ``ctx.channel`` / ``interaction.channel``).

    ``is_nsfw()`` is duck-typed rather than isinstance-checked so a Thread works
    for free - discord.py delegates a thread's ``is_nsfw()`` to its parent. Anything that cannot answer
    the question (a DM, a partial or unresolvable channel, an object that
    raises) is treated as NOT age-restricted: the safe answer to "may I show
    adult content here?" is no.
    """

    is_nsfw = getattr(channel, "is_nsfw", None)
    if not callable(is_nsfw):
        return False
    try:
        return bool(is_nsfw())
    except Exception:
        return False
