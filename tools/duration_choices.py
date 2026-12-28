"""Durations to pick from while typing a slash option, in the member's language.

The commands read a compact English form ("1d", "2h30m"). These suggestions show
words and send that form, so nobody has to know it. They never widen what a command
accepts: each one is something the command already reads.
"""

from __future__ import annotations

import datetime
import functools
import re

from discord import app_commands
from discord.ext import commands

from tools import i18n
from tools.formats import fold
from tools.i18n import ngettext
from tools.time import ShortTime

MINUTE, HOUR, DAY, WEEK = 60, 3600, 86400, 604800
_UNITS = {"m": MINUTE, "h": HOUR, "d": DAY, "w": WEEK}
_NUMBER = re.compile(r"(\d{1,4})\s*(.*)", re.DOTALL)
# Discord shows at most this many suggestions.
_MOST = 25


def in_words(count: int, unit: str) -> str:
    """``3 days`` for (3, "d"), in the current language."""
    if unit == "m":
        text = ngettext("{count} minute", "{count} minutes", count)
    elif unit == "h":
        text = ngettext("{count} hour", "{count} hours", count)
    elif unit == "d":
        text = ngettext("{count} day", "{count} days", count)
    else:
        text = ngettext("{count} week", "{count} weeks", count)
    return text.format(count=count)


def _words(unit: str) -> set[str]:
    """What the unit is called, one or several, here and in English."""
    said = {(n, in_words(n, unit)) for n in (1, 2)}
    with i18n.locale("en"):
        said |= {(n, in_words(n, unit)) for n in (1, 2)}
    return {fold(text).replace(str(n), "", 1).strip() for n, text in said}


def _units_meant(rest: str) -> list[str]:
    """The units whose word, or letter, starts with ``rest`` ("j" is "jours")."""
    if rest == "s":
        return []  # seconds, never "semaines"
    return [
        unit
        for unit in _UNITS
        if unit == rest or any(word.startswith(rest) for word in _words(unit))
    ]


def _seconds(typed: str):
    """How long a duration the commands read lasts, or None when they cannot."""
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        return (ShortTime(typed, now=now).dt - now).total_seconds()
    except (commands.BadArgument, OverflowError, ValueError):
        return None


# Units a reason may name besides the ones suggested here.
_ALSO = frozenset(
    "m h d w j min mins sec secs second seconds seconde secondes segundo segundos "
    "month months mois mes meses year years an ans ano anos μερα μερεσ".split()
)


@functools.cache
def _every_word():
    """``(words of all the languages, those written with no space after them)``."""
    words = {code: set() for code in i18n.LOCALES}
    for code in words:
        with i18n.locale(code):
            for unit in _UNITS:
                words[code] |= _words(unit)
    return _ALSO.union(*words.values()), tuple(words.get("ja", ()) - words["en"])


def starts_with_duration(text) -> bool:
    """True when ``text`` starts like a duration: "10m spam", "2 jours de pause".

    Whole words only, of any language: nobody asked "3 mi amigo" to be minutes.
    """
    typed = fold(text or "").strip()
    number = _NUMBER.fullmatch(typed)
    if number is None:
        return False
    first = typed.split()[0].rstrip(".,:;!)")
    if ShortTime.compiled.fullmatch(first) or re.fullmatch(r"\d{1,2}h\d{1,2}", first):
        return True
    word, after = re.match(r"([^\W\d_]*)(.?)", number[2], re.DOTALL).groups()
    known, unspaced = _every_word()
    return (word in known and after != "'") or word.startswith(unspaced)


def suggest(current, presets, *, low=1, high=None, label=in_words):
    """The choices for ``current``: the presets, or what the typed number can mean.

    ``presets`` are ``(count, unit)`` pairs, ``low`` and ``high`` the limits of the
    command in seconds, ``label`` how to say a pair.
    """
    typed = fold((current or "").strip())
    number = _NUMBER.fullmatch(typed)
    if number is not None and int(number[1]):
        count = int(number[1])
        pairs = [(count, unit) for unit in _units_meant(number[2])]
    else:
        pairs = [pair for pair in presets if typed in fold(label(*pair))]

    def allowed(seconds):
        return low <= seconds and (high is None or seconds <= high)

    choices = [
        app_commands.Choice(name=label(count, unit)[:100], value=f"{count}{unit}")
        for count, unit in pairs
        if allowed(count * _UNITS[unit])
    ]
    if not choices and typed and len(typed) <= 100:
        # "2h30m" has no preset, but the command reads it.
        seconds = _seconds(typed)
        if seconds is not None and allowed(seconds):
            choices.append(app_commands.Choice(name=typed, value=typed))
    return choices[:_MOST]
