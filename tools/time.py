from __future__ import annotations

import datetime
import re
import unicodedata
from typing import TYPE_CHECKING, Any, Optional, Union

import parsedatetime as pdt
from dateutil.relativedelta import relativedelta
from discord import app_commands
from discord.ext import commands
from discord.utils import TIMESTAMP_PATTERN

from . import time_words
from .formats import format_dt
from .i18n import _, current_locale, ngettext

if TYPE_CHECKING:
    from discord.ext.commands import Context
    from typing_extensions import Self

# Monkey patch mins and secs into the units
units = pdt.pdtLocales['en_US'].units
units['minutes'].append('mins')
units['seconds'].append('secs')


def in_calendar(dt: datetime.datetime) -> bool:
    """Whether ``dt`` is far enough from both ends of the calendar to change its zone."""
    return 1 < dt.year <= 9000


def from_timestamp(seconds: str) -> datetime.datetime:
    try:
        dt = datetime.datetime.fromtimestamp(int(seconds), tz=datetime.timezone.utc)
    except (OverflowError, ValueError, OSError):
        dt = None
    if dt is None or not in_calendar(dt):
        raise commands.BadArgument(bad_duration())
    return dt


def parse_timestamp_token(argument: str) -> Optional[datetime.datetime]:
    """Parse a pasted Discord timestamp token into an aware UTC datetime.

    Accepts a bare ``<t:unix>`` or a styled ``<t:unix:R>`` markdown token (the
    discord.py 2.7 canonical :data:`discord.utils.TIMESTAMP_PATTERN`) and returns
    the moment it points at, in UTC. Returns ``None`` when the whole string is
    not such a token, so callers can fall through to their existing parsing.

    Discord provides no timezone with the token, so UTC is assumed (same caveat
    as ``app_commands.Timestamp`` / ``commands.Timestamp``).
    """
    match = TIMESTAMP_PATTERN.fullmatch((argument or "").strip())
    if match is None:
        return None
    try:
        return from_timestamp(match.group(1))
    except commands.BadArgument:
        return None


async def member_zone(ctx: Context) -> datetime.tzinfo:
    """The zone the author's clock times are read in; UTC without the cog."""
    reminder = ctx.bot.reminder
    if reminder is None:
        return datetime.timezone.utc
    interaction = getattr(ctx, 'interaction', None)
    return await reminder.get_tzinfo(ctx.author.id, getattr(interaction, 'locale', None))


def unsure_time() -> str:
    """What to tell a member whose time was only half understood.

    No backtick: the error report already puts the text between two.
    """
    return _(
        "I'm not sure when you mean. Write the whole time first, like "
        '"tomorrow at 6pm" or "in 3 days", then your message.'
    )


def bad_duration() -> str:
    """What to tell a member whose duration could not be read."""
    return _("I can't read that duration. Write it like 10m, 2h, 3d or 1w.")


def past_time() -> str:
    """What to tell a member who gave a moment that is already gone."""
    return _("That time is in the past. Give me a moment in the future.")


# parsedatetime reads "this evening" as the evening of Monday; "evening" is today's.
# Only dropped where the library itself found the time, never in a message.
_THIS_PART = re.compile(r'this\s+(?=(?:morning|noon|afternoon|evening|night)\b)', re.IGNORECASE)
# "this morning's notes", "this evening at 8": the rest changes what it means.
_NOT_THE_PART = re.compile(r"['\u2019]s\b|\s+(?:at\s+)?\d", re.IGNORECASE)
# "at 9pm this evening": parsedatetime keeps 18:00 and drops the 9pm.
_HOUR_THEN_PART = re.compile(
    r'\d\s*(?:[ap]\.?m\.?\s+)?this\s+(?:morning|noon|afternoon|evening|night)$',
    re.IGNORECASE,
)


def tidy(argument: str) -> str:
    """One character per letter, and no endless blank: parsedatetime takes
    seconds on a message with thousands of spaces."""
    return re.sub(r'\s{20,}+', ' ', unicodedata.normalize('NFC', argument))


# parsedatetime holds the whole bot for seconds on a text full of dates: four times
# longer when it is twice as long, and twice longer for each "from", "after", "ago"...
_EDGE = 200
_LONGEST_FIELD = 100  # what the forms accept
_MODIFIERS = 10
_calendar_words = pdt.Constants()


def _ask(read, text: str, now: datetime.datetime, **options):
    """``read(text)``, one of parsedatetime's methods, or BadArgument when it cannot take it."""
    if len(_calendar_words.CRE_MODIFIER.findall(text.lower())) > _MODIFIERS:
        raise commands.BadArgument(unsure_time())
    try:
        return read(text, sourceTime=now, **options)
    except (OverflowError, ValueError, TypeError):  # a year that does not exist
        raise commands.BadArgument(unsure_time()) from None


def times_in(calendar, text: str, now: datetime.datetime):
    """What ``calendar.nlp`` finds in ``text``. In a long one, only near its start or its end.

    The cut falls on a blank close to the edge if there is one, never far from it: after
    "tomorrow at 6pm" and a long link, the nearest blank is inside the time.
    """
    if len(text) <= _EDGE:
        return _ask(calendar.nlp, text, now)
    blank = re.search(r'\s\S{0,40}$', text[:_EDGE])
    found = _ask(calendar.nlp, text[: blank.start() if blank else _EDGE], now)
    if found and found[0][2] in (0, 1):  # otherwise it may be half of the time at the end
        return found
    blank = re.match(r'\S{0,40}\s', text[-_EDGE:])
    start = len(text) - _EDGE + (blank.end() if blank else 0)
    found = _ask(calendar.nlp, text[start:], now)
    return found and tuple(
        (dt, status, start + begin, start + end, said) for dt, status, begin, end, said in found
    )


def check_outside_english(argument: str) -> None:
    """Refuse "5/1" and "20h" from a member who does not use the bot in English."""
    locale = current_locale.get()
    if locale != 'en' and time_words.is_unsure_outside_english(argument, month_first=locale in ('ja', 'zh_CN', 'zh_TW')):
        raise commands.BadArgument(unsure_time())


class ShortTime:
    compiled = re.compile(
        """
           (?:(?P<years>[0-9])(?:years?|y))?                      # e.g. 2y
           (?:(?P<months>[0-9]{1,2})(?:months?|mon?))?            # e.g. 2months
           (?:(?P<weeks>[0-9]{1,4})(?:weeks?|w))?                 # e.g. 10w
           (?:(?P<days>[0-9]{1,5})(?:days?|d))?                   # e.g. 14d
           (?:(?P<hours>[0-9]{1,5})(?:hours?|hr?s?))?             # e.g. 12h
           (?:(?P<minutes>[0-9]{1,5})(?:minutes?|m(?:ins?)?))?    # e.g. 10m
           (?:(?P<seconds>[0-9]{1,5})(?:seconds?|s(?:ecs?)?))?    # e.g. 15s
        """,
        re.VERBOSE,
    )

    discord_fmt = re.compile(r'<t:(?P<ts>[0-9]+)(?:\:?[RFfDdTt])?>')

    dt: datetime.datetime

    def __init__(
        self,
        argument: str,
        *,
        now: Optional[datetime.datetime] = None,
        tzinfo: datetime.tzinfo = datetime.timezone.utc,
    ):
        match = self.compiled.fullmatch(argument)
        if match is None or not match.group(0):
            match = self.discord_fmt.fullmatch(argument)
            if match is not None:
                self.dt = from_timestamp(match.group('ts'))
                if tzinfo is not datetime.timezone.utc:
                    self.dt = self.dt.astimezone(tzinfo)
                return
            else:
                raise commands.BadArgument(bad_duration())

        data = {k: int(v) for k, v in match.groupdict(default=0).items()}
        now = now or datetime.datetime.now(datetime.timezone.utc)
        # In real time: "24h" is 24 hours even when the clocks change.
        if now.tzinfo is not None:
            now = now.astimezone(datetime.timezone.utc)
        self.dt = now + relativedelta(**data)
        if tzinfo is not datetime.timezone.utc:
            self.dt = self.dt.astimezone(tzinfo)

    @classmethod
    async def convert(cls, ctx: Context, argument: str) -> Self:
        tzinfo = await member_zone(ctx)
        return cls(argument, now=ctx.message.created_at.astimezone(tzinfo), tzinfo=tzinfo)


class RelativeDelta(app_commands.Transformer, commands.Converter):
    @classmethod
    def __do_conversion(cls, argument: str) -> relativedelta:
        match = ShortTime.compiled.fullmatch(argument)
        if match is None or not match.group(0):
            raise ValueError('invalid time provided')

        data = {k: int(v) for k, v in match.groupdict(default=0).items()}
        return relativedelta(**data)

    async def convert(self, ctx: Context, argument: str) -> relativedelta:
        try:
            return self.__do_conversion(argument)
        except ValueError as e:
            raise commands.BadArgument(str(e)) from None

    async def transform(self, interaction, value: str) -> relativedelta:
        try:
            return self.__do_conversion(value)
        except ValueError as e:
            raise app_commands.AppCommandError(str(e)) from None


class HumanTime:
    calendar = pdt.Calendar(version=pdt.VERSION_CONTEXT_STYLE)
    # True when reading it took a time zone ("at 6pm"), False for a plain delay.
    clock = False

    def __init__(
        self,
        argument: str,
        *,
        now: Optional[datetime.datetime] = None,
        tzinfo: datetime.tzinfo = datetime.timezone.utc,
    ):
        argument = tidy(argument)
        if len(argument) > _LONGEST_FIELD:
            raise commands.BadArgument(unsure_time())
        now = now or datetime.datetime.now(tzinfo)
        local = now if now.tzinfo is not None else now.replace(tzinfo=datetime.timezone.utc)
        try:
            found = time_words.read_all(argument, local.astimezone(tzinfo))
        except time_words.Unsure:
            raise commands.BadArgument(unsure_time()) from None
        if found is not None:
            self.dt = found.dt
            self.clock = found.clock
            self._past = found.dt.astimezone(datetime.timezone.utc) < local
            return
        check_outside_english(argument)
        if current_locale.get() != 'en' and time_words.is_false_friend(argument):
            raise commands.BadArgument(unsure_time())
        delay = time_words.english_delay(argument, local.astimezone(tzinfo))
        if delay is not None:
            self.dt = delay
            self._past = False
            return

        argument = argument.strip()
        this_part = _THIS_PART.match(argument)
        if this_part is not None:
            argument = argument[this_part.end() :]
        dt, status = _ask(self.calendar.parseDT, argument, now, tzinfo=None)
        if not status.hasDateOrTime or not in_calendar(dt):
            raise commands.BadArgument(unsure_time())

        if not status.hasTime:
            # replace it with the current time
            dt = dt.replace(hour=now.hour, minute=now.minute, second=now.second, microsecond=now.microsecond)

        self.clock = status.hasTime
        self.dt: datetime.datetime = dt.replace(tzinfo=tzinfo)
        if (
            status.accuracy == pdt.pdtContext.ACU_HALFDAY
            and self.dt < local
            and not re.search(r'\d', argument)
        ):
            # "midnight", "noon" once it is gone: the next one.
            self.dt += datetime.timedelta(days=1)
        self._past: bool = self.dt.astimezone(datetime.timezone.utc) < local

    @classmethod
    async def convert(cls, ctx: Context, argument: str) -> Self:
        tzinfo = await member_zone(ctx)
        return cls(argument, now=ctx.message.created_at.astimezone(tzinfo), tzinfo=tzinfo)


class Time(HumanTime):
    def __init__(
        self,
        argument: str,
        *,
        now: Optional[datetime.datetime] = None,
        tzinfo: datetime.tzinfo = datetime.timezone.utc,
    ):
        if re.fullmatch(r'\s*[0-9]+h\s*', argument, re.IGNORECASE):
            check_outside_english(argument)
        try:
            o = ShortTime(argument, now=now, tzinfo=tzinfo)
        except Exception:
            super().__init__(argument, now=now, tzinfo=tzinfo)
        else:
            self.dt = o.dt
            self._past = False


class FutureTime(Time):
    def __init__(
        self,
        argument: str,
        *,
        now: Optional[datetime.datetime] = None,
        tzinfo: datetime.tzinfo = datetime.timezone.utc,
    ):
        super().__init__(argument, now=now, tzinfo=tzinfo)

        if self._past:
            raise commands.BadArgument(past_time())


class BadTimeTransform(app_commands.AppCommandError):
    pass


class TimeTransformer(app_commands.Transformer):
    async def transform(self, interaction, value: str) -> datetime.datetime:
        tzinfo = datetime.timezone.utc
        reminder = interaction.client.get_cog('Reminder')
        if reminder is not None:
            tzinfo = await reminder.get_tzinfo(interaction.user.id, interaction.locale)

        now = interaction.created_at.astimezone(tzinfo)
        try:
            short = ShortTime(value, now=now, tzinfo=tzinfo)
        except commands.BadArgument:
            try:
                human = FutureTime(value, now=now, tzinfo=tzinfo)
            except commands.BadArgument as e:
                raise BadTimeTransform(str(e)) from None
            else:
                return human.dt
        else:
            return short.dt


class FriendlyTimeResult:
    dt: datetime.datetime
    arg: str
    clock: bool

    __slots__ = ('dt', 'arg', 'clock')

    def __init__(self, dt: datetime.datetime, *, clock: bool = False):
        self.dt = dt
        self.arg = ''
        # True when reading it took the member's time zone ("at 6pm").
        self.clock = clock

    async def ensure_constraints(self, ctx: Context, uft: UserFriendlyTime, now: datetime.datetime, remaining: str) -> None:
        utc = datetime.timezone.utc
        if self.dt.astimezone(utc) < now.astimezone(utc):
            raise commands.BadArgument(past_time())

        if not remaining:
            if uft.default is None:
                raise commands.BadArgument(_("Write your message after the time."))
            remaining = uft.default

        if uft.converter is not None:
            self.arg = await uft.converter.convert(ctx, remaining)
        else:
            self.arg = remaining


# "me tomorrow...", "rappelle-moi demain... de": the request, not the reminder.
_ASKED = re.compile(
    r"(?:(?:rappelle[\s-])?moi|me|recu[eé]rdame|(?:υπεν)?θ[υύ]μισ[εέ]\s+μου)\s+(?:de\s+)?|[请請]?提醒我\s*", re.IGNORECASE
)
_TO = re.compile(r"(?:de\s+|d['’]|que\s+|να\s+)", re.IGNORECASE)


class UserFriendlyTime(commands.Converter):
    """That way quotes aren't absolutely necessary."""

    def __init__(
        self,
        converter: Optional[Union[type[commands.Converter], commands.Converter]] = None,
        *,
        default: Any = None,
    ):
        if isinstance(converter, type) and issubclass(converter, commands.Converter):
            converter = converter()

        if converter is not None and not isinstance(converter, commands.Converter):
            raise TypeError('commands.Converter subclass necessary.')

        self.converter: commands.Converter = converter  # type: ignore  # It doesn't understand this narrowing
        self.default: Any = default

    async def convert(self, ctx: Context, argument: str) -> FriendlyTimeResult:
        calendar = HumanTime.calendar
        regex = ShortTime.compiled
        now = ctx.message.created_at

        tzinfo = await member_zone(ctx)

        # The other languages come first: the short form below would take the
        # "18h" of "18h30 dentiste" for a delay.
        argument = tidy(argument)
        local = now.astimezone(tzinfo)
        asked = _ASKED.match(argument)
        spoken = argument[asked.end() :] if asked else argument
        try:
            found = time_words.read_start(spoken, local)
        except time_words.Unsure:
            raise commands.BadArgument(unsure_time()) from None
        if found is not None:
            result = FriendlyTimeResult(found.dt, clock=found.clock)
            remaining = spoken[found.end :].lstrip(' ,.\u3001\u3002\uff0c')
            if asked:
                remaining = _TO.sub('', remaining)
            await result.ensure_constraints(ctx, self, now, remaining)
            return result

        if re.match(r'[0-9]+h\s', spoken, re.IGNORECASE):
            check_outside_english(spoken)
        match = regex.match(argument)
        long = time_words.english_delay_start(spoken, local)
        # "1d12h" whole is the short form's, read as everywhere else.
        if long is not None and (asked or match is None or match.end() < long[1]):
            result = FriendlyTimeResult(long[0])
            remaining = spoken[long[1] :].lstrip(' ,.\u3001\u3002\uff0c')
            if asked:
                remaining = _TO.sub('', remaining, count=1)
            await result.ensure_constraints(ctx, self, now, remaining)
            return result

        if match is not None and match.group(0):
            data = {k: int(v) for k, v in match.groupdict(default=0).items()}
            if current_locale.get() != 'en' and argument[match.end() : match.end() + 1].isalnum():
                raise commands.BadArgument(unsure_time())  # "2main à 18h"
            remaining = argument[match.end() :].strip()
            dt = now + relativedelta(**data)
            result = FriendlyTimeResult(dt.astimezone(tzinfo))
            await result.ensure_constraints(ctx, self, now, remaining)
            return result

        if match is None or not match.group(0):
            match = ShortTime.discord_fmt.match(argument)
            if match is not None:
                result = FriendlyTimeResult(
                    from_timestamp(match.group('ts')).astimezone(tzinfo)
                )
                remaining = argument[match.end() :].strip()
                await result.ensure_constraints(ctx, self, now, remaining)
                return result

        # apparently nlp does not like "from now"
        # it likes "from x" in other cases though so let me handle the 'now' case
        if argument.endswith('from now'):
            argument = argument[:-8].strip()

        if argument[0:2] == 'me':
            # starts with "me to", "me in", or "me at "
            if argument[0:6] in ('me to ', 'me in ', 'me at '):
                argument = argument[6:]

        # Have to adjust the timezone so pdt knows how to handle things like "tomorrow at 6pm" in an aware way
        now = local
        elements = times_in(calendar, argument, now)
        if elements and _HOUR_THEN_PART.search(argument[: elements[0][3]]):
            raise commands.BadArgument(unsure_time())
        this_part = elements and _THIS_PART.match(argument, elements[0][2])
        if this_part:
            argument = argument[: this_part.start()] + argument[this_part.end() :]
            elements = times_in(calendar, argument, now)
            if not elements or _NOT_THE_PART.match(argument, elements[0][3]):
                raise commands.BadArgument(unsure_time())
        english = bool(elements) and time_words.is_english(
            argument, *elements[0][2:4], english_member=current_locale.get() == 'en'
        )
        if not english or elements[0][2] not in (0, 1):
            try:
                found = time_words.read_end(argument, now)
            except time_words.Unsure:
                raise commands.BadArgument(unsure_time()) from None
            if found is not None:
                result = FriendlyTimeResult(found.dt, clock=found.clock)
                await result.ensure_constraints(ctx, self, now, argument[: found.begin].rstrip(' ,\u3001\uff0c'))
                return result
        check_outside_english(argument)
        if not english:
            raise commands.BadArgument(unsure_time())

        # handle the following cases:
        # "date time" foo
        # date time foo
        # foo date time

        # first the first two cases:
        dt, status, begin, end, dt_string = elements[0]

        if not status.hasDateOrTime or not in_calendar(dt):
            raise commands.BadArgument(unsure_time())

        if begin not in (0, 1) and end != len(argument):
            raise commands.BadArgument(unsure_time())

        dt = dt.replace(tzinfo=tzinfo)
        if not status.hasTime:
            # replace it with the current time
            dt = dt.replace(hour=now.hour, minute=now.minute, second=now.second, microsecond=now.microsecond)

        delay = time_words.english_delay(dt_string, now)
        if delay is not None:
            dt = delay
        elif status.hasTime and not status.hasDate and dt < now:
            # if it's in the past, and it has a time but no date,
            # assume it's for the next occurrence of that time
            dt = dt + datetime.timedelta(days=1)

        result = FriendlyTimeResult(dt, clock=status.hasTime and delay is None)
        remaining = ''

        if begin in (0, 1):
            if begin == 1:
                # check if it's quoted:
                if argument[0] != '"':
                    raise commands.BadArgument(unsure_time())

                if not (end < len(argument) and argument[end] == '"'):
                    raise commands.BadArgument(unsure_time())

                remaining = argument[end + 1 :].lstrip(' ,.!')
            else:
                remaining = argument[end:].lstrip(' ,.!')
        elif len(argument) == end:
            remaining = argument[:begin].strip()

        await result.ensure_constraints(ctx, self, now, remaining)
        return result


def _count_of(n: int, unit: str) -> str:
    """``3 days`` in the current language."""
    text = {
        'year': lambda: ngettext('{count} year', '{count} years', n),
        'month': lambda: ngettext('{count} month', '{count} months', n),
        'week': lambda: ngettext('{count} week', '{count} weeks', n),
        'day': lambda: ngettext('{count} day', '{count} days', n),
        'hour': lambda: ngettext('{count} hour', '{count} hours', n),
        'minute': lambda: ngettext('{count} minute', '{count} minutes', n),
        'second': lambda: ngettext('{count} second', '{count} seconds', n),
    }[unit]()
    return text.format(count=n)


def human_timedelta(
    dt: datetime.datetime,
    *,
    source: Optional[datetime.datetime] = None,
    accuracy: Optional[int] = 3,
    brief: bool = False,
    suffix: bool = True,
) -> str:
    now = source or datetime.datetime.now(datetime.timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)

    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)

    # Microsecond free zone
    now = now.replace(microsecond=0)
    dt = dt.replace(microsecond=0)

    # Make sure they're both in the timezone
    now = now.astimezone(datetime.timezone.utc)
    dt = dt.astimezone(datetime.timezone.utc)

    # This implementation uses relativedelta instead of the much more obvious
    # divmod approach with seconds because the seconds approach is not entirely
    # accurate once you go over 1 week in terms of accuracy since you have to
    # hardcode a month as 30 or 31 days.
    # A query like "11 months" can be interpreted as "!1 months and 6 days"
    if dt > now:
        delta = relativedelta(dt, now)
        ago = False
    else:
        delta = relativedelta(now, dt)
        ago = suffix

    attrs = [
        ('year', 'y'),
        ('month', 'mo'),
        ('day', 'd'),
        ('hour', 'h'),
        ('minute', 'm'),
        ('second', 's'),
    ]

    output = []
    for attr, brief_attr in attrs:
        elem = getattr(delta, attr + 's')
        if not elem:
            continue

        if attr == 'day':
            weeks = delta.weeks
            if weeks:
                elem -= weeks * 7
                if not brief:
                    output.append(_count_of(weeks, 'week'))
                else:
                    output.append(f'{weeks}w')

        if elem <= 0:
            continue

        if brief:
            output.append(f'{elem}{brief_attr}')
        else:
            output.append(_count_of(elem, attr))

    if accuracy is not None:
        output = output[:accuracy]

    if len(output) == 0:
        return _('now')
    if brief:
        text = ' '.join(output)
    elif len(output) == 1:
        text = output[0]
    else:
        text = _('{items} and {last}').format(
            items=', '.join(output[:-1]), last=output[-1]
        )
    return _('{duration} ago').format(duration=text) if ago else text


def format_relative(dt: datetime.datetime) -> str:
    return format_dt(dt, 'R')
