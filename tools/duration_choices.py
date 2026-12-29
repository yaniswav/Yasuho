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


# Units a member may type besides the ones suggested here, as ShortTime reads them.
_ALSO = {
    word: unit
    for unit, words in {
        "s": "s sec secs second seconds seconde secondes segundo segundos",
        "m": "m mn min mins",
        "h": "h hr hrs",
        "d": "d j μερα μερεσ",
        "w": "w wk wks sem",
        "mo": "mo month months mois mes meses",
        "y": "y year years an ans ano anos",
    }.items()
    for word in words.split()
}
_LARGEST_FIRST = ("y", "mo", "w", "d", "h", "m", "s")
# Japanese and Chinese write the next word right after the unit; the longest unit
# goes first.
_UNSPACED = {
    "个小时": "h", "個小時": "h", "小时": "h", "小時": "h", "分钟": "m", "分鐘": "m", "秒钟": "s", "秒鐘": "s",
    "个钟头": "h", "個鐘頭": "h", "钟头": "h", "鐘頭": "h",
    "个星期": "w", "個星期": "w", "星期": "w", "周": "w", "天": "d",
    "週間": "w", "時間": "h", "日間": "d", "分間": "m", "秒間": "s",
    "週": "w", "日": "d", "分": "m", "秒": "s",
}  # fmt: skip
# "3 days ago", "all day", "on the 12th"...: a moment, not a duration.
_A_MOMENT = (*"中前後后内內之以のに目年的到连連", "不停", "不断", "不斷", "两头", "兩頭", "满分", "滿分", "打鱼", "打魚")
# "1小时半", "1時間半", "1天半".
_HALF = {"w": (84, "h"), "d": (12, "h"), "h": (30, "m"), "m": (30, "s")}
_CLOSING = ".,:;!)、。，！：）"
_PART = re.compile(r"(\d{1,4})\s*([^\W\d_]+)")
_NEXT = re.compile(r"\s*,?\s*(?:(?:and|et|y|και)\s+)?(?=\d)")
# "1h30": the minutes go without a unit.
_BARE_MINUTES = re.compile(r"([0-5]\d)(?=$|[\s.,:;!)])")


@functools.cache
def _every_word() -> dict[str, str]:
    """The units by name, in all the languages: a reason is typed in any of them."""
    words = dict(_ALSO)
    for code in i18n.LOCALES:
        with i18n.locale(code):
            words |= {word: unit for unit in _UNITS for word in _words(unit)}
    return words


def _unit(word, after):
    """``(unit, length of its name)`` when ``word`` is one, or starts with one."""
    # "3D" is not three days.
    known = None if word == "D" else _every_word().get(fold(word))
    if known:
        # Not "24h/24", "2 day-old", "3 d'affilee".
        whole = not after or after.isspace() or after.isdecimal() or after in _CLOSING
        return (known, len(word)) if whole else None
    for name, unit in _UNSPACED.items():
        if word.startswith(name):
            moment = word.startswith(_A_MOMENT, len(name))
            return None if moment else (unit, len(name))
    return None


def leading_duration(text):
    """``(seconds, the text after it)`` when ``text`` starts with a duration, or None.

    "10m spam", "2 jours de pause", "1d 12h", "1h30, spam". Whole words only: nobody
    asked "3 mi amigo" to be minutes.
    """
    text = (text or "").strip()
    parts, end = [], 0
    while gap := _NEXT.match(text, end):
        start = gap.end()
        part = _PART.match(text, start)
        unit = part and _unit(part[2], text[part.end() : part.end() + 1])
        if unit and (
            not parts
            or _LARGEST_FIRST.index(unit[0]) > _LARGEST_FIRST.index(parts[-1][1])
        ):
            parts.append((int(part[1]), unit[0]))
            end = part.start(2) + unit[1]
            if unit[0] in _HALF and text.startswith("半", end) and not text.startswith("半夜", end):
                parts.append(_HALF[unit[0]])
                end += 1
                break
            continue
        minutes = parts and parts[-1][1] == "h" and _BARE_MINUTES.match(text, start)
        if minutes:
            parts.append((int(minutes[1]), "m"))
            end = minutes.end()
        elif not parts or start == end:
            return None  # "3 warnings", "1h4x"
        break
    seconds = _seconds("".join(f"{count}{unit}" for count, unit in parts))
    if seconds is None:
        return None
    return seconds, text[end:].lstrip(f" \n-{_CLOSING}")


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
