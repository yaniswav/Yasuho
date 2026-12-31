"""How many links to unknown sites Lavalink opens at once.

Lavalink keeps a thread for each link it opens, for as long as the site takes to answer,
and has few of them: a handful of links to a site that never answers would stop the music
of every server. The sites Lavalink knows are asked by name and answer or fail quickly.
"""

from __future__ import annotations

import asyncio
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


class OpenLinks:
    """The links being opened: for each, who asked and until when it counts."""

    def __init__(self, clock: typing.Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._open: typing.Dict[object, typing.Tuple[typing.Any, float]] = {}

    async def load(self, member_id: typing.Any, search: typing.Coroutine) -> typing.Any:
        """The answer to ``search``. Raises :class:`NoAnswer`."""
        if not self.has_room(member_id):
            search.close()
            raise NoAnswer
        task = asyncio.ensure_future(search)
        self._open[task] = (member_id, self._clock() + LOST_SECONDS)
        task.add_done_callback(self._answered)
        done, _waiting = await asyncio.wait({task}, timeout=WAIT_SECONDS)
        if not done:
            raise NoAnswer
        return task.result()

    def has_room(self, member_id: typing.Any) -> bool:
        now = self._clock()
        self._open = {key: one for key, one in self._open.items() if one[1] > now}
        # A saved song has no asker: only the limit for everybody counts for it.
        theirs = member_id is not None and sum(
            member == member_id for member, _until in self._open.values()
        )
        return len(self._open) < FOR_ALL and theirs < PER_MEMBER

    def _answered(self, task: asyncio.Task) -> None:
        # Our own client gave up waiting: Lavalink's thread may still be busy.
        error = None if task.cancelled() else task.exception()
        if isinstance(error, TimeoutError) or getattr(error, "code", None) == TIMED_OUT:
            return
        self._open.pop(task, None)
