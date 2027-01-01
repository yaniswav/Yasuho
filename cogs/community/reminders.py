import asyncio
import datetime
import json
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from . import reminders_store as reminders_tool
from tools import channel_access, duration_choices, i18n, premium, premium_upsell, timezones
from tools.formats import random_colour
from tools.i18n import _, ngettext
from tools.premium_archive import classify as classify_archival
from tools.time import (
    FutureTime,
    UserFriendlyTime,
    human_timedelta,
    parse_timestamp_token,
    past_time,
)
from tools.views import AuthorLayoutView, AuthorView, LocaleModal

log = logging.getLogger(__name__)

# Fallback reminder body when the user leaves the message blank; mirrors the
# free-text command's UserFriendlyTime(default="something").
DEFAULT_REMINDER_MESSAGE = "something"
# The longest reminder text accepted, on every surface (the modal's field and
# the command). It leaves room under Discord's 2000-character message limit for
# the confirmation and delivery wording around it, recurrence footer included.
MAX_REMINDER_MESSAGE = 1500

# Cap pending reminders per user so nobody can flood the timers table.
#
# PREMIUM CAP (M4c, .claude/plans/monetisation/4-plan-retenu.md). This stays
# the FREE value - tools.premium restates it (FREE_MAX_PENDING_REMINDERS) and
# tests/tools/test_premium.py's drift guard checks the two against each
# other. Both creation surfaces (RemindModal.on_submit, Reminder.remind) read
# the EFFECTIVE cap from ``tools.premium.resolve_user_limits(bot,
# user_id).max_pending_reminders`` instead (Pack Confort raises it; a
# missing/raising resolver degrades to this FREE value).
#
# OWNER DECISION: pending ONE-SHOT reminders are NEVER archived. Unlike a
# favourite or a recurring series, a one-shot is finite - it fires exactly
# once and its row is gone - so after a refund/revocation it still fires
# normally; a lowered cap only refuses NEW ones while the user is over it
# (the existing guard below, re-checked against the effective cap). There is
# nothing to list as "(archived)" and nothing a dispatcher could skip: the
# excess simply drains itself on its own schedule.
MAX_PENDING_REMINDERS = 25

# Cap RECURRING reminders per user, bot-wide. A recurring reminder is the only
# kind that re-inserts itself, so it is the only kind whose row count does not
# drain on its own: five of them at the 1h floor is 120 rows/day of churn per
# user, which is the ceiling we are willing to underwrite at 1000+ guilds.
#
# PREMIUM CAP (M4c): same restatement/drift-guard shape as
# MAX_PENDING_REMINDERS above (FREE_MAX_RECURRING_REMINDERS), effective cap
# from ``tools.premium.resolve_user_limits(...).max_recurring_reminders``.
# UNLIKE a one-shot, a recurring series never drains itself - it re-inserts
# its own next occurrence forever - so a series over the effective cap is
# ARCHIVED (see :meth:`Reminder._recurring_archival`): it is skipped by the
# dispatcher (no delivery) but kept moving to its next scheduled occurrence
# (no hot loop, no backlog burst on reinstatement - see dispatch_timers),
# stays listed with a marker, stays cancellable, stays exported.
MAX_RECURRING_REMINDERS = 5

# The recurring cap's count, shared by the pre-flight read and the guarded
# creation below so the two can never drift into counting different things.
RECURRING_COUNT_QUERY = (
    "SELECT COUNT(*) FROM timers "
    "WHERE event = 'reminder' AND extra->>'author_id' = $1 "
    "AND extra->>'repeat_seconds' IS NOT NULL"
)

# The rows (id + creation order + the member's own "kept" choice), rather
# than a bare count, this user's recurring reminders need for archival
# classification (:meth:`Reminder._recurring_archival`). Same index and
# predicates as RECURRING_COUNT_QUERY above (``timers_reminder_author_idx
# (event, (extra->>'author_id'), expires)``), bounded by the ABSOLUTE safety
# ceiling (``premium.USER_CEILINGS["max_recurring_reminders"]``) rather than
# the user's current effective cap, so an archived excess is never hidden from
# the classification that is deciding its own fate.
#
# ``kept`` (owner decision, 2026-10-07: a member can choose which of their
# OWN recurring reminders ride out a downgrade in the free slots, instead of
# always the oldest - see :class:`_KeepSelect` / :meth:`Reminder.
# set_recurring_kept`) is read here as plain text (``'true'``/``'false'``/
# absent) straight off ``extra`` - no new column, no schema change - and
# handed to :func:`tools.premium_archive.classify` unchanged from how every
# other resource already supplies it.
RECURRING_ROWS_QUERY = (
    "SELECT id, created, extra->>'kept' AS kept, "
    "extra->>'series_created' AS series_created FROM timers "
    "WHERE event = 'reminder' AND extra->>'author_id' = $1 "
    "AND extra->>'repeat_seconds' IS NOT NULL "
    "LIMIT $2"
)

# Author-scoped write for the member's own recurring "kept" choice (see
# RECURRING_ROWS_QUERY's own comment above and :meth:`Reminder.
# set_recurring_kept`). ``$3`` is the literal JSON text ``'true'``/``'false'``,
# cast to jsonb at the database - never trusted as anything else - so the
# same one statement serves both halves of the write. Scoped by
# ``extra->>'author_id' = $1`` exactly like ``cancel_reminder``'s DELETE: the
# id in ``$2`` is NEVER trusted alone, only ids that are ALSO this author's
# own recurring reminders are ever touched.
SET_RECURRING_KEPT_QUERY = (
    "UPDATE timers SET extra = jsonb_set(extra, '{kept}', $3::jsonb) "
    "WHERE event = 'reminder' AND extra->>'author_id' = $1 "
    "AND extra->>'repeat_seconds' IS NOT NULL AND id = ANY($2::bigint[])"
)

# Advisory-lock class id for the recurring cap (see create_reminder_timer).
# The TWO-ARGUMENT form of pg_advisory_xact_lock has a key space entirely
# separate from the one-argument bigint form tools/privacy.py locks avatar
# history on, so this lock provably cannot collide with any other in the bot.
# The second half is the user id folded into int4; a fold collision only ever
# costs two unrelated members microseconds on a command neither runs often.
_RECURRING_LOCK_CLASS = 0x52454D49  # 'REMI'
_INT4_FOLD = 2147483647

TIMER_CLAIM_TIMEOUT_MINUTES = 5
TIMER_RETRY_MAX_SECONDS = 3600

# Delivery semantics split by event (see dispatch_timers):
#
# * DURABLE_TIMER_EVENTS use claim -> deliver -> delete with bounded retries.
#   The action MUST be idempotent (a re-fire is harmless) and losing a firing
#   is worse than doubling it. Only the tempban unban qualifies: a missed unban
#   is a permanent ban, and the unban is idempotent through call_timer's
#   NotFound guard, so at-least-once is safe and durability is valuable.
# * Every other event (reminders, and the generic ``*_timer_complete`` dispatch
#   used by announcements/temprole) uses DELETE-as-atomic-claim BEFORE delivery
#   (at-most-once). Those side effects are NOT idempotent - a doubled
#   announcement or temprole re-fire is user-visible - so a crash mid-delivery
#   must lose the firing, never double it. Reminders being posted (MAX_POSTING at
#   most) are given UNLOAD_SECONDS to finish when the bot stops.
DURABLE_TIMER_EVENTS = frozenset({"tempban"})

# Channels where a reminder is being posted at the same time.
MAX_POSTING = 10
# What a stop leaves them to finish.
UNLOAD_SECONDS = 5.0

# A durable timer that keeps failing is retried with exponential backoff up to
# this many attempts; on exhaustion the row is dead-lettered (deleted + logged)
# so a permanently Forbidden action cannot retry for eternity.
MAX_TIMER_ATTEMPTS = 12

# dispatch_timers is the only background worker in the bot started as a bare
# create_task with no done callback to notice if it dies. Its own while loop
# already catches every plain Exception and keeps going (see dispatch_timers),
# so in practice the task only ends via cancellation or the bot closing - but
# that is an invariant of today's code, not a law of physics, so the done
# callback below is a backstop: if the task EVER ends with an exception that
# escaped the loop, it is logged loudly and the dispatcher is restarted rather
# than silently leaving reminders (and tempban unbans) stopped for the rest of
# the process life. The backoff is exponential starting here...
DISPATCH_RESTART_BACKOFF_INITIAL = 5
# ...capped here, so a crash loop (e.g. a permanently broken DB pool) cannot
# spin the event loop with restarts more often than once every 5 minutes.
DISPATCH_RESTART_BACKOFF_MAX = 300
# A dispatcher that stayed up at least this long before dying is treated as
# having recovered: the NEXT crash starts the backoff over at the initial
# delay instead of inheriting however far an earlier crash loop had climbed.
DISPATCH_RESTART_HEALTHY_SECONDS = 300


def _author_mention_only(author_id):
    """The single-entry ``users=`` list a reminder delivery may ping.

    ``[]`` (no user mention resolves) rather than a raise when the id is
    missing or corrupt: the delivery it guards happens after the row has
    already been deleted, so nothing here may cost a firing. An unresolvable
    id also cannot produce a working ``<@...>`` tag in the body anyway.
    """
    try:
        return [discord.Object(id=int(author_id))]
    except (TypeError, ValueError):
        return []


class ReminderUndeliverable(Exception):
    """This reminder must not be delivered right now.

    Raised rather than swallowed because the delivery shapes have to answer it
    differently: a one-shot is simply dropped (its row is already gone), while a
    RECURRING one has a next occurrence its claim already committed. Carrying
    that distinction in the return value of ``call_timer`` would let a future
    caller ignore it by accident; an exception cannot be ignored silently.

    ``terminal`` says whether the SERIES dies with this firing. True means the
    cause is permanent and nothing will ever make the next occurrence
    deliverable (the channel is gone; the author left the guild), so the
    committed next occurrence is unwound or the series re-fires for ever. False
    means only THIS occurrence is undeliverable and the series is left alone -
    the difference between "there is nobody to remind" and "not today".

    ``reason`` is what the operator log says, so every subclass names one.
    """

    reason = "it can no longer be delivered"
    terminal = True


class ReminderChannelGone(ReminderUndeliverable):
    """A reminder's target channel no longer exists (a 404 on fetch_channel)."""

    reason = "its channel no longer exists"


class ReminderGuildGone(ReminderUndeliverable):
    """The bot is no longer in the guild a reminder's channel belongs to.

    Discord answers ``fetch_channel`` with a 403, not a 404, once the bot has
    been removed from a guild, so :class:`ReminderChannelGone` never fires
    there. Only raised when the bot is ready and the guild is absent from its
    cache (see :meth:`Reminder._left_guild`).
    """

    reason = "the bot is no longer in its server"


class ReminderAudienceGone(ReminderUndeliverable):
    """The author is no longer in the guild, so nobody is left to remind.

    They left, or were kicked or banned. A reminder is a self-addressed message
    that happens to be delivered in public, and it PINGS its author every time.
    Left unchecked, a banned member keeps being announced and mentioned, on a
    schedule, in a room they can no longer even open - which is a standing
    notification pointed at somebody the server has already shown the door, and
    the one party who could cancel it is the one party who can no longer reach
    ``/reminders``.

    TERMINAL, and only on proof: the sole thing that reaches this class is a
    REST 404 on ``fetch_member`` (see :meth:`Reminder._audience_gone`).
    """

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class ReminderChannelHidden(ReminderUndeliverable):
    """The author cannot currently SEE the channel this reminder is posted in, or,
    for a repeating one, WRITE there.

    NOT terminal, and that is the whole point of the class existing. Losing
    ``view_channel`` is not losing your membership: a moderator locking a channel
    down for an afternoon, an ongoing raid lockdown, a role handed out at 9am and
    back at 5pm all read identically at fire time. Ending the series there would
    silently and permanently delete every recurring reminder everyone had in that
    room, with no notice to anybody - a moderator's temporary decision destroying
    members' data, discovered only by its absence.

    So this firing is skipped and the series lives: when the channel opens again,
    the next occurrence simply delivers. The one-shot case still loses its
    delivery (its row was already claimed and deleted, which is the at-most-once
    contract this whole path is built on), and the skip is logged either way.
    """

    terminal = False

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def timer_retry_delay(attempts):
    """Return the bounded exponential retry delay after a delivery failure."""
    return min(60 * (2 ** max(0, attempts)), TIMER_RETRY_MAX_SECONDS)


def format_interval(seconds):
    """A localized 'every 2 days' label for a recurrence interval.

    The unit choice is the store's pure ``split_interval`` (coarsest exact unit);
    only the pluralisation lives here, through ``ngettext`` so languages with
    other plural rules than English get real forms rather than an '(s)' suffix.
    """
    unit, count = reminders_tool.split_interval(seconds)
    if unit == "week":
        return ngettext("every week", "every {count} weeks", count).format(count=count)
    if unit == "day":
        return ngettext("every day", "every {count} days", count).format(count=count)
    if unit == "hour":
        return ngettext("every hour", "every {count} hours", count).format(count=count)
    if unit == "minute":
        return ngettext(
            "every minute", "every {count} minutes", count
        ).format(count=count)
    return ngettext(
        "every second", "every {count} seconds", count
    ).format(count=count)


def repeat_problem_message(problem):
    """The user-facing explanation for a rejected repeat interval.

    Mirrors the ``problem`` codes ``reminders_store.parse_repeat`` returns, kept
    out of that module so the parsing stays free of any i18n dependency.
    """
    if problem == "too_short":
        return _(
            "I can only repeat a reminder once an hour at most. Try `hourly` "
            "or something longer like `2d`."
        )
    if problem == "too_long":
        return _("I can only repeat a reminder for up to a year - try `365d` or less.")
    return _(
        "I couldn't understand that repeat interval. Try `hourly`, `daily`, "
        "`weekly`, or a duration like `2d` or `12h`."
    )


def recurring_limit_message(max_recurring_reminders=MAX_RECURRING_REMINDERS):
    """The refusal shown when a member is already at the recurring cap.

    ``max_recurring_reminders`` defaults to the FREE value for callers (and
    tests) that do not pass one; both surfaces that call this (the modal and
    the command) always pass the caller's EFFECTIVE cap
    (``tools.premium.resolve_user_limits(bot, user_id).max_recurring_reminders``).
    """
    return _(
        "You already have {count} repeating reminders - cancel one with "
        "`/reminders` before adding another."
    ).format(count=max_recurring_reminders)


def clip_reminder_message(message):
    """``message`` cut to :data:`MAX_REMINDER_MESSAGE` with a ``...`` marker.

    New reminders are refused past the cap, but rows stored before it existed
    can be longer, and their delivery must still fit in one message. Text
    within the cap is returned untouched (``truncate`` would also strip it).
    """
    if not isinstance(message, str) or len(message) <= MAX_REMINDER_MESSAGE:
        return message
    return reminders_tool.truncate(message, MAX_REMINDER_MESSAGE)


def reminder_confirmation(dt, message, repeat_seconds, *, clock=False):
    """The 'Okay, reminding you ...' acknowledgement, shared by both surfaces.

    The one-shot wording is untouched (same msgid, same arguments as before this
    feature existed); a recurring reminder gets its own sentence carrying the
    interval, so nobody has to guess whether the repeat was accepted.

    ``clock``: an hour was given ("at 6pm"), so the hour understood is said,
    with the way to change the zone it was read in.
    """
    when = discord.utils.format_dt(dt, "R")
    message = clip_reminder_message(message)
    if repeat_seconds is None:
        text = _("Okay, reminding you {when}: {message}").format(
            when=when, message=message
        )
    else:
        text = _("Okay, reminding you {when} and then {interval}: {message}").format(
            when=when, interval=format_interval(repeat_seconds), message=message
        )
    if clock:
        text += "\n" + _(
            "-# Set for {time} ({offset}). Not your time zone? Use `/language timezone`."
        ).format(time=f"{dt:%H:%M}", offset=timezones.offset(dt))
    return text


def recurrence_extra(repeat_seconds):
    """The ``extra`` fragment that turns a new timer into a recurring series.

    Empty for a one-shot, so ``create_timer`` receives exactly the keyword
    arguments it always did and the stored JSON of a non-repeating reminder is
    byte-identical to what this feature replaced.
    """
    if repeat_seconds is None:
        return {}
    return {"repeat_seconds": repeat_seconds, "occurrence": 1}


class RemindModal(LocaleModal):
    """Interactive reminder form: a short "When" and a paragraph "Message".

    The "When" field is parsed with the cog's own time parsing (ShortTime for
    relative/absolute inputs, falling back to FutureTime for natural language),
    then the same "reminder" timer row the text command creates is inserted.
    """

    def __init__(self, cog, channel_id, author_id, guild_id=None, repeat=None):
        super().__init__(title=_("Set a reminder"))
        self.cog = cog
        self.channel_id = channel_id
        self.author_id = author_id
        self.guild_id = guild_id
        # Prefilled when /remind was invoked with a repeat but no time, so the
        # option the member already picked is not silently lost to the form.
        self.repeat_default = (repeat or "").strip()[:32] or None

        self.when_input = discord.ui.TextInput(
            label=_("When"),
            placeholder=_("e.g. 10m, tomorrow at 6pm, or a <t:...> tag"),
            style=discord.TextStyle.short,
            required=True,
            max_length=100,
        )
        self.add_item(self.when_input)

        self.message_input = discord.ui.TextInput(
            label=_("Message"),
            placeholder=_("What should I remind you about?"),
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=MAX_REMINDER_MESSAGE,
        )
        self.add_item(self.message_input)

        # Optional third field: leaving it blank keeps the historical one-shot
        # behaviour exactly. It exists mainly for the prefix surface, which
        # cannot pass the slash command's `repeat` option.
        self.repeat_input = discord.ui.TextInput(
            label=_("Repeat (optional)"),
            placeholder=_("hourly, daily, weekly, or e.g. 2d - blank for once"),
            style=discord.TextStyle.short,
            required=False,
            max_length=32,
            default=self.repeat_default,
        )
        self.add_item(self.repeat_input)

    async def on_submit(self, interaction):
        when_raw = (self.when_input.value or "").strip()
        message = (self.message_input.value or "").strip() or _(
            DEFAULT_REMINDER_MESSAGE
        )

        repeat_seconds, problem = reminders_tool.parse_repeat(
            self.repeat_input.value
        )
        if problem is not None:
            return await interaction.response.send_message(
                repeat_problem_message(problem), ephemeral=True
            )

        tzinfo = await self.cog.get_tzinfo(
            interaction.user.id, getattr(interaction, "locale", None)
        )
        now = interaction.created_at.astimezone(tzinfo)

        # A pasted Discord timestamp token wins outright (UTC); otherwise fall
        # back to the short form and natural language of FutureTime.
        dt = parse_timestamp_token(when_raw)
        clock = False
        if dt is None:
            try:
                read = FutureTime(when_raw, now=now, tzinfo=tzinfo)
                dt, clock = read.dt, read.clock
            except commands.BadArgument as error:
                # "In the past" is not the same mistake as "not understood".
                text = str(error)
                if text != past_time():
                    text = _(
                        "I couldn't understand that time. Try something like "
                        "`10m`, `tomorrow at 6pm`, or `in 3 days`."
                    )
                return await interaction.response.send_message(text, ephemeral=True)
        else:
            dt = dt.astimezone(tzinfo)

        if dt.astimezone(datetime.timezone.utc) <= interaction.created_at:
            return await interaction.response.send_message(
                _("That time is in the past. Give me a moment in the future."),
                ephemeral=True,
            )

        # Effective caps (M4c): the free values unless this user has Pack
        # Confort - see tools.premium.UserLimits.max_pending_reminders/
        # max_recurring_reminders.
        limits = premium.resolve_user_limits(self.cog.bot, self.author_id)
        already_top_tier = premium_upsell.is_user_already_top_tier(
            self.cog.bot, self.author_id
        )
        if (
            await self.cog._pending_reminder_count(self.author_id)
            >= limits.max_pending_reminders
        ):
            text = _(
                "You already have {count} reminders pending - wait for some "
                "to fire before adding more."
            ).format(count=limits.max_pending_reminders)
            upsell = await premium_upsell.for_user_refusal(
                self.cog.bot,
                limit_key="reminders_pending",
                person_id=self.author_id,
                already_top_tier=already_top_tier,
                benefit=str(premium.USER_PREMIUM.max_pending_reminders),
            )
            send_kwargs = {"ephemeral": True}
            if upsell is not None:
                text = text + "\n" + upsell.line
                view = upsell.view()
                if view is not None:
                    send_kwargs["view"] = view
            return await interaction.response.send_message(text, **send_kwargs)

        # The recurring cap is enforced BY the insert (one locked count-and-
        # insert), not by a separate read before it, so two concurrent submits
        # cannot both squeeze past a cap they each read as clear.
        created = await self.cog.create_reminder_timer(
            dt,
            repeat_seconds=repeat_seconds,
            **(reminders_tool.wall_clock(dt, repeat_seconds) if clock else {}),
            author_id=self.author_id,
            channel_id=self.channel_id,
            guild_id=self.guild_id,
            message=message,
        )
        if created is None:
            text = recurring_limit_message(limits.max_recurring_reminders)
            upsell = await premium_upsell.for_user_refusal(
                self.cog.bot,
                limit_key="reminders_recurring",
                person_id=self.author_id,
                already_top_tier=already_top_tier,
                benefit=str(premium.USER_PREMIUM.max_recurring_reminders),
            )
            send_kwargs = {"ephemeral": True}
            if upsell is not None:
                text = text + "\n" + upsell.line
                view = upsell.view()
                if view is not None:
                    send_kwargs["view"] = view
            return await interaction.response.send_message(text, **send_kwargs)

        await interaction.response.send_message(
            reminder_confirmation(dt, message, repeat_seconds, clock=clock),
            ephemeral=True,
            # The modal body is stored verbatim (the prefix surface defangs
            # its own through clean_content), so this echo carries raw user
            # text. Nothing in an acknowledgement needs to ping anyone.
            allowed_mentions=discord.AllowedMentions.none(),
        )


class RemindLauncherView(AuthorView):
    """A single button that opens the reminder modal (prefix-command path).

    Prefix invocations have no interaction to open a modal with, so the command
    posts this view and the author clicks the button to summon the modal.
    """

    def __init__(
        self, cog, author_id, channel_id, guild_id=None, timeout=180, repeat=None
    ):
        super().__init__(
            author_id, timeout=timeout, deny_message="This prompt isn't for you."
        )
        self.cog = cog
        self.channel_id = channel_id
        self.guild_id = guild_id
        self.repeat = repeat

        button = discord.ui.Button(
            label=_("Set a reminder"),
            style=discord.ButtonStyle.primary,
            emoji="\N{ALARM CLOCK}",
        )
        button.callback = self._open
        self.add_item(button)

    async def _open(self, interaction):
        await interaction.response.send_modal(
            RemindModal(
                self.cog,
                self.channel_id,
                self.author_id,
                self.guild_id,
                repeat=self.repeat,
            )
        )


class _RemPagerButton(discord.ui.Button):
    """A reminders-card pager button whose click delegates to a bound handler.

    Components V2 layouts cannot use the ``@discord.ui.button`` decorator
    (buttons live inside :class:`discord.ui.ActionRow` children), so Prev/Next
    are plain instances that forward their click to a coroutine on the owning
    card - the same shape as the leveling cog's ``_PagerButton``.
    """

    def __init__(self, handler, **kwargs):
        super().__init__(**kwargs)
        self._handler = handler

    async def callback(self, interaction):
        await self._handler(interaction)


class _CancelSelect(discord.ui.Select):
    """Dropdown of the visible page's reminders; picking one cancels it.

    Confirm-less by design (a cancel is trivially reversible - just re-run
    ``/remind``), so the pick deletes the timer and the card re-renders in
    place. Labels are the truncated reminder text; the description carries the
    relative fire time so a member can tell two same-worded reminders apart.
    """

    def __init__(self, card, page_reminders):
        self._owner = card
        options = []
        for r in page_reminders:
            label = reminders_tool.truncate(
                r["message"], reminders_tool.SELECT_LABEL_MAX
            ) or _("(no text)")
            when = human_timedelta(r["expires"])
            options.append(
                discord.SelectOption(
                    label=label,
                    value=str(r["id"]),
                    description=_("in {when}").format(when=when)[
                        : reminders_tool.SELECT_LABEL_MAX
                    ],
                )
            )
        super().__init__(
            placeholder=_("Cancel a reminder..."),
            options=options
            or [discord.SelectOption(label=_("(nothing to cancel)"), value="_none")],
            disabled=not options,
        )

    async def callback(self, interaction):
        try:
            value = self.values[0]
            if value == "_none":
                return await interaction.response.defer()
            await self._owner._cancel(interaction, int(value))
        except Exception:
            log.exception("Reminder cancel select failed")


def _series_created(row):
    """When a recurring series was first created: ``series_created`` from
    ``extra`` when present (stable across reinsertions), else the row's own
    ``created``. A malformed value falls back too rather than raising."""
    raw = row.get("series_created")
    if raw:
        try:
            value = datetime.datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            value = None
        if value is not None:
            if value.tzinfo is None:
                value = value.replace(tzinfo=datetime.timezone.utc)
            return value
    return row["created"]


class _KeepSelect(discord.ui.Select):
    """Multi-select of EVERY recurring reminder, choosing which stay active.

    Owner decision (2026-10-07, after a Pack Confort refund): "l'utilisateur
    peut choisir lesquels restent actifs dans sa limite gratuite; sans choix,
    les plus anciens restent actifs selon un ordre stable". Shown by
    :meth:`RemindersCard._build` ONLY when the member currently has at least
    one archived recurring reminder - a member who has never gone over their
    cap sees no change at all (there is nothing to choose between).

    Unlike :class:`_CancelSelect` this is NOT page-scoped: it lists every
    recurring reminder the card holds, across every page, because the choice
    is about the whole series set, not about whichever ten reminders happen
    to be on screen. That is always <= 25 options with no truncation needed:
    ``tools.premium.USER_CEILINGS["max_recurring_reminders"]`` (the ABSOLUTE
    ceiling no recurring count can ever exceed - see RECURRING_ROWS_QUERY's
    own bound) is exactly 25, Discord's own per-select option ceiling.

    Pre-selects whichever reminders are currently ACTIVE (not archived), so
    submitting with no change leaves the classification exactly as it was.
    ``max_values`` is the member's CURRENT effective recurring cap, clamped
    to the option count (never above it - Discord itself would reject that).
    """

    def __init__(self, card, recurring, max_recurring_reminders):
        self._owner = card
        self.candidate_ids = [r["id"] for r in recurring]
        options = [
            discord.SelectOption(
                label=reminders_tool.truncate(
                    r["message"], reminders_tool.SELECT_LABEL_MAX
                )
                or _("(no text)"),
                value=str(r["id"]),
                description=format_interval(r["repeat_seconds"])[
                    : reminders_tool.SELECT_LABEL_MAX
                ],
                default=not r.get("archived"),
            )
            for r in recurring
        ]
        super().__init__(
            placeholder=_("Choose which stay active..."),
            min_values=0,
            max_values=max(1, min(max_recurring_reminders, len(options))),
            options=options,
        )

    async def callback(self, interaction):
        try:
            await self._owner._apply_kept(
                interaction, self.values, self.candidate_ids
            )
        except Exception:
            log.exception("Reminder keep-active select failed")


class RemindersCard(AuthorLayoutView):
    """Paginated Components V2 card of a member's pending reminders.

    One line per reminder (relative fire time, truncated text, the channel it
    fires in), :data:`~cogs.community.reminders_store.REMINDER_PAGE_SIZE` per page, with an
    in-card :class:`_CancelSelect` so cancellation lives right where the list
    is - no separate command. Author-gated through
    :class:`~tools.views.AuthorLayoutView` so only the member who opened it can
    flip pages or cancel (the slash surface is also ephemeral, so it never
    leaks a member's reminders into the channel). The pager row only appears
    past a single page.
    """

    def __init__(self, cog, author_id, reminders, capped, *, timeout=180):
        super().__init__(author_id, timeout=timeout)
        self.cog = cog
        self.reminders = reminders
        self.capped = capped
        self.page = 0
        self._build()

    def _line(self, r):
        """One card line: fire time + text, plus a subtext of context notes.

        The notes row carries where it fires and - for a recurring reminder -
        the repeat glyph and its interval. Composing the subtext from parts
        keeps the msgid count flat (one note per fact) instead of needing one
        combined msgid per combination of facts; a one-shot channel reminder
        still renders exactly the string it always did.
        """
        text = reminders_tool.truncate(
            r["message"], reminders_tool.LINE_TEXT_MAX
        ) or _("(no text)")
        line = _("{when} - {text}").format(
            when=discord.utils.format_dt(r["expires"], "R"), text=text
        )
        notes = []
        if r["channel_id"]:
            notes.append(
                _("in <#{channel}>").format(channel=r["channel_id"])
            )
        if r.get("repeat_seconds"):
            interval_note = "{glyph} {interval}".format(
                glyph=reminders_tool.REPEAT_GLYPH,
                interval=format_interval(r["repeat_seconds"]),
            )
            if r.get("archived"):
                # Marked, not hushed - same "(archived)" wording the
                # favourites / shared server playlists / role menus / voice
                # hubs cards all use (M4a-1/M4a-3/M4c): the series stays
                # listed and cancellable while it sits over its author's
                # effective recurring cap, it just does not fire.
                interval_note += " " + _("(archived)")
            notes.append(interval_note)
        if notes:
            return line + "\n-# " + " - ".join(notes)
        return line

    def _build(self):
        self.clear_items()
        total = len(self.reminders)
        self.page, total_pages, start, end = reminders_tool.paginate(
            total, self.page
        )
        page_reminders = self.reminders[start:end]

        container = discord.ui.Container(accent_colour=random_colour())
        container.add_item(discord.ui.TextDisplay("## " + _("Your reminders")))
        container.add_item(discord.ui.Separator())

        if not self.reminders:
            container.add_item(
                discord.ui.TextDisplay(
                    _(
                        "You have no reminders set. Use `/remind` to add one."
                    )
                )
            )
            self.add_item(container)
            return

        container.add_item(
            discord.ui.TextDisplay(
                "\n".join(self._line(r) for r in page_reminders)
            )
        )
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.ActionRow(_CancelSelect(self, page_reminders)))

        recurring = [r for r in self.reminders if r.get("repeat_seconds")]
        has_archived_recurring = any(
            r.get("archived") for r in recurring
        )
        if has_archived_recurring:
            # Said once, so an archived series does not look like a bug.
            container.add_item(
                discord.ui.TextDisplay(
                    "-# "
                    + _(
                        "Recurring reminders marked (archived) are over your "
                        "current limit: they are paused, not deleted. You can "
                        "still cancel them, and they resume at their next "
                        "time if your limit goes back up."
                    )
                )
            )
            # Owner decision (2026-10-07): the member picks which of their OWN
            # recurring reminders ride out the downgrade, instead of always
            # the oldest. Shown ONLY here - a member who has never gone over
            # their cap has nothing to choose between, so their card stays
            # byte-identical to before this feature existed.
            container.add_item(
                discord.ui.TextDisplay(
                    "-# "
                    + _(
                        "Pick below which recurring reminders stay active "
                        "within your current limit."
                    )
                )
            )
            limits = premium.resolve_user_limits(
                getattr(self.cog, "bot", None), self.author_id
            )
            container.add_item(
                discord.ui.ActionRow(
                    _KeepSelect(self, recurring, limits.max_recurring_reminders)
                )
            )

        footer = _("-# {count} pending").format(
            count=reminders_tool.format_count(total, self.capped)
        )
        if total_pages > 1:
            footer = _("-# Page {page}/{pages} - {count} pending").format(
                page=self.page + 1,
                pages=total_pages,
                count=reminders_tool.format_count(total, self.capped),
            )
        container.add_item(discord.ui.TextDisplay(footer))

        if total_pages > 1:
            container.add_item(
                discord.ui.ActionRow(
                    _RemPagerButton(
                        self._prev,
                        label=_("Prev"),
                        emoji="\N{BLACK LEFT-POINTING TRIANGLE}",
                        style=discord.ButtonStyle.secondary,
                        disabled=self.page <= 0,
                    ),
                    _RemPagerButton(
                        self._next,
                        label=_("Next"),
                        emoji="\N{BLACK RIGHT-POINTING TRIANGLE}",
                        style=discord.ButtonStyle.secondary,
                        disabled=self.page >= total_pages - 1,
                    ),
                )
            )

        self.add_item(container)

    async def _cancel(self, interaction, reminder_id):
        # Confirm-less delete: drop it from the DB (author+type scoped) and from
        # the local list, then re-render in place.
        if await self.cog.cancel_reminder(reminder_id, self.author_id):
            self.reminders = [r for r in self.reminders if r["id"] != reminder_id]
            # Once anything is removed the remaining count is at or below the cap,
            # so the "25+" overflow marker no longer applies.
            self.capped = False
        else:
            # It fired meanwhile: a repeating one goes on under a new id.
            rows, self.capped = await self.cog.list_pending_reminders(self.author_id)
            self.reminders = [r for r in rows if r["id"] != reminder_id]
        self._build()
        await interaction.response.edit_message(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )

    async def _apply_kept(self, interaction, selected_values, candidate_ids):
        """Write the member's "kept" choice from :class:`_KeepSelect`, then
        re-render the card from a fresh read so the (possibly changed)
        archived marks are correct immediately - no restart, no next
        dispatch tick, the same lazy-classification contract every other
        reader of :meth:`Reminder._recurring_archival` already relies on.

        ``selected_values`` is clamped to the member's CURRENT effective
        recurring cap before it is written - not just trusting the
        component's own ``max_values`` as rendered, which can have gone
        stale if the cap dropped between opening this card and submitting
        (a refund landing mid-interaction): the write must never honour more
        "kept" picks than the member is entitled to right now.
        """
        limits = premium.resolve_user_limits(
            getattr(self.cog, "bot", None), self.author_id
        )
        selected_ids = [int(v) for v in selected_values][
            : limits.max_recurring_reminders
        ]
        await self.cog.set_recurring_kept(
            self.author_id, selected_ids, candidate_ids
        )
        self.reminders, self.capped = await self.cog.list_pending_reminders(
            self.author_id
        )
        self._build()
        await interaction.response.edit_message(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )

    async def _prev(self, interaction):
        try:
            self.page -= 1
            self._build()
            await interaction.response.edit_message(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )
        except Exception:
            log.exception("Reminders prev failed")

    async def _next(self, interaction):
        try:
            self.page += 1
            self._build()
            await interaction.response.edit_message(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )
        except Exception:
            log.exception("Reminders next failed")


class Reminder(commands.Cog):
    """Reminders and time-based timers (reminders, temp-bans)."""

    def __init__(self, bot):
        self.bot = bot
        self._have_data = asyncio.Event()
        self._task = None
        self._restart_task = None
        # {channel id: task}, the reminders being posted (see _deliver_aside).
        self._posting = {}
        self._dispatch_backoff = DISPATCH_RESTART_BACKOFF_INITIAL
        self._dispatch_started_at = None

    async def cog_load(self):
        # The seam (``bot.reminder``, read by tools/time.py and several other
        # cogs via get_cog("Reminder")) and the dispatch task both start here,
        # not in __init__: if add_cog fails partway (another cog's cog_load
        # raises, etc.) nothing of this cog's background state should exist -
        # an orphan task with no cog to cancel it, and a seam pointing at a
        # half-added cog, are exactly the failure mode __init__-time startup
        # risked.
        self.bot.reminder = self
        self._start_dispatch_task()

    async def cog_unload(self):
        if self._task is not None:
            self._task.cancel()
        if self._restart_task is not None:
            self._restart_task.cancel()
        # Each has deleted its row already: cut short, its reminder would be lost.
        posting = list(self._posting.values())
        if posting:
            _done, late = await asyncio.wait(posting, timeout=UNLOAD_SECONDS)
            for task in late:
                task.cancel()
            if late:
                log.warning("Stopped while %d reminders were being posted", len(late))
        # Only clear the seam if it is still ours: a cog reload can run a new
        # instance's cog_load before the old instance's cog_unload, and the
        # old instance must not clobber the new one's seam on its way out.
        if self.bot.reminder is self:
            self.bot.reminder = None

    def _start_dispatch_task(self):
        """(Re)launch the dispatch loop and arm its crash-restart callback."""
        self._dispatch_started_at = self.bot.loop.time()
        self._task = self.bot.loop.create_task(self.dispatch_timers())
        self._task.add_done_callback(self._on_dispatch_done)

    def _on_dispatch_done(self, task):
        """Restart the dispatcher if it died, with a bounded backoff.

        A cancelled task (cog_unload, or a reload tearing this instance down)
        must NOT restart - that is a deliberate shutdown, not a crash. A task
        that simply returned (``bot.is_closed()`` went True) needs no restart
        either. Only an exception that escaped dispatch_timers' own loop -
        which should never happen, see the module-level comment - triggers
        the backoff-and-restart path.
        """
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        ran_for = self.bot.loop.time() - self._dispatch_started_at
        if ran_for >= DISPATCH_RESTART_HEALTHY_SECONDS:
            self._dispatch_backoff = DISPATCH_RESTART_BACKOFF_INITIAL
        delay = self._dispatch_backoff
        self._dispatch_backoff = min(
            self._dispatch_backoff * 2, DISPATCH_RESTART_BACKOFF_MAX
        )
        log.exception(
            "Reminder dispatch task crashed after running %.0fs; restarting "
            "in %ss",
            ran_for,
            delay,
            exc_info=exc,
        )
        self._restart_task = self.bot.loop.create_task(self._restart_dispatch(delay))

    async def _restart_dispatch(self, delay):
        await asyncio.sleep(delay)
        self._start_dispatch_task()

    async def get_tzinfo(self, user_id, client_locale=None):
        """The zone this member's clock times are read in (tools/timezones.py)."""
        return await timezones.resolve(self.bot.db_pool, user_id, client_locale)

    async def _send_with_upsell(
        self, ctx, text, *, limit_key, benefit, already_top_tier, is_slash
    ):
        """Send a prefix/hybrid refusal's ``text``, with the upsell line (and,
        on slash, a button) riding along.

        Prefix (``is_slash=False``): never ephemeral, so the extra line is
        appended to the SAME plain message, and no button is ever offered -
        the plan's own rule for a surface with no component support.

        Slash: ``ctx.send`` here has no ``ephemeral=True`` (this command's
        base refusal is PUBLIC), so the upsell cannot ride the same reply -
        it goes out as a SEPARATE ephemeral followup instead, after the
        public refusal, never merged into it.
        """
        upsell = await premium_upsell.for_user_refusal(
            self.bot,
            limit_key=limit_key,
            person_id=ctx.author.id,
            already_top_tier=already_top_tier,
            benefit=str(benefit),
            allow_button=is_slash,
        )
        if upsell is None:
            return await ctx.send(text)
        if not is_slash:
            return await ctx.send(text + "\n" + upsell.line)
        await ctx.send(text)
        followup_kwargs = {"ephemeral": True}
        view = upsell.view()
        if view is not None:
            followup_kwargs["view"] = view
        await ctx.interaction.followup.send(upsell.line, **followup_kwargs)

    async def _pending_reminder_count(self, user_id):
        """How many reminders this user currently has queued."""
        return (
            await self.bot.db_pool.fetchval(
                "SELECT COUNT(*) FROM timers "
                "WHERE event = 'reminder' AND extra->>'author_id' = $1",
                str(user_id),
            )
            or 0
        )

    async def _pending_recurring_count(self, user_id, connection=None):
        """How many RECURRING reminders this user currently has queued.

        ``connection`` runs the count on a caller-held connection, which is how
        :meth:`create_reminder_timer` counts inside its lock; the default reads
        through the pool.

        Cost: the same ``timers_reminder_author_idx (event, (extra->>'author_id'),
        expires)`` the pending-count guard already rides. Both predicates are
        equality on the index's leading columns, so Postgres walks only this
        user's own entries - bounded by :data:`MAX_PENDING_REMINDERS` (25) - and
        rechecks ``repeat_seconds`` on those few heap rows (``extra`` is not in
        the index, so this is not an index-only scan). At 1000+ guilds the scan
        width is a function of one user's cap, never of the table size, so no
        new index is warranted.
        """
        executor = connection if connection is not None else self.bot.db_pool
        return await executor.fetchval(RECURRING_COUNT_QUERY, str(user_id)) or 0

    async def _recurring_limit_reached(
        self, user_id, connection=None, *, max_recurring_reminders=MAX_RECURRING_REMINDERS
    ):
        """True when this user cannot add another recurring reminder.

        ``max_recurring_reminders`` defaults to the FREE value for callers
        (and tests) that do not pass one; :meth:`create_reminder_timer`
        always passes the caller's EFFECTIVE cap.
        """
        return (
            await self._pending_recurring_count(user_id, connection)
            >= max_recurring_reminders
        )

    async def _recurring_archival(self, user_id, connection=None):
        """Classify this user's recurring reminders for archival (M4c).

        ONE query, bounded and cheap: at most
        ``premium.USER_CEILINGS["max_recurring_reminders"]`` rows for this ONE
        user, over the same ``timers_reminder_author_idx (event,
        (extra->>'author_id'), expires)`` the pending-count guard already
        rides (see :meth:`_pending_recurring_count`'s own cost note). Called
        once per DUE recurring reminder by the dispatcher - never once per
        tick, never once per user per tick (see :meth:`_deliver_at_most_once`)
        - and once per ``/reminders`` list render (only when the user has at
        least one recurring row at all).

        Pure classification handed to :func:`tools.premium_archive.classify`,
        keyed by the timer row's own ``id`` (the surrogate key every
        cancel/dispatch lookup already uses), ordered kept-first then oldest
        ``created`` first (:func:`tools.premium_archive.classify`'s own
        order). ``kept`` (owner decision 2026-10-07, :class:`_KeepSelect`)
        comes straight off ``extra->>'kept'`` - absent/anything other than
        the literal text ``'true'`` reads as not-kept, which is also exactly
        what every row written before this feature existed, and every row no
        member has ever touched the picker for, already carries: the oldest-
        first behaviour is unchanged until a member makes an explicit choice.
        A series re-inserts a FRESH row (a new id, a fresh ``created``) every
        time it fires, so "oldest" is read from ``extra->>'series_created'``,
        the creation time of the series' FIRST row, carried over by
        :meth:`_claim_and_reschedule` (falling back to ``created`` for a row
        written before that key existed). Ordering by the row's own
        ``created`` would rotate the active set: every firing would make its
        series the newest and hand its slot to an archived one. ``kept`` also
        survives that reinsertion (:meth:`_claim_and_reschedule` copies the
        whole ``extra`` dict - ``kept`` included - onto the next occurrence's
        row), so a member's choice keeps winning its series the active slot
        occurrence after occurrence, not just for the one row that was
        active when they made it.
        """
        executor = connection if connection is not None else self.bot.db_pool
        rows = await executor.fetch(
            RECURRING_ROWS_QUERY,
            str(user_id),
            premium.USER_CEILINGS["max_recurring_reminders"],
        )
        resources = [
            {
                "id": row["id"],
                "created_at": _series_created(row),
                "kept": row.get("kept") == "true",
            }
            for row in rows
        ]
        limits = premium.resolve_user_limits(self.bot, user_id)
        return classify_archival(resources, limits.max_recurring_reminders)

    async def set_recurring_kept(self, user_id, kept_ids, candidate_ids):
        """Write this member's own recurring "kept" choice (owner decision,
        2026-10-07: a refunded Pack Confort member picks which of their own
        recurring reminders ride out the downgrade; with no choice, the
        existing oldest-first/stable order is unchanged).

        ``kept_ids`` get ``kept=true``; every OTHER id in ``candidate_ids``
        (the full set :class:`_KeepSelect` presented - never an id outside
        it, so a stale or tampered value can only ever touch a reminder the
        member was actually shown) gets ``kept=false`` - explicit, not
        merely absent, so a member who UNchecks a previously-kept series
        reliably loses that priority rather than relying on an older value
        happening to still be absent.

        AUTHOR-SCOPED, never trusting the id alone: both halves run through
        :data:`SET_RECURRING_KEPT_QUERY`'s ``extra->>'author_id' = $1``
        predicate (plus ``event = 'reminder'`` and a live
        ``repeat_seconds``), the same scoping ``cancel_reminder``'s DELETE
        already uses - another member's reminders can never be touched by
        this call, whatever ``kept_ids``/``candidate_ids`` the caller
        (already clamped to the caller's OWN effective cap - see
        :class:`_KeepSelect`) hands it.

        ONE transaction for both writes, so a crash between them can never
        leave a reminder in neither state. Touches only ``extra``'s
        ``kept`` key - never ``expires`` - so this can NEVER cause a
        delivery burst: a series moving from archived to active simply
        resumes at whatever future occurrence its ``expires`` already
        pointed to (:meth:`_deliver_archived_recurring` kept it moving
        forward the whole time it sat archived), through the ordinary
        :meth:`_deliver_at_most_once` path, exactly like reinstatement via a
        renewed Pack Confort already works.
        """
        kept_ids = {int(i) for i in kept_ids}
        candidate_ids = [int(i) for i in candidate_ids]
        cleared_ids = [i for i in candidate_ids if i not in kept_ids]
        async with self.bot.db_pool.acquire() as conn:
            async with conn.transaction():
                if kept_ids:
                    await conn.execute(
                        SET_RECURRING_KEPT_QUERY,
                        str(user_id),
                        list(kept_ids),
                        "true",
                    )
                if cleared_ids:
                    await conn.execute(
                        SET_RECURRING_KEPT_QUERY,
                        str(user_id),
                        cleared_ids,
                        "false",
                    )

    async def list_pending_reminders(self, user_id):
        """This user's pending reminders, soonest first, bounded and parsed.

        Scoped to ``event = 'reminder'`` AND this author (never a tempban or any
        other timer event).

        Bounded by the ABSOLUTE safety ceiling
        (``premium.USER_CEILINGS["max_pending_reminders"]``), not by the free
        :data:`REMINDER_LIST_CAP` (M4c, .claude/plans/monetisation/4-plan-retenu.md):
        a Pack Confort user can have up to :data:`tools.premium.USER_PREMIUM`'s 60
        pending, and a one-shot is NEVER archived (see MAX_PENDING_REMINDERS's own
        "OWNER DECISION" comment), so every one of them must stay visible and
        cancellable here regardless of today's effective cap - the same
        "fetch bounded by the ceiling, not the current cap" shape
        ``Music._fetch_favourites`` already uses. Fetches one row past that
        ceiling so the caller can still tell "exactly the ceiling" from "more
        than the ceiling" and render the overflow rather than silently dropping
        rows - a defensive case :meth:`create_reminder_timer`'s own guard should
        make unreachable (it never lets a user's pending count exceed their
        effective cap, itself clamped to this same ceiling), kept as a backstop
        rather than an unbounded fetch. Returns ``(reminders, capped)`` where
        each reminder is a plain dict
        (``id``/``expires``/``channel_id``/``message``/``event``) and ``capped``
        is True when the user has more pending than the ceiling.

        A FREE user (<=25 pending) sees byte-identical rows and ``capped`` to
        before this fix: the ceiling is well above 25, so nothing here changes
        for them.
        """
        list_cap = premium.USER_CEILINGS["max_pending_reminders"]
        rows = await self.bot.db_pool.fetch(
            "SELECT id, expires, extra FROM timers "
            "WHERE event = 'reminder' AND extra->>'author_id' = $1 "
            "ORDER BY expires ASC LIMIT $2",
            str(user_id),
            list_cap + 1,
        )
        parsed = []
        recurring_seen = False
        for row in rows:
            extra = reminders_tool.parse_extra(row["extra"])
            repeat_seconds = reminders_tool.recurrence_seconds(extra)
            if repeat_seconds is not None:
                recurring_seen = True
            parsed.append(
                {
                    "id": row["id"],
                    "expires": row["expires"],
                    "channel_id": extra.get("channel_id"),
                    "message": extra.get("message") or "",
                    "event": "reminder",
                    # None for a one-shot; the card only marks a line when set.
                    "repeat_seconds": repeat_seconds,
                }
            )
        # Archived marking (M4c): only paid for when at least one row is
        # recurring at all - a user with only one-shot reminders (never
        # archived - see MAX_PENDING_REMINDERS's own "OWNER DECISION" comment)
        # never pays this extra query.
        if recurring_seen:
            archival = await self._recurring_archival(user_id)
            for reminder in parsed:
                reminder["archived"] = (
                    reminder["repeat_seconds"] is not None
                    and not archival.is_active(reminder["id"])
                )
        else:
            for reminder in parsed:
                reminder["archived"] = False
        # Defensive type scoping on top of the SQL filter, then apply the cap.
        parsed = reminders_tool.filter_reminders(parsed)
        capped = len(parsed) > list_cap
        return parsed[:list_cap], capped

    async def cancel_reminder(self, reminder_id, user_id):
        """Delete one of ``user_id``'s own reminders; return True if it existed.

        The DELETE is scoped to ``event = 'reminder'`` AND this author, so a user
        can only ever cancel their OWN reminders and never another timer type
        (e.g. a moderation tempban). A claimed reminder cannot be cancelled
        because delivery has already started. If this removes the row the loop
        is currently sleeping on, we wake the loop so it re-sleeps against the
        new earliest timer. Returns False when the row was already gone, already
        claimed, or a previous cancel removed it.

        For a RECURRING reminder this cancels the whole series, with no extra
        code: a series is never more than one pending row (the next occurrence
        is only inserted when the current one fires), so deleting that row is
        deleting the series. Cancelling mid-delivery is the one race the
        ``claimed_at IS NULL`` guard leaves - and the recurring dispatch path
        deletes and re-inserts inside a single transaction, so the cancel either
        wins outright (nothing fires, nothing is rescheduled) or loses to a
        delivery that has already committed the next occurrence, which the user
        can then cancel again.
        """
        row = await self.bot.db_pool.fetchrow(
            "DELETE FROM timers WHERE id = $1 AND event = 'reminder' "
            "AND extra->>'author_id' = $2 AND claimed_at IS NULL RETURNING id",
            reminder_id,
            str(user_id),
        )
        if row is not None:
            # Wake the dispatch loop: the earliest timer may have just changed,
            # so it should re-read and re-sleep. Harmless (an extra wakeup) even
            # when the cancelled reminder was not the one being awaited.
            self._have_data.set()
            return True
        return False

    async def create_reminder_timer(self, when, *, repeat_seconds=None, **extra):
        """Create a reminder timer; return the row, or None if the cap refused it.

        THE creation entry point for both surfaces (the command and the modal).
        A one-shot goes straight to :meth:`create_timer` and is byte-identical to
        what it always was - the recurrence keys are absent and no cap is
        consulted at all.

        A RECURRING one counts and inserts under one per-user advisory lock,
        instead of the check-then-act the pending cap uses, because the two caps
        fail differently. A one-shot that slips past its cap fires once and is
        gone, so the overshoot drains itself. A recurring one re-inserts itself
        for ever and nothing re-checks the cap afterwards, so a single burst of
        concurrent `/remind ... repeat:` calls would park that member above the
        ceiling permanently. The lock closes that window outright rather than
        merely narrowing it: a plain guarded INSERT would still let two
        READ COMMITTED snapshots miss each other's uncommitted row.

        Scale note: the lock is transaction-scoped (released by COMMIT/ROLLBACK,
        never leaked), keyed by THIS member, and taken only on the recurring
        creation path - a rare, human-paced command. Two members never wait on
        each other, so it adds no contention at 1000+ guilds.
        """
        if repeat_seconds is None:
            return await self.create_timer(when, "reminder", **extra)

        user_id = extra["author_id"]
        # Effective cap (M4c): the free value unless this user has Pack
        # Confort - see tools.premium.UserLimits.max_recurring_reminders.
        # Resolved OUTSIDE the lock/transaction below: it is a synchronous,
        # I/O-free dict lookup (EntitlementCache.for_user), so there is
        # nothing to hold the advisory lock any longer for.
        max_recurring_reminders = premium.resolve_user_limits(
            self.bot, user_id
        ).max_recurring_reminders
        async with self.bot.db_pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock($1, $2)",
                    _RECURRING_LOCK_CLASS,
                    user_id % _INT4_FOLD,
                )
                if await self._recurring_limit_reached(
                    user_id, conn, max_recurring_reminders=max_recurring_reminders
                ):
                    return None
                row = await conn.fetchrow(
                    "INSERT INTO timers(event, expires, created, extra) "
                    "VALUES($1, $2, $3, $4::jsonb) RETURNING id",
                    "reminder",
                    when,
                    datetime.datetime.now(datetime.timezone.utc),
                    json.dumps({**extra, **recurrence_extra(repeat_seconds)}),
                )
        self._have_data.set()
        return row

    async def create_timer(self, when, event, **extra):
        row = await self.bot.db_pool.fetchrow(
            "INSERT INTO timers(event, expires, created, extra) "
            "VALUES($1, $2, $3, $4::jsonb) RETURNING id",
            event,
            when,
            datetime.datetime.now(datetime.timezone.utc),
            json.dumps(extra),
        )
        self._have_data.set()
        return row

    async def get_active_timer(self):
        """The next timer, leaving aside the reminders that wait for their channel."""
        return await self.bot.db_pool.fetchrow(
            "SELECT * FROM timers WHERE (claimed_at IS NULL "
            "OR claimed_at < now() - interval '5 minutes') "
            "AND NOT (event = 'reminder' AND "
            "($1 OR COALESCE(extra->>'channel_id', '') = ANY($2::text[]))) "
            "ORDER BY expires LIMIT 1",
            len(self._posting) >= MAX_POSTING,
            list(self._posting),
        )

    def _deliver_aside(self, row):
        """Post a reminder without making every other timer of the bot wait for it.

        One at a time per channel, where Discord slows down, and it is only claimed when
        its turn comes: a stop never loses the ones still waiting.
        """
        channel = str(reminders_tool.parse_extra(row["extra"]).get("channel_id") or "")

        async def deliver():
            try:
                await self._deliver_at_most_once(row)
            except Exception:
                # Still due when the claim itself failed: not again at once.
                log.exception("Error while delivering reminder %s", row["id"])
                await asyncio.sleep(5)
            finally:
                self._posting.pop(channel, None)
                self._have_data.set()

        self._posting[channel] = asyncio.create_task(deliver())

    async def dispatch_timers(self):
        await self.bot.wait_until_ready()
        while not self.bot.is_closed():
            try:
                self._have_data.clear()
                row = await self.get_active_timer()
                if row is None:
                    await self._have_data.wait()
                    continue

                now = datetime.datetime.now(datetime.timezone.utc)
                delta = (row["expires"] - now).total_seconds()
                if delta > 0:
                    try:
                        await asyncio.wait_for(
                            self._have_data.wait(), timeout=min(delta, 86400)
                        )
                    except asyncio.TimeoutError:
                        pass
                    continue

                # Two delivery contracts, chosen by event (see
                # DURABLE_TIMER_EVENTS). Tempbans take the durable claim ->
                # deliver -> delete path with bounded retries; everything else
                # takes the at-most-once DELETE-as-claim path.
                if row["event"] in DURABLE_TIMER_EVENTS:
                    await self._deliver_durable(row)
                elif row["event"] == "reminder":
                    self._deliver_aside(row)
                else:
                    await self._deliver_at_most_once(row)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Error while dispatching timers")
                await asyncio.sleep(5)

    async def _recurring_due_row_is_archived(self, row):
        """True when the DUE recurring reminder ``row`` is over its author's cap.

        ONE query (:meth:`_recurring_archival`), paid only for a row the
        dispatcher is ABOUT to deliver - never once per tick, never once per
        user per tick: :meth:`dispatch_timers` only ever holds a single
        candidate row (the globally-earliest due timer,
        ``get_active_timer``'s ``ORDER BY expires LIMIT 1``), so this runs at
        most once per ACTUAL occurrence of ONE recurring series, i.e. at the
        series' own interval (once an hour for an hourly reminder), not once
        per dispatcher wakeup.
        """
        author_id = reminders_tool.parse_extra(row["extra"]).get("author_id")
        if author_id is None:
            return False
        archival = await self._recurring_archival(author_id)
        return not archival.is_active(row["id"])

    async def _deliver_archived_recurring(self, row, repeat_seconds):
        """Skip ONE occurrence of an archived recurring series without firing it.

        NO HOT LOOP (M4c). Reuses :meth:`_claim_and_reschedule` VERBATIM - the
        same fast-forward logic every recurring reminder already uses to move
        itself to its next FUTURE occurrence - but never calls
        :meth:`call_timer`. That is the whole mechanism: the row's own
        ``expires`` always advances to a time that is still in the future
        relative to "now" (:func:`cogs.community.reminders_store.next_occurrence`
        jumps straight to the correct future slot even after a long gap, no
        iteration), so the NEXT time ``get_active_timer`` runs its ``ORDER BY
        expires LIMIT 1``, this series is no longer the earliest due row and
        the dispatcher sleeps again instead of spinning on it. The series is
        touched once per its own scheduled occurrence while archived (e.g.
        once an hour for an hourly reminder) - never delivered, but never
        re-selected on every dispatcher wakeup either.

        RESUMES WITH NO BACKLOG BURST when re-entitled: the series' ``expires``
        was kept moving forward the whole time it sat archived, so the very
        next occurrence after reinstatement delivers normally through
        :meth:`_deliver_at_most_once`'s ordinary path - there is no missed
        window to catch up on, because nothing was ever skipped AHEAD of
        schedule, only AT each of its own due times.
        """
        claimed, _next_id = await self._claim_and_reschedule(row, repeat_seconds)
        if claimed is None:
            # A cancel (or another worker) already took it - nothing to skip.
            return
        log.info(
            "Archived recurring reminder %s rescheduled without delivering "
            "(author over their effective recurring cap)",
            claimed["id"],
        )

    async def _deliver_at_most_once(self, row):
        """Fire reminders / generic dispatched events with at-most-once safety.

        The DELETE is the atomic claim (BL2 contract): the row is removed BEFORE
        delivery, so exactly one worker can win it and a crash mid-delivery loses
        at most one firing - it can never double-fire. ``cancel_reminder``
        competes on the very same conditional DELETE, so a race there simply
        means the loser sees no row and does nothing.

        A recurring reminder takes the same claim, wrapped in a transaction that
        also enqueues its next occurrence (see :meth:`_claim_and_reschedule`).
        Announcements use their store's calendar claim/reschedule transaction
        before the generic event dispatch. Other events and reminders without
        a valid ``repeat_seconds`` use the single-statement claim below.

        ARCHIVED RECURRING REMINDERS (M4c) are the one exception to "claim
        then deliver": a series over its author's effective recurring cap
        (Pack Confort refunded/revoked) is rescheduled to its next FUTURE
        occurrence through the exact same :meth:`_claim_and_reschedule` fast-
        forward logic every recurring reminder already uses, but
        :meth:`call_timer` is never invoked - see :meth:`_deliver_archived_recurring`
        for why this is what stops it from hot-looping the dispatcher.
        """
        if row["event"] == "announcement" and row.get("announcement_id") is not None:
            engine = self.bot.get_cog("ScheduledAnnouncements")
            if engine is None:
                # Raising here would retry this same earliest row every 5 s and
                # stall every other timer behind it; push it back instead.
                log.warning("ANNOUNCE-POSTPONED timer=%s reason=engine-unloaded", row["id"])
                await self.bot.db_pool.execute(
                    "UPDATE timers SET expires = now() + interval '5 minutes' "
                    "WHERE id = $1 AND claimed_at IS NULL",
                    row["id"],
                )
                return
            claimed = await engine.store.claim_and_reschedule(row)
            if claimed is not None:
                await self.call_timer(claimed)
            return
        repeat_seconds = None
        next_id = None
        if row["event"] == "reminder":
            repeat_seconds = reminders_tool.recurrence_seconds(
                reminders_tool.parse_extra(row["extra"])
            )
        if repeat_seconds is not None and await self._recurring_due_row_is_archived(
            row
        ):
            await self._deliver_archived_recurring(row, repeat_seconds)
            return
        if repeat_seconds is not None:
            claimed, next_id = await self._claim_and_reschedule(row, repeat_seconds)
        else:
            claimed = await self.bot.db_pool.fetchrow(
                "DELETE FROM timers WHERE id = $1 AND claimed_at IS NULL RETURNING *",
                row["id"],
            )
        if claimed is None:
            # Someone else (another worker, or a cancel) already took it.
            return
        try:
            await self.call_timer(claimed)
        except asyncio.CancelledError:
            raise
        except ReminderUndeliverable as undeliverable:
            # The claim IS the delete, so a one-shot is already dropped and there
            # is nothing more to do - exactly the behaviour this path always had.
            # A recurring one is different: the reschedule is committed by now,
            # so a PERMANENT cause left alone would re-fire this series for ever,
            # at up to 24 deliveries a day, into a channel that cannot exist
            # again or at a member who is no longer there to receive it. Nothing
            # else would ever stop it (the series re-inserts itself, and no other
            # timer kind survives this path), so it ends here.
            #
            # A NON-terminal cause is the opposite instruction: skip this
            # occurrence and leave the committed next one exactly where it is.
            # Deleting a member's whole series because a moderator closed a
            # channel this afternoon would be the bot destroying their data over
            # a state that routinely reverts. See ReminderChannelHidden.
            if next_id is not None and undeliverable.terminal:
                await self._end_recurring_series(
                    next_id, claimed, reason=undeliverable.reason
                )
            elif next_id is not None:
                log.info(
                    "Reminder series %s skipped one occurrence: %s",
                    claimed["id"],
                    undeliverable.reason,
                )
            else:
                # A one-shot leaves no row behind to explain itself, so the drop
                # is stated here. Ids and a reason only: PRIVACY.md says the bot
                # does not store message content, and a log file is storage.
                log.info(
                    "Reminder %s dropped without delivering: %s",
                    claimed["id"],
                    undeliverable.reason,
                )
        except Exception:
            # The row is already gone, so there is nothing to retry: at-most-once
            # deliberately drops this firing rather than risk a double-send.
            log.exception(
                "Timer %s (%s) delivery failed after atomic claim; dropping "
                "(at-most-once)",
                claimed["id"],
                claimed["event"],
            )

    async def _end_recurring_series(self, next_id, claimed, *, reason):
        """Delete the next occurrence a claim already committed, ending a series.

        The unwind half of :meth:`_claim_and_reschedule`'s ordering: that method
        deliberately commits the next occurrence BEFORE delivering, so a crash
        costs one firing instead of the whole series. When the delivery instead
        proves the series can never be delivered again, the same ordering has to
        be paid back - here.

        Best-effort and never raised out of: the reminder itself is already gone,
        so the worst case of a failure here is the series limping on until the
        next attempt takes the very same path.
        """
        try:
            await self.bot.db_pool.execute(
                "DELETE FROM timers WHERE id = $1 AND claimed_at IS NULL", next_id
            )
        except Exception:
            log.exception(
                "Failed to end recurring reminder series at timer %s", next_id
            )
            return
        log.warning(
            "Ended recurring reminder series (next timer %s, author %s): %s",
            next_id,
            reminders_tool.parse_extra(claimed["extra"]).get("author_id"),
            reason,
        )

    async def _claim_and_reschedule(self, row, repeat_seconds):
        """Claim a due recurring reminder AND enqueue its next occurrence.

        Ordering, and why: the reschedule happens BEFORE the delivery, never
        after. The two orderings fail differently and only one of them is
        recoverable by the user.

        * reschedule AFTER the send: a crash between the send and the INSERT
          ends the series silently. The member keeps waiting for a daily
          reminder that will never come again and has no way to notice - the
          failure is invisible.
        * reschedule BEFORE the send (this): a crash between the INSERT and the
          send costs exactly ONE delivery, and the series lives. The member sees
          a gap, not a disappearance, and the next occurrence arrives on time.

        At-most-once is preserved either way, because the claim IS the delete:
        the fired row is gone before anything is sent, so no crash can replay
        it. Losing one delivery is the price of never double-sending, which is
        the same trade the non-recurring path already makes.

        The claim and the INSERT run in ONE transaction, so the remaining window
        - crash after the claim but before the reschedule, which WOULD kill the
        series - does not exist: either both commit or neither does, and if
        neither does the row is still pending and simply fires again later.

        Returns ``(claimed, next_id)``: the claimed row as a plain dict whose
        ``extra`` carries the delivery-only keys ``missed`` and ``next_at``
        (never persisted: the row written for the next occurrence is built from
        the claimed extra, not from this copy), plus the id of that next
        occurrence so the caller can unwind it if the delivery proves the series
        is undeliverable (see :meth:`_end_recurring_series`). ``(None, None)``
        when someone else won the claim.
        """
        now = datetime.datetime.now(datetime.timezone.utc)
        next_at, missed = reminders_tool.next_at_the_same_hour(
            row["expires"], repeat_seconds, now, reminders_tool.parse_extra(row["extra"])
        ) or reminders_tool.next_occurrence(row["expires"], repeat_seconds, now)
        async with self.bot.db_pool.acquire() as conn:
            async with conn.transaction():
                claimed = await conn.fetchrow(
                    "DELETE FROM timers WHERE id = $1 AND claimed_at IS NULL "
                    "RETURNING *",
                    row["id"],
                )
                if claimed is None:
                    # A cancel or another worker took it; the transaction has
                    # written nothing, so there is no orphan next occurrence.
                    return None, None
                extra = reminders_tool.parse_extra(claimed["extra"])
                next_extra = dict(extra)
                # The counter is the ordinal of the SCHEDULED slot, so slots
                # skipped by an outage still advance it - it stays a faithful
                # "how far along the series is", not a delivery count. A corrupt
                # counter must NOT raise here: the transaction would roll back,
                # leaving the row pending and re-firing every few seconds
                # forever, so it falls back to 1 instead.
                next_extra["occurrence"] = (
                    reminders_tool.occurrence_number(extra) + 1 + missed
                )
                # The series' own creation time, kept across reinsertions so
                # archival keeps a stable "oldest first" order (see
                # _recurring_archival). A row from before this key existed
                # contributes its own ``created``.
                if not extra.get("series_created") and claimed.get("created"):
                    next_extra["series_created"] = claimed["created"].isoformat()
                next_id = await conn.fetchval(
                    "INSERT INTO timers(event, expires, created, extra) "
                    "VALUES($1, $2, $3, $4::jsonb) RETURNING id",
                    claimed["event"],
                    next_at,
                    now,
                    json.dumps(next_extra),
                )
        delivery_extra = dict(extra)
        delivery_extra["missed"] = missed
        delivery_extra["next_at"] = next_at.isoformat()
        delivered = dict(claimed)
        delivered["extra"] = delivery_extra
        return delivered, next_id

    async def _deliver_durable(self, row):
        """Fire a durable (idempotent) timer with claim -> deliver -> delete.

        The claim leases the row (``claimed_at``); a crash after delivery but
        before the delete lets the 5-minute stale-claim reclaim re-run it, which
        is safe because the action is idempotent. Delivery failures release the
        claim and reschedule with exponential backoff, incrementing ``attempts``;
        once ``attempts`` would reach :data:`MAX_TIMER_ATTEMPTS` the row is
        dead-lettered (deleted + logged) so it cannot retry forever.
        """
        claimed = await self.bot.db_pool.fetchrow(
            "UPDATE timers SET claimed_at = now() WHERE id = $1 "
            "AND (claimed_at IS NULL OR "
            "claimed_at < now() - interval '5 minutes') RETURNING *",
            row["id"],
        )
        if claimed is None:
            return
        try:
            await self.call_timer(claimed)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            prior_attempts = int(claimed["attempts"] or 0)
            attempts = prior_attempts + 1
            if attempts >= MAX_TIMER_ATTEMPTS:
                await self.bot.db_pool.execute(
                    "DELETE FROM timers WHERE id = $1", claimed["id"]
                )
                log.error(
                    "Timer dead-letter: dropping %s timer id=%s after %s "
                    "attempts; extra=%s last_error=%s",
                    claimed["event"],
                    claimed["id"],
                    attempts,
                    claimed["extra"],
                    str(exc)[:500],
                )
                return
            delay = timer_retry_delay(prior_attempts)
            await self.bot.db_pool.execute(
                "UPDATE timers SET claimed_at = NULL, "
                "attempts = attempts + 1, last_error = $2, "
                "expires = now() + "
                "($3::double precision * interval '1 second') "
                "WHERE id = $1",
                claimed["id"],
                str(exc)[:500],
                delay,
            )
            log.exception(
                "Timer %s (%s) delivery failed; retry %s/%s in %ss",
                claimed["id"],
                claimed["event"],
                attempts,
                MAX_TIMER_ATTEMPTS,
                delay,
            )
        else:
            await self.bot.db_pool.execute(
                "DELETE FROM timers WHERE id = $1", claimed["id"]
            )

    @staticmethod
    def _recurrence_footer(extra):
        """The subtext appended to a RECURRING reminder's delivery, else ''.

        Two facts, both only knowable at delivery time: how many occurrences an
        outage swallowed (so a gap never looks like the bot silently dropping
        the series), and when the next one lands. Both keys are injected by
        :meth:`_claim_and_reschedule` and are absent from every one-shot
        reminder, so a non-recurring delivery is byte-identical to before.
        """
        repeat_seconds = reminders_tool.recurrence_seconds(extra)
        if repeat_seconds is None:
            return ""
        parts = []
        # Total, like every other reader of `extra`: the key is injected
        # in-process today and never persisted, but the whole point of parsing
        # `extra` defensively is that nothing downstream has to know that. A
        # ValueError here would cost this delivery outright (at-most-once has
        # already deleted the row), so a corrupt count means "say nothing about
        # missed occurrences", never "lose the reminder".
        try:
            missed = int(extra.get("missed") or 0)
        except (TypeError, ValueError):
            missed = 0
        if missed > 0:
            parts.append(
                ngettext(
                    "I was offline, so {count} occurrence was missed.",
                    "I was offline, so {count} occurrences were missed.",
                    missed,
                ).format(count=missed)
            )
        next_at = extra.get("next_at")
        if next_at:
            try:
                when = datetime.datetime.fromisoformat(next_at)
            except (TypeError, ValueError):
                when = None
            if when is not None:
                parts.append(
                    _("Repeats {interval} - next {when}").format(
                        interval=format_interval(repeat_seconds),
                        when=discord.utils.format_dt(when, "R"),
                    )
                )
        if not parts:
            return ""
        return "\n-# " + " ".join(parts)

    async def _audience_gone(self, channel, extra):
        """The exception this delivery must raise, or ``None`` to deliver.

        Asked at FIRE time, every time, because everything it checks can change
        between scheduling and delivery and a recurring reminder is scheduled
        once and delivered for ever. Two ways to lose the right to be pinged in
        a room, and they are NOT the same verdict:

        * no longer a member of the guild -> :class:`ReminderAudienceGone`,
          terminal: nobody will ever receive this series again;
        * still a member, cannot currently see the channel (or, for a repeating
          reminder, write in it) ->
          :class:`ReminderChannelHidden`, NOT terminal: this occurrence is
          skipped and the series survives, because a channel being closed is
          routinely temporary and a moderator must not be able to delete
          everyone's recurring reminders by restricting a room for an afternoon.

        DELIBERATELY CONSERVATIVE about what counts as proof. ``get_member``
        answering ``None`` is not proof of absence (a cache can miss), so it is
        confirmed with a REST ``fetch_member`` and only a 404 - the API stating
        outright that this user is not in the guild - ends anything. Any other
        HTTP failure returns ``None`` and the reminder is delivered: a network
        blip must never be able to cancel somebody's series.

        A DM has no guild and no channel overwrites - the recipient IS the
        channel - so it is skipped whole, which also keeps every DM reminder on
        exactly the path it took before this check existed.

        Scale story (1000+ guilds). Zero queries and no REST call in the normal
        case: the members intent is on, so ``get_member`` is a dict hit and
        ``permissions_for`` is a local permission fold. The REST fallback only
        runs on a genuine cache miss, at most once per DELIVERY - a schedule
        bounded by MAX_PENDING_REMINDERS per member and paced in hours by the
        one-hour recurrence floor - so it cannot burst.
        """
        guild = getattr(channel, "guild", None)
        if guild is None:
            return None
        try:
            author_id = int(extra.get("author_id"))
        except (TypeError, ValueError):
            # A corrupt id cannot be checked and cannot be mentioned either (see
            # _author_mention_only); it must not cost the delivery on top.
            return None

        member = guild.get_member(author_id)
        if member is None:
            fetch = getattr(guild, "fetch_member", None)
            if fetch is None:
                return None
            try:
                member = await fetch(author_id)
            except discord.NotFound:
                return ReminderAudienceGone("is no longer a member of the server")
            except discord.HTTPException:
                return None
        try:
            if not channel.permissions_for(member).view_channel:
                return ReminderChannelHidden("cannot currently see the channel")
            # Muted, in timeout, or the channel is locked: a series prepared before
            # must not go on speaking for them. A one-shot has no next time: it goes.
            if (
                reminders_tool.recurrence_seconds(extra) is not None
                and not self._may_write(channel, member)
            ):
                return ReminderChannelHidden("cannot currently write in the channel")
        except Exception:
            log.debug("Could not read reminder channel permissions", exc_info=True)
        return None

    @staticmethod
    def _may_write(channel, member):
        """Whether ``member`` may write in ``channel``. Yes when it cannot be known."""
        voice = isinstance(channel, (discord.VoiceChannel, discord.StageChannel))
        if channel_access.missing_permissions(channel, member, *(["connect"] if voice else [])):
            return False
        return (
            not getattr(channel, "locked", False)
            or channel.permissions_for(member).manage_threads
        )

    def _left_guild(self, extra):
        """Whether the bot is provably no longer in the reminder's guild.

        After READY every guild the bot is in sits in the cache, an outage one
        included (it is only flagged ``unavailable``), so a ready bot missing
        it from the cache has left it. A DM reminder has no guild to leave.
        """
        guild_id = extra.get("guild_id")
        if guild_id is None or not self.bot.is_ready():
            return False
        return self.bot.get_guild(guild_id) is None

    async def _author_locale(self, extra):
        """The language of the reminder's author, else their server's.

        The timer row is already deleted at this point: a failed lookup costs the
        translation, never the reminder.
        """
        try:
            return await i18n.resolve_locale(
                self.bot, user_id=extra["author_id"], guild_id=extra.get("guild_id")
            )
        except Exception:
            log.exception("Could not resolve the language of a reminder")
            return i18n.DEFAULT_LOCALE

    async def call_timer(self, row):
        extra = reminders_tool.parse_extra(row["extra"])
        event = row["event"]
        if event == "reminder":
            ch = self.bot.get_channel(extra["channel_id"])
            if ch is None:
                try:
                    ch = await self.bot.fetch_channel(extra["channel_id"])
                except discord.NotFound:
                    log.warning(
                        "Dropping timer %s because channel %s no longer exists",
                        row["id"],
                        extra["channel_id"],
                    )
                    raise ReminderChannelGone(extra["channel_id"]) from None
                except discord.Forbidden:
                    # A 403 is what a guild the bot has LEFT answers, but also
                    # what an uncached private thread or a channel the bot was
                    # just locked out of answers - the latter can come back, so
                    # only a guild missing from a ready bot's cache ends a series.
                    if self._left_guild(extra):
                        log.warning(
                            "Dropping timer %s because the bot left guild %s",
                            row["id"],
                            extra.get("guild_id"),
                        )
                        raise ReminderGuildGone(extra.get("guild_id")) from None
                    raise ReminderChannelHidden(
                        "the bot cannot currently access the channel"
                    ) from None
            undeliverable = await self._audience_gone(ch, extra)
            if undeliverable is not None:
                log.warning(
                    "Not delivering timer %s: its author %s %s",
                    row["id"],
                    extra.get("author_id"),
                    undeliverable.reason,
                )
                raise undeliverable
            with i18n.locale(await self._author_locale(extra)):
                text = _("<@{author_id}>, {when}: {message}").format(
                    author_id=extra["author_id"],
                    when=human_timedelta(row["created"]),
                    message=clip_reminder_message(extra["message"]),
                ) + self._recurrence_footer(extra)
            await ch.send(
                text,
                # The body is free text the author typed, and a recurring
                # reminder re-broadcasts it on a schedule - with default
                # mentions that is a ping-harassment tool pointed at whoever
                # they named. Only the author's own mention (the one the
                # template itself writes) may resolve; everything else in the
                # body is inert text. Total, like every other reader of
                # `extra`: the row is already deleted by the time we get here,
                # so a corrupt author_id must cost the mention, never the
                # delivery.
                allowed_mentions=discord.AllowedMentions(
                    users=_author_mention_only(extra.get("author_id")),
                    roles=False,
                    everyone=False,
                ),
            )
        elif event == "tempban":
            g = self.bot.get_guild(extra["guild_id"])
            if g is None:
                try:
                    g = await self.bot.fetch_guild(extra["guild_id"])
                except (discord.NotFound, discord.Forbidden):
                    log.warning(
                        "Dropping temp-ban timer %s because guild %s is unavailable",
                        row["id"],
                        extra["guild_id"],
                    )
                    return
            try:
                await g.unban(
                    discord.Object(id=extra["user_id"]),
                    reason="Temp-ban expired",
                )
            except discord.NotFound:
                # Already manually unbanned: the intended final state is
                # satisfied, so acknowledge the timer.
                return
        else:
            # Let other cogs own their timer events (e.g. scheduled
            # announcements) without coupling them into this cog.
            self.bot.dispatch(f"{event}_timer_complete", extra)

    @commands.hybrid_command(aliases=["remindme", "reminder"])
    @app_commands.describe(
        when=(
            "What to remind you about (and when, e.g. '10m buy milk'). "
            "Blank opens a form."
        ),
        at=(
            "A Discord timestamp to fire at, e.g. a <t:...> tag. "
            "Overrides the time in 'when'."
        ),
        repeat=(
            "Repeat it: hourly, daily, weekly, or a duration like 2d "
            "(min 1h, max 365d). Blank fires once."
        ),
    )
    async def remind(
        self,
        ctx,
        at: Optional[commands.Timestamp] = None,
        *,
        when: str = None,
        repeat: Optional[str] = None,
    ):
        """Remind you of something later.

        ``repeat`` is deliberately declared AFTER the consume-rest ``when``:
        discord.py's prefix parser stops at the first keyword-only parameter, so
        on the prefix surface ``repeat`` is never parsed and always keeps its
        default - ``?remind 10m buy milk`` behaves exactly as it always has,
        with no risk of the repeat option swallowing the message. Prefix users
        reach the recurrence through the modal's "Repeat" field instead.
        """

        repeat_seconds, problem = reminders_tool.parse_repeat(repeat)
        if problem is not None:
            return await ctx.send(repeat_problem_message(problem))

        # A slash answer needs no permission, the reminder itself will. Checked
        # before the form opens too: it posts in this same channel.
        if ctx.guild is not None:
            problem = channel_access.refusal(
                ctx.guild, ctx.channel, actor=ctx.author
            )
            if problem:
                return await ctx.send(problem, ephemeral=True)

        # Nothing at all supplied -> offer the interactive form. Slash
        # invocations can open the modal straight away; prefix invocations have
        # no interaction, so they get a button that opens it on click.
        if at is None and when is None:
            if ctx.interaction is not None:
                return await ctx.interaction.response.send_modal(
                    RemindModal(
                        self,
                        ctx.channel.id,
                        ctx.author.id,
                        ctx.guild.id if ctx.guild else None,
                        repeat=repeat,
                    )
                )
            view = RemindLauncherView(
                self,
                ctx.author.id,
                ctx.channel.id,
                ctx.guild.id if ctx.guild else None,
                repeat=repeat,
            )
            view.message = await ctx.send(
                _("Tap the button below to set a reminder."), view=view
            )
            return

        clock = False
        if at is not None:
            # A native timestamp wins as the fire time; the free-text remainder
            # (if any) is the message VERBATIM - no time parsing on it. Cleaned
            # for parity with the natural-language path (defangs @mentions).
            dt = at
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            now = ctx.message.created_at.astimezone(datetime.timezone.utc)
            if dt <= now:
                return await ctx.send(
                    _("That time is in the past. Give me a moment in the future.")
                )
            remainder = (when or "").strip()
            if remainder:
                message = await commands.clean_content().convert(ctx, remainder)
            else:
                message = _(DEFAULT_REMINDER_MESSAGE)
        else:
            # No 'at' -> byte-for-byte today's path: the very same converter,
            # invoked manually, so 'when' still yields (dt, message) and raises
            # the same BadArgument on a bad or past time.
            result = await UserFriendlyTime(
                commands.clean_content, default="something"
            ).convert(ctx, when)
            dt = result.dt
            message = result.arg
            clock = result.clock

        # The modal caps its field; the command path has no such bound, and a
        # slash option takes up to 6000 characters. Refused before anything is
        # stored, so an over-long reminder is never half-created.
        if len(message) > MAX_REMINDER_MESSAGE:
            return await ctx.send(
                _(
                    "That reminder is too long - keep it to {limit} characters "
                    "or fewer."
                ).format(limit=MAX_REMINDER_MESSAGE)
            )

        # Effective caps (M4c): see RemindModal.on_submit's own comment.
        limits = premium.resolve_user_limits(self.bot, ctx.author.id)
        already_top_tier = premium_upsell.is_user_already_top_tier(
            self.bot, ctx.author.id
        )
        is_slash = premium_upsell.is_slash_context(ctx)
        if (
            await self._pending_reminder_count(ctx.author.id)
            >= limits.max_pending_reminders
        ):
            text = _(
                "You already have {count} reminders pending - wait for some "
                "to fire before adding more."
            ).format(count=limits.max_pending_reminders)
            return await self._send_with_upsell(
                ctx,
                text,
                limit_key="reminders_pending",
                benefit=premium.USER_PREMIUM.max_pending_reminders,
                already_top_tier=already_top_tier,
                is_slash=is_slash,
            )

        # Same as the modal: the recurring cap lives inside the insert, so it
        # cannot be raced by two invocations that both read it as clear.
        created = await self.create_reminder_timer(
            dt,
            repeat_seconds=repeat_seconds,
            **(reminders_tool.wall_clock(dt, repeat_seconds) if clock else {}),
            author_id=ctx.author.id,
            channel_id=ctx.channel.id,
            guild_id=ctx.guild.id if ctx.guild else None,
            message=message,
        )
        if created is None:
            text = recurring_limit_message(limits.max_recurring_reminders)
            return await self._send_with_upsell(
                ctx,
                text,
                limit_key="reminders_recurring",
                benefit=premium.USER_PREMIUM.max_recurring_reminders,
                already_top_tier=already_top_tier,
                is_slash=is_slash,
            )

        await ctx.send(
            reminder_confirmation(dt, message, repeat_seconds, clock=clock)
        )

    @remind.autocomplete("repeat")
    async def repeat_autocomplete(self, interaction, current):
        """Suggest intervals in words, without closing the list.

        Fixed choices would make Discord refuse anything else, and "2d" or "12h" work
        too: a number typed with a unit, in the member's language, becomes one.
        """
        await i18n.apply_interaction_locale(interaction)
        typed = (current or "").strip().lower()
        named = reminders_tool.REPEAT_PRESETS.get(typed)
        if named is not None:
            return [app_commands.Choice(name=format_interval(named), value=typed)]
        return duration_choices.suggest(
            current,
            ((1, "h"), (1, "d"), (2, "d"), (1, "w"), (2, "w")),
            low=reminders_tool.MIN_REPEAT_SECONDS,
            high=reminders_tool.MAX_REPEAT_SECONDS,
            label=lambda count, unit: format_interval(
                reminders_tool.parse_repeat(f"{count}{unit}")[0] or 0
            ),
        )

    @commands.hybrid_command(name="reminders", aliases=["myreminders"])
    async def reminders(self, ctx):
        """Shows and lets you cancel your pending reminders."""

        reminders_list, capped = await self.list_pending_reminders(ctx.author.id)
        view = RemindersCard(self, ctx.author.id, reminders_list, capped)
        # A LayoutView carries its own content, so no embed/content; suppress
        # mentions since TextDisplay resolves them. Ephemeral on the slash
        # surface so a member's reminders never leak into the channel (prefix
        # invocations have no ephemeral option and post to the channel, but the
        # card is still author-gated so only the invoker can drive it).
        view.message = await ctx.send(
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def setup(bot):
    await bot.add_cog(Reminder(bot))
