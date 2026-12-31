"""AniList activity feed: the global poller and its management commands.

A guild may configure up to two feed channels; each feed follows a set of
AniList users and this cog mirrors their new activities (list progress + text
posts) into the channel. A single ``tasks.loop`` poller fetches new activities
in batches from AniList's public GraphQL API and fans them out to the channels
that want them, leaning on the pure helpers in ``cogs.anilist.feed_policy`` for all
filtering/routing/coalescing/markdown work.

Cursor + dedup. ``Page.activities`` has no ``id_greater`` argument, so the
poller cursors on TWO marks kept in ``anilist_feed_state``: ``last_created_at``
drives the server-side ``createdAt_greater`` filter (unix seconds), and
``last_activity_id`` is a client-side id high-water mark. Two activities can
share a createdAt second, so the createdAt filter alone can duplicate or skip at
the boundary; dropping ids ``<= last_activity_id`` is the real dedup. Both marks
only ever advance.

Catch-up pacing. A tick that plans more than a normal tick's worth of cards
(after an API outage the whole held backlog lands in one tick) spaces them out
through :class:`_CatchUpPacer` instead of firing them into the channel inside a
single second. A normal 1-3 card tick is not paced at all, and pacing never
touches the cursor - see the class docstring for the budget and the arbitration.

Rendering lives behind two methods - ``_render_activity`` / ``_render_digest`` -
which return ``channel.send`` kwargs. They now build polished Components V2
layouts (:class:`ActivityCard` / :class:`ActivityDigest`); the poller, cursor
and commands never touch rendering.

PREMIUM LIMITS AND LAZY ARCHIVAL (M4a-2,
.claude/plans/monetisation/4-plan-retenu.md). ``feed_policy.MAX_FEEDS_PER_GUILD``/
``MAX_FOLLOWS_PER_FEED``/``MAX_SUBS_PER_FEED`` stay the FREE defaults (the
drift test in tests/tools/test_premium.py ties them to
``tools.premium.FREE_MAX_*``); every COMMAND and the poller itself instead
read the guild's EFFECTIVE caps through :meth:`AniListFeed._guild_limits`
(:func:`cogs.anilist.helpers.resolve_guild_limits` - FREE on a missing or
raising ``bot.premium``, never a crash). When a guild's stored rows outgrow
its current effective cap - Yasuho+ lapsed, was refunded, or never applied -
nothing is deleted: the excess is ARCHIVED, computed fresh on every read by
:func:`tools.premium_archive.classify` from the resource's own creation order
(no stored flag, no sweep). Three independent scopes, all per guild/per feed:

* a FEED beyond ``max_feeds_per_guild`` (:meth:`_feed_archival`) is not
  polled and nothing is ever delivered to it - :meth:`_load_feeds` drops it
  before the poller even sees it;
* a FOLLOW beyond ``max_follows_per_feed`` *within an active feed*
  (:meth:`_feed_follow_archival`) has its activity neither fetched nor
  delivered - :meth:`_load_follows` only ever returns the active ones, which
  is also what keeps the AniList request budget (the per-tick followed-id
  union) from growing with a cap it would otherwise have no reason to
  respect;
* a SUBSCRIBED TITLE beyond ``max_subs_per_feed`` (:meth:`_feed_sub_archival`)
  is likewise never delivered.

MUTES ARE THE EXCEPTION, ON PURPOSE: a mute is protective (archiving one
would mean MORE posts, the opposite of every other archival rule here), so
every stored mute stays fully effective regardless of the feed's follow
count - only adding a NEW one is refused at/over the current
``max_follows_per_feed`` (see :meth:`_add_mute`). :meth:`_load_mutes` is
therefore untouched by this lot.

REACTIVATION FLOODS NOTHING. There is no per-follow or per-sub cursor
anywhere in this package - the activity poller's cursor is the single GLOBAL
``createdAt_greater`` mark above, and the airing/chapter pollers' cursors are
likewise global (or, for chapters, per-manga and shared across every guild
subscribed to it). A follow or subscription that comes back from being
archived is therefore already indistinguishable from a brand new one: the
very next tick simply resumes asking AniList for activity newer than the
cursor. That cursor never stays more than :data:`CURSOR_MAX_LAG` behind the
clock (:meth:`AniListFeed._tick` moves it even when nobody is followed or
nobody was active), and a follow never receives what happened before it was
added, so there is no stored backlog to flood regardless of how long the
resource spent archived.
"""

from __future__ import annotations

import asyncio
import logging
import time
import typing
from datetime import datetime, timezone

import discord
from discord.ext import commands, tasks

# --- Re-exports -------------------------------------------------------------
#
# feed.py is the package's public module: the poller/cursor machinery and the
# cog live here, and the interactive/render/action code moved to feed_views,
# feed_render and feed_delivery. Every symbol that used to live in this module is
# re-imported below so that every existing ``cogs.anilist.feed.<name>`` import
# path (airing.py, chapters.py and the test suite) keeps resolving to the exact
# same object (``feed.Name is feed_x.Name``). Names the cog itself uses at
# runtime carry no marker; the rest are pure re-exports flagged for the linter.
from . import feed_coalesce as afc
from . import feed_filters
from . import feed_policy as af
from .alerts_wizard import build_alerts_wizard, open_anime_alerts_wizard
from .breaker import (
    CircuitOpen,
    breaker_for,
    errors_are_target_level,
    guarded_request,
)
from .feed_delivery import (
    _ACTION_DEBOUNCE,  # noqa: F401
    _ADD_STATUS_WORDS,  # noqa: F401
    ADD_LOOKUP_QUERY,  # noqa: F401
    REPLY_MAX_LENGTH,  # noqa: F401
    SAVE_REPLY_MUTATION,  # noqa: F401
    TOGGLE_LIKE_MUTATION,  # noqa: F401
    _activity_url,  # noqa: F401
    _authed_graphql,  # noqa: F401
    _AuthError,  # noqa: F401
    _check_debounce,  # noqa: F401
    _ConfigureEntryView,  # noqa: F401
    _deny_feed_action,  # noqa: F401
    _feed_ephemeral,  # noqa: F401
    _FetchError,
    _GoneError,  # noqa: F401
    _media_title,  # noqa: F401
    _parse_retry_after,
    _RateLimited,
    _ReplyModal,  # noqa: F401
    _resolve_token,  # noqa: F401
    _run_add,  # noqa: F401
    _run_like,  # noqa: F401
    _run_reply,  # noqa: F401
    _status_word,  # noqa: F401
    _throttle_for,
)
from .feed_render import (
    _LIST_ACTION_TEMPLATES,  # noqa: F401
    ActivityCard,
    ActivityDigest,
    _bold_link,  # noqa: F401
    _card_subline,  # noqa: F401
    _colour_from_media,  # noqa: F401
    _list_action,  # noqa: F401
    _user_summary,  # noqa: F401
)
from .feed_views import (
    _TYPE_LABELS,  # noqa: F401
    ADD_TEMPLATE,  # noqa: F401
    ANILIST_BLUE,  # noqa: F401
    CARD_ACCENT,  # noqa: F401
    LIKE_TEMPLATE,  # noqa: F401
    PANEL_DISABLED,  # noqa: F401
    PANEL_ENABLED,  # noqa: F401
    REPLY_TEMPLATE,  # noqa: F401
    AddFollowModal,  # noqa: F401
    AniListFeedPanel,
    FeedAddButton,
    FeedLikeButton,
    FeedReplyButton,
    _FeedListView,
    _FeedNoticeView,
    _MuteManagerView,
    _refresh_layout,  # noqa: F401
    _SubsManagerView,
)
from .helpers import (
    API_URL,
    channel_allows_adult,
    find_channel,
    open_channel,
    resolve_guild_limits,
)
from .queries import SEARCH_QUERY, VIEWER_QUERY
from .replies import NoPingReplies
from .throttle import note_response, recorder_for
from tools import channel_access, i18n, interactions, premium, premium_upsell
from tools.db import affected_rows
from tools.http import TIMEOUT, get_session
from tools.i18n import _, ngettext
from tools.premium_archive import classify as classify_archival

log = logging.getLogger(__name__)


# Per-guild advisory-lock namespaces (two-argument pg_advisory_xact_lock, whose key
# space is separate from the one-argument form). Distinct from every other
# namespace in the bot: ANWA/ANRR (anilist), ANNC, SUGT, BDAY, PLSY, TEMP, REMI.
FEED_LOCK_NS = 0x414E4645  # 'ANFE': feeds-per-guild count guard
SUB_LOCK_NS = 0x414E5342  # 'ANSB': tracked-titles count guard

# Poller cadence. 120s stays far below the (currently degraded 30/min) rate
# limit even with several chunks per tick.
POLL_SECONDS = 120

# Activity types we ask AniList for. MESSAGE (private wall posts) is excluded
# server-side; it also has no ``user`` field, so a selection assuming user on
# every member would fail.
POLL_TYPES = ["TEXT", "ANIME_LIST", "MANGA_LIST"]

# AniList silently clamps perPage to 50, so 50 is the real page size.
PER_PAGE = 50

# Hard safety cap on pages fetched per user-chunk per tick, so a pathological
# burst cannot spiral into an unbounded fetch. When a chunk hits the cap it has
# an unfetched tail (higher ids), so the global cursor is held at that chunk's
# highest fetched id/createdAt and the remainder rides the next tick instead of
# being skipped by dedup or the createdAt filter.
MAX_PAGES_PER_CHUNK = 4

# Minimum gap between successive GraphQL requests within a tick. It paces a
# multi-chunk / multi-page burst under even the degraded 30/min budget (1 req
# per 2s) so a backlogged install cannot 429 itself mid-tick.
REQUEST_SPACING = 2.0

# Every chunk request of a tick is bounded by ONE ``createdAt_lesser`` taken
# before the first request, this many seconds in the past. The chunks are
# fetched seconds apart, so without a shared upper bound a later chunk can
# return an activity newer than one an earlier chunk missed, and the global
# marks would then skip the missed one forever. The margin absorbs clock skew
# and AniList's write lag; anything newer simply rides the next tick.
ACTIVITY_SETTLE_SECONDS = 10

# How far behind the clock the createdAt mark may stay when nothing new came in.
# Not zero: an activity AniList publishes a little late must still be fetched
# (the id mark drops what was already posted).
CURSOR_MAX_LAG = 3600

# Auto-disable a feed after this many consecutive delivery failures.
MAX_DELIVERY_FAILURES = 10

# --- Catch-up pacing --------------------------------------------------------
#
# A channel normally gets a card or three per tick and they are sent back to
# back, which is fine. After an API outage the held backlog lands in ONE tick and
# the whole thing used to hit the channel inside the same second (the 2026-08-02
# incident: AniList was down ~7h and every card arrived at once). Pacing spaces a
# BURSTING CHANNEL's cards out; every other channel keeps sending back to back
# with no added latency at all.
#
# PER CHANNEL, not per tick. The burst a reader can perceive is the one in the
# channel they are looking at, and ``plan_posts`` already caps that at
# ``MAX_FULL_POSTS_PER_TICK`` (5) rich cards - the rest of a channel's share
# collapses into ONE digest. A tick-wide threshold would instead measure FAN-OUT:
# forty guilds each getting their one new card would trip it and pay a gap
# between two cards nobody sees together. So the trigger is a channel's own card
# count, and the fleet only ever contributes to the shared BUDGET below.
#
# Budget. ``tasks.Loop`` schedules the next iteration at
# ``last_iteration + POLL_SECONDS`` and, when an iteration overruns that, starts
# the next one IMMEDIATELY (``if now > self._next_iteration: self._next_iteration
# = now``). So a tick that outlives the 120s period does not just run late - it
# collapses the poll cadence and doubles the request rate against the shared
# per-IP budget REQUEST_SPACING exists to protect. This ceiling is therefore a
# QUARTER of the period, and the tick's fetch is charged against it before
# pacing sees it (``_tick`` passes what is left of it once the fetch returns):
# fetch + pacing together can never claim more than a quarter of the period,
# whatever ``(requests - 1) * REQUEST_SPACING`` grows to, and the remaining 90s
# stays margin for the sends themselves (one Discord round trip per card, plus
# one per digest, which pacing deliberately does not model - it bounds SLEEPING,
# not the tick).
#
# It is also what bounds the cursor: ``_tick`` saves the fetch cursor after
# ``_dispatch`` returns, so a paced tick holds it for as long as it sleeps, and a
# restart inside that window re-delivers the tick's batch. That replay is not new
# (an unpaced dispatch has always had the same window, the length of its sends),
# but pacing lengthens it - hence a quarter rather than the half a wall-clock
# argument alone would allow, and hence the per-channel trigger above, which
# keeps every ordinary tick's window at exactly zero.
#
# SCALE. Ordinary traffic is never paced at any fleet size: N channels x 1-3
# cards is N x 0 gaps. Only channels at >= CATCHUP_MIN_CARDS cards pay, they are
# bounded at 4 gaps each by MAX_FULL_POSTS_PER_TICK, and the tick's TOTAL
# sleeping is capped by the budget no matter how many of them there are - past
# CATCHUP_MAX_PACED_GAPS gaps the budget simply runs out and the remaining cards
# are sent unpaced. Sleeping is thus O(1) in guild count, and the per-tick cost
# of the feature at 1000 guilds is the same 30s ceiling it is at 3.
CATCHUP_PACING_BUDGET = POLL_SECONDS / 4.0  # 30s of sleeping per tick, hard cap

# Target gap between two cards of a bursting channel.
CATCHUP_SPACING = 10.0

# A channel receiving this many rich cards in one tick is catching up. 1-3 cards
# is what an ordinary 120s tick brings a channel, and those are NEVER paced.
CATCHUP_MIN_CARDS = 4

# Floor on the compressed gap. Squeezing below it buys nothing - the sends
# themselves (a round trip each, under Discord's 5-messages-per-5s per-channel
# bucket) already space delivery about that far apart - so the gap never goes
# under it. When the budget cannot afford every gap at the floor the TAIL goes
# unpaced instead: total sleeping stays inside the budget either way, and one
# extra card can never swing the tick's wall clock by a whole minute.
CATCHUP_MIN_SPACING = 1.0

# Derived documentation/assertion handles, in GAPS (a channel of N paced cards
# contributes N - 1 gaps): how many gaps fit at the full 1-per-10s target, and
# how many can be paced at all before the budget is spent. The pacer recomputes
# both from the budget it is actually given, which is smaller on a slow tick.
CATCHUP_TARGET_GAPS = int(CATCHUP_PACING_BUDGET // CATCHUP_SPACING)  # 3
CATCHUP_MAX_PACED_GAPS = int(CATCHUP_PACING_BUDGET // CATCHUP_MIN_SPACING)  # 30

# Upper bound on dead coalescing-card rows swept per poll tick. The sweep rides
# the poll tick (no new timer) and this cap keeps it O(1)-ish: a huge backlog
# drains over several ticks instead of one unbounded DELETE.
COALESCE_PRUNE_BATCH = 500

# AniList's ``userId_in`` array filter accepts up to ~10k ids. The poller already
# chunks the followed-id union by ``PER_PAGE`` (50) per request, so no single
# request's ``userId_in`` ever approaches that cap - each chunk carries at most 50
# ids. This threshold is a pure operational signal: if the TOTAL followed union
# ever grows this large the request count (ceil(union / 50) chunks per tick) is
# worth an operator's attention long before the API filter itself is a concern.
IN_FILTER_WARN_AT = 9000


# --- GraphQL ----------------------------------------------------------------

# Batched activity fetch. Inline fragments keep the ListActivity / TextActivity
# selections apart (TextActivity has no media; MessageActivity - excluded via
# type_in - has no user). sort: ID returns ascending by id.
ACTIVITY_QUERY = """
query ($userIds: [Int], $types: [ActivityType], $createdAtGreater: Int, $createdAtLesser: Int, $page: Int, $perPage: Int) {
  Page(page: $page, perPage: $perPage) {
    activities(
      userId_in: $userIds
      type_in: $types
      createdAt_greater: $createdAtGreater
      createdAt_lesser: $createdAtLesser
      sort: ID
    ) {
      __typename
      ... on ListActivity {
        id
        type
        status
        progress
        createdAt
        siteUrl
        likeCount
        replyCount
        user { id name siteUrl avatar { large } }
        media {
          id
          title { romaji english userPreferred }
          coverImage { extraLarge large color }
          bannerImage
          format
          isAdult
          siteUrl
          episodes
          chapters
          type
        }
      }
      ... on TextActivity {
        id
        type
        text(asHtml: false)
        createdAt
        siteUrl
        likeCount
        replyCount
        user { id name siteUrl avatar { large } }
      }
    }
  }
}
"""

# Resolve a username to the AniList user for the follow command.
USER_SEARCH_QUERY = """
query ($name: String) {
  User(search: $name) {
    id
    name
    siteUrl
    avatar { large }
  }
}
"""


def _chunk(seq, size):
    """Yield successive ``size``-long slices of ``seq``."""

    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def _chunk_boundary(raw_activities):
    """Highest fetched ``(id, created_at)`` in a page-capped chunk.

    Activities come back ascending by id, so the highest id marks the end of
    what we managed to fetch for this chunk; its ``createdAt`` is the safe
    createdAt boundary (nothing at or below it in this chunk is unfetched).
    Returns ``None`` when no entry carries a usable id.
    """

    best_id = None
    best_created = 0
    for raw in raw_activities:
        if not isinstance(raw, dict):
            continue
        aid = raw.get("id")
        if aid is None:
            continue
        if best_id is None or aid > best_id:
            best_id = aid
            best_created = raw.get("createdAt") or 0
    if best_id is None:
        return None
    return best_id, best_created


def _monotonic():
    """The tick's own clock, in its own function so a test can freeze it.

    ``time.monotonic`` and never ``time.time``: the pacing budget is an ELAPSED
    time, and it must not change because the host adjusted its wall clock in the
    middle of a poll.
    """
    return time.monotonic()


class _CatchUpPacer:
    """Card spacing for the channels that are bursting, and only for those.

    Built ONCE per tick from the tick's plan and consulted right before each
    card, so the decision is a single comparison at delivery time. Two separate
    questions, deliberately kept apart:

    * WHICH channels are paced - :meth:`paces`, answered per channel from that
      channel's OWN card count against :data:`CATCHUP_MIN_CARDS`. A channel with
      1-3 cards (an ordinary tick, at any fleet size) is not paced at all: no
      sleep, and no suspension point either, so ordinary delivery is unchanged.
    * HOW LONG the gap is - one value for the whole tick, derived from the total
      number of gaps the paced channels need:
      ``max(CATCHUP_MIN_SPACING, min(CATCHUP_SPACING, budget / gaps))``. The gap
      never squeezes below the floor, because below it spacing buys nothing.

    Total sleeping is bounded by ``budget`` in every case, because the pacer also
    counts how many gaps it can AFFORD at that gap (``paced_gaps``) and stops
    sleeping once they are spent. A tick that needs more gaps than it can afford
    paces its head and sends its tail back to back - it never bursts everything
    and never overruns, and one extra card can only ever change the tick's wall
    clock by one gap rather than by the whole budget.

    ``budget`` is what :meth:`AniListFeed._tick` has left of
    :data:`CATCHUP_PACING_BUDGET` once the fetch is paid for, so a slow fetch
    shrinks pacing rather than adding to it; at zero the pacer is inert.

    The gap is a real ``asyncio.sleep`` inside the poll task, so ``cog_unload``
    (``self._poll_feeds.cancel()``) interrupts it at once: nothing on the
    delivery path catches ``asyncio.CancelledError`` (a ``BaseException``), only
    ``except Exception``.

    Deliberately NOT a deferral. Holding the tail for the next tick would mean
    clamping the cursor, and the cursor is ONE global row (``anilist_feed_state``
    id = 1) with no per-channel delivery mark: a hold applies to every guild at
    once, so one busy channel would stall the whole bot's feed. Pacing is a
    presentation concern and stays entirely inside delivery - it never touches
    the cursor, the dedup marks or the coalescing records.
    """

    __slots__ = ("gaps", "budget", "gap", "paced_gaps", "slept")

    def __init__(self, gaps, budget=CATCHUP_PACING_BUDGET):
        self.gaps = max(int(gaps), 0)
        self.budget = max(float(budget), 0.0)
        self.slept = 0.0
        self.gap = 0.0
        self.paced_gaps = 0
        if self.gaps and self.budget:
            self.gap = max(
                CATCHUP_MIN_SPACING, min(CATCHUP_SPACING, self.budget / self.gaps)
            )
            # Integer count rather than a running float remainder: the total is
            # then exactly ``paced_gaps * gap <= budget``, with no drift to argue
            # about at the last gap. The epsilon is there so an uncompressed
            # ``gap = budget / gaps`` affords all ``gaps`` of them - binary
            # floating point makes that division come out a hair over.
            self.paced_gaps = min(self.gaps, int(self.budget / self.gap + 1e-9))

    def paces(self, cards):
        """Whether a channel receiving ``cards`` rich cards this tick is paced."""

        return bool(self.gap) and cards >= CATCHUP_MIN_CARDS

    async def wait(self):
        """Space one card from the previous one in the SAME channel.

        A no-op once the tick's budget is spent, which is what lets a fleet-wide
        backlog degrade smoothly instead of falling off a cliff.
        """

        if not self.paced_gaps:
            return
        self.paced_gaps -= 1
        await asyncio.sleep(self.gap)
        self.slept += self.gap


def _normalize(raw):
    """Flatten a raw GraphQL activity into the dict the helpers/render expect.

    Returns ``None`` for anything without an id (which cannot be cursored or
    deduped). ``is_adult`` is read from the media for list activities and is
    always ``False`` for text activities.
    """

    if not isinstance(raw, dict):
        return None
    aid = raw.get("id")
    if aid is None:
        return None

    user = raw.get("user") or {}
    avatar = user.get("avatar") or {}
    base = {
        "id": aid,
        "type": raw.get("type"),
        "kind": raw.get("__typename"),
        "user_id": user.get("id"),
        "user_name": user.get("name"),
        "user_url": user.get("siteUrl"),
        "user_avatar": avatar.get("large"),
        "created_at": raw.get("createdAt") or 0,
        "site_url": raw.get("siteUrl"),
        "like_count": raw.get("likeCount"),
        "reply_count": raw.get("replyCount"),
        "is_adult": False,
    }

    if base["kind"] == "ListActivity":
        media = raw.get("media") or {}
        base["media"] = media
        base["status"] = raw.get("status")
        base["progress"] = raw.get("progress")
        base["is_adult"] = bool(media.get("isAdult"))
    elif base["kind"] == "TextActivity":
        base["text"] = raw.get("text")

    return base


class AniListFeed(NoPingReplies, commands.Cog):
    """Mirror followed AniList users' activity into per-guild feed channels."""

    def __init__(self, bot):
        self.bot = bot
        # Unix timestamp before which the poller stays quiet (429 embargo).
        self._embargo_until = 0
        # Bring the ONE shared AniList poller circuit breaker into existence at
        # boot rather than at the first request, so the LOAD line can say
        # breaker=closed from the start instead of going quiet until something
        # happens. Idempotent - airing and chapters call the same function and
        # get the same object (see cogs/anilist/breaker.py).
        breaker_for(bot)
        self._poll_feeds.start()

    async def cog_load(self):
        # Register the feed's Like / Reply DynamicItems process-wide so their
        # clicks dispatch on EVERY card, including ones posted before this start
        # (the whole point of DynamicItem - no per-message view is needed).
        try:
            self.bot.add_dynamic_items(FeedLikeButton, FeedReplyButton, FeedAddButton)
        except Exception:
            log.exception("AniList feed: failed to register the action buttons")

    def cog_unload(self):
        self._poll_feeds.cancel()
        # Drop the dynamic-item registration so a clean reload does not leave a
        # stale template behind (it is re-added by the next cog_load).
        try:
            self.bot.remove_dynamic_items(
                FeedLikeButton, FeedReplyButton, FeedAddButton
            )
        except Exception:
            log.exception("AniList feed: failed to remove the action buttons")

    # ------------------------------------------------------------------
    # GraphQL plumbing (one session per call, matching the codebase pattern)
    # ------------------------------------------------------------------
    async def _graphql(self, query, variables):
        """POST a GraphQL request to AniList.

        Returns the parsed JSON. Raises :class:`_RateLimited` on a 429 (with the
        Retry-After seconds) and :class:`_FetchError` on any other network/HTTP
        failure or a GraphQL error with no usable data.
        """

        payload = {"query": query, "variables": variables}
        headers = {"Content-Type": "application/json", "Accept": "application/json"}

        try:
            async with get_session(self.bot).post(
                API_URL, json=payload, headers=headers, timeout=TIMEOUT
            ) as r:
                note_response(recorder_for(self.bot), "feed", r.headers, r.status)
                if r.status == 429:
                    raise _RateLimited(
                        _parse_retry_after(r.headers.get("Retry-After"))
                    )
                try:
                    data = await r.json()
                except Exception:
                    data = None
                if data is None:
                    raise _FetchError("AniList HTTP %s with no JSON body" % r.status)
        except _RateLimited:
            raise
        except _FetchError:
            raise
        except Exception as exc:  # timeout / connection reset / ...
            raise _FetchError(str(exc)) from exc

        # A "not found" (e.g. unknown username) returns data with a null field
        # plus errors - that is a normal result the caller inspects. Only treat
        # errors with NO data payload as a hard fetch failure.
        if isinstance(data, dict) and data.get("errors") and not data.get("data"):
            errors = data.get("errors")
            raise _FetchError(
                "AniList GraphQL errors: " + str(errors)[:200],
                service_down=not errors_are_target_level(errors),
            )
        return data

    async def _poller_graphql(self, query, variables):
        """:meth:`_graphql` for the POLLER, under the shared circuit breaker.

        Only the poller goes through here. ``_graphql`` itself stays ungated
        because the admin follow-lookup and title-search call it too, and those
        are interactive: a person is waiting on them, they already fail one
        request at a time, and they are bounded by the interactive throttle
        instead (:mod:`cogs.anilist.throttle`). Silently refusing them for up to
        an hour would turn an AniList outage into a bot that looks broken.
        """

        return await guarded_request(
            self.bot, "feed", lambda: self._graphql(query, variables)
        )

    async def _fetch_activities(self, user_ids, last_created):
        """Fetch new activities for ``user_ids`` since ``last_created``.

        Chunks the ids by 50 and paginates each chunk while a page is full, up
        to ``MAX_PAGES_PER_CHUNK``. ``createdAt_greater`` is ``last_created - 1``
        so the boundary second is re-included (dedup then drops the already-seen
        ids client-side). Every request shares one ``createdAt_lesser`` taken
        before the first one (``ACTIVITY_SETTLE_SECONDS`` in the past), so all
        chunks see the same window and the global marks cannot jump past an
        activity an earlier chunk was fetched too soon to see; anything at or
        past that bound is dropped here too and rides the next tick. Requests
        are spaced by ``REQUEST_SPACING`` so a large, backlogged install
        cannot burst past the rate limit mid-tick. May raise
        :class:`_RateLimited` / :class:`_FetchError`, or
        :class:`~cogs.anilist.breaker.CircuitOpen` when the shared breaker
        tripped mid-tick (which is what stops the remaining chunks dead instead
        of finishing the burst against a service that just failed).

        Returns ``(activities, safe_boundary)``. ``safe_boundary`` is ``None``
        when every chunk drained within the page cap; otherwise it is the
        ``(id, created_at)`` mark the global cursor may safely advance to - the
        lowest highest-fetched id / createdAt across the chunks that hit the cap.
        Those chunks still have an unfetched tail (higher ids), so the caller
        must not advance past this boundary or the tail would be lost.
        """

        created_greater = max(0, last_created - 1)
        created_lesser = int(time.time()) - ACTIVITY_SETTLE_SECONDS
        activities = []
        safe_id = None
        safe_created = None
        first = True
        for chunk in _chunk(user_ids, PER_PAGE):
            chunk_batch = []
            capped = True
            for page in range(1, MAX_PAGES_PER_CHUNK + 1):
                if not first:
                    await asyncio.sleep(REQUEST_SPACING)
                first = False
                data = await self._poller_graphql(
                    ACTIVITY_QUERY,
                    {
                        "userIds": chunk,
                        "types": POLL_TYPES,
                        "createdAtGreater": created_greater,
                        "createdAtLesser": created_lesser,
                        "page": page,
                        "perPage": PER_PAGE,
                    },
                )
                page_data = ((data or {}).get("data") or {}).get("Page")
                if not isinstance(page_data, dict):
                    # An error, not a quiet page: the cursor must not move.
                    raise _FetchError("activities answer without a page")
                batch = page_data.get("activities") or []
                chunk_batch.extend(batch)
                if len(batch) < PER_PAGE:
                    capped = False
                    break
            chunk_batch = [
                raw
                for raw in chunk_batch
                if isinstance(raw, dict)
                and (raw.get("createdAt") or 0) < created_lesser
            ]
            activities.extend(chunk_batch)
            if capped:
                # Every page (including the last) was full: we hit the cap with
                # more waiting. Bound the global cursor at this chunk's highest
                # fetched id/createdAt so its unfetched tail rides the next tick
                # instead of being skipped by dedup or the createdAt filter.
                log.warning(
                    "AniList feed: page cap (%s) reached for a user chunk; "
                    "holding the cursor so the remainder rides the next tick",
                    MAX_PAGES_PER_CHUNK,
                )
                boundary = _chunk_boundary(chunk_batch)
                if boundary is not None:
                    bid, bcreated = boundary
                    if safe_id is None or bid < safe_id:
                        safe_id = bid
                    if safe_created is None or bcreated < safe_created:
                        safe_created = bcreated
        safe_boundary = None if safe_id is None else (safe_id, safe_created)
        return activities, safe_boundary

    # ------------------------------------------------------------------
    # Database access
    # ------------------------------------------------------------------
    def _guild_limits(self, guild_id):
        """Effective per-guild premium limits - see :func:`resolve_guild_limits`."""

        return resolve_guild_limits(self.bot, guild_id)

    async def _refuse_with_upsell(self, ctx, text, *, limit_key, benefit):
        """Send a GUILD-scoped ``/anilistfeed`` refusal's ``text``, with the
        upsell riding along - same shape as
        :meth:`cogs.music.playlists_shared.ServerPlaylistMixin._refuse_with_upsell`
        (these ``ctx.send`` calls are public too: no ``ephemeral=True`` passed
        anywhere in this command tree), duplicated rather than shared because
        the two mixins live in unrelated cogs with no common base worth adding
        for four lines of dispatch.
        """
        is_slash = premium_upsell.is_slash_context(ctx)
        upsell = await premium_upsell.for_guild_refusal(
            self.bot,
            limit_key=limit_key,
            guild_id=ctx.guild.id,
            person_id=ctx.author.id,
            is_admin=premium_upsell.invoker_is_admin(ctx.author),
            already_top_tier=premium_upsell.is_guild_already_top_tier(
                self.bot, ctx.guild.id
            ),
            benefit=benefit,
            allow_button=is_slash,
        )
        if upsell is None:
            await ctx.send(text)
            return
        if not is_slash:
            await ctx.send(text + "\n" + upsell.line)
            return
        await ctx.send(text)
        followup_kwargs = {"ephemeral": True}
        view = upsell.view()
        if view is not None:
            followup_kwargs["view"] = view
        await ctx.interaction.followup.send(upsell.line, **followup_kwargs)

    async def _load_feeds(self):
        """Every ENABLED feed, minus any ARCHIVED one (M4a-2).

        A feed is archived when its guild holds more feeds than its CURRENT
        effective ``max_feeds_per_guild`` - computed fresh every tick from
        ALL of the guild's feed rows (enabled or not, exactly like
        :meth:`_create_feed`'s own count: a disabled feed still occupies a
        slot) in creation order, oldest first. An archived feed must never
        reach :meth:`_dispatch`: it is not polled and nothing is ever
        delivered to it. One query, then an O(total feed rows) grouping in
        Python - bounded fleet-wide by
        ``tools.premium.GUILD_CEILINGS["max_feeds_per_guild"]`` per guild, so
        this stays cheap at 1000+ guilds.
        """

        rows = await self.bot.db_pool.fetch(
            "SELECT guild_id, channel_id, types, filters, fail_count, enabled, "
            "created_at FROM anilist_feeds;"
        )
        if not rows:
            return []
        by_guild = {}
        for row in rows:
            by_guild.setdefault(row["guild_id"], []).append(row)
        active = set()
        for guild_id, guild_rows in by_guild.items():
            max_feeds = self._guild_limits(guild_id).max_feeds_per_guild
            resources = [
                {"id": row["channel_id"], "created_at": row["created_at"]}
                for row in guild_rows
            ]
            archival = classify_archival(resources, max_feeds)
            active.update((guild_id, cid) for cid in archival.active_ids)
        return [
            row
            for row in rows
            if row["enabled"] and (row["guild_id"], row["channel_id"]) in active
        ]

    async def _load_follows(self):
        """Every follow of every ENABLED feed, minus any ARCHIVED one (M4a-2).

        A follow is archived when its OWN feed holds more follows than the
        guild's current effective ``max_follows_per_feed``, oldest-first
        within that feed. Classified per feed (not per guild - each feed has
        its own follow set), still a single query plus an
        O(total follow rows) grouping. Feed-LEVEL archival (the whole feed
        over its guild's feed-count cap) is handled by the caller
        (:meth:`_tick`, which already holds the feed set :meth:`_load_feeds`
        filtered and intersects it against these rows) rather than here, so
        this method keeps answering correctly when a caller/test hands it a
        fixed feed set of its own.

        Dropping an archived follow here is also what keeps the per-tick
        AniList request budget bounded as ``max_follows_per_feed`` rises for
        Yasuho+: it never reaches the followed-id union :meth:`_tick` builds,
        so it costs nothing beyond its own stored row.
        """

        rows = await self.bot.db_pool.fetch(
            "SELECT f.guild_id, f.channel_id, f.anilist_user_id, f.added_at "
            "FROM anilist_follows f "
            "JOIN anilist_feeds fe "
            "  ON fe.guild_id = f.guild_id AND fe.channel_id = f.channel_id "
            "WHERE fe.enabled = TRUE;"
        )
        if not rows:
            return rows
        by_feed = {}
        for row in rows:
            by_feed.setdefault((row["guild_id"], row["channel_id"]), []).append(row)
        kept = []
        for (guild_id, _channel_id), feed_rows in by_feed.items():
            max_follows = self._guild_limits(guild_id).max_follows_per_feed
            resources = [
                {"id": row["anilist_user_id"], "created_at": row["added_at"]}
                for row in feed_rows
            ]
            archival = classify_archival(resources, max_follows)
            kept.extend(
                row for row in feed_rows if archival.is_active(row["anilist_user_id"])
            )
        return kept

    async def _load_mutes(self):
        """Every per-channel mute of every ENABLED feed, in one query per tick.

        The mirror of :meth:`_load_follows`, and deliberately a SEPARATE query
        rather than a LEFT JOIN on it: the follow rows drive the fetch scope
        (the followed union sent to AniList) and that scope must stay
        byte-identical whatever is muted. Muted rows only ever reach
        :meth:`_dispatch`, i.e. delivery.
        """

        return await self.bot.db_pool.fetch(
            "SELECT m.guild_id, m.channel_id, m.anilist_user_id "
            "FROM anilist_feed_mutes m "
            "JOIN anilist_feeds fe "
            "  ON fe.guild_id = m.guild_id AND fe.channel_id = m.channel_id "
            "WHERE fe.enabled = TRUE;"
        )

    async def _load_state(self):
        row = await self.bot.db_pool.fetchrow(
            "SELECT last_activity_id, last_created_at "
            "FROM anilist_feed_state WHERE id = 1;"
        )
        if row is None:
            return 0, 0
        return row["last_activity_id"], row["last_created_at"]

    async def _save_state(self, last_id, last_created):
        await self.bot.db_pool.execute(
            "INSERT INTO anilist_feed_state "
            "(id, last_activity_id, last_created_at, updated_at) "
            "VALUES (1, $1, $2, now()) "
            "ON CONFLICT (id) DO UPDATE SET "
            "last_activity_id = GREATEST("
            "  anilist_feed_state.last_activity_id, EXCLUDED.last_activity_id), "
            "last_created_at = GREATEST("
            "  anilist_feed_state.last_created_at, EXCLUDED.last_created_at), "
            "updated_at = now();",
            last_id,
            last_created,
        )

    async def _record_failure(self, feed):
        """Bump a feed's fail_count and auto-disable it past the threshold."""

        try:
            row = await self.bot.db_pool.fetchrow(
                "UPDATE anilist_feeds "
                "SET fail_count = fail_count + 1, "
                "enabled = CASE WHEN fail_count + 1 >= $3 THEN FALSE ELSE enabled END "
                "WHERE guild_id = $1 AND channel_id = $2 "
                "RETURNING fail_count, enabled;",
                feed["guild_id"],
                feed["channel_id"],
                MAX_DELIVERY_FAILURES,
            )
        except Exception:
            log.exception("AniList feed: could not record a delivery failure")
            return
        if row is not None and not row["enabled"]:
            log.warning(
                "AniList feed disabled after %s failures: guild=%s channel=%s",
                row["fail_count"],
                feed["guild_id"],
                feed["channel_id"],
            )

    async def _reset_failure(self, feed):
        """Clear a feed's fail_count after a successful delivery."""

        try:
            await self.bot.db_pool.execute(
                "UPDATE anilist_feeds SET fail_count = 0 "
                "WHERE guild_id = $1 AND channel_id = $2 AND fail_count <> 0;",
                feed["guild_id"],
                feed["channel_id"],
            )
        except Exception:
            log.exception("AniList feed: could not reset fail_count")

    # ------------------------------------------------------------------
    # Poller
    # ------------------------------------------------------------------
    @tasks.loop(seconds=POLL_SECONDS)
    async def _poll_feeds(self):
        # Fully wrapped: an unexpected error must never kill the loop.
        try:
            await self._tick()
        except Exception:
            log.exception("AniList feed: poll tick failed")

    @_poll_feeds.before_loop
    async def _before_poll(self):
        await self.bot.wait_until_ready()

    @_poll_feeds.error
    async def _poll_error(self, error):
        log.exception("AniList feed: poll loop crashed; restarting", exc_info=error)
        self._poll_feeds.restart()

    async def _tick(self):
        # Wall clock spent by this tick so far, charged against the pacing
        # ceiling further down (see the budget comment before _dispatch). A
        # monotonic reading, not ``now``: it must not move if the system clock
        # does.
        tick_started = _monotonic()
        now = int(time.time())
        if now < self._embargo_until:
            return  # still under a 429 backoff
        if breaker_for(self.bot).is_open():
            # AniList is down for everybody (the shared breaker says so). Skip
            # the whole tick BEFORE the database round trips, and say nothing:
            # the opening WARNING and the LOAD line already carry the news, and
            # one line per skipped tick is what made the September outage
            # unreadable.
            return

        # Coalescing-card maintenance. Drop rows whose live card is certainly
        # dead (untouched past AGE_CAP + PRUNE_GRACE) so the table stays ~1 row
        # per active reading session. Bounded, index-served, DB-only and best
        # effort - it rides this tick (no new timer) and is NOT part of the
        # cursor/dedup machinery below, which stays byte-identical.
        await self._prune_coalesce_posts()

        feeds = await self._load_feeds()
        if not feeds:
            return await self._advance_idle_cursor(now)

        # M4a-2: _load_feeds already dropped any feed ARCHIVED over its
        # guild's max_feeds_per_guild. Intersecting _load_follows' rows
        # against this set is what keeps an archived feed's followed users
        # out of the fetch union below too (on top of _load_follows' own
        # per-follow archival) - done here, not inside _load_follows itself,
        # so that method keeps answering correctly for a caller/test that
        # hands it a fixed feed set rather than the real _load_feeds.
        active_feed_keys = {(feed["guild_id"], feed["channel_id"]) for feed in feeds}

        follow_rows = await self._load_follows()
        follows_by_channel = {}
        followed_since = {}
        followed_ids = set()
        for row in follow_rows:
            key = (row["guild_id"], row["channel_id"])
            if key not in active_feed_keys:
                continue
            follows_by_channel.setdefault(key, set()).add(row["anilist_user_id"])
            followed_since.setdefault(key, {})[row["anilist_user_id"]] = row.get(
                "added_at"
            )
            followed_ids.add(row["anilist_user_id"])
        if not followed_ids:
            # nobody followed anywhere -> no API call
            return await self._advance_idle_cursor(now)

        # Operational guard: the followed union drives the per-tick request count
        # (ceil(len / PER_PAGE) chunks) and, in the limit, AniList's ~10k userId_in
        # cap. Chunking keeps each request tiny, so this only ever warns; it never
        # drops a follow.
        if len(followed_ids) >= IN_FILTER_WARN_AT:
            log.warning(
                "AniList feed: %s followed users is approaching AniList's ~10k "
                "userId_in cap (%s chunk requests/tick); consider sharding feeds",
                len(followed_ids),
                -(-len(followed_ids) // PER_PAGE),
            )

        last_id, last_created = await self._load_state()

        # First run ever (both marks zero): anti-backfill. Anchor the createdAt
        # cursor to now and post nothing, so we never dump historical activity.
        if last_id == 0 and last_created == 0:
            await self._save_state(0, now)
            return

        try:
            raw, safe_boundary = await self._fetch_activities(
                sorted(followed_ids), last_created
            )
        except CircuitOpen:
            # The breaker tripped between the top-of-tick check and here (an
            # earlier chunk failed). Cursors are untouched, so the unfetched
            # tail rides a later tick exactly as it would after any failure.
            return
        except _RateLimited as exc:
            self._embargo_until = now + exc.retry_after
            log.warning(
                "AniList feed: rate limited, backing off for %ss", exc.retry_after
            )
            return
        except _FetchError as exc:
            # Abort cleanly; cursors are NOT advanced past unprocessed work.
            # _FetchError's own message is often empty (it wraps a bare
            # str(exc) - e.g. a timeout whose str() is "") which used to
            # render as an uninformative "fetch failed (); cursors held".
            # Fall back to the wrapped cause (network/timeout errors set one
            # via ``from exc``) so the exception's type name is always
            # visible even when both messages are empty.
            detail = exc.__cause__ or exc
            log.warning(
                "AniList feed: fetch failed (%s: %r); cursors held",
                type(detail).__name__,
                detail,
            )
            return

        normalized = [n for n in (_normalize(a) for a in raw) if n is not None]

        # Advance the high-water marks past everything we fetched (even the
        # dedup-filtered ones - they were fetched successfully).
        new_id, new_created = last_id, last_created
        for n in normalized:
            if n["id"] > new_id:
                new_id = n["id"]
            if n["created_at"] > new_created:
                new_created = n["created_at"]

        # A page-capped chunk has an unfetched tail (higher ids). Never let a
        # different chunk's fresher max drag the global marks past that chunk's
        # safe boundary, or its tail is skipped forever by dedup / the createdAt
        # filter. Everything above the boundary is held for the next tick.
        if safe_boundary is not None:
            safe_id, safe_created = safe_boundary
            new_id = max(last_id, min(new_id, safe_id))
            new_created = max(last_created, min(new_created, safe_created))
        else:
            # Everything up to now was fetched: do not stay on an old activity.
            new_created = max(new_created, now - CURSOR_MAX_LAG)

        # Real dedup: only ids strictly beyond the id mark are actually new, and
        # nothing beyond the safe boundary (>= new_id here) is delivered yet.
        fresh = [n for n in normalized if last_id < n["id"] <= new_id]
        if fresh:
            # Per-channel mutes are loaded HERE, one query, and nowhere else:
            # every cursor decision above (the high-water marks, the safe
            # boundary clamp, the dedup window) is already made and cannot see
            # them. A mute therefore only ever removes a card from ONE channel;
            # it can never make an activity skip the global cursor, nor hide it
            # from another feed following the same user.
            mute_rows = await self._load_mutes()
            mutes_by_channel = {}
            for row in mute_rows:
                key = (row["guild_id"], row["channel_id"])
                mutes_by_channel.setdefault(key, set()).add(row["anilist_user_id"])

            # Whatever is left of the pacing ceiling once the fetch is paid for.
            # The fetch spaces its requests by REQUEST_SPACING and grows with the
            # followed union, so charging it here is what keeps pacing from ever
            # being the thing that pushes a tick past POLL_SECONDS: a fetch that
            # already ate the ceiling leaves a budget of 0 and an inert pacer.
            budget = max(
                0.0, CATCHUP_PACING_BUDGET - (_monotonic() - tick_started)
            )
            await self._dispatch(
                feeds,
                follows_by_channel,
                fresh,
                mutes_by_channel=mutes_by_channel,
                followed_since=followed_since,
                pacing_budget=budget,
            )

        if new_id != last_id or new_created != last_created:
            await self._save_state(new_id, new_created)

    async def _advance_idle_cursor(self, now):
        """Keep the createdAt mark near the clock while nobody is followed, so the
        first follow after a quiet period does not post the whole gap."""

        last_id, last_created = await self._load_state()
        if last_created < now - CURSOR_MAX_LAG:
            await self._save_state(last_id, now)

    async def _dispatch(
        self, feeds, follows_by_channel, activities, *,
        mutes_by_channel=None,
        followed_since=None,
        pacing_budget=CATCHUP_PACING_BUDGET,
    ):
        """Route ``activities`` to the feeds and deliver each channel's share.

        ``mutes_by_channel`` maps ``(guild_id, channel_id)`` to the set of
        followed AniList user ids that THIS feed does not want delivered. It is
        threaded into each feed dict and applied by ``route_activities``, i.e.
        at delivery only: the feed still counts as following those users, so the
        fetch scope and the global cursor are untouched by a mute.

        ``followed_since`` maps the same key to ``{user id: added_at}``: nothing a
        user did before this feed followed them is delivered.

        ``pacing_budget`` is the seconds of catch-up spacing this tick may still
        afford (:data:`CATCHUP_PACING_BUDGET` minus what the tick has already
        spent). It bounds SLEEPING only - every send, digests included, is paid
        for out of the rest of the poll period.
        """

        mutes_by_channel = mutes_by_channel or {}
        followed_since = followed_since or {}
        feed_dicts = []
        feed_by_channel = {}
        has_adult = any(a.get("is_adult") for a in activities)
        for feed in feeds:
            key = (feed["guild_id"], feed["channel_id"])
            ids = follows_by_channel.get(key)
            if not ids:
                continue
            feed_by_channel[feed["channel_id"]] = feed
            feed_dicts.append(
                {
                    "channel_id": feed["channel_id"],
                    "types": set(feed["types"] or ()),
                    # Yasuho+ only; a lapsed guild's stored filters are ignored.
                    "filters": (
                        set(feed.get("filters") or ())
                        if self._guild_limits(feed["guild_id"]).anilist_feed_filters
                        else ()
                    ),
                    "followed_ids": ids,
                    "followed_since": followed_since.get(key),
                    "muted_ids": mutes_by_channel.get(key) or (),
                    "allow_adult": has_adult
                    and await self._allow_adult(feed["channel_id"]),
                }
            )

        routed = af.route_activities(activities, feed_dicts)

        # What each channel will actually send as rich cards: its routed share
        # capped by plan_posts' per-channel MAX_FULL (the remainder collapses
        # into ONE digest, which is never paced). Every key of ``routed`` comes
        # from ``feed_dicts``, so no membership guard is needed here.
        cards_by_channel = {
            channel_id: min(len(items), af.MAX_FULL_POSTS_PER_TICK)
            for channel_id, items in routed.items()
        }

        # Only the channels that are themselves bursting are paced, and each of
        # them needs cards - 1 gaps. Summing across them is what shares the one
        # budget out; a tick where nobody is bursting sums to 0 and the pacer is
        # inert, however many channels it fanned out to.
        planned_gaps = sum(
            cards - 1
            for cards in cards_by_channel.values()
            if cards >= CATCHUP_MIN_CARDS
        )
        pacer = _CatchUpPacer(planned_gaps, budget=pacing_budget)
        if pacer.gap:
            log.info(
                "AniList feed: catch-up tick, spacing %s of %s gap(s) by %.2fs "
                "(<= %.1fs of pacing)",
                pacer.paced_gaps,
                planned_gaps,
                pacer.gap,
                pacer.budget,
            )

        for channel_id, items in routed.items():
            feed = feed_by_channel.get(channel_id)
            if feed is None:
                continue
            await self._deliver_channel(feed, channel_id, items, pacer=pacer)

    async def _allow_adult(self, channel_id):
        """Whether the destination channel/thread allows adult activities.

        Resolves the id, then defers to :func:`helpers.channel_allows_adult` -
        the same resolver the lookup surface uses, so "is this channel allowed
        adult content?" has one answer in this package. Threads delegate
        ``is_nsfw()`` to their parent; an unresolvable channel defaults to False
        (and is handled as a delivery failure at send time).
        """

        return channel_allows_adult(await find_channel(self.bot, channel_id))

    async def _deliver_channel(self, feed, channel_id, items, *, pacer=None):
        """Post one channel's activities, tracking delivery success/failure.

        ``pacer`` is the tick-scoped :class:`_CatchUpPacer`. THIS channel is
        paced only if its own card count says it is bursting - a channel with an
        ordinary one to three cards sends them back to back even when some other
        channel in the same tick is catching up, and the gap never straddles the
        boundary between two channels (nobody reads both at once). The digest,
        being one summary message, is never paced. Omitting the pacer (the
        default) delivers at full speed, which is what every non-poller caller
        wants.
        """

        channel = await open_channel(self.bot, channel_id, feed["guild_id"])
        if channel is None:
            await self._record_failure(feed)
            return

        # Resolve the destination guild's language once per channel and render
        # every card/digest inside it: the LayoutViews call _() at construction
        # time, so both the build and send must run under the locale context. A
        # Thread exposes .guild too; an unresolvable guild falls back to default.
        loc = await i18n.resolve_guild_locale(
            self.bot, getattr(channel, "guild", None)
        )
        try:
            with i18n.locale(loc):
                full, digest = af.plan_posts(items)
                paced = pacer is not None and pacer.paces(len(full))
                for index, activity in enumerate(full):
                    if paced and index:
                        await pacer.wait()
                    await self._deliver_card(feed["guild_id"], channel, activity)
                if digest:
                    # The digest (the busy-tick remainder) is never coalesced: it
                    # is a fresh, presentational summary and holds no record.
                    await channel.send(
                        allowed_mentions=discord.AllowedMentions.none(),
                        **self._render_digest(digest),
                    )
        except (discord.Forbidden, discord.NotFound):
            log.warning(
                "AniList feed: delivery to channel %s failed (forbidden/gone)",
                channel_id,
            )
            await self._record_failure(feed)
        except discord.HTTPException:
            # Count it: the cursor advances regardless of delivery, so a
            # sustained Discord outage would otherwise silently drop every batch.
            # Letting repeated HTTP failures accrue eventually auto-disables the
            # feed; a lone blip is cleared by the next success via _reset_failure.
            log.exception(
                "AniList feed: HTTP error delivering to channel %s", channel_id
            )
            await self._record_failure(feed)
        except Exception:
            log.exception(
                "AniList feed: unexpected delivery error for channel %s", channel_id
            )
        else:
            if feed["fail_count"]:
                await self._reset_failure(feed)

    # ------------------------------------------------------------------
    # Coalescing delivery. A reader who saves ch.50 then ch.54 on the same
    # manga emits two AniList activities where the second supersedes the first;
    # rather than post two cards we fold consecutive same-status progress
    # increments into ONE card, EDITED in place (a Discord edit is silent = zero
    # notification), within a session window. The pure decision lives in
    # cogs.anilist.feed_coalesce; here is the thin I/O shell around it. Each
    # channel keeps its OWN record + message id, so fan-out edits independently.
    # ------------------------------------------------------------------
    async def _deliver_card(self, guild_id, channel, activity):
        """Deliver one full activity, coalescing consecutive list-progress saves.

        A coalescible list-progress activity folds into the live card for its
        ``(channel, user, media)`` slot when
        :func:`~cogs.anilist.feed_coalesce.decide_delivery` says EDIT - a silent
        in-place edit whose freshly rebuilt :class:`ActivityCard` carries the
        LATEST activity id (so the Like/Reply/Add buttons act on it) - otherwise
        a fresh card is posted and (re)recorded. Text posts, progress-less list
        activities and any activity missing a user/media key never coalesce: they
        post fresh and hold no record. A 404 on the edit (the card was deleted in
        THIS channel) falls back to a fresh post here only, overwriting the stale
        record; other channels' rows are untouched.
        """

        user_id = activity.get("user_id")
        media_id = (activity.get("media") or {}).get("id")

        # Only a list-progress activity with a full (user, media) key can key a
        # record; everything else posts fresh and is never tracked.
        if not afc.is_coalescible(activity) or user_id is None or media_id is None:
            await channel.send(
                allowed_mentions=discord.AllowedMentions.none(),
                **self._render_activity(activity),
            )
            return

        record = await self._load_coalesce_record(channel.id, user_id, media_id)
        decision = afc.decide_delivery(
            activity, record, datetime.now(timezone.utc)
        )

        if decision.action == afc.EDIT:
            try:
                await channel.get_partial_message(decision.message_id).edit(
                    allowed_mentions=discord.AllowedMentions.none(),
                    **self._render_activity(activity),
                )
            except discord.NotFound:
                # The live card was deleted in THIS channel: fall through to a
                # fresh post + record overwrite. Other channels stay untouched.
                log.info(
                    "AniList feed: coalescing card %s gone in channel %s; "
                    "reposting",
                    decision.message_id,
                    channel.id,
                )
            else:
                await self._touch_coalesce_record(
                    channel.id, user_id, media_id, activity
                )
                return

        message = await channel.send(
            allowed_mentions=discord.AllowedMentions.none(),
            **self._render_activity(activity),
        )
        await self._record_coalesce_post(
            guild_id, channel.id, user_id, media_id, message.id, activity
        )

    async def _load_coalesce_record(self, channel_id, user_id, media_id):
        """Load the live coalescing record for a slot, or ``None``.

        Reads straight from ``anilist_feed_posts`` (never an in-memory cache), so
        an edit resumes across a restart: the message id lives in the table.
        """

        row = await self.bot.db_pool.fetchrow(
            "SELECT message_id, status, last_progress, created_at, updated_at "
            "FROM anilist_feed_posts "
            "WHERE channel_id = $1 AND user_id = $2 AND media_id = $3;",
            channel_id,
            user_id,
            media_id,
        )
        if row is None:
            return None
        return afc.CoalesceRecord(
            message_id=row["message_id"],
            status=row["status"],
            last_progress=row["last_progress"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def _record_coalesce_post(
        self, guild_id, channel_id, user_id, media_id, message_id, activity
    ):
        """Upsert the coalescing row for a freshly posted card (both clocks reset).

        A new card starts a new session, so BOTH ``created_at`` (the AGE_CAP
        clock) and ``updated_at`` (the SESSION_GAP clock) are set to now, even
        when this overwrites a stale row for the same slot.
        """

        await self.bot.db_pool.execute(
            "INSERT INTO anilist_feed_posts "
            "(guild_id, channel_id, user_id, media_id, message_id, activity_id, "
            " last_progress, status, created_at, updated_at) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, now(), now()) "
            "ON CONFLICT (channel_id, user_id, media_id) DO UPDATE SET "
            "guild_id = EXCLUDED.guild_id, "
            "message_id = EXCLUDED.message_id, "
            "activity_id = EXCLUDED.activity_id, "
            "last_progress = EXCLUDED.last_progress, "
            "status = EXCLUDED.status, "
            "created_at = now(), "
            "updated_at = now();",
            guild_id,
            channel_id,
            user_id,
            media_id,
            message_id,
            activity.get("id"),
            activity.get("progress"),
            activity.get("status"),
        )

    async def _touch_coalesce_record(self, channel_id, user_id, media_id, activity):
        """Advance the coalescing row after a silent in-place edit.

        The card keeps its message and its first-post time (the AGE_CAP clock),
        so only ``activity_id`` / ``last_progress`` / ``status`` and the
        SESSION_GAP clock (``updated_at``) move forward.
        """

        await self.bot.db_pool.execute(
            "UPDATE anilist_feed_posts SET "
            "activity_id = $4, last_progress = $5, status = $6, updated_at = now() "
            "WHERE channel_id = $1 AND user_id = $2 AND media_id = $3;",
            channel_id,
            user_id,
            media_id,
            activity.get("id"),
            activity.get("progress"),
            activity.get("status"),
        )

    async def _prune_coalesce_posts(self):
        """Delete coalescing rows whose card is certainly dead (bounded sweep).

        A row is dead once its last edit (``updated_at``) is older than
        ``AGE_CAP + PRUNE_GRACE``: the session has lapsed (the card can no longer
        be edited) and an active card is touched at least every ``SESSION_GAP``.
        Rides the ``anilist_feed_posts_prune_idx`` and caps each sweep at
        :data:`COALESCE_PRUNE_BATCH` rows. Best-effort: a failure here must never
        disturb the poll.
        """

        dead_after = afc.AGE_CAP + afc.PRUNE_GRACE
        try:
            await self.bot.db_pool.execute(
                "DELETE FROM anilist_feed_posts WHERE ctid IN ("
                "  SELECT ctid FROM anilist_feed_posts "
                "  WHERE updated_at < now() - ($1 * interval '1 second') "
                "  ORDER BY updated_at LIMIT $2"
                ");",
                dead_after,
                COALESCE_PRUNE_BATCH,
            )
        except Exception:
            log.exception("AniList feed: coalescing-card prune failed")

    # ------------------------------------------------------------------
    # Rendering - the send-kwargs boundary. Both return a Components V2
    # LayoutView (ActivityCard / ActivityDigest); the layout craft lives in
    # those classes above, keeping this method boundary a one-liner.
    # ------------------------------------------------------------------
    def _render_activity(self, activity):
        """Render one activity into send kwargs (``dict(view=...)``)."""

        return {"view": ActivityCard(activity)}

    def _render_digest(self, items):
        """Render the coalesced remainder into send kwargs (``dict(view=...)``)."""

        return {"view": ActivityDigest(items)}

    # ------------------------------------------------------------------
    # Management commands
    # ------------------------------------------------------------------
    async def _feeds_for_guild(self, guild_id):
        return await self.bot.db_pool.fetch(
            "SELECT channel_id, types, self_add, enabled, fail_count, created_at "
            "FROM anilist_feeds WHERE guild_id = $1 ORDER BY created_at;",
            guild_id,
        )

    async def _feed_archival(self, guild_id, feeds=None, max_feeds=None):
        """Classify every feed of ``guild_id`` against its CURRENT effective
        ``max_feeds_per_guild`` (M4a-2). ``feeds`` lets a caller that already
        ran :meth:`_feeds_for_guild` hand those same rows back in rather than
        pay a second query; ``max_feeds`` likewise reuses an already-resolved
        limit. Feeds are keyed by ``channel_id`` (unique within a guild).
        """

        if feeds is None:
            feeds = await self._feeds_for_guild(guild_id)
        if max_feeds is None:
            max_feeds = self._guild_limits(guild_id).max_feeds_per_guild
        resources = [
            {"id": feed["channel_id"], "created_at": feed["created_at"]}
            for feed in feeds
        ]
        return classify_archival(resources, max_feeds)

    async def _refuse_if_feed_archived(
        self, guild_id, channel_id, *, person_id=None, is_admin=True
    ):
        """The standard refusal message when ``channel_id``'s feed is itself
        ARCHIVED over its guild's effective ``max_feeds_per_guild`` (M4a-2),
        else ``None``.

        ``person_id=None`` (the default) preserves the pre-M5 behaviour
        exactly - no upsell, just the plain text - for any caller (direct or
        through a test) that has no acting person to attribute a 7-day claim
        to. Every REAL Discord-facing caller below passes its own
        ``person_id``; ``is_admin`` defaults to True because every one of
        them except ``/anilistfeed me``'s own direct call is manage_guild-
        gated (the panel can only be opened by an admin; every other edit
        helper this refusal guards is itself behind
        ``@commands.has_permissions(manage_guild=True)`` or reached only from
        that same admin panel) - ``/anilistfeed me`` computes its own
        ``is_admin`` instead of relying on this default.

        AN ARCHIVED FEED IS NON-MODIFIABLE (the plan's own rule - see this
        module's docstring): this is the ONE check every entry point that adds
        to or reconfigures a feed calls FIRST - follows (:meth:`_add_follow`,
        and ``/anilistfeed me`` joining), mutes (:meth:`_add_mute`), tracked
        titles (:meth:`_add_channel_sub`), its activity types
        (:meth:`_set_types`), its self-add flag (:meth:`_toggle_self_add`),
        its enabled/disabled state (:meth:`_set_enabled`, EITHER direction -
        toggling it now would leave a change waiting to take effect the
        moment the cap rises again) and moving it to another channel
        (:meth:`_move_feed`). REMOVAL is never
        gated by this - unfollow/unmute/untrack and deleting the feed itself
        all keep working on an archived feed, exactly as the plan promises
        ("suppression toujours permise"); none of those callers call this
        helper.

        One extra read per call: :meth:`_feed_archival`'s own
        :meth:`_feeds_for_guild` query, bounded by
        ``tools.premium.GUILD_CEILINGS["max_feeds_per_guild"]`` (12) rows per
        guild and served by the ``anilist_feeds`` primary key's ``guild_id``
        prefix. Cheap, and only ever paid by an admin-triggered interactive
        mutation - never by the poller's hot path, which has its own
        archival pass already (:meth:`_load_feeds`).
        """

        archival = await self._feed_archival(guild_id)
        if archival.is_active(channel_id):
            return None
        text = _(
            "This feed is archived - this server is over its current feed "
            "limit. It can be deleted, but not edited. See /premium for "
            "options."
        )
        if person_id is None:
            return text
        # Text-only: this is a shared helper returning a plain string to
        # callers at several different depths, several of which (the panel's
        # select/button callbacks) have no easy way to thread a view back
        # through. "anilist_feeds" is the cap that caused the archival in the
        # first place.
        upsell = await premium_upsell.for_guild_refusal(
            self.bot,
            limit_key="anilist_feeds",
            guild_id=guild_id,
            person_id=person_id,
            is_admin=is_admin,
            already_top_tier=premium_upsell.is_guild_already_top_tier(
                self.bot, guild_id
            ),
            benefit=str(premium.GUILD_PREMIUM.max_feeds_per_guild),
            allow_button=False,
        )
        if upsell is not None:
            text = text + "\n" + upsell.line
        return text

    async def _follows_for_feed(self, guild_id, channel_id):
        return await self.bot.db_pool.fetch(
            "SELECT anilist_user_id, anilist_username, added_at FROM anilist_follows "
            "WHERE guild_id = $1 AND channel_id = $2 ORDER BY anilist_username;",
            guild_id,
            channel_id,
        )

    async def _feed_follow_archival(
        self, guild_id, channel_id, follows=None, max_follows=None
    ):
        """Classify a feed's follows against the guild's CURRENT effective
        ``max_follows_per_feed`` (M4a-2). Mirrors :meth:`_feed_archival`:
        ``follows``/``max_follows`` let a caller reuse what it already
        fetched/resolved. Follows are keyed by ``anilist_user_id``.
        """

        if follows is None:
            follows = await self._follows_for_feed(guild_id, channel_id)
        if max_follows is None:
            max_follows = self._guild_limits(guild_id).max_follows_per_feed
        resources = [
            {"id": follow["anilist_user_id"], "created_at": follow["added_at"]}
            for follow in follows
        ]
        return classify_archival(resources, max_follows)

    async def _create_feed(self, guild_id, channel_id, person_id=None):
        """Create a feed on ``channel_id``. Returns an error string, else None.

        The existence check, the cap count and the insert run in ONE transaction
        behind a per-guild advisory lock: READ COMMITTED alone lets concurrent
        creations all pass the count and overshoot ``max_feeds_per_guild``.
        """

        # The EFFECTIVE cap (M4a-2): the free value unless this guild has
        # Yasuho+ - tools.premium.GuildLimits.max_feeds_per_guild.
        max_feeds = self._guild_limits(guild_id).max_feeds_per_guild
        async with self.bot.db_pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock($1, $2)",
                    FEED_LOCK_NS,
                    guild_id % 2147483647,
                )
                exists = await conn.fetchval(
                    "SELECT 1 FROM anilist_feeds "
                    "WHERE guild_id = $1 AND channel_id = $2;",
                    guild_id,
                    channel_id,
                )
                if exists:
                    return _("{channel} is already an AniList feed.").format(
                        channel=f"<#{channel_id}>"
                    )
                count = await conn.fetchval(
                    "SELECT COUNT(*) FROM anilist_feeds WHERE guild_id = $1;",
                    guild_id,
                )
                if count < max_feeds:
                    await conn.execute(
                        "INSERT INTO anilist_feeds (guild_id, channel_id) "
                        "VALUES ($1, $2);",
                        guild_id,
                        channel_id,
                    )
                    return None
        # Over the cap. The upsell claim is its own write, so it happens after
        # the transaction (and its lock) is released.
        text = _(
            "This server already has the maximum of {max} feeds. Delete "
            "one first."
        ).format(max=max_feeds)
        if person_id is not None:
            # The panel's only caller (feed_views.py's creation/move
            # ChannelSelect) is admin-only (the panel requires manage_guild to
            # open) - same "anilist_feeds" key `/anilistfeed set` already
            # wires. Text-only: interactions.reply (the panel's reply surface)
            # has no view= support.
            upsell = await premium_upsell.for_guild_refusal(
                self.bot,
                limit_key="anilist_feeds",
                guild_id=guild_id,
                person_id=person_id,
                is_admin=True,
                already_top_tier=premium_upsell.is_guild_already_top_tier(
                    self.bot, guild_id
                ),
                benefit=str(premium.GUILD_PREMIUM.max_feeds_per_guild),
                allow_button=False,
            )
            if upsell is not None:
                text = text + "\n" + upsell.line
        return text

    async def _move_feed(self, guild_id, old_channel_id, new_channel_id, person_id=None):
        """Move a feed (and its follows) to a new channel, in one transaction.

        ``channel_id`` is part of the primary key on every table, so a move is
        implemented as insert+delete of the feed row plus an UPDATE of the
        ``channel_id`` on each of its child tables (follows, title subs AND
        mutes) - all inside a single transaction so a failure partway through can
        never leave the feed split across two channels.

        ORDER IS LOAD-BEARING, twice over. The new feed row is inserted FIRST:
        the children carry ``(guild_id, channel_id)`` foreign keys to
        anilist_feeds and those are enforced on every UPDATE (the migration adds
        them NOT VALID, which only skips the initial scan), so moving a child to
        a channel with no feed row yet is a ForeignKeyViolationError. The old
        feed row is deleted LAST, and only once every child has been moved off
        it: those keys are ON DELETE CASCADE, so a child still pointing at the
        old channel would be destroyed instead of moved - which is exactly how a
        mute would have been silently dropped, un-hiding someone who never asked
        to be un-hidden.

        The row keeps its Yasuho+ filters and its ``created_at``: the oldest feeds
        are the ones that survive a premium lapse (classify_archival), so a moved
        feed must not become the newest. The source row is locked, so a dashboard
        write to it waits instead of landing on a row about to be deleted.

        Returns an error string, else None.
        """

        if old_channel_id == new_channel_id:
            return None
        # M4a-2: moving IS modifying the feed - an archived one (over the
        # guild's current max_feeds_per_guild) stays put until it is deleted
        # or the cap rises again. Checked before the "already a feed"
        # lookup below, cheapest-first.
        archived_error = await self._refuse_if_feed_archived(
            guild_id, old_channel_id, person_id=person_id
        )
        if archived_error:
            return archived_error
        exists = await self.bot.db_pool.fetchval(
            "SELECT 1 FROM anilist_feeds WHERE guild_id = $1 AND channel_id = $2;",
            guild_id,
            new_channel_id,
        )
        if exists:
            return _("{channel} is already an AniList feed.").format(
                channel=f"<#{new_channel_id}>"
            )
        async with self.bot.db_pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "SELECT types, self_add, enabled, fail_count, filters, created_at "
                    "FROM anilist_feeds WHERE guild_id = $1 AND channel_id = $2 "
                    "FOR UPDATE;",
                    guild_id,
                    old_channel_id,
                )
                if row is None:
                    return _("That feed no longer exists.")
                await conn.execute(
                    "INSERT INTO anilist_feeds "
                    "(guild_id, channel_id, types, self_add, enabled, fail_count, "
                    " filters, created_at) "
                    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8);",
                    guild_id,
                    new_channel_id,
                    row["types"],
                    row["self_add"],
                    row["enabled"],
                    row["fail_count"],
                    row["filters"],
                    row["created_at"],
                )
                await conn.execute(
                    "UPDATE anilist_follows SET channel_id = $3 "
                    "WHERE guild_id = $1 AND channel_id = $2;",
                    guild_id,
                    old_channel_id,
                    new_channel_id,
                )
                await conn.execute(
                    "UPDATE anilist_channel_subs SET channel_id = $3 "
                    "WHERE guild_id = $1 AND channel_id = $2;",
                    guild_id,
                    old_channel_id,
                    new_channel_id,
                )
                # Mutes move with the feed too: leaving them behind would let the
                # ON DELETE CASCADE below erase them, and a member who muted
                # someone here would start being posted at again after a move.
                await conn.execute(
                    "UPDATE anilist_feed_mutes SET channel_id = $3 "
                    "WHERE guild_id = $1 AND channel_id = $2;",
                    guild_id,
                    old_channel_id,
                    new_channel_id,
                )
                await conn.execute(
                    "DELETE FROM anilist_feeds WHERE guild_id = $1 AND channel_id = $2;",
                    guild_id,
                    old_channel_id,
                )
        return None

    async def _set_types(self, guild_id, channel_id, types, person_id=None):
        """Set a feed's activity types. Returns an error string when the
        feed is ARCHIVED (M4a-2 - see :meth:`_refuse_if_feed_archived`), else
        ``None`` after the update."""

        error = await self._refuse_if_feed_archived(
            guild_id, channel_id, person_id=person_id
        )
        if error:
            return error
        ordered = sorted(types, key=af.ALLOWED_TYPES.index)
        await self.bot.db_pool.execute(
            "UPDATE anilist_feeds SET types = $3::text[] "
            "WHERE guild_id = $1 AND channel_id = $2;",
            guild_id,
            channel_id,
            ordered,
        )
        return None

    async def _toggle_self_add(self, guild_id, channel_id, person_id=None):
        """Flip a feed's self-add flag. Returns an error string when the
        feed is ARCHIVED (M4a-2 - see :meth:`_refuse_if_feed_archived`), else
        ``None`` after the update."""

        error = await self._refuse_if_feed_archived(
            guild_id, channel_id, person_id=person_id
        )
        if error:
            return error
        await self.bot.db_pool.execute(
            "UPDATE anilist_feeds SET self_add = NOT self_add "
            "WHERE guild_id = $1 AND channel_id = $2;",
            guild_id,
            channel_id,
        )
        return None

    # ------------------------------------------------------------------
    # Tracked-releases subscriptions (the per-feed explicit-title circuit)
    # ------------------------------------------------------------------
    async def _channel_subs_for_feed(self, guild_id, channel_id):
        """Every tracked-release subscription of a feed, ordered for the panel."""

        return await self.bot.db_pool.fetch(
            "SELECT media_id, media_type, title, created_at "
            "FROM anilist_channel_subs "
            "WHERE guild_id = $1 AND channel_id = $2 "
            "ORDER BY media_type, lower(title), media_id;",
            guild_id,
            channel_id,
        )

    async def _feed_sub_archival(self, guild_id, channel_id, subs=None, max_subs=None):
        """Classify a feed's tracked-release subscriptions against the guild's
        CURRENT effective ``max_subs_per_feed`` (M4a-2). Mirrors
        :meth:`_feed_archival`/:meth:`_feed_follow_archival`: ``subs``/
        ``max_subs`` let a caller reuse what it already fetched/resolved.
        Subscriptions are keyed by ``media_id``.
        """

        if subs is None:
            subs = await self._channel_subs_for_feed(guild_id, channel_id)
        if max_subs is None:
            max_subs = self._guild_limits(guild_id).max_subs_per_feed
        resources = [
            {"id": sub["media_id"], "created_at": sub["created_at"]} for sub in subs
        ]
        return classify_archival(resources, max_subs)

    async def _channel_sub_count(self, guild_id, channel_id):
        return await self.bot.db_pool.fetchval(
            "SELECT COUNT(*) FROM anilist_channel_subs "
            "WHERE guild_id = $1 AND channel_id = $2;",
            guild_id,
            channel_id,
        )

    async def _add_channel_sub(
        self, guild_id, channel_id, media_id, media_type, title, added_by
    ):
        """Insert/refresh a subscription, enforcing the per-feed cap.

        Returns an error string when the media type is unusable, no usable
        display title survived (romaji/english both empty, which would store a
        silent no-op), or the feed is already at the guild's CURRENT effective
        ``max_subs_per_feed`` (M4a-2 - the FREE value is
        :data:`af.MAX_SUBS_PER_FEED`) with this title not yet tracked; else
        ``None`` after the upsert (which refreshes the cached title). Never
        touches a token.
        """

        if (
            media_id is None
            or media_type not in ("ANIME", "MANGA")
            or not (title and title.strip())
        ):
            # A subscription with no usable display title is unrecoverable: a
            # MANGA can never be MangaDex-mapped (the search is seeded from this
            # title), and the panel has nothing to render. Reject it rather than
            # store a silent no-op the admin was told is tracked.
            return _("I couldn't read that title - try searching again.")
        # M4a-2: a title cannot be tracked on an ARCHIVED feed (checked after
        # the input validation above, so a bad title/type is still reported
        # as such rather than masked by the archived message).
        archived_error = await self._refuse_if_feed_archived(
            guild_id, channel_id, person_id=added_by
        )
        if archived_error:
            return archived_error
        max_subs = self._guild_limits(guild_id).max_subs_per_feed
        # Count guard and upsert in ONE transaction behind a per-guild advisory
        # lock (READ COMMITTED alone lets concurrent adds all pass the count and
        # overshoot ``max_subs_per_feed``).
        async with self.bot.db_pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock($1, $2)",
                    SUB_LOCK_NS,
                    guild_id % 2147483647,
                )
                already = await conn.fetchval(
                    "SELECT 1 FROM anilist_channel_subs "
                    "WHERE guild_id = $1 AND channel_id = $2 AND media_id = $3;",
                    guild_id,
                    channel_id,
                    media_id,
                )
                count = await conn.fetchval(
                    "SELECT COUNT(*) FROM anilist_channel_subs "
                    "WHERE guild_id = $1 AND channel_id = $2;",
                    guild_id,
                    channel_id,
                )
                full = af.sub_cap_exceeded(count, bool(already), max_subs)
                if not full:
                    await conn.execute(
                        "INSERT INTO anilist_channel_subs "
                        "(guild_id, channel_id, media_id, media_type, title, added_by) "
                        "VALUES ($1, $2, $3, $4, $5, $6) "
                        "ON CONFLICT (guild_id, channel_id, media_id) DO UPDATE SET "
                        "media_type = EXCLUDED.media_type, title = EXCLUDED.title;",
                        guild_id,
                        channel_id,
                        media_id,
                        media_type,
                        title,
                        added_by,
                    )
                    return None
        text = _(
            "This feed already tracks the maximum of {max} titles. Remove "
            "one first."
        ).format(max=max_subs)
        # Reached only from the subs panel (an interaction), never a bare
        # ctx - no button here (the panel renders the error as plain text
        # in a Container, with no ActionRow wired for one at this call
        # depth), text-only upsell still respects the 7-day throttle.
        get_guild = getattr(self.bot, "get_guild", None)
        guild = get_guild(guild_id) if get_guild is not None else None
        member = guild.get_member(added_by) if guild is not None else None
        is_admin = premium_upsell.invoker_is_admin(member) if member else False
        upsell = await premium_upsell.for_guild_refusal(
            self.bot,
            limit_key="anilist_subs",
            guild_id=guild_id,
            person_id=added_by,
            is_admin=is_admin,
            already_top_tier=premium_upsell.is_guild_already_top_tier(
                self.bot, guild_id
            ),
            benefit=str(max_subs),
            allow_button=False,
        )
        if upsell is not None:
            text = text + "\n" + upsell.line
        return text

    async def _remove_channel_sub(self, guild_id, channel_id, media_id):
        await self.bot.db_pool.execute(
            "DELETE FROM anilist_channel_subs "
            "WHERE guild_id = $1 AND channel_id = $2 AND media_id = $3;",
            guild_id,
            channel_id,
            media_id,
        )

    async def _search_channel_candidates(self, query):
        """Cross-type AniList search (UNAUTHENTICATED) for subscribable titles.

        Reuses the shared ``SEARCH_QUERY`` the update flow uses, so a candidate
        carries the ``type`` (ANIME/MANGA) the subscription needs. Returns the raw
        media dicts, or ``[]`` on an empty query or any AniList failure (the caller
        treats both as "no match"). No token is ever used.
        """

        query = (query or "").strip()
        if not query:
            return []
        # This is an admin-triggered INTERACTIVE search, not a poller call, so it
        # shares the interactive ceiling with the buttons/lookups (allow_global
        # backstop only - the caller carries no per-user identity here). A dropped
        # search degrades to the method's normal "no match" shape; the poller's own
        # _graphql path in _fetch_activities stays untouched.
        throttle = _throttle_for(self.bot)
        if throttle is not None and not throttle.allow_global():
            log.warning(
                "AniList interactive ceiling reached; dropping an admin title "
                "search to protect the pollers"
            )
            return []
        try:
            data = await self._graphql(SEARCH_QUERY, {"search": query})
        except (_RateLimited, _FetchError):
            return []
        page = ((data or {}).get("data") or {}).get("Page") or {}
        return page.get("media") or []

    async def _render_subs_manager(
        self, interaction, guild, author_id, channel_id, *, page=0, note=None, new=False
    ):
        """Render the ephemeral tracked-releases manager from fresh DB state.

        ``new=True`` sends a fresh ephemeral message (the panel button's first
        open); otherwise it edits the manager message in place (a remove / paging /
        add / cancel step). Loads the feed's subscriptions, builds a
        :class:`_SubsManagerView` and binds its ``message`` so the timeout cleanup
        works.
        """

        subs = await self._channel_subs_for_feed(guild.id, channel_id)
        view = _SubsManagerView(
            self, guild, author_id, channel_id, subs, page=page, note=note
        )
        # A Components V2 LayoutView carries its content inside the view, so every
        # send/edit passes ``view=`` only (no embed): Discord rejects an ``embed=``
        # on a CV2 message and this manager is CV2 from its first render.
        if new:
            await interaction.response.send_message(view=view, ephemeral=True)
            view.message = await interaction.original_response()
            return view
        if interaction.response.is_done():
            view.message = await interaction.edit_original_response(view=view)
        else:
            await interaction.response.edit_message(view=view)
            view.message = await interaction.original_response()
        return view

    async def _render_mute_manager(
        self, interaction, guild, author_id, channel_id, *, page=0, note=None,
        new=False,
    ):
        """Render the ephemeral muted-users manager from fresh DB state.

        ``new=True`` sends a fresh ephemeral message (the panel button's first
        open); otherwise it edits the manager message in place (a toggle or a
        paging step). Loads the feed's follows AND its mutes - the manager lists
        every followed user and marks who is hidden - builds a
        :class:`_MuteManagerView` and binds its ``message`` so the timeout
        cleanup works.
        """

        follows = await self._follows_for_feed(guild.id, channel_id)
        mute_rows = await self._mutes_for_feed(guild.id, channel_id)
        muted_ids = {row["anilist_user_id"] for row in mute_rows}
        view = _MuteManagerView(
            self,
            guild,
            author_id,
            channel_id,
            follows,
            muted_ids,
            page=page,
            note=note,
        )
        # A Components V2 LayoutView carries its content inside the view, so every
        # send/edit passes ``view=`` only (no embed): Discord rejects an ``embed=``
        # on a CV2 message and this manager is CV2 from its first render.
        if new:
            await interaction.response.send_message(view=view, ephemeral=True)
            view.message = await interaction.original_response()
            return view
        if interaction.response.is_done():
            view.message = await interaction.edit_original_response(view=view)
        else:
            await interaction.response.edit_message(view=view)
            view.message = await interaction.original_response()
        return view

    async def _set_enabled(self, guild_id, channel_id, enabled, person_id=None):
        """Enable or disable a feed. Returns an error string when the feed is
        ARCHIVED (M4a-2 - see :meth:`_refuse_if_feed_archived`), else
        ``None`` after the update.

        Gated like every other edit, in EITHER direction: an archived feed
        is frozen, not just "frozen while enabled" - toggling it now would
        otherwise leave a state change (enabled flipped, fail_count reset)
        waiting to take effect the moment the cap rises again, which is
        exactly the leakage the plan's "non-modifiable" rule exists to
        prevent.
        """

        error = await self._refuse_if_feed_archived(
            guild_id, channel_id, person_id=person_id
        )
        if error:
            return error
        await self.bot.db_pool.execute(
            "UPDATE anilist_feeds SET enabled = $3, "
            "fail_count = CASE WHEN $3 THEN 0 ELSE fail_count END "
            "WHERE guild_id = $1 AND channel_id = $2;",
            guild_id,
            channel_id,
            enabled,
        )
        return None

    async def _delete_feed_rows(self, guild_id, channel_id):
        """Delete a feed and its follows, mutes and subscriptions in one transaction.

        Returns ``True`` when a feed row was actually deleted, else ``False``.
        """

        async with self.bot.db_pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "DELETE FROM anilist_feed_mutes "
                    "WHERE guild_id = $1 AND channel_id = $2;",
                    guild_id,
                    channel_id,
                )
                await conn.execute(
                    "DELETE FROM anilist_follows "
                    "WHERE guild_id = $1 AND channel_id = $2;",
                    guild_id,
                    channel_id,
                )
                await conn.execute(
                    "DELETE FROM anilist_channel_subs "
                    "WHERE guild_id = $1 AND channel_id = $2;",
                    guild_id,
                    channel_id,
                )
                result = await conn.execute(
                    "DELETE FROM anilist_feeds WHERE guild_id = $1 AND channel_id = $2;",
                    guild_id,
                    channel_id,
                )
        return result.split()[-1] != "0"

    async def _resolve_anilist_user(self, username):
        """Resolve a username via AniList's User(search).

        Returns ``(user_id, name, url, error_message)`` - exactly one of
        ``user_id`` or ``error_message`` is meaningfully set.
        """

        username = (username or "").strip()
        if not username:
            return None, None, None, _("Give me an AniList username to follow.")

        # Admin-triggered INTERACTIVE lookup: share the interactive ceiling with
        # the buttons/lookups (allow_global backstop only). A drop reuses the same
        # rate-limit message the AniList-429 branch already returns; the poller's
        # own _graphql path in _fetch_activities is never gated here.
        throttle = _throttle_for(self.bot)
        if throttle is not None and not throttle.allow_global():
            log.warning(
                "AniList interactive ceiling reached; dropping an admin follow "
                "lookup to protect the pollers"
            )
            return (
                None,
                None,
                None,
                _(
                    "AniList is rate limiting me right now - try again in a "
                    "minute."
                ),
            )

        try:
            data = await self._graphql(USER_SEARCH_QUERY, {"name": username})
        except _RateLimited:
            return (
                None,
                None,
                None,
                _(
                    "AniList is rate limiting me right now - try again in a "
                    "minute."
                ),
            )
        except _FetchError:
            return (
                None,
                None,
                None,
                _("I could not reach AniList - try again shortly."),
            )

        user = ((data or {}).get("data") or {}).get("User")
        if not user or user.get("id") is None:
            return (
                None,
                None,
                None,
                _("I found no AniList user named **{name}**.").format(
                    name=username
                ),
            )
        return user["id"], user.get("name") or username, user.get("siteUrl"), None

    async def _follow_count(self, guild_id, channel_id):
        return await self.bot.db_pool.fetchval(
            "SELECT COUNT(*) FROM anilist_follows "
            "WHERE guild_id = $1 AND channel_id = $2;",
            guild_id,
            channel_id,
        )

    async def _follow_exists(self, guild_id, channel_id, user_id):
        row = await self.bot.db_pool.fetchval(
            "SELECT 1 FROM anilist_follows "
            "WHERE guild_id = $1 AND channel_id = $2 AND anilist_user_id = $3;",
            guild_id,
            channel_id,
            user_id,
        )
        return bool(row)

    async def _insert_follow(self, guild_id, channel_id, user_id, name, added_by):
        await self.bot.db_pool.execute(
            "INSERT INTO anilist_follows "
            "(guild_id, channel_id, anilist_user_id, anilist_username, added_by) "
            "VALUES ($1, $2, $3, $4, $5) "
            "ON CONFLICT (guild_id, channel_id, anilist_user_id) "
            "DO UPDATE SET anilist_username = EXCLUDED.anilist_username;",
            guild_id,
            channel_id,
            user_id,
            name,
            added_by,
        )

    async def _add_follow(
        self, guild_id, channel_id, user_id, name, added_by, *, offer_upsell=True
    ):
        """Insert/refresh a follow, enforcing the per-feed cap.

        Returns an error string when the FEED itself is ARCHIVED (M4a-2 -
        see :meth:`_refuse_if_feed_archived`) or already at the guild's
        CURRENT effective ``max_follows_per_feed`` (the FREE value is
        :data:`af.MAX_FOLLOWS_PER_FEED`), else None.

        ``offer_upsell=False`` (the moderator ``/anilistfeed follow`` command
        passes this) skips embedding the upsell into the returned text
        entirely: that command's ``ctx.send`` is PUBLIC, and this method
        cannot tell its caller WHICH of the two refusal reasons fired without
        a second return channel, so there is no safe way to route a "merge
        into the public text" caller through the usual separate-ephemeral-
        followup pattern from inside here. The panel's ``AddFollowModal``
        (``offer_upsell=True``, the default) replies through
        ``tools.interactions.reply``, which IS ephemeral by default, so
        merging is safe there.
        """

        error = await self._refuse_if_feed_archived(
            guild_id, channel_id, person_id=added_by if offer_upsell else None
        )
        if error:
            return error
        if not await self._follow_exists(guild_id, channel_id, user_id):
            max_follows = self._guild_limits(guild_id).max_follows_per_feed
            count = await self._follow_count(guild_id, channel_id)
            if count >= max_follows:
                text = _(
                    "This feed already follows the maximum of {max} users."
                ).format(max=max_follows)
                if offer_upsell:
                    # The two callers (the moderator `/anilistfeed follow`
                    # command and the panel's AddFollowModal, same as
                    # _AddFollowButton's own pre-check above) are both
                    # manage_guild-gated - is_admin is never False on this
                    # path. Text-only: this method returns a plain string, no
                    # caller-specific view to attach it to.
                    upsell = await premium_upsell.for_guild_refusal(
                        self.bot,
                        limit_key="anilist_follows",
                        guild_id=guild_id,
                        person_id=added_by,
                        is_admin=True,
                        already_top_tier=premium_upsell.is_guild_already_top_tier(
                            self.bot, guild_id
                        ),
                        benefit=str(premium.GUILD_PREMIUM.max_follows_per_feed),
                        allow_button=False,
                    )
                    if upsell is not None:
                        text = text + "\n" + upsell.line
                return text
        await self._insert_follow(guild_id, channel_id, user_id, name, added_by)
        return None

    async def _remove_follow(self, guild_id, channel_id, user_id, *, clear_mute=True):
        """Unfollow a user in this feed, optionally dropping their mute row too.

        A mute only ever qualifies an existing follow ("keep polling them, just
        not here"). When a MODERATOR unfollows, leaving the row behind would make
        a later re-follow arrive silently muted, which nobody asked for - so the
        two deletes ride one transaction. That is the default and it is what
        every manage_guild surface (``/anilistfeed unfollow``, the panel's remove
        select) wants.

        ``clear_mute=False`` is for the one caller that is NOT a moderator:
        ``/anilistfeed me`` leaving a feed. A mute is moderator state about a
        member, so the member must not be able to erase it by leaving and
        re-joining; their mute row survives the leave and is still there (still
        hiding them) if they come back. Nothing else reads a mute whose follow is
        gone - :func:`feed_policy.route_activities` only ever consults the muted
        set for a user the feed FOLLOWS - so the surviving row is inert until the
        follow returns, and ``/anilistfeed unmute`` (which reads the mute table,
        not the follow table) can still clear it by hand.

        Returns True when a follow row was actually deleted. Callers that read a
        row before calling can therefore still tell a real unfollow from a race
        (the follow vanished between their read and this delete) and avoid
        confirming something that did not happen.
        """

        async with self.bot.db_pool.acquire() as conn:
            async with conn.transaction():
                deleted = await conn.fetchval(
                    "DELETE FROM anilist_follows "
                    "WHERE guild_id = $1 AND channel_id = $2 "
                    "AND anilist_user_id = $3 RETURNING 1;",
                    guild_id,
                    channel_id,
                    user_id,
                )
                if clear_mute:
                    await conn.execute(
                        "DELETE FROM anilist_feed_mutes "
                        "WHERE guild_id = $1 AND channel_id = $2 "
                        "AND anilist_user_id = $3;",
                        guild_id,
                        channel_id,
                        user_id,
                    )
        return deleted is not None

    # ------------------------------------------------------------------
    # Per-channel mutes (delivery-only: the follow keeps being polled)
    # ------------------------------------------------------------------
    async def _mute_exists(self, guild_id, channel_id, user_id):
        """Whether this feed currently mutes ``user_id`` (moderator state)."""

        return bool(
            await self.bot.db_pool.fetchval(
                "SELECT 1 FROM anilist_feed_mutes "
                "WHERE guild_id = $1 AND channel_id = $2 AND anilist_user_id = $3;",
                guild_id,
                channel_id,
                user_id,
            )
        )

    async def _mutes_for_feed(self, guild_id, channel_id):
        """Every mute of a feed, ordered for the panel."""

        return await self.bot.db_pool.fetch(
            "SELECT anilist_user_id, anilist_username FROM anilist_feed_mutes "
            "WHERE guild_id = $1 AND channel_id = $2 "
            "ORDER BY lower(anilist_username), anilist_user_id;",
            guild_id,
            channel_id,
        )

    async def _mute_count(self, guild_id, channel_id):
        return await self.bot.db_pool.fetchval(
            "SELECT COUNT(*) FROM anilist_feed_mutes "
            "WHERE guild_id = $1 AND channel_id = $2;",
            guild_id,
            channel_id,
        )

    async def _followed_user_by_name(self, guild_id, channel_id, username):
        """Resolve a username against THIS feed's follows (case-insensitive).

        Muting is only meaningful for a user the feed already follows, so the
        name is matched against the stored follows rather than AniList: no
        network call, no way to mute a stranger, and the caller can tell the
        admin exactly what went wrong. Returns the row, or None.
        """

        return await self.bot.db_pool.fetchrow(
            "SELECT anilist_user_id, anilist_username FROM anilist_follows "
            "WHERE guild_id = $1 AND channel_id = $2 "
            "AND lower(anilist_username) = lower($3);",
            guild_id,
            channel_id,
            username,
        )

    async def _add_mute(self, guild_id, channel_id, user_id, name, person_id=None):
        """Insert/refresh a mute, enforcing the per-feed cap.

        The cap is the guild's CURRENT effective ``max_follows_per_feed``
        (M4a-2 - the FREE value is :data:`af.MAX_FOLLOWS_PER_FEED`): a feed
        can at most mute everyone it follows, so the mute table can never
        outgrow the follow table it qualifies. Re-muting an already-muted
        user only refreshes the cached name (no new row), so it is never
        blocked by the cap. Returns an error string when the FEED itself is
        ARCHIVED (see :meth:`_refuse_if_feed_archived`) or the cap is
        reached, else None.

        A STORED MUTE IS NEVER ARCHIVED (see the module docstring): a mute is
        protective, so every stored one stays fully effective however far
        over the cap the feed's follow count later climbs (a downgrade never
        touches this table). That is a different thing from the FEED it
        belongs to being archived: an archived feed delivers nothing to
        anyone muted or not, and this method refuses adding (or refreshing)
        a mute on one exactly like it refuses a new follow or subscription,
        per the plan's "archived = non-modifiable" rule.
        """

        error = await self._refuse_if_feed_archived(
            guild_id, channel_id, person_id=person_id
        )
        if error:
            return error
        already = await self.bot.db_pool.fetchval(
            "SELECT 1 FROM anilist_feed_mutes "
            "WHERE guild_id = $1 AND channel_id = $2 AND anilist_user_id = $3;",
            guild_id,
            channel_id,
            user_id,
        )
        if not already:
            max_follows = self._guild_limits(guild_id).max_follows_per_feed
            count = await self._mute_count(guild_id, channel_id)
            if count >= max_follows:
                text = _(
                    "This feed already mutes the maximum of {max} users."
                ).format(max=max_follows)
                if person_id is not None:
                    # Derived from the same "anilist_follows" cap a feed can
                    # never mute more than it follows - both callers
                    # (the moderator `/anilistfeed mute` command and the
                    # panel's mute manager) are manage_guild-gated.
                    upsell = await premium_upsell.for_guild_refusal(
                        self.bot,
                        limit_key="anilist_follows",
                        guild_id=guild_id,
                        person_id=person_id,
                        is_admin=True,
                        already_top_tier=premium_upsell.is_guild_already_top_tier(
                            self.bot, guild_id
                        ),
                        benefit=str(premium.GUILD_PREMIUM.max_follows_per_feed),
                        allow_button=False,
                    )
                    if upsell is not None:
                        text = text + "\n" + upsell.line
                return text
        await self.bot.db_pool.execute(
            "INSERT INTO anilist_feed_mutes "
            "(guild_id, channel_id, anilist_user_id, anilist_username) "
            "VALUES ($1, $2, $3, $4) "
            "ON CONFLICT (guild_id, channel_id, anilist_user_id) "
            "DO UPDATE SET anilist_username = EXCLUDED.anilist_username;",
            guild_id,
            channel_id,
            user_id,
            name,
        )
        return None

    async def _remove_mute(self, guild_id, channel_id, user_id):
        """Unmute a user in this feed. Returns True when a row was removed."""

        result = await self.bot.db_pool.execute(
            "DELETE FROM anilist_feed_mutes "
            "WHERE guild_id = $1 AND channel_id = $2 AND anilist_user_id = $3;",
            guild_id,
            channel_id,
            user_id,
        )
        return affected_rows(result) > 0

    async def _open_panel(self, ctx):
        feeds = await self._feeds_for_guild(ctx.guild.id)
        selected_channel_id = feeds[0]["channel_id"] if feeds else None
        follows = (
            await self._follows_for_feed(ctx.guild.id, selected_channel_id)
            if selected_channel_id is not None
            else []
        )
        subs_count = (
            await self._channel_sub_count(ctx.guild.id, selected_channel_id)
            if selected_channel_id is not None
            else 0
        )
        mutes_count = (
            await self._mute_count(ctx.guild.id, selected_channel_id)
            if selected_channel_id is not None
            else 0
        )
        view = AniListFeedPanel(
            self,
            ctx.guild,
            ctx.author.id,
            feeds,
            selected_channel_id,
            follows,
            subs_count,
            mutes_count,
        )
        view.message = await ctx.send(view=view)

    async def _resolve_target(self, ctx):
        """Pick the feed a follow/unfollow applies to.

        Returns ``(channel_id, error_message)`` with exactly one set. With one
        feed it is used directly; with two, the current channel wins if it is a
        feed, else the user is asked to run the command in a feed channel.
        """

        # Only enabled feeds are valid follow/unfollow targets: an auto-disabled
        # feed is not read by the poller, so attaching a follow to it does
        # nothing, and it must not count toward the multi-feed disambiguation.
        feeds = [
            feed
            for feed in await self._feeds_for_guild(ctx.guild.id)
            if feed["enabled"]
        ]
        if not feeds:
            return None, _(
                "This server has no active AniList feed. Create or re-enable one "
                "with `/anilistfeed set` first."
            )
        if len(feeds) == 1:
            return feeds[0]["channel_id"], None

        channel_ids = {feed["channel_id"] for feed in feeds}
        if ctx.channel.id in channel_ids:
            return ctx.channel.id, None
        channels = ", ".join(f"<#{cid}>" for cid in channel_ids)
        return None, _(
            "This server has several feeds. Run this in a feed channel "
            "({channels})."
        ).format(channels=channels)

    # The bare group opens the panel by prefix; Discord cannot run a bare group,
    # so on the slash surface it is `/anilistfeed panel`.
    @commands.hybrid_group(name="anilistfeed", aliases=["alfeed"], fallback="panel")
    @commands.guild_only()
    async def anilistfeed(self, ctx: commands.Context):
        """Open this server's AniList feed control panel."""

        if ctx.invoked_subcommand is None:
            # The panel is admin-only, but the `me` subcommand deliberately is
            # NOT: a group-level manage_guild check runs before every subcommand
            # (early_invoke), which would wrongly gate `me` too. So the gate
            # lives here, on the bare-panel path only; each admin subcommand
            # carries its own manage_guild check.
            if not ctx.author.guild_permissions.manage_guild:
                raise commands.MissingPermissions(["manage_guild"])
            await self._open_panel(ctx)

    @anilistfeed.command(name="set")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(channel="The channel for the feed (defaults to here).")
    async def anilistfeed_set(
        self,
        ctx: commands.Context,
        channel: typing.Optional[
            typing.Union[discord.TextChannel, discord.Thread]
        ] = None,
    ):
        """Create or re-enable an AniList feed on a channel (default: here)."""

        target = channel or ctx.channel
        problem = channel_access.refusal(ctx.guild, target, actor=ctx.author)
        if problem:
            return await ctx.send(problem, ephemeral=True)
        row = await self.bot.db_pool.fetchrow(
            "SELECT enabled FROM anilist_feeds WHERE guild_id = $1 AND channel_id = $2;",
            ctx.guild.id,
            target.id,
        )

        if row is None:
            # The EFFECTIVE cap (M4a-2): the free value unless this guild has
            # Yasuho+ - tools.premium.GuildLimits.max_feeds_per_guild.
            max_feeds = self._guild_limits(ctx.guild.id).max_feeds_per_guild
            count = await self.bot.db_pool.fetchval(
                "SELECT COUNT(*) FROM anilist_feeds WHERE guild_id = $1;",
                ctx.guild.id,
            )
            if count >= max_feeds:
                return await self._refuse_with_upsell(
                    ctx,
                    _(
                        "This server already has the maximum of {max} feeds. "
                        "Remove one with `/anilistfeed remove` first."
                    ).format(max=max_feeds),
                    limit_key="anilist_feeds",
                    benefit=str(premium.GUILD_PREMIUM.max_feeds_per_guild),
                )
            await self.bot.db_pool.execute(
                "INSERT INTO anilist_feeds (guild_id, channel_id) VALUES ($1, $2);",
                ctx.guild.id,
                target.id,
            )
            message = (
                _(
                    "AniList feed created in {channel}. Add users with "
                    "`/anilistfeed follow`."
                ).format(channel=target.mention)
                + "\n\n"
                + _(
                    "Next: track the shows you want episode alerts for with "
                    "`/anilistfeed quicksetup`."
                )
            )
        elif not row["enabled"]:
            # M4a-2: re-enabling is an edit too, refused the same way the
            # panel's Enable/Disable button is (_set_enabled).
            #
            # No ``person_id`` passed to ``_set_enabled`` here: this command's
            # ``ctx.send`` is PUBLIC (no ``ephemeral=True`` anywhere in this
            # command tree, like ``_refuse_with_upsell``'s own docstring says),
            # so embedding the upsell into the returned text would put it in
            # a public message on slash - the plan requires EPHEMERE. Routed
            # through ``_refuse_with_upsell`` instead, which keeps the base
            # refusal public and sends the upsell as a separate ephemeral
            # followup (or appends it on prefix, where there is no ephemeral
            # concept at all).
            error = await self._set_enabled(ctx.guild.id, target.id, True)
            if error:
                return await self._refuse_with_upsell(
                    ctx,
                    error,
                    limit_key="anilist_feeds",
                    benefit=str(premium.GUILD_PREMIUM.max_feeds_per_guild),
                )
            message = _("AniList feed re-enabled in {channel}.").format(
                channel=target.mention
            )
        else:
            message = _("{channel} is already an AniList feed.").format(
                channel=target.mention
            )

        await ctx.send(view=_FeedNoticeView(_("AniList feed"), message))

    @anilistfeed.command(name="quicksetup")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def anilistfeed_quicksetup(self, ctx: commands.Context):
        """Set up anime episode alerts in a few clicks."""

        if ctx.interaction is None:
            # Prefix path: no interaction to answer, so the card is a plain
            # (author-locked) message.
            view = await build_alerts_wizard(self, ctx.guild, ctx.author, ctx.channel)
            if isinstance(view, str):
                return await ctx.send(view)
            view.message = await ctx.send(view=view)
            return
        await interactions.defer_ephemeral(ctx)
        await open_anime_alerts_wizard(ctx.interaction)

    @anilistfeed.command(name="follow")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(username="The AniList username to follow.")
    async def anilistfeed_follow(self, ctx: commands.Context, *, username: str):
        """Follow an AniList user in this server's feed."""

        channel_id, error = await self._resolve_target(ctx)
        if error:
            return await ctx.send(error)

        async with ctx.typing():
            user_id, name, url, error = await self._resolve_anilist_user(username)
        if error:
            return await ctx.send(error)

        # offer_upsell=False: this command's ctx.send is PUBLIC (see
        # _add_follow's own docstring) - the upsell must never ride a public
        # slash reply, and this call site cannot tell archived from
        # cap-exceeded without a second return channel to safely split the
        # two into a separate ephemeral followup. Left unwired rather than
        # risking a public leak; the panel's AddFollowModal still offers it.
        error = await self._add_follow(
            ctx.guild.id, channel_id, user_id, name, ctx.author.id, offer_upsell=False
        )
        if error:
            return await ctx.send(error)

        user_value = f"[{name}]({url})" if url else name
        body = "**{user}:** {value}\n**{feed}:** <#{channel}>".format(
            user=_("User"), value=user_value, feed=_("Feed"), channel=channel_id
        )
        await ctx.send(view=_FeedNoticeView(_("Now following"), body))

    @anilistfeed.command(name="unfollow")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(username="The AniList username to stop following.")
    async def anilistfeed_unfollow(self, ctx: commands.Context, *, username: str):
        """Stop following an AniList user (by stored name, case-insensitive)."""

        channel_id, error = await self._resolve_target(ctx)
        if error:
            return await ctx.send(error)

        name = username.strip()
        # Resolve first, then delete through _remove_follow: the mute row that
        # qualified this follow has to die with it, and that pairing lives in
        # one helper so no caller can unfollow and leave a stale mute behind.
        row = await self._followed_user_by_name(ctx.guild.id, channel_id, name)
        if row is None:
            return await ctx.send(
                _("This feed is not following **{name}**.").format(name=name)
            )
        # The delete reports what it actually did, so a follow that vanished
        # between the read above and here is answered honestly instead of being
        # confirmed as an unfollow this command did not perform.
        removed = await self._remove_follow(
            ctx.guild.id, channel_id, row["anilist_user_id"]
        )
        if not removed:
            return await ctx.send(
                _("This feed is not following **{name}**.").format(name=name)
            )
        await ctx.send(
            _("Unfollowed **{name}**.").format(name=row["anilist_username"])
        )

    @anilistfeed.command(name="mute")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(
        username="A followed AniList user to hide from this feed's channel."
    )
    async def anilistfeed_mute(self, ctx: commands.Context, *, username: str):
        """Hide a followed AniList user's activity in this feed only."""

        channel_id, error = await self._resolve_target(ctx)
        if error:
            return await ctx.send(error)

        name = username.strip()
        row = await self._followed_user_by_name(ctx.guild.id, channel_id, name)
        if row is None:
            return await ctx.send(
                _(
                    "This feed is not following **{name}**, so there is nothing "
                    "to mute. Muting only hides someone the feed already "
                    "follows - see `/anilistfeed list`."
                ).format(name=name)
            )

        # No person_id here, same reasoning as anilistfeed_follow just above:
        # this command's ctx.send is PUBLIC, and the upsell must never ride a
        # public slash reply. The panel's mute manager still offers it.
        error = await self._add_mute(
            ctx.guild.id,
            channel_id,
            row["anilist_user_id"],
            row["anilist_username"],
        )
        if error:
            return await ctx.send(error)

        body = _(
            "**{name}** stays followed, but their activity is no longer posted "
            "in <#{channel}>. Other feeds following them are unaffected."
        ).format(name=row["anilist_username"] or name, channel=channel_id)
        await ctx.send(view=_FeedNoticeView(_("Muted here"), body))

    @anilistfeed.command(name="unmute")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(
        username="A muted AniList user to show again in this feed's channel."
    )
    async def anilistfeed_unmute(self, ctx: commands.Context, *, username: str):
        """Show a muted AniList user's activity in this feed again."""

        channel_id, error = await self._resolve_target(ctx)
        if error:
            return await ctx.send(error)

        name = username.strip()
        row = await self.bot.db_pool.fetchrow(
            "SELECT anilist_user_id, anilist_username FROM anilist_feed_mutes "
            "WHERE guild_id = $1 AND channel_id = $2 "
            "AND lower(anilist_username) = lower($3);",
            ctx.guild.id,
            channel_id,
            name,
        )
        if row is None:
            return await ctx.send(
                _("**{name}** is not muted in this feed.").format(name=name)
            )
        await self._remove_mute(ctx.guild.id, channel_id, row["anilist_user_id"])
        await ctx.send(
            _("Unmuted **{name}** - their activity is posted here again.").format(
                name=row["anilist_username"] or name
            )
        )

    async def _member_follow_id(self, ctx, channel_id):
        """The follow row in this feed that is ``ctx.author``'s own, or None.

        TOKEN-FREE ON PURPOSE. Leaving is a data-subject action - "stop posting
        MY activity in this channel" - so it must not depend on a live AniList
        link. Someone who ran ``/anilist logout`` (or whose token simply
        expired) still has their activity mirrored, and asking them to re-link
        an account they deliberately unlinked before they may leave is exactly
        the trap this closes. Two rungs, neither of which the member has to act
        on first:

        1. the numeric AniList id an airing / chapter opt-in already stored for
           this Discord user - the same durable mapping
           ``ScheduleMixin._resolve_anilist_user_id`` reads at its second rung,
           written once at opt-in precisely so a poller needs no token. It
           survives ``/anilist logout``, and it is what makes leaving work
           REGARDLESS OF WHO ADDED THEM: a moderator-added follow of their
           account matches on the id like any other.
        2. failing that, the self-add TRAIL: a row of this feed whose
           ``added_by`` is the caller. ``/anilistfeed me`` is the only add a
           member without Manage Server can perform, and it can only ever add
           THEIR OWN account - so such a row is proof of ownership when no id
           could be resolved. Restricted to exactly one candidate row and to
           callers without Manage Server, because a moderator's ``added_by``
           trail is other people (``/anilistfeed follow`` stamps the moderator),
           and a moderator is never the stuck data subject anyway: they have
           ``/anilistfeed unfollow <username>``.

        Deliberately NO token rung here, and not only because a token may be
        gone: the command's join path below already spends the one authed VIEWER
        call a linked member costs, and leaves on its result. Resolving the id a
        second time here would double this command's AniList budget for every
        join, on an API the poller already shares at 30 requests a minute.

        Returns an AniList user id this feed currently follows, or None. None
        is not the end of the road: the command's own token path below is the
        third chance, and it is the one that catches the last residual case -
        a member a moderator added, who never opted into either tracker and
        never self-added, has nothing in this bot tying their Discord account to
        that AniList account except a live link.
        """

        # One statement, and it answers "which followed row is theirs" rather
        # than "what is their id": the id lands in the anilist_follows PK prefix
        # this feed's reads already ride.
        row = await self.bot.db_pool.fetchrow(
            "SELECT anilist_user_id FROM anilist_follows "
            "WHERE guild_id = $1 AND channel_id = $2 AND anilist_user_id IN ("
            "SELECT anilist_user_id FROM anilist_airing_optins WHERE user_id = $3 "
            "UNION ALL "
            "SELECT anilist_user_id FROM anilist_chapter_optins WHERE user_id = $3"
            ") LIMIT 1;",
            ctx.guild.id,
            channel_id,
            ctx.author.id,
        )
        if row is not None and row["anilist_user_id"]:
            return row["anilist_user_id"]

        perms = getattr(ctx.author, "guild_permissions", None)
        if getattr(perms, "manage_guild", False):
            return None
        rows = await self.bot.db_pool.fetch(
            "SELECT anilist_user_id FROM anilist_follows "
            "WHERE guild_id = $1 AND channel_id = $2 AND added_by = $3 LIMIT 2;",
            ctx.guild.id,
            channel_id,
            ctx.author.id,
        )
        if len(rows) == 1:
            return rows[0]["anilist_user_id"]
        return None

    @anilistfeed.command(name="me")
    @commands.guild_only()
    async def anilistfeed_me(self, ctx: commands.Context):
        """Join or leave this server's AniList feed with your linked account.

        Toggle: already followed -> leave; not yet followed -> join.

        LEAVING IS UNCONDITIONAL and comes first, before both gates joining
        takes. Neither gate has any business standing between a member and
        "stop mirroring me": the self-add setting is a JOIN policy (a server
        that turns it off is refusing new members, not trapping the ones
        already in), and requiring a live token made the feed impossible to
        leave for exactly the person most likely to want out - someone who has
        already unlinked their AniList account. Joining still needs both.
        """

        channel_id, error = await self._resolve_target(ctx)
        if error:
            return await ctx.send(error)

        leaving_id = await self._member_follow_id(ctx, channel_id)
        if leaving_id is not None:
            # clear_mute=False: this is the MEMBER leaving, not a moderator
            # unfollowing them. Dropping the mute row here would hand any muted
            # member a one-command way to undo a moderator decision (leave, then
            # re-join unmuted), so the mute outlives the leave and is waiting if
            # they come back. See _remove_follow.
            await self._remove_follow(
                ctx.guild.id, channel_id, leaving_id, clear_mute=False
            )
            return await ctx.send(
                _("You have left the AniList feed in <#{channel}>.").format(
                    channel=channel_id
                )
            )

        feed = await self.bot.db_pool.fetchrow(
            "SELECT self_add FROM anilist_feeds WHERE guild_id = $1 AND channel_id = $2;",
            ctx.guild.id,
            channel_id,
        )
        if feed is None or not feed["self_add"]:
            return await ctx.send(
                _(
                    "This feed does not let members join themselves. Ask a "
                    "moderator to turn on **Members can join** in "
                    "`/anilistfeed panel`."
                )
            )

        anilist = self.bot.get_cog("AniList")
        if anilist is None:
            return await ctx.send(_("AniList actions are unavailable right now."))

        status, token = await anilist._token_status(ctx.author.id)
        if status == "missing":
            return await ctx.send(
                _("Link your AniList account first with `/anilist login`.")
            )
        if status != "ok" or not token:
            return await ctx.send(
                _(
                    "Your AniList link is no longer valid - re-link it with "
                    "`/anilist login`."
                )
            )

        async with ctx.typing():
            data = await anilist._graphql(VIEWER_QUERY, {}, token=token)
        viewer = ((data or {}).get("data") or {}).get("Viewer")
        if not viewer or viewer.get("id") is None:
            return await ctx.send(_("Could not resolve your AniList account."))

        user_id = viewer["id"]
        name = viewer.get("name") or ctx.author.display_name

        if await self._follow_exists(ctx.guild.id, channel_id, user_id):
            # Still a leave, not a join: the id this LIVE viewer call just
            # returned can differ from the one _member_follow_id resolved (it
            # may answer from the schedule cache, which a re-link to a second
            # AniList account does not invalidate). Same rule as up there,
            # clear_mute=False included - a mute is moderator state and must
            # outlive the member's own leave.
            await self._remove_follow(
                ctx.guild.id, channel_id, user_id, clear_mute=False
            )
            return await ctx.send(
                _("You have left the AniList feed in <#{channel}>.").format(
                    channel=channel_id
                )
            )

        # M4a-2: joining is adding a follow, refused on an ARCHIVED feed
        # exactly like a moderator's own `/anilistfeed follow` - but only
        # reached here, AFTER both leave branches above, so leaving an
        # archived feed always keeps working.
        #
        # No ``person_id`` here either, same reasoning as anilistfeed_set's
        # re-enable branch above: this command's ``ctx.send`` is PUBLIC (see
        # the follows-cap refusal right below, which already goes through
        # ``_refuse_with_upsell`` for exactly this reason) - routed the same
        # way rather than risking the upsell in a public slash message.
        archived_error = await self._refuse_if_feed_archived(ctx.guild.id, channel_id)
        if archived_error:
            return await self._refuse_with_upsell(
                ctx,
                archived_error,
                limit_key="anilist_feeds",
                benefit=str(premium.GUILD_PREMIUM.max_feeds_per_guild),
            )

        max_follows = self._guild_limits(ctx.guild.id).max_follows_per_feed
        count = await self._follow_count(ctx.guild.id, channel_id)
        if count >= max_follows:
            return await self._refuse_with_upsell(
                ctx,
                _("This feed is full right now - ask a moderator to make room."),
                limit_key="anilist_follows",
                benefit=str(premium.GUILD_PREMIUM.max_follows_per_feed),
            )
        await self._insert_follow(ctx.guild.id, channel_id, user_id, name, ctx.author.id)
        message = _("You have joined the AniList feed in <#{channel}>.").format(
            channel=channel_id
        )
        # A member re-joining a feed that still mutes them would otherwise wait
        # for activity that is never going to be posted. Its own msgid, appended:
        # the join line is unchanged (and still translated) for everyone else.
        if await self._mute_exists(ctx.guild.id, channel_id, user_id):
            message += "\n" + _(
                "A moderator has hidden your activity in that channel, so "
                "nothing of yours is posted there until they unhide it."
            )
        await ctx.send(message)

    @anilistfeed.command(name="filter")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(
        completed_only="Only post completed titles.",
        hide_planning="Skip plans to watch or read.",
        hide_progress="Skip episode and chapter progress updates.",
        hide_dropped="Skip dropped and paused titles.",
    )
    async def anilistfeed_filter(
        self,
        ctx: commands.Context,
        completed_only: typing.Optional[bool] = None,
        hide_planning: typing.Optional[bool] = None,
        hide_progress: typing.Optional[bool] = None,
        hide_dropped: typing.Optional[bool] = None,
    ):
        """Show or change which list activities this feed posts (Yasuho+)."""

        await feed_filters.run_filter_command(
            self,
            ctx,
            {
                "completed_only": completed_only,
                "hide_planning": hide_planning,
                "hide_progress": hide_progress,
                "hide_dropped": hide_dropped,
            },
        )

    @anilistfeed.command(name="list")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def anilistfeed_list(self, ctx: commands.Context):
        """List this server's feeds, their types and followed users."""

        await self._send_feed_list(ctx)

    async def _send_feed_list(self, ctx):
        feeds = await self._feeds_for_guild(ctx.guild.id)
        if not feeds:
            return await ctx.send(
                _(
                    "This server has no AniList feed yet. Create one with "
                    "`/anilistfeed set`."
                )
            )

        follow_rows = await self.bot.db_pool.fetch(
            "SELECT channel_id, anilist_username FROM anilist_follows "
            "WHERE guild_id = $1 ORDER BY anilist_username;",
            ctx.guild.id,
        )
        follows_by_channel = {}
        for row in follow_rows:
            follows_by_channel.setdefault(row["channel_id"], []).append(
                row["anilist_username"]
            )

        # One guild-wide query for the mutes too, so the listing stays two reads
        # whatever the number of feeds.
        mute_rows = await self.bot.db_pool.fetch(
            "SELECT channel_id, anilist_username FROM anilist_feed_mutes "
            "WHERE guild_id = $1 ORDER BY lower(anilist_username);",
            ctx.guild.id,
        )
        mutes_by_channel = {}
        for row in mute_rows:
            mutes_by_channel.setdefault(row["channel_id"], []).append(
                row["anilist_username"]
            )

        # Feed-level archival (M4a-2): an archived feed - over the guild's
        # current max_feeds_per_guild - is marked below, not hidden: it is
        # still listed and still deletable, just not polled or edited.
        archival = await self._feed_archival(ctx.guild.id, feeds=feeds)

        blocks = []
        for feed in feeds:
            cid = feed["channel_id"]
            channel = ctx.guild.get_channel_or_thread(cid)
            label = ("#" + channel.name) if channel is not None else str(cid)
            if not archival.is_active(cid):
                label += " " + _("(archived)")

            types = ", ".join(feed["types"] or ()) or _("none")
            status = _("enabled") if feed["enabled"] else _("disabled")
            names = follows_by_channel.get(cid) or []
            if names:
                following = ", ".join(names)
                if len(following) > 900:
                    following = following[:900].rstrip() + "..."
            else:
                following = _("no one yet")

            muted_names = [n for n in (mutes_by_channel.get(cid) or []) if n]
            if muted_names:
                muted = ", ".join(muted_names)
                if len(muted) > 500:
                    muted = muted[:500].rstrip() + "..."
                muted = ngettext(
                    "{names} ({count} user hidden here, still followed)",
                    "{names} ({count} users hidden here, still followed)",
                    len(muted_names),
                ).format(names=muted, count=len(muted_names))
            else:
                muted = _("no one")

            # The Muted line is its OWN msgid, appended: folding it into the
            # existing three-line msgid would have invalidated that string in
            # every locale and reverted the whole block to English until the next
            # translation pass.
            value = _(
                "Status: {status}\nTypes: {types}\nFollowing: {names}"
            ).format(status=status, types=types, names=following)
            value += "\n" + _("Muted: {muted}").format(muted=muted)
            blocks.append((label, value))

        await ctx.send(view=_FeedListView(_("AniList feeds"), blocks))

    @anilistfeed.command(name="remove", aliases=["delete"])
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(channel="The feed's channel (defaults to here).")
    async def anilistfeed_remove(
        self,
        ctx: commands.Context,
        channel: typing.Optional[
            typing.Union[discord.TextChannel, discord.Thread]
        ] = None,
    ):
        """Delete a feed and its follows (default: this channel)."""

        target = channel or ctx.channel
        deleted = await self._delete_feed_rows(ctx.guild.id, target.id)

        if not deleted:
            return await ctx.send(
                _("{channel} is not an AniList feed.").format(
                    channel=target.mention
                )
            )
        await ctx.send(
            _("Removed the AniList feed in {channel}.").format(
                channel=target.mention
            )
        )
