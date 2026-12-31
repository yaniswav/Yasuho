from __future__ import annotations

import datetime
import random
import re
import unicodedata
from typing import Any, Optional, Sequence

import discord

# How much of a quoted-back argument a public message shows. Long enough for any
# real name (playlist names cap at 60, a voice channel name at 100), short enough
# that a 2000-character argument can neither blow the 2000-char message limit nor
# wall a channel.
ECHO_LIMIT = 80


def random_colour() -> int:
    """Return a random embed colour spanning the full RGB range."""
    return random.randint(0x000000, 0xFFFFFF)


def fold(text: str) -> str:
    """``text`` as people type it in a hurry: no capitals, no accents."""
    folded = unicodedata.normalize("NFKD", text.casefold())
    return "".join(char for char in folded if not unicodedata.combining(char))


class plural:
    def __init__(self, value: int):
        self.value: int = value

    def __format__(self, format_spec: str) -> str:
        v = self.value
        singular, sep, plural = format_spec.partition('|')
        plural = plural or f'{singular}s'
        if abs(v) != 1:
            return f'{v} {plural}'
        return f'{v} {singular}'


def human_join(seq: Sequence[str], delim: str = ', ', final: str = 'or') -> str:
    size = len(seq)
    if size == 0:
        return ''

    if size == 1:
        return seq[0]

    if size == 2:
        return f'{seq[0]} {final} {seq[1]}'

    return delim.join(seq[:-1]) + f' {final} {seq[-1]}'


def format_dt(dt: datetime.datetime, style: Optional[str] = None) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)

    if style is None:
        return f'<t:{int(dt.timestamp())}>'
    return f'<t:{int(dt.timestamp())}:{style}>'


# ---------------------------------------------------------------------------
# Quoting somebody else's text into a message the bot signs
# ---------------------------------------------------------------------------
# Third-party text (a track title, a playlist name, a channel name a moderator
# typed) is markup until it is made inert. These live HERE, and not in one
# package, because three of them already need the same rule: cogs/music's
# safetext, cogs/community/profile's presence card and cogs/moderation. A rule
# with three copies is a rule that drifts.


_LABEL_SAFE = str.maketrans("[]\\", "()/")


def one_line(text: Any) -> str:
    """Collapse every run of whitespace, newlines included, into single spaces.

    Markdown structure (``#``, ``-#``, ``>``) only means anything at the START of
    a line, so a value with no interior newline left cannot forge a heading or a
    quote block inside a message someone else's text is embedded in.
    """
    return " ".join(str(text).split())


_QUOTES = {'"': '"', "'": "'", "\u201c": "\u201d", "\u2018": "\u2019", "\u00ab": "\u00bb", "\u300c": "\u300d"}


def unquoted(text: str) -> str:
    """``text`` without the pair of quotes around it.

    An argument that takes the rest of the line keeps the quotes people type
    around a name with spaces, as every other argument needs them.
    """
    text = text.strip()
    if len(text) > 2 and _QUOTES.get(text[0]) == text[-1]:
        return text[1:-1].strip()
    return text


def link_label(text: Any, *, limit: int | None = None) -> str:
    """``text`` flattened and made inert inside a ``[label](url)`` link label.

    A ``]`` closes the label early and a trailing ``\\`` escapes the closing one,
    so a title like ``x](https://evil.example) [free nitro`` could draw its own
    link. They are replaced, not escaped: Discord on phones shows the escaping
    backslashes, and ``Song (Remix)`` reads well everywhere.
    """
    flattened = one_line(text)
    if limit is not None and len(flattened) > limit:
        flattened = flattened[: max(0, limit - 3)] + "..."
    return flattened.translate(_LABEL_SAFE)


# What counts as a link in what Yasuho repeats in her own name. A bare "example.com" is not clickable in Discord. Not anchored, and read with
# .search(): a link counts wherever it stands in the text.
LINK_RE = re.compile(r"https?://\S+|discord\.gg/\S+", re.IGNORECASE)
INVITE_RE = re.compile(
    r"(?:https?://)?(?:www\.)?"
    r"(?:discord(?:\.gg|app\.com/invite|\.com/invite)|discord\.me|discord\.io)"
    r"/[\w-]+",
    re.IGNORECASE,
)


def contains_link(text) -> bool:
    """True when a link or a Discord invite appears ANYWHERE inside ``text``."""

    # A backslash is not shown, and the link behind it may still open.
    text = str(text).replace("\\", "")
    return bool(LINK_RE.search(text) or INVITE_RE.search(text))


def public_echo(text: Any, *, limit: int = ECHO_LIMIT, links: bool = True) -> str:
    """A user-typed value made inert for quoting back into a PUBLIC message.

    Flattened, clipped to ``limit``, then markdown-escaped. The escape is
    ``discord.utils.escape_markdown``, which neutralises ``* _ ~ | `` ` `` \\``,
    a line-leading ``>`` and a complete ``[text](url)`` - so a name like
    ``[click here](https://evil.example)`` is quoted as visible text instead of
    becoming a link the bot appears to endorse. Every ``](`` is escaped as well,
    since the text around the value could close a link it leaves open. Clipping
    happens BEFORE the escape so the cap governs what the member wrote, not how
    many backslashes it took to defuse it (and so the clip can never cut a
    ``\\x`` pair in half).

    A bare address stays clickable, unless ``links`` is False: its ``://`` is then
    escaped too, which shows the same text without the link.

    This is only half the guard: it stops the MARKUP. The PINGS are stopped at
    the send, by passing ``allowed_mentions=discord.AllowedMentions.none()`` -
    the two always travel together.
    """
    flattened = one_line(text)
    if len(flattened) > limit:
        flattened = flattened[: max(0, limit - 3)] + "..."
    escaped = discord.utils.escape_markdown(flattened, ignore_links=links)
    escaped = escaped.replace("](", "]\\(")
    return escaped if links else escaped.replace("://", "\\://")
