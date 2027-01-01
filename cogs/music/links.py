"""How many links to unknown sites Lavalink opens at once.

Lavalink keeps a thread for each link it opens, for as long as the site takes to answer,
and has few of them: a handful of links to a site that never answers would stop the music
of every server. The sites Lavalink knows are asked by name and answer or fail quickly.
"""

from __future__ import annotations

import asyncio
import functools
import time
import typing
from urllib.parse import urlsplit

from tools.i18n import _

KNOWN_SITES = (
    "youtube.com", "youtu.be", "spotify.com", "spotify.link", "deezer.com",
    "deezer.page.link", "apple.com", "soundcloud.com", "bandcamp.com", "twitch.tv",
    "vimeo.com", "nicovideo.jp",
)
PER_MEMBER = 1
# The bot has ten connections to Lavalink at most, and everything goes through them.
FOR_ALL = 4
WAIT_SECONDS = 10.0
# Our wait can end long before Lavalink's: the place stays taken meanwhile.
LOST_SECONDS = 1800.0
# A site that did not answer is not asked again for that long, whoever asks.
SILENT_SECONDS = 600.0
MAX_SILENT = 256
# "co.uk" and its like are not a site, and each name of these belongs to somebody else.
SHARED_ENDINGS = frozenset({"ac", "co", "com", "edu", "gov", "ne", "net", "or", "org"})
SHARED_SITES = (
    ".amazonaws.com", ".b-cdn.net", ".cloudfront.net", ".duckdns.org", ".github.io",
    ".herokuapp.com", ".netlify.app", ".pages.dev", ".r2.dev", ".radio.co",
    ".vercel.app", ".workers.dev",
)
TIMED_OUT = 28  # curl's code: sonolink talks to Lavalink with curl_cffi


class NoAnswer(Exception):
    """The link was not opened in time, or could not be tried at all."""


def no_answer() -> str:
    return _(
        "I can't open links from that site right now. Try YouTube, Spotify or the "
        "name of a song."
    )


def is_unknown_site(query: str) -> bool:
    if not query.lower().startswith(("http://", "https://")):
        return False
    try:
        host = (urlsplit(query).hostname or "").rstrip(".")
    except ValueError:
        return True
    return not any(host == site or host.endswith("." + site) for site in KNOWN_SITES)


def site_of(query: str) -> str:
    """The site of a link, without its subdomains: they all belong to the same person."""
    try:
        host = (urlsplit(query).hostname or "").rstrip(".").lower()
    except ValueError:
        return ""
    labels = host.split(".")
    if ":" in host or labels[-1].isdigit():
        return host
    if host.endswith(SHARED_SITES):
        return host
    # "a.example.com" -> "example.com", "a.example.co.uk" -> "example.co.uk"
    short = len(labels[-1]) == 2 and labels[-2:][0] in SHARED_ENDINGS
    return ".".join(labels[-3 if short else -2:])


class OpenLinks:
    """The links being opened: for each, who asked and until when it counts."""

    def __init__(self, clock: typing.Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._open: typing.Dict[object, typing.Tuple[typing.Any, float]] = {}
        self._silent: typing.Dict[str, float] = {}

    async def load(
        self, member_id: typing.Any, query: str, search: typing.Coroutine
    ) -> typing.Any:
        """The answer to ``search``, which opens ``query``. Raises :class:`NoAnswer`."""
        if not self.has_room(member_id, query):
            search.close()
            raise NoAnswer
        task = asyncio.ensure_future(search)
        self._open[task] = (member_id, self._clock() + LOST_SECONDS)
        site = site_of(query)
        task.add_done_callback(functools.partial(self._answered, site))
        done, _waiting = await asyncio.wait({task}, timeout=WAIT_SECONDS)
        if not done:
            self._keep_away_from(site)
            raise NoAnswer
        return task.result()

    def has_room(self, member_id: typing.Any, query: str) -> bool:
        now = self._clock()
        if self._silent.get(site_of(query), 0.0) > now:
            return False
        self._open = {key: one for key, one in self._open.items() if one[1] > now}
        # A saved song has no asker: only the limit for everybody counts for it.
        theirs = member_id is not None and sum(
            member == member_id for member, _until in self._open.values()
        )
        return len(self._open) < FOR_ALL and theirs < PER_MEMBER

    def _keep_away_from(self, site: str) -> None:
        self._silent.pop(site, None)
        if len(self._silent) >= MAX_SILENT:
            del self._silent[next(iter(self._silent))]
        self._silent[site] = self._clock() + SILENT_SECONDS

    def _answered(self, site: str, task: asyncio.Task) -> None:
        # Our own client gave up waiting: Lavalink's thread may still be busy.
        error = None if task.cancelled() else task.exception()
        if isinstance(error, TimeoutError) or getattr(error, "code", None) == TIMED_OUT:
            self._keep_away_from(site)
            return
        self._open.pop(task, None)
        self._silent.pop(site, None)
